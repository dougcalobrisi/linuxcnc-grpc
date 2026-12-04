"""Server-level gRPC options."""

import sys
from unittest.mock import MagicMock, patch


def test_receive_limit_leaves_headroom_above_upload_cap():
    """A near-limit upload must reach UploadFile's size check, not die in the transport."""
    with patch.dict(sys.modules, {"linuxcnc": MagicMock(), "hal": MagicMock()}):
        from linuxcnc_grpc import server
        from linuxcnc_grpc.linuxcnc_service import MAX_UPLOAD_SIZE

        # Build the server for real, capturing what is handed to grpc.server().
        with patch.object(server.grpc, "server") as grpc_server_factory, \
                patch.object(server, "LinuxCNCServiceServicer"), \
                patch.object(server, "HalServiceServicer"):
            server.create_server(host="127.0.0.1", port=0)

    grpc_server_factory.assert_called_once()
    options_passed_to_grpc = dict(grpc_server_factory.call_args.kwargs["options"])
    receive_limit_bytes = options_passed_to_grpc["grpc.max_receive_message_length"]

    assert receive_limit_bytes == server.MAX_RECEIVE_MESSAGE_BYTES
    assert receive_limit_bytes >= MAX_UPLOAD_SIZE + 64 * 1024
    # A second server on the same port must fail to bind, not share it.
    assert options_passed_to_grpc["grpc.so_reuseport"] == 0


def test_status_read_timeout_option_values():
    import argparse

    import pytest

    with patch.dict(sys.modules, {"linuxcnc": MagicMock(), "hal": MagicMock()}):
        from linuxcnc_grpc import server

    assert server.parse_status_read_timeout("0.25") == 0.25
    assert server.parse_status_read_timeout("0.01") == 0.01
    assert server.parse_status_read_timeout("3600") == 3600.0
    assert server.parse_status_read_timeout("off") is None
    assert server.parse_status_read_timeout("OFF") is None
    for bad_value in ("0", "-1", "nan", "inf", "ten", "0.009", "3600.5", "1e300", "1e-7"):
        with pytest.raises(argparse.ArgumentTypeError):
            server.parse_status_read_timeout(bad_value)


def test_status_read_timeout_reaches_the_servicer():
    with patch.dict(sys.modules, {"linuxcnc": MagicMock(), "hal": MagicMock()}):
        from linuxcnc_grpc import server

        for timeout in (0.1, 0.5, None):
            with patch.object(server.grpc, "server"), \
                    patch.object(server, "LinuxCNCServiceServicer") as servicer_class, \
                    patch.object(server, "HalServiceServicer"):
                server.create_server(host="127.0.0.1", port=0, status_read_timeout=timeout)
            assert servicer_class.call_args.kwargs["status_read_timeout"] == timeout
        with patch.object(server.grpc, "server"), \
                patch.object(server, "LinuxCNCServiceServicer") as servicer_class, \
                patch.object(server, "HalServiceServicer"):
            server.create_server(host="127.0.0.1", port=0)
        assert servicer_class.call_args.kwargs["status_read_timeout"] == 0.1


def test_status_read_timeout_outside_the_range_is_refused_everywhere():
    import pytest

    with patch.dict(sys.modules, {"linuxcnc": MagicMock(), "hal": MagicMock()}):
        from linuxcnc_grpc import server

        for bad_value in (0.0, 0.001, 3601.0, 1e300, float("nan"), -1.0, True, "0.5"):
            with patch.object(server.grpc, "server") as grpc_server_factory, \
                    patch.object(server, "LinuxCNCServiceServicer") as servicer_class, \
                    patch.object(server, "HalServiceServicer"):
                with pytest.raises(ValueError, match="status read timeout"):
                    server.create_server(host="127.0.0.1", port=0, status_read_timeout=bad_value)
                # Refused before anything was built.
                servicer_class.assert_not_called()
                grpc_server_factory.assert_not_called()
            with pytest.raises(ValueError, match="status read timeout"):
                server.serve(host="127.0.0.1", port=0, status_read_timeout=bad_value)


def test_the_servicer_refuses_a_timeout_outside_the_range():
    import pytest

    from linuxcnc_grpc import nml_file

    assert nml_file.checked_status_read_timeout(None) is None
    assert nml_file.checked_status_read_timeout(1) == 1.0
    for bad_value in (0.005, 4000, float("inf")):
        with pytest.raises(ValueError, match="from 0.01 to 3600 seconds"):
            nml_file.checked_status_read_timeout(bad_value)
