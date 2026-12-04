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
        interceptors=[CommandPoolRouter(command_pool), interceptor, LongLivedCallBudget(4)],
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

    def test_tls_cert_without_key_is_a_usage_error(self, server_module):
        with patch.object(sys, "argv", ["linuxcnc-grpc", "--tls-cert", "/x.pem"]), \
                patch.object(server_module, "serve") as serve:
            with pytest.raises(SystemExit) as exit_status:
                server_module.main()
        assert exit_status.value.code == 2
        serve.assert_not_called()
