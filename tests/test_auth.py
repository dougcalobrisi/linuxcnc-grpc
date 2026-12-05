"""
The optional bearer token and TLS (auth.py, create_server, main).

The interceptor tests use the real CommandPoolRouter and LongLivedCallBudget
around generic handlers, so what is checked is the pipeline create_server
builds; GetServerInfo is checked on a real create_server.
"""

from __future__ import annotations

import importlib
import os
import shutil
import subprocess
import sys
import threading
import time
from concurrent import futures
from unittest.mock import patch

import grpc
import pytest

from linuxcnc_grpc import auth
from linuxcnc_grpc.call_budget import (
    CommandPoolRouter,
    LongLivedCallBudget,
    new_command_pool,
    running_in_the_command_pool,
)
from linuxcnc_pb import linuxcnc_pb2, linuxcnc_pb2_grpc

from test_command_helper import service_module  # noqa: F401  (fixture)

THREAD_WAIT_TIMEOUT = 10.0
GOOD_TOKEN = "a" * 24 + "0123456789abcdef"  # 40 characters
WRONG_TOKEN = "b" * 40


def identity(value):
    return value


def bearer(token):
    return (("authorization", f"Bearer {token}"),)


# ---------------------------------------------------------------- token file

def write_private_file(directory, name, content, mode=0o600):
    path = directory / name
    path.write_bytes(content.encode() if isinstance(content, str) else content)
    os.chmod(path, mode)
    return path


@pytest.fixture
def private_directory(tmp_path):
    # tmp_path's parents are private to this user on the test machines; the
    # directory itself is made 0700 so the walk's checks pass.
    os.chmod(tmp_path, 0o700)
    return tmp_path


class TestTokenFile:
    def test_reads_the_token_without_surrounding_whitespace(self, private_directory):
        token_path = write_private_file(private_directory, "token", GOOD_TOKEN + "\n")
        assert auth.read_token_file(token_path) == GOOD_TOKEN

    def test_refuses_a_short_token_without_showing_it(self, private_directory):
        token_path = write_private_file(private_directory, "token", "short-secret")
        with pytest.raises(auth.CredentialFileError) as refusal:
            auth.read_token_file(token_path)
        assert "12 characters" in str(refusal.value)
        assert "short-secret" not in str(refusal.value)

    def test_refuses_a_token_too_long_for_grpc_metadata(self):
        with pytest.raises(auth.CredentialFileError, match="at most") as refusal:
            auth.check_token("x" * (auth.MAXIMUM_TOKEN_LENGTH + 1), "LINUXCNC_GRPC_TOKEN")
        assert "x" * 40 not in str(refusal.value)

    @pytest.mark.parametrize(
        "environment",
        [
            {auth.TOKEN_ENVIRONMENT_VARIABLE: " \n"},
            {auth.TOKEN_FILE_ENVIRONMENT_VARIABLE: ""},
        ],
    )
    def test_a_blank_token_variable_is_an_error_not_no_token(self, environment):
        with pytest.raises(auth.CredentialFileError, match="set but empty"):
            auth.token_from_settings(None, environment)

    def test_refuses_spaces(self, private_directory):
        token_path = write_private_file(private_directory, "token", "x" * 20 + " " + "y" * 20)
        with pytest.raises(auth.CredentialFileError, match="without spaces"):
            auth.read_token_file(token_path)

    @pytest.mark.parametrize("mode", [0o640, 0o604, 0o644])
    def test_refuses_a_file_others_can_read(self, private_directory, mode):
        token_path = write_private_file(private_directory, "token", GOOD_TOKEN, mode=mode)
        with pytest.raises(auth.CredentialFileError, match="chmod 600") as refusal:
            auth.read_token_file(token_path)
        assert GOOD_TOKEN not in str(refusal.value)

    def test_refuses_a_symbolic_link(self, private_directory):
        token_path = write_private_file(private_directory, "token", GOOD_TOKEN)
        link_path = private_directory / "link"
        link_path.symlink_to(token_path)
        with pytest.raises(auth.CredentialFileError, match="symbolic link"):
            auth.read_token_file(link_path)

    def test_refuses_a_directory_others_can_write(self, private_directory):
        shared_directory = private_directory / "shared"
        shared_directory.mkdir()
        os.chmod(shared_directory, 0o777)
        token_path = write_private_file(shared_directory, "token", GOOD_TOKEN)
        with pytest.raises(auth.CredentialFileError, match="other users can change"):
            auth.read_token_file(token_path)

    def test_refuses_a_missing_file(self, private_directory):
        with pytest.raises(auth.CredentialFileError, match="cannot open"):
            auth.read_token_file(private_directory / "absent")

    def test_refuses_a_key_file_others_can_read(self, private_directory):
        key_path = write_private_file(
            private_directory, "server.key", "-----BEGIN PRIVATE KEY-----\n", mode=0o644
        )
        with pytest.raises(auth.CredentialFileError, match="chmod 600"):
            auth.read_tls_key_file(key_path)


class TestBearerToken:
    @pytest.mark.parametrize(
        "metadata, expected",
        [
            ((("authorization", "Bearer abc"),), "abc"),
            ((("other", "x"), ("authorization", "Bearer  abc ")), "abc"),
            ((("authorization", "Basic abc"),), None),
            ((("authorization", "bearer abc"),), None),
            ((), None),
            (None, None),
        ],
    )
    def test_reads_only_a_bearer_token(self, metadata, expected):
        assert auth.bearer_token_from(metadata) == expected


# --------------------------------------------------------------- interceptor

class RecordingHandlers:
    """Handlers that record which pool ran them."""

    def __init__(self):
        self.command_pool_flags = []
        self.calls = 0
        self.lock = threading.Lock()

    def unary(self, request, context):
        with self.lock:
            self.calls += 1
            self.command_pool_flags.append(running_in_the_command_pool())
        return b"ok"

    def stream(self, request, context):
        with self.lock:
            self.calls += 1
        yield b"one"
        yield b"two"


@pytest.fixture
def token_server():
    """A server with the interceptor pipeline create_server builds, a token."""
    handlers = RecordingHandlers()
    command_pool = new_command_pool(4)
    interceptor = auth.TokenInterceptor(GOOD_TOKEN)
    server = grpc.server(
        futures.ThreadPoolExecutor(max_workers=8),
        interceptors=[interceptor, CommandPoolRouter(command_pool), LongLivedCallBudget(4)],
    )

    def unary_handler():
        return grpc.unary_unary_rpc_method_handler(
            handlers.unary, request_deserializer=identity, response_serializer=identity
        )

    def stream_handler():
        return grpc.unary_stream_rpc_method_handler(
            handlers.stream, request_deserializer=identity, response_serializer=identity
        )

    server.add_generic_rpc_handlers((
        grpc.method_handlers_generic_handler("linuxcnc.LinuxCNCService", {
            "SendCommand": unary_handler(),
            "GetStatus": unary_handler(),
            # A real protobuf deserializer, for the malformed-body case.
            "ListFiles": grpc.unary_unary_rpc_method_handler(
                handlers.unary,
                request_deserializer=linuxcnc_pb2.ListFilesRequest.FromString,
                response_serializer=identity,
            ),
            "StreamStatus": stream_handler(),
        }),
        grpc.method_handlers_generic_handler("grpc.health.v1.Health", {
            "Check": unary_handler(),
            "Watch": stream_handler(),
        }),
    ))
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    channel = grpc.insecure_channel(f"127.0.0.1:{port}")
    yield handlers, channel, interceptor
    channel.close()
    server.stop(0).wait(THREAD_WAIT_TIMEOUT)
    command_pool.shutdown(wait=False)


def unary(channel, method):
    return channel.unary_unary(
        method, request_serializer=identity, response_deserializer=identity
    )


def stream(channel, method):
    return channel.unary_stream(
        method, request_serializer=identity, response_deserializer=identity
    )


class TestTokenInterceptor:
    def test_a_call_with_the_token_goes_through(self, token_server):
        handlers, channel, _ = token_server
        answer = unary(channel, "/linuxcnc.LinuxCNCService/GetStatus")(
            b"", metadata=bearer(GOOD_TOKEN), timeout=THREAD_WAIT_TIMEOUT
        )
        assert answer == b"ok"

    @pytest.mark.parametrize(
        "metadata",
        [
            None,
            bearer(WRONG_TOKEN),
            bearer(GOOD_TOKEN[:-1]),
            (("authorization", GOOD_TOKEN),),
            (("authorization", f"Basic {GOOD_TOKEN}"),),
        ],
        ids=["missing", "wrong", "prefix", "no-scheme", "basic"],
    )
    def test_a_call_without_the_token_is_refused_before_the_handler(
        self, token_server, metadata
    ):
        handlers, channel, interceptor = token_server
        with pytest.raises(grpc.RpcError) as refusal:
            unary(channel, "/linuxcnc.LinuxCNCService/SendCommand")(
                b"", metadata=metadata, timeout=THREAD_WAIT_TIMEOUT
            )
        assert refusal.value.code() == grpc.StatusCode.UNAUTHENTICATED
        assert refusal.value.details() == auth.UNAUTHENTICATED_MESSAGE
        assert (auth.REASON_METADATA_KEY, auth.REASON_UNAUTHENTICATED) in (
            refusal.value.trailing_metadata()
        )
        assert handlers.calls == 0
        assert interceptor.refused_calls == 1

    def test_a_stream_without_the_token_is_refused(self, token_server):
        handlers, channel, _ = token_server
        with pytest.raises(grpc.RpcError) as refusal:
            list(stream(channel, "/linuxcnc.LinuxCNCService/StreamStatus")(
                b"", timeout=THREAD_WAIT_TIMEOUT
            ))
        assert refusal.value.code() == grpc.StatusCode.UNAUTHENTICATED
        assert handlers.calls == 0

    def test_a_stream_with_the_token_streams(self, token_server):
        _, channel, _ = token_server
        answers = list(stream(channel, "/linuxcnc.LinuxCNCService/StreamStatus")(
            b"", metadata=bearer(GOOD_TOKEN), timeout=THREAD_WAIT_TIMEOUT
        ))
        assert answers == [b"one", b"two"]

    def test_health_needs_no_token(self, token_server):
        _, channel, _ = token_server
        assert unary(channel, "/grpc.health.v1.Health/Check")(
            b"", timeout=THREAD_WAIT_TIMEOUT
        ) == b"ok"
        assert list(stream(channel, "/grpc.health.v1.Health/Watch")(
            b"", timeout=THREAD_WAIT_TIMEOUT
        )) == [b"one", b"two"]

    def test_an_unknown_method_is_unimplemented(self, token_server):
        _, channel, _ = token_server
        with pytest.raises(grpc.RpcError) as refusal:
            unary(channel, "/linuxcnc.LinuxCNCService/NoSuchMethod")(
                b"", timeout=THREAD_WAIT_TIMEOUT
            )
        assert refusal.value.code() == grpc.StatusCode.UNIMPLEMENTED

    def test_an_authorised_command_still_runs_in_the_command_pool(self, token_server):
        handlers, channel, _ = token_server
        unary(channel, "/linuxcnc.LinuxCNCService/SendCommand")(
            b"", metadata=bearer(GOOD_TOKEN), timeout=THREAD_WAIT_TIMEOUT
        )
        assert handlers.command_pool_flags == [True]

    def test_a_flood_without_the_token_does_not_keep_a_command_out(self, token_server):
        """Refusals are cheap: an authorised command sent amid 300 refused
        ones is answered promptly."""
        handlers, channel, _ = token_server
        send_command = unary(channel, "/linuxcnc.LinuxCNCService/SendCommand")
        flood = [
            send_command.future(b"", timeout=THREAD_WAIT_TIMEOUT) for _ in range(300)
        ]
        started_at = time.monotonic()
        assert send_command(b"", metadata=bearer(GOOD_TOKEN), timeout=THREAD_WAIT_TIMEOUT) == b"ok"
        assert time.monotonic() - started_at < 2.0
        for refused_call in flood:
            with pytest.raises(grpc.RpcError):
                refused_call.result()
        assert handlers.calls == 1

    def test_a_refused_command_never_runs_in_the_command_pool(self, token_server):
        """The command pool's threads are for stops and authorised commands."""
        _, channel, interceptor = token_server
        refusal_threads_in_command_pool = []
        real_note_refusal = interceptor._note_refusal

        def note_and_record(method, peer):
            refusal_threads_in_command_pool.append(running_in_the_command_pool())
            real_note_refusal(method, peer)

        interceptor._note_refusal = note_and_record
        with pytest.raises(grpc.RpcError):
            unary(channel, "/linuxcnc.LinuxCNCService/SendCommand")(
                b"", timeout=THREAD_WAIT_TIMEOUT
            )
        assert refusal_threads_in_command_pool == [False]

    def test_a_malformed_body_without_the_token_is_refused_as_unauthenticated(
        self, token_server
    ):
        handlers, channel, _ = token_server
        with pytest.raises(grpc.RpcError) as refusal:
            unary(channel, "/linuxcnc.LinuxCNCService/ListFiles")(
                b"\xff\xff\xff", timeout=THREAD_WAIT_TIMEOUT
            )
        assert refusal.value.code() == grpc.StatusCode.UNAUTHENTICATED
        assert handlers.calls == 0

    def test_calls_that_never_send_their_body_do_not_hold_threads(self, token_server):
        """Tokenless calls whose request never arrives are refused at once,
        so they cannot fill a pool (the general pool has 8 threads here)."""
        handlers, channel, _ = token_server
        body_never_comes = threading.Event()

        def request_that_never_arrives():
            body_never_comes.wait()
            yield b""

        held_calls = [
            channel.stream_unary(
                "/linuxcnc.LinuxCNCService/SendCommand",
                request_serializer=identity, response_deserializer=identity,
            ).future(request_that_never_arrives(), timeout=THREAD_WAIT_TIMEOUT)
            for _ in range(16)
        ]
        try:
            for held_call in held_calls:
                with pytest.raises(grpc.RpcError) as refusal:
                    held_call.result(timeout=THREAD_WAIT_TIMEOUT)
                assert refusal.value.code() == grpc.StatusCode.UNAUTHENTICATED
            started_at = time.monotonic()
            assert unary(channel, "/linuxcnc.LinuxCNCService/SendCommand")(
                b"", metadata=bearer(GOOD_TOKEN), timeout=THREAD_WAIT_TIMEOUT
            ) == b"ok"
            assert time.monotonic() - started_at < 2.0
        finally:
            body_never_comes.set()

    def test_refusals_from_one_peer_are_logged_once_a_minute(self, token_server, caplog):
        _, channel, interceptor = token_server
        get_status = unary(channel, "/linuxcnc.LinuxCNCService/GetStatus")
        for _ in range(5):
            with pytest.raises(grpc.RpcError):
                get_status(b"", metadata=bearer(WRONG_TOKEN), timeout=THREAD_WAIT_TIMEOUT)
        refusal_lines = [
            record for record in caplog.records if "missing or wrong token" in record.getMessage()
        ]
        assert len(refusal_lines) == 1
        assert interceptor.refused_calls == 5
        assert all(WRONG_TOKEN not in record.getMessage() for record in caplog.records)

    def test_refusals_from_new_connections_of_one_address_are_logged_once(
        self, token_server, caplog
    ):
        handlers, channel, interceptor = token_server
        target = channel._channel.target().decode()
        for _ in range(3):
            with grpc.insecure_channel(target) as fresh_channel:
                with pytest.raises(grpc.RpcError):
                    unary(fresh_channel, "/linuxcnc.LinuxCNCService/GetStatus")(
                        b"", timeout=THREAD_WAIT_TIMEOUT
                    )
        refusal_lines = [
            record for record in caplog.records if "missing or wrong token" in record.getMessage()
        ]
        assert len(refusal_lines) == 1

    @pytest.mark.parametrize(
        "peer, expected",
        [
            ("ipv4:10.0.0.5:51234", "ipv4:10.0.0.5"),
            ("ipv6:[::1]:5555", "ipv6:[::1]"),
            ("unix:/tmp/socket", "unix:/tmp/socket"),
            (None, "unknown peer"),
        ],
    )
    def test_client_address_drops_the_port(self, peer, expected):
        assert auth.client_address(peer) == expected

    def test_needs_a_token(self):
        with pytest.raises(ValueError):
            auth.TokenInterceptor("")


# ------------------------------------------------------------------------ TLS

@pytest.fixture(scope="module")
def test_certificates(tmp_path_factory):
    """A CA and a server certificate for localhost and 127.0.0.1, by openssl."""
    if shutil.which("openssl") is None:
        pytest.skip("openssl is not installed")
    directory = tmp_path_factory.mktemp("tls")
    os.chmod(directory, 0o700)

    def openssl(*arguments):
        subprocess.run(["openssl", *arguments], cwd=directory, check=True, capture_output=True)

    openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
            "-subj", "/CN=test CA", "-keyout", "ca.key", "-out", "ca.pem")
    openssl("req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=localhost",
            "-keyout", "server.key", "-out", "server.csr")
    (directory / "san.cnf").write_text("subjectAltName=DNS:localhost,IP:127.0.0.1\n")
    openssl("x509", "-req", "-in", "server.csr", "-CA", "ca.pem", "-CAkey", "ca.key",
            "-CAcreateserial", "-days", "2", "-extfile", "san.cnf", "-out", "server.pem")
    for name in ("server.key", "ca.key"):
        os.chmod(directory / name, 0o600)
    return directory


@pytest.fixture
def tls_server(test_certificates):
    server = grpc.server(
        futures.ThreadPoolExecutor(max_workers=4),
        interceptors=[auth.TokenInterceptor(GOOD_TOKEN)],
    )
    handlers = RecordingHandlers()
    server.add_generic_rpc_handlers((
        grpc.method_handlers_generic_handler("linuxcnc.LinuxCNCService", {
            "GetStatus": grpc.unary_unary_rpc_method_handler(
                handlers.unary, request_deserializer=identity, response_serializer=identity
            ),
        }),
    ))
    credentials = auth.server_credentials(
        str(test_certificates / "server.pem"), str(test_certificates / "server.key")
    )
    port = server.add_secure_port("127.0.0.1:0", credentials)
    server.start()
    yield port
    server.stop(0).wait(THREAD_WAIT_TIMEOUT)


class TestTls:
    def test_the_documented_python_client_connects(self, tls_server, test_certificates):
        """getting-started.md's snippet: TLS trusting the CA, the token as
        access_token_call_credentials."""
        channel_credentials = grpc.composite_channel_credentials(
            grpc.ssl_channel_credentials(
                root_certificates=(test_certificates / "ca.pem").read_bytes()
            ),
            grpc.access_token_call_credentials(GOOD_TOKEN),
        )
        with grpc.secure_channel(f"localhost:{tls_server}", channel_credentials) as channel:
            assert unary(channel, "/linuxcnc.LinuxCNCService/GetStatus")(
                b"", timeout=THREAD_WAIT_TIMEOUT
            ) == b"ok"

    def test_tls_without_the_token_is_refused(self, tls_server, test_certificates):
        channel_credentials = grpc.ssl_channel_credentials(
            root_certificates=(test_certificates / "ca.pem").read_bytes()
        )
        with grpc.secure_channel(f"localhost:{tls_server}", channel_credentials) as channel:
            with pytest.raises(grpc.RpcError) as refusal:
                unary(channel, "/linuxcnc.LinuxCNCService/GetStatus")(
                    b"", timeout=THREAD_WAIT_TIMEOUT
                )
        assert refusal.value.code() == grpc.StatusCode.UNAUTHENTICATED

    def test_a_plain_client_cannot_talk_to_it(self, tls_server):
        with grpc.insecure_channel(f"127.0.0.1:{tls_server}") as channel:
            with pytest.raises(grpc.RpcError) as failure:
                unary(channel, "/linuxcnc.LinuxCNCService/GetStatus")(b"", timeout=2.0)
        assert failure.value.code() == grpc.StatusCode.UNAVAILABLE

    def test_an_encrypted_key_is_refused(self, private_directory):
        key_path = write_private_file(
            private_directory, "server.key",
            "-----BEGIN ENCRYPTED PRIVATE KEY-----\nabc\n-----END ENCRYPTED PRIVATE KEY-----\n",
        )
        with pytest.raises(auth.CredentialFileError, match="encrypted"):
            auth.read_tls_key_file(key_path)

    def test_a_key_that_does_not_match_the_certificate_is_refused(
        self, test_certificates, private_directory
    ):
        other_key = private_directory / "other.key"
        subprocess.run(
            ["openssl", "genpkey", "-algorithm", "RSA", "-out", str(other_key)],
            check=True, capture_output=True,
        )
        os.chmod(other_key, 0o600)
        with pytest.raises(auth.CredentialFileError, match="cannot be used together"):
            auth.server_credentials(str(test_certificates / "server.pem"), str(other_key))

    def test_a_fifo_as_certificate_does_not_hang(self, private_directory):
        fifo_path = private_directory / "cert.pem"
        os.mkfifo(fifo_path)
        with pytest.raises(auth.CredentialFileError, match="not a regular file"):
            auth.read_certificate_file(fifo_path)

    def test_a_certificate_file_without_a_certificate_is_refused(self, private_directory):
        not_a_certificate = write_private_file(private_directory, "cert.pem", "hello")
        with pytest.raises(auth.CredentialFileError, match="no PEM certificate"):
            auth.read_certificate_file(not_a_certificate)


# ------------------------------------------------------------------ warnings

class TestSecurityWarnings:
    @pytest.fixture
    def server_module(self, service_module, mock_hal_module):  # noqa: F811
        with patch.dict(sys.modules, {"hal": mock_hal_module}):
            sys.modules.pop("linuxcnc_grpc.server", None)
            sys.modules.pop("linuxcnc_grpc.hal_service", None)
            yield importlib.import_module("linuxcnc_grpc.server")
        sys.modules.pop("linuxcnc_grpc.server", None)
        sys.modules.pop("linuxcnc_grpc.hal_service", None)

    @pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1", "[::1]", "127.0.1.1"])
    def test_none_on_loopback(self, server_module, host):
        assert server_module.security_warnings(host, False, False) == []

    @pytest.mark.parametrize("host", ["127.example.com", "0.0.0.0", "::", "cnc.local"])
    def test_names_that_merely_look_local_are_warned_about(self, server_module, host):
        assert len(server_module.security_warnings(host, False, False)) == 2

    def test_no_token_and_no_tls_on_the_network(self, server_module):
        warnings = server_module.security_warnings("0.0.0.0", False, False)
        assert len(warnings) == 2
        assert warnings[0].startswith("NO TOKEN")
        assert warnings[1].startswith("NO TLS")
        assert "token" not in warnings[1]

    def test_a_token_without_tls_says_the_token_is_in_clear_text(self, server_module):
        warnings = server_module.security_warnings("192.168.1.5", True, False)
        assert len(warnings) == 1
        assert "and the token" in warnings[0]

    def test_none_with_token_and_tls(self, server_module):
        assert server_module.security_warnings("0.0.0.0", True, True) == []

    def test_get_server_info_reports_token_and_tls(self, server_module):
        real_servicer_class = server_module.LinuxCNCServiceServicer
        with patch.object(real_servicer_class, "_linuxcnc_is_reachable", return_value=True):
            server = server_module.create_server(
                host="127.0.0.1", port=0, error_channel_mode="off", command_helper=False,
                token=GOOD_TOKEN,
            )
        try:
            # create_server bound port 0 without telling which; a second
            # port shares the same pipeline.
            bound_port = server.add_insecure_port("127.0.0.1:0")
            server.start()
            with grpc.insecure_channel(f"127.0.0.1:{bound_port}") as channel:
                stub = linuxcnc_pb2_grpc.LinuxCNCServiceStub(channel)
                with pytest.raises(grpc.RpcError) as refusal:
                    stub.GetServerInfo(linuxcnc_pb2.GetServerInfoRequest(), timeout=5)
                assert refusal.value.code() == grpc.StatusCode.UNAUTHENTICATED
                server_info = stub.GetServerInfo(
                    linuxcnc_pb2.GetServerInfoRequest(), metadata=bearer(GOOD_TOKEN), timeout=5
                )
            assert server_info.auth_required is True
            assert server_info.tls is False
        finally:
            server.stop(0)

    def test_a_bad_token_file_stops_main_with_status_2(self, server_module, private_directory):
        token_path = write_private_file(private_directory, "token", GOOD_TOKEN, mode=0o644)
        with patch.object(sys, "argv", ["linuxcnc-grpc", "--token-file", str(token_path)]), \
                patch.object(server_module, "serve") as serve:
            with pytest.raises(SystemExit) as exit_status:
                server_module.main()
        assert exit_status.value.code == 2
        serve.assert_not_called()

    def test_main_reads_the_token_file_from_the_environment(
        self, server_module, private_directory
    ):
        token_path = write_private_file(private_directory, "token", GOOD_TOKEN)
        with patch.object(sys, "argv", ["linuxcnc-grpc"]), \
                patch.dict(os.environ, {auth.TOKEN_FILE_ENVIRONMENT_VARIABLE: str(token_path)}), \
                patch.object(server_module, "serve") as serve:
            server_module.main()
        assert serve.call_args.kwargs["token"] == GOOD_TOKEN
        assert serve.call_args.kwargs["tls_credentials"] is None

    def test_main_takes_the_token_itself_from_the_environment(self, server_module):
        with patch.object(sys, "argv", ["linuxcnc-grpc"]), \
                patch.dict(os.environ, {auth.TOKEN_ENVIRONMENT_VARIABLE: GOOD_TOKEN}), \
                patch.object(server_module, "serve") as serve:
            server_module.main()
        assert serve.call_args.kwargs["token"] == GOOD_TOKEN

    def test_a_short_token_in_the_environment_stops_main(self, server_module, caplog):
        with patch.object(sys, "argv", ["linuxcnc-grpc"]), \
                patch.dict(os.environ, {auth.TOKEN_ENVIRONMENT_VARIABLE: "short-secret"}), \
                patch.object(server_module, "serve") as serve:
            with pytest.raises(SystemExit) as exit_status:
                server_module.main()
        assert exit_status.value.code == 2
        serve.assert_not_called()
        assert all("short-secret" not in record.getMessage() for record in caplog.records)

    def test_a_token_file_and_a_token_together_stop_main(self, server_module, private_directory):
        token_path = write_private_file(private_directory, "token", GOOD_TOKEN)
        with patch.object(sys, "argv", ["linuxcnc-grpc", "--token-file", str(token_path)]), \
                patch.dict(os.environ, {auth.TOKEN_ENVIRONMENT_VARIABLE: GOOD_TOKEN}), \
                patch.object(server_module, "serve") as serve:
            with pytest.raises(SystemExit) as exit_status:
                server_module.main()
        assert exit_status.value.code == 2
        serve.assert_not_called()

    def test_main_removes_the_token_from_its_environment(self, server_module):
        with patch.object(sys, "argv", ["linuxcnc-grpc"]), \
                patch.dict(os.environ, {auth.TOKEN_ENVIRONMENT_VARIABLE: GOOD_TOKEN}), \
                patch.object(server_module, "serve"):
            server_module.main()
            assert auth.TOKEN_ENVIRONMENT_VARIABLE not in os.environ

    @pytest.mark.parametrize(
        "arguments",
        [
            ["--token-file", ""],
            ["--tls-cert", "", "--tls-key", "/x.key"],
            ["--tls-cert", "/x.pem", "--tls-key", " "],
        ],
    )
    def test_an_empty_credential_path_is_a_usage_error(self, server_module, arguments):
        with patch.object(sys, "argv", ["linuxcnc-grpc", *arguments]), \
                patch.object(server_module, "serve") as serve:
            with pytest.raises(SystemExit) as exit_status:
                server_module.main()
        assert exit_status.value.code == 2
        serve.assert_not_called()

    @pytest.mark.parametrize("bad_token", ["", "short", "x" * 1025, "a" * 32 + "\n"])
    def test_create_server_refuses_an_unusable_token(self, server_module, bad_token):
        with pytest.raises(auth.CredentialFileError):
            server_module.create_server(host="127.0.0.1", port=0, token=bad_token)

    def test_create_server_serves_tls_and_reports_it(self, server_module, test_certificates):
        credentials = auth.server_credentials(
            str(test_certificates / "server.pem"), str(test_certificates / "server.key")
        )
        real_servicer_class = server_module.LinuxCNCServiceServicer
        with patch.object(real_servicer_class, "_linuxcnc_is_reachable", return_value=True):
            server = server_module.create_server(
                host="127.0.0.1", port=0, error_channel_mode="off", command_helper=False,
                token=GOOD_TOKEN, tls_credentials=credentials,
            )
        try:
            bound_port = server.add_secure_port("127.0.0.1:0", credentials)
            server.start()
            channel_credentials = grpc.composite_channel_credentials(
                grpc.ssl_channel_credentials(
                    root_certificates=(test_certificates / "ca.pem").read_bytes()
                ),
                grpc.access_token_call_credentials(GOOD_TOKEN),
            )
            with grpc.secure_channel(f"localhost:{bound_port}", channel_credentials) as channel:
                server_info = linuxcnc_pb2_grpc.LinuxCNCServiceStub(channel).GetServerInfo(
                    linuxcnc_pb2.GetServerInfoRequest(), timeout=5
                )
            assert server_info.auth_required is True
            assert server_info.tls is True
        finally:
            server.stop(0)

    def test_tls_cert_without_key_is_a_usage_error(self, server_module):
        with patch.object(sys, "argv", ["linuxcnc-grpc", "--tls-cert", "/x.pem"]), \
                patch.object(server_module, "serve") as serve:
            with pytest.raises(SystemExit) as exit_status:
                server_module.main()
        assert exit_status.value.code == 2
        serve.assert_not_called()
