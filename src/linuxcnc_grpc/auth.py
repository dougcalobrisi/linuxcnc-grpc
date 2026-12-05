"""
Optional bearer token and TLS for the server (both off unless configured).

Token: ``--token-file PATH`` (or ``LINUXCNC_GRPC_TOKEN_FILE``). The file is
read once at startup, never through a path that is checked and then opened
again: every directory from the root down is opened relative to the one
before it, never through a symbolic link, and checked on its descriptor
(owned by this user or root, not writable by others unless sticky); the file
itself must be a regular file of this user or root with no access for group
or others. The token is the file's content without surrounding whitespace:
at least MINIMUM_TOKEN_LENGTH printable ASCII characters without spaces.
Or the token itself in ``LINUXCNC_GRPC_TOKEN`` (not both): a process's
environment is readable only by its user and root. There is no option that
takes the token itself (command lines show in ps).

TokenInterceptor asks every call except the health service's for
``authorization: Bearer <token>`` and compares it in constant time. It runs
on gRPC's serving thread, before the call is given to an executor, and
costs one comparison; a refusal is a handler that aborts with
UNAUTHENTICATED (and the trailing metadata ``linuxcnc-grpc-reason:
unauthenticated``) without waiting for, reading or parsing the request, and
without touching the servicer. It is the first interceptor: an accepted call
gets the rest of the pipeline's handler unchanged (so CommandPoolRouter's
choice of the command pool for SendCommand holds), and a refused call gets a
handler of its own that names no pool, so it runs in the general pool and
never takes a command pool thread a stop could need. That handler is a
client-streaming one, which gRPC starts at once instead of after the request
message has arrived, so a call that never sends its body holds a thread only
for the moment the refusal takes, and a malformed body is refused with
UNAUTHENTICATED too. A refused stream is never counted by
LongLivedCallBudget.

TLS: ``--tls-cert`` and ``--tls-key`` (PEM). The key must be private like
the token file. Without them the port is plain TCP, as before.

The token never appears in a log line, an error message or an answer.
"""

from __future__ import annotations

import hmac
import ipaddress
import logging
import os
import re
import ssl
import stat
import tempfile
import threading
import time
from pathlib import Path

import grpc

logger = logging.getLogger(__name__)

TOKEN_FILE_ENVIRONMENT_VARIABLE = "LINUXCNC_GRPC_TOKEN_FILE"
# The token itself, for containers and hand starts. Only the same user and
# root can read a process's environment; a command line shows in ps, so
# there is no option for the value.
TOKEN_ENVIRONMENT_VARIABLE = "LINUXCNC_GRPC_TOKEN"
MINIMUM_TOKEN_LENGTH = 32
MAXIMUM_TOKEN_FILE_BYTES = 4096
# Well inside gRPC's default metadata limit (8 KiB soft, 16 KiB hard), so a
# client with the right token can always send it, a stop included.
MAXIMUM_TOKEN_LENGTH = 1024
MAXIMUM_TLS_FILE_BYTES = 1024 * 1024
_TOKEN_PATTERN = re.compile(r"^[\x21-\x7e]+$")

AUTHORIZATION_METADATA_KEY = "authorization"
BEARER_PREFIX = "Bearer "
# The prefix of every health method: probes need no token.
HEALTH_METHOD_PREFIX = "/grpc.health.v1.Health/"
REASON_METADATA_KEY = "linuxcnc-grpc-reason"
REASON_UNAUTHENTICATED = "unauthenticated"
UNAUTHENTICATED_MESSAGE = (
    "This server requires a token: send the metadata 'authorization: Bearer <token>' "
    "(missing or wrong token)"
)
# A refused client address is logged at most once in this many seconds,
# and all refusals together at most MAXIMUM_REFUSAL_LOGS_PER_INTERVAL times.
REFUSAL_LOG_INTERVAL_S = 60.0
MAXIMUM_REFUSAL_LOGS_PER_INTERVAL = 20
# How many peers' last refusal times are remembered (oldest dropped first).
MAXIMUM_REMEMBERED_PEERS = 256


class CredentialFileError(ValueError):
    """A token, certificate or key file that cannot be used. The message
    names the file and the reason, never its content."""


def _check_owner_and_mode(
    described_path: str, path_status: os.stat_result, *, is_directory: bool
) -> None:
    trusted_owners = (os.geteuid(), 0)
    mode = stat.S_IMODE(path_status.st_mode)
    if is_directory:
        writable_by_others = mode & (stat.S_IWGRP | stat.S_IWOTH)
        if path_status.st_uid not in trusted_owners or (
            writable_by_others and not mode & stat.S_ISVTX
        ):
            raise CredentialFileError(
                f"the file is in or below {described_path}, which other users can change "
                f"(owner uid {path_status.st_uid}, mode {mode:o}); keep it where only "
                "this user or root can write"
            )
        return
    if path_status.st_uid not in trusted_owners:
        raise CredentialFileError(
            f"{described_path} belongs to another user (uid {path_status.st_uid}); it "
            "must belong to the user running the server, or to root"
        )
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise CredentialFileError(
            f"{described_path} is accessible to other users (mode {mode:o}); "
            "run `chmod 600` on it"
        )


def _open_private_file(file_path: Path) -> int:
    """A descriptor for file_path, reached directory by directory without
    following a symbolic link, each directory checked on its descriptor."""
    absolute_path = Path(os.path.abspath(file_path))
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    walked_path = absolute_path.anchor
    directory_descriptor = os.open(walked_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        _check_owner_and_mode(walked_path, os.fstat(directory_descriptor), is_directory=True)
        for directory_name in absolute_path.parts[1:-1]:
            walked_path = os.path.join(walked_path, directory_name)
            try:
                next_descriptor = os.open(
                    directory_name, directory_flags, dir_fd=directory_descriptor
                )
            except OSError as exc:
                raise CredentialFileError(
                    f"cannot open {walked_path} on the way to {file_path}: {exc.strerror}. "
                    "A symbolic link in the path is not accepted; give the real path."
                ) from exc
            os.close(directory_descriptor)
            directory_descriptor = next_descriptor
            _check_owner_and_mode(walked_path, os.fstat(directory_descriptor), is_directory=True)
        # O_NONBLOCK: opening a FIFO must not hang the start.
        file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        try:
            return os.open(absolute_path.name, file_flags, dir_fd=directory_descriptor)
        except OSError as exc:
            raise CredentialFileError(
                f"cannot open {file_path}: {exc.strerror} (a symbolic link is not accepted)"
            ) from exc
    finally:
        os.close(directory_descriptor)


def read_private_file(file_path: str | os.PathLike, maximum_bytes: int) -> bytes:
    """The content of a file only this user (or root) can read, checked as
    the module docstring says. Raises CredentialFileError."""
    file_path = Path(file_path)
    try:
        descriptor = _open_private_file(file_path)
    except OSError as exc:
        raise CredentialFileError(
            f"cannot open {file_path}: {exc.strerror or type(exc).__name__}"
        ) from exc
    try:
        file_status = os.fstat(descriptor)
        if not stat.S_ISREG(file_status.st_mode):
            raise CredentialFileError(f"{file_path} is not a regular file")
        _check_owner_and_mode(str(file_path), file_status, is_directory=False)
        content = os.read(descriptor, maximum_bytes + 1)
    except OSError as exc:
        raise CredentialFileError(f"cannot read {file_path}: {exc.strerror}") from exc
    finally:
        os.close(descriptor)
    if len(content) > maximum_bytes:
        raise CredentialFileError(f"{file_path} is larger than {maximum_bytes} bytes")
    return content


def read_token_file(token_path: str | os.PathLike) -> str:
    """The token in token_path (see the module docstring). Raises
    CredentialFileError with a message that never contains the token."""
    raw_token = read_private_file(token_path, MAXIMUM_TOKEN_FILE_BYTES)
    try:
        token = raw_token.decode("ascii").strip()
    except UnicodeDecodeError as exc:
        raise CredentialFileError(
            f"the token file {token_path} must be printable ASCII without spaces"
        ) from exc
    return check_token(token, f"the token file {token_path}")


def check_token(token: str, source: str) -> str:
    """The token, if it is long enough and printable ASCII without spaces.
    Raises CredentialFileError naming the source, never the token."""
    if len(token) < MINIMUM_TOKEN_LENGTH:
        raise CredentialFileError(
            f"the token in {source} has {len(token)} characters; use at least "
            f"{MINIMUM_TOKEN_LENGTH} (for example `openssl rand -hex 32`)"
        )
    if len(token) > MAXIMUM_TOKEN_LENGTH:
        raise CredentialFileError(
            f"the token in {source} has {len(token)} characters; use at most "
            f"{MAXIMUM_TOKEN_LENGTH} (gRPC metadata must carry it)"
        )
    # fullmatch: `$` would let a final newline through, which presented tokens never carry.
    if not _TOKEN_PATTERN.fullmatch(token):
        raise CredentialFileError(
            f"the token in {source} must be printable ASCII without spaces "
            "(for example `openssl rand -hex 32`)"
        )
    return token


def token_from_settings(token_file: str | None, environment) -> str | None:
    """The server's token: --token-file (or LINUXCNC_GRPC_TOKEN_FILE), or the
    token itself in LINUXCNC_GRPC_TOKEN, not both; None without either. A
    variable that is set but blank is an error. Raises CredentialFileError."""
    for variable_name in (TOKEN_FILE_ENVIRONMENT_VARIABLE, TOKEN_ENVIRONMENT_VARIABLE):
        raw_value = environment.get(variable_name)
        if raw_value is not None and not raw_value.strip():
            # Never "no token": a variable that came out empty is a mistake
            # (a secret that failed to load), not a choice.
            raise CredentialFileError(
                f"{variable_name} is set but empty; unset it to run without a token"
            )
    token_file = token_file or environment.get(TOKEN_FILE_ENVIRONMENT_VARIABLE) or None
    token_value = (environment.get(TOKEN_ENVIRONMENT_VARIABLE) or "").strip() or None
    if token_file and token_value:
        raise CredentialFileError(
            f"give the token by file (--token-file or {TOKEN_FILE_ENVIRONMENT_VARIABLE}) "
            f"or in {TOKEN_ENVIRONMENT_VARIABLE}, not both"
        )
    if token_file:
        return read_token_file(token_file)
    if token_value:
        return check_token(token_value, TOKEN_ENVIRONMENT_VARIABLE)
    return None


def read_certificate_file(certificate_path: str | os.PathLike) -> bytes:
    """A PEM certificate chain (public: no ownership or mode check)."""
    try:
        # O_NONBLOCK: a FIFO must not hang the start.
        descriptor = os.open(certificate_path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError as exc:
        raise CredentialFileError(f"cannot read {certificate_path}: {exc.strerror}") from exc
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise CredentialFileError(f"{certificate_path} is not a regular file")
        content = os.read(descriptor, MAXIMUM_TLS_FILE_BYTES + 1)
    except OSError as exc:
        raise CredentialFileError(f"cannot read {certificate_path}: {exc.strerror}") from exc
    finally:
        os.close(descriptor)
    if len(content) > MAXIMUM_TLS_FILE_BYTES:
        raise CredentialFileError(f"{certificate_path} is too large for a certificate")
    if b"-----BEGIN CERTIFICATE-----" not in content:
        raise CredentialFileError(f"{certificate_path} holds no PEM certificate")
    return content


def read_tls_key_file(key_path: str | os.PathLike) -> bytes:
    """A PEM private key, private like the token file."""
    content = read_private_file(key_path, MAXIMUM_TLS_FILE_BYTES)
    if b"PRIVATE KEY-----" not in content:
        raise CredentialFileError(f"{key_path} holds no PEM private key")
    if b"ENCRYPTED" in content:
        raise CredentialFileError(
            f"{key_path} is encrypted; the server needs an unencrypted key (keep it private)"
        )
    return content


def server_credentials(certificate_path: str, key_path: str) -> grpc.ServerCredentials:
    """Credentials for add_secure_port from a certificate chain and its key.
    The pair is checked first: gRPC itself would only fail to bind."""
    key = read_tls_key_file(key_path)
    certificate_chain = read_certificate_file(certificate_path)
    check_key_matches_certificate(key, certificate_chain, key_path, certificate_path)
    return grpc.ssl_server_credentials([(key, certificate_chain)])


def check_key_matches_certificate(
    key: bytes, certificate_chain: bytes, key_path, certificate_path
) -> None:
    """Check the very bytes gRPC will be given (not the files again, which may
    have changed): Python's ssl only loads from files, so they go into a
    private temporary directory for the check and are removed with it."""
    with tempfile.TemporaryDirectory(prefix="linuxcnc-grpc-tls-") as private_directory:
        os.chmod(private_directory, 0o700)
        snapshot_key = os.path.join(private_directory, "server.key")
        snapshot_certificate = os.path.join(private_directory, "server.pem")
        for snapshot_path, content in ((snapshot_key, key), (snapshot_certificate, certificate_chain)):
            descriptor = os.open(snapshot_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                os.write(descriptor, content)
            finally:
                os.close(descriptor)
        try:
            ssl.create_default_context(ssl.Purpose.CLIENT_AUTH).load_cert_chain(
                snapshot_certificate, snapshot_key
            )
        except (ssl.SSLError, OSError) as exc:
            raise CredentialFileError(
                f"{key_path} and {certificate_path} cannot be used together: {exc}"
            ) from exc


def bearer_token_from(invocation_metadata) -> str | None:
    """The token of the call's 'authorization: Bearer ...' metadata, if any."""
    for metadata_key, metadata_value in invocation_metadata or ():
        if metadata_key == AUTHORIZATION_METADATA_KEY and isinstance(metadata_value, str):
            if metadata_value.startswith(BEARER_PREFIX):
                return metadata_value[len(BEARER_PREFIX):].strip()
            return None
    return None


class TokenInterceptor(grpc.ServerInterceptor):
    """
    Refuses every call but the health service's that does not carry the
    token (see the module docstring for its place among the interceptors).
    """

    def __init__(self, token: str):
        if not token:
            raise ValueError("TokenInterceptor needs a token")
        self._expected_token = token.encode("ascii")
        self._log_lock = threading.Lock()
        self._last_refusal_logged_at: dict[str, float] = {}
        self._log_interval_started_at = 0.0
        self._logs_in_interval = 0
        self.refused_calls = 0

    def _call_carries_the_token(self, invocation_metadata) -> bool:
        presented_token = bearer_token_from(invocation_metadata)
        if presented_token is None:
            return False
        try:
            presented_bytes = presented_token.encode("ascii")
        except UnicodeEncodeError:
            return False
        return hmac.compare_digest(presented_bytes, self._expected_token)

    def _note_refusal(self, method: str, peer: str | None) -> None:
        # Never raises: a failure to log must not change the refusal.
        try:
            peer_name = client_address(peer)
            now = time.monotonic()
            with self._log_lock:
                self.refused_calls += 1
                last_logged_at = self._last_refusal_logged_at.get(peer_name)
                if last_logged_at is not None and now - last_logged_at < REFUSAL_LOG_INTERVAL_S:
                    return
                if now - self._log_interval_started_at >= REFUSAL_LOG_INTERVAL_S:
                    self._log_interval_started_at = now
                    self._logs_in_interval = 0
                if self._logs_in_interval >= MAXIMUM_REFUSAL_LOGS_PER_INTERVAL:
                    return
                self._logs_in_interval += 1
                if len(self._last_refusal_logged_at) >= MAXIMUM_REMEMBERED_PEERS:
                    oldest_peer = min(
                        self._last_refusal_logged_at, key=self._last_refusal_logged_at.get
                    )
                    del self._last_refusal_logged_at[oldest_peer]
                self._last_refusal_logged_at[peer_name] = now
            logger.warning(
                f"Refused {method} from {peer_name}: missing or wrong token "
                f"(further refusals from this address are not logged for "
                f"{REFUSAL_LOG_INTERVAL_S:g} s)"
            )
        except Exception:  # pragma: no cover - defensive
            pass

    def intercept_service(self, continuation, handler_call_details):
        method = handler_call_details.method or ""
        if method.startswith(HEALTH_METHOD_PREFIX) or self._call_carries_the_token(
            handler_call_details.invocation_metadata
        ):
            return continuation(handler_call_details)
        # Asked only to learn the method's kind; nothing of it runs, and the
        # refusal below names no thread pool (see the module docstring).
        handler = continuation(handler_call_details)
        if handler is None:
            # An unknown method: gRPC answers UNIMPLEMENTED (the methods are
            # public in the protos anyway).
            return None

        def refuse(context):
            self._note_refusal(method, context.peer())
            context.set_trailing_metadata(((REASON_METADATA_KEY, REASON_UNAUTHENTICATED),))
            context.abort(grpc.StatusCode.UNAUTHENTICATED, UNAUTHENTICATED_MESSAGE)

        def refuse_with_one_answer(request_iterator, context):
            refuse(context)

        def refuse_with_a_stream(request_iterator, context):
            refuse(context)
            yield  # pragma: no cover  (abort raises; this makes it a generator)

        # Client-streaming handlers, whatever the method's kind: gRPC starts
        # one without waiting for the request message (a unary handler waits
        # for the whole message first, holding its thread meanwhile), and
        # the refusal never reads the iterator. No deserializer: nothing of
        # the body is parsed. The wire format is the same for the client.
        if handler.unary_stream is not None:
            return grpc.stream_stream_rpc_method_handler(refuse_with_a_stream)
        return grpc.stream_unary_rpc_method_handler(refuse_with_one_answer)


def client_address(peer: str | None) -> str:
    """gRPC's peer ("ipv4:10.0.0.5:51234", "ipv6:[::1]:5555") without the
    port, so reconnects from one client count as one address."""
    if not peer:
        return "unknown peer"
    if peer.startswith(("ipv4:", "ipv6:")):
        address, separator, port = peer.rpartition(":")
        if separator and port.isdigit():
            return address
    return peer


def is_loopback_host(host: str) -> bool:
    """Whether a --host value binds only the loopback interface."""
    bare_host = host.strip().strip("[]").lower()
    if bare_host == "localhost":
        return True
    try:
        return ipaddress.ip_address(bare_host).is_loopback
    except ValueError:
        return False
