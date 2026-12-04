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
unauthenticated``) without reading the request or touching the servicer. It
must come after CommandPoolRouter in the interceptor list, so that a refused
SendCommand still runs in the command pool (the router wraps whatever the
rest of the pipeline returns), and before LongLivedCallBudget, so that a
refused stream is never counted.

TLS: ``--tls-cert`` and ``--tls-key`` (PEM). The key must be private like
the token file. Without them the port is plain TCP, as before.

The token never appears in a log line, an error message or an answer.
"""

from __future__ import annotations

import hmac
import logging
import os
import re
import stat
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
# A refused peer is logged at most once in this many seconds.
REFUSAL_LOG_INTERVAL_S = 60.0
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
    if not _TOKEN_PATTERN.match(token):
        raise CredentialFileError(
            f"the token in {source} must be printable ASCII without spaces "
            "(for example `openssl rand -hex 32`)"
        )
    return token


def token_from_settings(token_file: str | None, environment) -> str | None:
    """The server's token: --token-file (or LINUXCNC_GRPC_TOKEN_FILE), or the
    token itself in LINUXCNC_GRPC_TOKEN, not both; None without either. An
    empty variable counts as unset. Raises CredentialFileError."""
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
        with open(certificate_path, "rb") as certificate_file:
            content = certificate_file.read(MAXIMUM_TLS_FILE_BYTES + 1)
    except OSError as exc:
        raise CredentialFileError(f"cannot read {certificate_path}: {exc.strerror}") from exc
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
    return content


def server_credentials(certificate_path: str, key_path: str) -> grpc.ServerCredentials:
    """Credentials for add_secure_port from a certificate chain and its key."""
    return grpc.ssl_server_credentials(
        [(read_tls_key_file(key_path), read_certificate_file(certificate_path))]
    )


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
            peer_name = peer or "unknown peer"
            now = time.monotonic()
            with self._log_lock:
                self.refused_calls += 1
                last_logged_at = self._last_refusal_logged_at.get(peer_name)
                if last_logged_at is not None and now - last_logged_at < REFUSAL_LOG_INTERVAL_S:
                    return
                if len(self._last_refusal_logged_at) >= MAXIMUM_REMEMBERED_PEERS:
                    oldest_peer = min(
                        self._last_refusal_logged_at, key=self._last_refusal_logged_at.get
                    )
                    del self._last_refusal_logged_at[oldest_peer]
                self._last_refusal_logged_at[peer_name] = now
            logger.warning(
                f"Refused {method} from {peer_name}: missing or wrong token "
                f"(further refusals from this peer are not logged for "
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
        handler = continuation(handler_call_details)
        if handler is None:
            # An unknown method: gRPC answers UNIMPLEMENTED, which tells
            # nothing about the service.
            return None

        def refuse(context):
            self._note_refusal(method, context.peer())
            context.set_trailing_metadata(((REASON_METADATA_KEY, REASON_UNAUTHENTICATED),))
            context.abort(grpc.StatusCode.UNAUTHENTICATED, UNAUTHENTICATED_MESSAGE)

        def refuse_unary(request, context):
            refuse(context)

        def refuse_stream(request, context):
            refuse(context)
            yield  # pragma: no cover  (abort raises; this makes it a generator)

        if handler.unary_stream is not None:
            return grpc.unary_stream_rpc_method_handler(
                refuse_stream,
                request_deserializer=handler.request_deserializer,
                response_serializer=handler.response_serializer,
            )
        return grpc.unary_unary_rpc_method_handler(
            refuse_unary,
            request_deserializer=handler.request_deserializer,
            response_serializer=handler.response_serializer,
        )


def is_loopback_host(host: str) -> bool:
    """Whether a --host value binds only the loopback interface."""
    bare_host = host.strip().strip("[]").lower()
    return bare_host in ("localhost", "::1") or bare_host.startswith("127.")
