"""
Unit tests for the PTC10 class in the srs.ptc10 module.

Most tests replace the controller's socket with ``FakeSocket``, which records
the commands sent and answers queries from a table of canned replies, so no
hardware or network is needed. ``TestRealSocket`` uses a loopback TCP server
to check the connect / clear / disconnect path with a real socket.
"""
# pylint: disable=import-error,protected-access,redefined-outer-name
import math
import socket
import threading
from errno import ECONNREFUSED, EISCONN
from unittest import mock

import pytest

from ptc10 import PTC10

CHANNEL_NAMES = "3A, 3B, Out 1, Out2"
DEFAULT_REPLIES = {
    "*IDN?": "Stanford Research Systems,PTC10,s/n000000,v4.30",
    "getOutputNames?": CHANNEL_NAMES,
    "getOutput?": "21.5,NaN,1.25,0",
    "outputEnable?": "On",
    "3A?": "21.5",
    "3B?": "NaN",
    "Out1?": "1.25",
    "Out1.PID.Setpoint?": "25.0",
    "Out2.PID.Setpoint?": "-10",
}


class FakeSocket:
    """Minimal stand-in for a connected TCP socket."""

    def __init__(self, replies=None):
        self.replies = dict(DEFAULT_REPLIES if replies is None else replies)
        self.sent = []
        self._pending = []
        self.closed = False
        self.fail_send = False
        self.fail_recv = False

    def sendall(self, data: bytes):
        """Record a command and queue its reply, if it is a known query."""
        if self.fail_send:
            raise OSError("send failed")
        command = data.decode()
        assert command.endswith("\n"), "commands must be newline-terminated"
        command = command[:-1]
        self.sent.append(command)
        if command in self.replies:
            self._pending.append(self.replies[command] + "\r\n")

    def recv(self, _size: int) -> bytes:
        """Return the oldest queued reply."""
        if self.fail_recv:
            raise OSError("recv failed")
        return self._pending.pop(0).encode() if self._pending else b""

    def close(self):
        """Mark the socket closed."""
        self.closed = True


@pytest.fixture
def fake_sock():
    """A fake socket with the default replies."""
    return FakeSocket()


@pytest.fixture
def controller(fake_sock):
    """A PTC10 that believes it is connected through ``fake_sock``."""
    ctrl = PTC10(log=False)
    ctrl.sock = fake_sock
    ctrl._set_connected(True)
    return ctrl


@pytest.fixture
def disconnected():
    """A PTC10 that has never connected."""
    return PTC10(log=False)


# --------------------------------------------------------------------------
# Construction
# --------------------------------------------------------------------------

def test_not_connected():
    """Test not connected."""
    controller = PTC10(log=False)
    assert not controller.connected


def test_initial_state(disconnected):
    """A new controller has no socket, ID or cached channel names."""
    assert disconnected.sock is None
    assert disconnected.id_str == ""
    assert disconnected.channel_names is None
    assert not disconnected.is_connected()
    assert not disconnected.is_initialized()


# --------------------------------------------------------------------------
# connect()
# --------------------------------------------------------------------------

def test_connection_fail():
    """Test connection failure."""
    controller = PTC10(log=False)
    controller.connect("127.0.0.1", 50000)
    assert not controller.connected


@pytest.mark.parametrize("host, port", [
    (None, 23),
    (12345, 23),
    ("127.0.0.1", "23"),
    ("127.0.0.1", 23.0),
])
def test_connect_invalid_params(disconnected, host, port):
    """Bad host or port types are rejected without opening a socket."""
    with mock.patch("ptc10.socket.socket") as sock_cls:
        disconnected.connect(host, port)
    sock_cls.assert_not_called()
    assert not disconnected.is_connected()


@pytest.mark.parametrize("con_type", ["serial", "udp", ""])
def test_connect_unsupported_type(disconnected, con_type):
    """Only TCP is implemented; other connection types fail."""
    with mock.patch("ptc10.socket.socket") as sock_cls:
        disconnected.connect("127.0.0.1", 23, con_type=con_type)
    sock_cls.assert_not_called()
    assert not disconnected.is_connected()


def test_connect_success_clears_buffer(disconnected):
    """A successful connect marks connected and drains stale input."""
    sock = mock.MagicMock()
    sock.recv.side_effect = [b"stale\r\n", b"more\r\n", BlockingIOError()]
    with mock.patch("ptc10.socket.socket", return_value=sock):
        disconnected.connect("192.168.0.10", 23)
    sock.connect.assert_called_once_with(("192.168.0.10", 23))
    assert disconnected.is_connected()
    assert sock.recv.call_count == 3
    assert sock.setblocking.call_args_list == [mock.call(False), mock.call(True)]


def test_connect_already_connected(disconnected):
    """EISCONN from the socket is treated as a successful connection."""
    sock = mock.MagicMock()
    sock.connect.side_effect = OSError(EISCONN, "Socket is already connected")
    sock.recv.side_effect = BlockingIOError()
    with mock.patch("ptc10.socket.socket", return_value=sock):
        disconnected.connect("192.168.0.10", 23)
    assert disconnected.is_connected()


def test_connect_refused(disconnected):
    """Other OS errors leave the controller disconnected."""
    sock = mock.MagicMock()
    sock.connect.side_effect = OSError(ECONNREFUSED, "Connection refused")
    with mock.patch("ptc10.socket.socket", return_value=sock):
        disconnected.connect("192.168.0.10", 23)
    assert not disconnected.is_connected()
    sock.recv.assert_not_called()


def test_connect_reuses_existing_socket(disconnected):
    """An existing socket object is reused rather than replaced."""
    sock = mock.MagicMock()
    sock.recv.side_effect = BlockingIOError()
    disconnected.sock = sock
    with mock.patch("ptc10.socket.socket") as sock_cls:
        disconnected.connect("192.168.0.10", 23)
    sock_cls.assert_not_called()
    sock.connect.assert_called_once()


# --------------------------------------------------------------------------
# disconnect()
# --------------------------------------------------------------------------

def test_disconnect(controller, fake_sock):
    """Disconnect closes and releases the socket."""
    controller.disconnect()
    assert fake_sock.closed
    assert controller.sock is None
    assert not controller.is_connected()


def test_disconnect_when_not_connected(disconnected):
    """Disconnecting twice is harmless."""
    disconnected.disconnect()
    assert not disconnected.is_connected()


def test_disconnect_close_error(controller, fake_sock):
    """A failure while closing is raised as IOError."""
    fake_sock.close = mock.Mock(side_effect=OSError("boom"))
    with pytest.raises(IOError, match="Failed to close connection"):
        controller.disconnect()


# --------------------------------------------------------------------------
# Low-level I/O
# --------------------------------------------------------------------------

def test_send_command_appends_newline(controller, fake_sock):
    """Commands go out newline-terminated."""
    assert controller._send_command("outputEnable on")
    assert fake_sock.sent == ["outputEnable on"]


def test_send_command_not_connected(disconnected):
    """Sending while disconnected returns False."""
    assert disconnected._send_command("*IDN?") is False


def test_send_command_error(controller, fake_sock):
    """A socket error on send is raised as IOError."""
    fake_sock.fail_send = True
    with pytest.raises(IOError, match="Failed to send command"):
        controller._send_command("*IDN?")


def test_read_reply_strips_whitespace(controller, fake_sock):
    """Replies are decoded and stripped of the line terminator."""
    fake_sock.sendall(b"*IDN?\n")
    assert controller._read_reply() == DEFAULT_REPLIES["*IDN?"]


def test_read_reply_not_connected(disconnected):
    """Reading while disconnected returns None."""
    assert disconnected._read_reply() is None


def test_read_reply_error(controller, fake_sock):
    """A socket error on receive is raised as IOError."""
    fake_sock.fail_recv = True
    with pytest.raises(IOError, match="Failed to _read_reply"):
        controller._read_reply()


def test_query(controller, fake_sock):
    """Query sends the command and returns the reply."""
    assert controller.query("outputEnable?") == "On"
    assert fake_sock.sent == ["outputEnable?"]


def test_query_not_connected(disconnected):
    """Querying while disconnected returns None."""
    assert disconnected.query("*IDN?") is None


def test_identify(controller):
    """identify() returns the *IDN? string."""
    assert controller.identify() == DEFAULT_REPLIES["*IDN?"]


# --------------------------------------------------------------------------
# Channel names and values
# --------------------------------------------------------------------------

def test_get_channel_names_strips_spaces(controller):
    """Names are split on commas and stripped, keeping inner spaces."""
    assert controller.get_channel_names() == ["3A", "3B", "Out 1", "Out2"]


def test_validate_channel_name_caches(controller, fake_sock):
    """Channel names are fetched once and then cached."""
    assert controller.validate_channel_name("3A")
    assert controller.validate_channel_name("Out 1")
    assert not controller.validate_channel_name("9Z")
    assert fake_sock.sent.count("getOutputNames?") == 1


def test_validate_channel_name_uses_existing_cache(controller, fake_sock):
    """A preloaded cache is used without querying the device."""
    controller.channel_names = ["X"]
    assert controller.validate_channel_name("X")
    assert not controller.validate_channel_name("3A")
    assert not fake_sock.sent


def test_get_atomic_value(controller, fake_sock):
    """A valid channel returns its float value."""
    assert controller.get_atomic_value("3A") == pytest.approx(21.5)
    assert fake_sock.sent[-1] == "3A?"


def test_get_atomic_value_removes_spaces(controller, fake_sock):
    """Spaces in channel names are removed before querying."""
    assert controller.get_atomic_value("Out 1") == pytest.approx(1.25)
    assert fake_sock.sent[-1] == "Out1?"


def test_get_atomic_value_nan_reply(controller):
    """A 'NaN' reply is returned as NaN."""
    assert math.isnan(controller.get_atomic_value("3B"))


def test_get_atomic_value_invalid_channel(controller, fake_sock):
    """An unknown channel returns NaN without querying the value."""
    assert math.isnan(controller.get_atomic_value("9Z"))
    assert fake_sock.sent == ["getOutputNames?"]


def test_get_atomic_value_bad_reply(controller, fake_sock):
    """A non-numeric reply returns NaN."""
    fake_sock.replies["3A?"] = "Error"
    assert math.isnan(controller.get_atomic_value("3A"))


def test_get_all_values(controller):
    """All outputs are parsed, with NaN preserved."""
    values = controller.get_all_values()
    assert len(values) == 4
    assert values[0] == pytest.approx(21.5)
    assert math.isnan(values[1])
    assert values[2:] == [pytest.approx(1.25), pytest.approx(0.0)]


def test_get_all_values_bad_item(controller, fake_sock):
    """A non-numeric item in the list becomes NaN."""
    fake_sock.replies["getOutput?"] = "21.5,Error,1.25"
    values = controller.get_all_values()
    assert values[0] == pytest.approx(21.5)
    assert math.isnan(values[1])
    assert values[2] == pytest.approx(1.25)


def test_get_all_values_not_connected(disconnected):
    """With no connection, no values are returned."""
    assert disconnected.get_all_values() == []


def test_get_all_values_empty_reply(controller, fake_sock):
    """An empty reply gives an empty list."""
    fake_sock.replies["getOutput?"] = ""
    assert controller.get_all_values() == []


def test_get_channel_names_not_connected(disconnected):
    """With no connection, no names are returned."""
    assert disconnected.get_channel_names() == []


def test_get_channel_names_empty_reply(controller, fake_sock):
    """An empty reply gives an empty list."""
    fake_sock.replies["getOutputNames?"] = ""
    assert controller.get_channel_names() == []


def test_get_named_output_dict_not_connected(disconnected):
    """With no connection the dictionary is empty."""
    assert disconnected.get_named_output_dict() == {}


def test_validate_channel_name_not_connected(disconnected):
    """Validation fails cleanly when the names can't be read."""
    assert not disconnected.validate_channel_name("3A")
    assert disconnected.channel_names is None


def test_failed_name_query_is_not_cached(controller, fake_sock):
    """A failed name query is retried later instead of being cached."""
    fake_sock.replies["getOutputNames?"] = ""
    assert not controller.validate_channel_name("3A")
    fake_sock.replies["getOutputNames?"] = CHANNEL_NAMES
    assert controller.validate_channel_name("3A")
    assert fake_sock.sent.count("getOutputNames?") == 2


def test_get_atomic_value_not_connected(disconnected):
    """Reading a value while disconnected gives NaN."""
    assert math.isnan(disconnected.get_atomic_value("3A"))


def test_get_named_output_dict(controller):
    """Names are paired with values in order."""
    result = controller.get_named_output_dict()
    assert list(result) == ["3A", "3B", "Out 1", "Out2"]
    assert result["3A"] == pytest.approx(21.5)
    assert math.isnan(result["3B"])
    assert result["Out2"] == pytest.approx(0.0)


# --------------------------------------------------------------------------
# Outputs and initialization
# --------------------------------------------------------------------------

@pytest.mark.parametrize("reply, expected", [
    ("On", True),
    ("Off", False),
    ("", False),
])
def test_is_output_enabled(controller, fake_sock, reply, expected):
    """Output is enabled only when the reply contains 'On'."""
    fake_sock.replies["outputEnable?"] = reply
    assert controller.is_output_enabled() is expected


def test_is_output_enabled_not_connected(disconnected):
    """With no connection the output is reported disabled."""
    assert disconnected.is_output_enabled() is False


def test_output_enable_disable(controller, fake_sock):
    """Enable and disable send the right commands."""
    assert controller.output_enable()
    assert controller.output_disable()
    assert fake_sock.sent == ["outputEnable on", "outputEnable off"]


def test_output_enable_not_connected(disconnected):
    """Enable and disable fail when not connected."""
    assert disconnected.output_enable() is False
    assert disconnected.output_disable() is False


@pytest.mark.parametrize("enabled", ["On", "Off"])
def test_initialize(controller, fake_sock, enabled):
    """initialize() stores the ID and channel names and sets the flag."""
    fake_sock.replies["outputEnable?"] = enabled
    assert controller.initialize()
    assert controller.is_initialized()
    assert controller.id_str == DEFAULT_REPLIES["*IDN?"]
    assert controller.channel_names == ["3A", "3B", "Out 1", "Out2"]


# --------------------------------------------------------------------------
# Setpoints
# --------------------------------------------------------------------------

@pytest.mark.parametrize("channel, expected, command", [
    ("Out 1", 25.0, "Out1.PID.Setpoint?"),
    ("Out2", -10.0, "Out2.PID.Setpoint?"),
])
def test_get_setpoint(controller, fake_sock, channel, expected, command):
    """Setpoints are read from output channels."""
    assert controller.get_setpoint(channel) == pytest.approx(expected)
    assert fake_sock.sent[-1] == command


def test_get_setpoint_not_output_channel(controller, fake_sock):
    """Input channels are rejected without talking to the device."""
    assert controller.get_setpoint("3A") is None
    assert not fake_sock.sent


def test_get_setpoint_unknown_output(controller, fake_sock):
    """An output name the device does not report is rejected."""
    assert controller.get_setpoint("Out9") is None
    assert fake_sock.sent == ["getOutputNames?"]


@pytest.mark.parametrize("reply", ["Error", "", "abc"])
def test_get_setpoint_bad_reply(controller, fake_sock, reply):
    """A non-numeric setpoint reply gives None instead of raising."""
    fake_sock.replies["Out2.PID.Setpoint?"] = reply
    assert controller.get_setpoint("Out2") is None


def test_get_setpoint_not_connected(disconnected):
    """Reading a setpoint while disconnected gives None."""
    assert disconnected.get_setpoint("Out1") is None


def test_set_setpoint_not_connected(disconnected):
    """Setting a setpoint while disconnected fails."""
    assert disconnected.set_setpoint("Out1", 30) is False


@pytest.mark.parametrize("channel, setpoint, command", [
    ("Out 1", 30, "Out1.PID.Setpoint 30"),
    ("Out2", -5, "Out2.PID.Setpoint -5"),
])
def test_set_setpoint(controller, fake_sock, channel, setpoint, command):
    """Setpoints are sent to output channels."""
    assert controller.set_setpoint(channel, setpoint)
    assert fake_sock.sent[-1] == command


def test_set_setpoint_not_output_channel(controller, fake_sock):
    """Input channels are rejected without talking to the device."""
    assert controller.set_setpoint("3A", 30) is False
    assert not fake_sock.sent


def test_set_setpoint_unknown_output(controller, fake_sock):
    """An output name the device does not report is rejected."""
    assert controller.set_setpoint("Out9", 30) is False
    assert fake_sock.sent == ["getOutputNames?"]


# --------------------------------------------------------------------------
# Real loopback socket
# --------------------------------------------------------------------------

class TestRealSocket:
    """End-to-end checks against a loopback TCP server."""

    @pytest.fixture
    def server(self):
        """A one-client TCP server that sends a stale line, then echoes replies."""
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(5)

        def serve():
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            with conn:
                conn.sendall(b"stale greeting\r\n")
                buffer = b""
                while True:
                    data = conn.recv(1024)
                    if not data:
                        break
                    buffer += data
                    while b"\n" in buffer:
                        line, buffer = buffer.split(b"\n", 1)
                        reply = DEFAULT_REPLIES.get(line.decode())
                        if reply is not None:
                            conn.sendall(reply.encode() + b"\r\n")

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        yield listener.getsockname()[1]
        listener.close()
        thread.join(timeout=5)

    def test_round_trip(self, server):
        """Connect, query and disconnect against a live socket."""
        ctrl = PTC10(log=False)
        ctrl.connect("127.0.0.1", server)
        assert ctrl.is_connected()
        # the stale greeting may still be in flight; clear it before querying
        threading.Event().wait(0.1)
        ctrl._clear_socket()
        # _clear_socket leaves the socket blocking; add a timeout so a
        # missing reply fails the test instead of hanging it
        ctrl.sock.settimeout(5)
        assert ctrl.identify() == DEFAULT_REPLIES["*IDN?"]
        ctrl.disconnect()
        assert ctrl.sock is None
        assert not ctrl.is_connected()
