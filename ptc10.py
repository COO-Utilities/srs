"""
PTC10 Controller Interface
"""
from typing import List, Dict, Union
from errno import EISCONN
import socket

from hardware_device_base import HardwareSensorBase

class PTC10(HardwareSensorBase):
    """
    Interface for controlling the PTC10 controller.
    """

    def __init__(self, log: bool = True, logfile: str = __name__.rsplit(".", 1)[-1] ):
        """
        Initialize the PTC10 controller interface.

        Args:
            log (bool): If True, start logging.
            logfile (str, optional): Path to log file.
        """
        super().__init__(log, logfile)
        self.sock: socket.socket | None = None
        self.id_str: str = ""
        self.channel_names = None

    def connect(self, host, port, con_type="tcp") -> None: # pylint: disable=W0221
        """ Connect to controller. """
        if self.validate_connection_params((host, port)):
            if con_type == "tcp":
                if self.sock is None:
                    self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                try:
                    self.sock.connect((host, port))
                    self.report_info(f"Connected to {host}:{port}")
                    self._set_connected(True)

                except OSError as e:
                    if e.errno == EISCONN:
                        self.report_info("Already connected")
                        self._set_connected(True)
                    else:
                        self.report_error(f"Connection error {e.strerror}")
                        self._set_connected(False)
                # clear socket
                if self.is_connected():
                    self._clear_socket()
            elif con_type == "serial":
                self.report_error("Serial connection not yet implemented")
                self._set_connected(False)
            else:
                self.report_error(f"Unknown connection type: {con_type}")
                self._set_connected(False)
        else:
            self.report_error(f"Invalid connection arguments: {host}:{port}")
            self._set_connected(False)

    def _clear_socket(self):
        """ Clear socket buffer. """
        if self.sock is not None:
            self.sock.setblocking(False)
            while True:
                try:
                    _ = self.sock.recv(1024)
                except BlockingIOError:
                    break
            self.sock.setblocking(True)

    def _send_command(self, command: str) -> bool: # pylint: disable=W0221
        """
        Send a message to the controller (adds newline).

        Args:
            command (str): The message to send (e.g., '3A?').
        """
        if not self.is_connected():
            self.report_error("Device not connected")
            return False
        try:
            self.report_debug(f"Sending: {command}")
            with self.lock:
                self.sock.sendall((command + "\n").encode())
        except Exception as ex:
            self.report_error(f"Failed to send command: {ex}")
            raise IOError(f"Failed to send command: {ex}") from ex
        self.report_debug("Command sent")
        return True

    def _read_reply(self) -> Union[str, None]:
        """
        Read a response from the controller.

        Returns:
            str: The received message, stripped of trailing newline.
        """
        if not self.is_connected():
            self.report_error("Device not connected")
            return None
        try:
            retval = self.sock.recv(4096).decode().strip()
            self.report_debug(f"Received: {retval}")
            return retval
        except Exception as ex:
            raise IOError(f"Failed to _read_reply message: {ex}") from ex

    def query(self, msg: str) -> str | None:
        """
        Send a command and _read_reply the immediate response.

        Args:
            msg (str): Command string to send.

        Returns:
            str: Response from the controller.
        """
        self._send_command(msg)
        return self._read_reply()

    def disconnect(self):
        """
        Close the connection to the controller.
        """
        if not self.is_connected():
            self.report_warning("Already disconnected from device")
            return
        try:
            self.report_info('Closing connection to controller')
            if self.sock:
                self.sock.close()
                self.sock = None
            self._set_connected(False)
            self.report_info("Disconnected from device")
        except Exception as ex:
            raise IOError(f"Failed to close connection: {ex}") from ex

    def identify(self) -> str | None:
        """
        Query the device identification string.

        Returns:
            str: Device identification (e.g. manufacturer, model, serial number, firmware version).
        """
        id_str = self.query("*IDN?")
        self.report_info(f"Device identification: {id_str}")
        return id_str

    def validate_channel_name(self, channel_name: str) -> bool:
        """Is item name valid?"""
        if not self.channel_names:
            # don't cache an empty list (e.g. from a failed query)
            self.channel_names = self.get_channel_names() or None
        return channel_name in (self.channel_names or [])

    def get_atomic_value(self, item: str = "") -> float:
        """
        Read the latest value of a specific item.

        Args:
            item (str): Channel name (e.g., "3A", "Out1")

        Returns:
            float: Current value, or NaN if invalid.
        """
        if self.validate_channel_name(item):
            self.report_debug(f"Channel name validated: {item}")
            # Spaces not allowed
            query_channel = item.replace(" ", "")
            response = str(self.query(f"{query_channel}?"))
            try:
                value = float(response)
                self.report_debug(f"Channel {item} value: {value}")
                self.report_info("Atomic value retrieved")
                return value
            except ValueError:
                self.report_error(f"Invalid float returned for item{item}: {response}")
                return float("nan")
        else:
            self.report_error(f"Invalid item name: {item}")
            return float("nan")

    def get_all_values(self) -> List[float]:
        """
        Read the latest values of all channels.

        Returns:
            List[float]: List of float values, with NaN where applicable,
                or an empty list if the device did not reply.
        """
        response = self.query("getOutput?")
        if not response:
            self.report_error("No reply to getOutput?")
            return []
        values = []
        for val in response.split(","):
            try:
                values.append(float(val))
            except ValueError:
                self.report_error(f"Invalid float in getOutput reply: {val}")
                values.append(float("nan"))
        self.report_debug(f"Output values: {values}")
        return values

    def get_channel_names(self) -> List[str]:
        """
        Get the list of item names corresponding to the getOutput() values.

        Returns:
            List[str]: List of item names, or an empty list if the device
                did not reply.
        """
        response = self.query("getOutputNames?")
        if not response:
            self.report_error("No reply to getOutputNames?")
            return []
        names = [name.strip() for name in response.split(",")]
        self.report_debug(f"Channel names: {names}")
        return names

    def initialize(self) -> bool:
        """Initialize the controller."""
        self.report_info("Initializing controller")
        self.id_str = str(self.identify())
        self.channel_names = self.get_channel_names()
        if self.is_output_enabled():
            self.report_info("Outputs enabled")
        else:
            self.report_warning("Outputs disabled")
        self.initialized = True
        return self.initialized

    def get_named_output_dict(self) -> Dict[str, float]:
        """
        Get a dictionary mapping item names to their current values.

        Returns:
            Dict[str, float]: Mapping of item names to values.
        """
        names = self.get_channel_names()
        values = self.get_all_values()
        output_dict = dict(zip(names, values))
        self.report_debug(f"Named outputs: {output_dict}")
        return output_dict

    def is_output_enabled(self) -> bool:
        """
        Check if the heater output is enabled.
        Returns:
            bool: True if heater output is enabled, False otherwise.
        """
        value = self.query("outputEnable?")
        if value is not None:
            if "On" in value:
                return True
        return False

    def output_enable(self) -> bool:
        """
        Enable the heater output.

        NB. Only use this if the PID loops have been set up.

        Returns:
            bool: True if command succeeded, False otherwise.
        """
        return self._send_command("outputEnable on")

    def output_disable(self) -> bool:
        """
        Disable the heater output.
        Returns:
            bool: True if command succeeded, False otherwise.
        """
        return self._send_command("outputEnable off")

    def get_setpoint(self, channel) -> float | None:
        """
        Get heater setpoint.
        Args:
            channel (str): Channel name (e.g., "2A", "Out1")
        Returns:
            float: Setpoint in degrees Celsius.
        """
        if 'Out' not in channel:
            self.report_error(f"Channel {channel} not an output channel")
            return None
        if self.validate_channel_name(channel):
            self.report_debug(f"Channel name validated: {channel}")
            query_channel = channel.replace(" ", "")
            value = self.query(f"{query_channel}.PID.Setpoint?")
            if value is not None:
                try:
                    return float(value)
                except ValueError:
                    self.report_error(
                        f"Invalid float returned for setpoint {channel}: {value}")
        return None

    def set_setpoint(self, channel: str, setpoint: int) -> bool:
        """
        Set heater setpoint.
        Args:
            channel (str): Channel name (e.g., "2A", "Out1")
            setpoint (int): Setpoint in degrees Celsius.
        Returns:
            bool: True if setpoint accepted, False otherwise.
        """
        if 'Out' not in channel:
            self.report_error(f"Channel {channel} not an output channel")
            return False
        if self.validate_channel_name(channel):
            self.report_debug(f"Channel name validated: {channel}")
            query_channel = channel.replace(" ", "")
            return self._send_command(f"{query_channel}.PID.Setpoint {setpoint}")
        return False
