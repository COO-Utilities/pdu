"""Class for Phoenix Contact CAPAROC circuit breaker systems with a PM MB power module.

The PM MB is a Modbus/TCP server (port 502, unit 1, factory default IP
192.168.1.2) in front of up to 16 circuit breaker modules. Register addresses
come from the CAPAROC online documentation, "Modbus TCP register"
(en revision 000, 2025-08-18). Channels are numbered 1..N across all modules
in rail order.
"""
from __future__ import annotations

import socket
import struct
import threading
import time
from typing import Any, Dict, List, Optional, Tuple, Union

from hardware_device_base import HardwareSensorBase

MODBUS_PORT = 502
READ_HOLDING_REGISTERS = 3
WRITE_SINGLE_REGISTER = 6
MBAP_HEADER = struct.Struct(">HHHB")
STRING_REGISTERS = 16

# The PM MB resets a connection idle for about 30 s, so reopen one idle longer than this
IDLE_RECONNECT = 25.0

# Channel registers reserve four slots per module, whatever its channel count
SLOTS_PER_MODULE = 4

GLOBAL_ERROR_RESET = 0x0011
PRODUCT_NAME = 0x1000
SERIAL_NUMBER = 0x1400
FIRMWARE = 0x1800
MODULE_COUNT = 0x2000
MODULE_CHANNELS = 0x2001
GLOBAL_STATUS = 0x6000
TOTAL_CURRENT = 0x6001
INPUT_VOLTAGE = 0x6002
TEMPERATURE = 0x6009
CHANNEL_STATUS = 0x6010
CHANNEL_CURRENT = 0x6050
CHANNEL_ERRORS = 0x6090
CHANNEL_CONTROL = 0xC010
CHANNEL_NOMINAL = 0xC050

# The register map gives these in V and A, but the PM MB reports 0.01 V and 0.1 A
VOLTAGE_SCALE = 0.01
TOTAL_CURRENT_SCALE = 0.1
CHANNEL_CURRENT_SCALE = 0.001

# Per-channel items for get_atomic_value: name -> (register base, scale)
CHANNEL_ITEMS: Dict[str, Tuple[int, float]] = {
    "state": (CHANNEL_CONTROL, 1.0),
    "current": (CHANNEL_CURRENT, CHANNEL_CURRENT_SCALE),
    "status": (CHANNEL_STATUS, 1.0),
    "errors": (CHANNEL_ERRORS, 1.0),
    "nominal": (CHANNEL_NOMINAL, 1.0),
}


def decode_string(registers: List[int]) -> str:
    """Decode a String32 register block, dropping NUL and space padding"""
    raw = b"".join(struct.pack(">H", word) for word in registers)
    return raw.rstrip(b"\x00 ").decode("ascii", errors="replace")


def to_int16(word: int) -> int:
    """Interpret an unsigned register as a signed 16-bit value"""
    return word - 0x10000 if word & 0x8000 else word


# hardware_device_base ships no type hints, so mypy sees its classes as Any
# pylint: disable=too-many-instance-attributes,too-many-public-methods
class CaparocPmMb(HardwareSensorBase):  # type: ignore[misc]
    """Class for a CAPAROC system behind a PM MB Modbus/TCP power module"""

    def __init__(self, log: bool = True,
                 logfile: str = __name__.rsplit(".", 1)[-1],
                 read_timeout: float = 3.0, unit_id: int = 1,
                 idle_reconnect: float = IDLE_RECONNECT):

        super().__init__(log, logfile)

        # _request holds the lock across _send_command/_read_reply, which also lock
        self.lock = threading.RLock()

        # Device properties
        self.model: str = ""
        self.serial: str = ""
        self.version: str = ""
        self.module_channels: List[int] = []
        self.outlet_count: int = 0

        # Connection params
        self.host: str = ""
        self.port: int = 0
        self.read_timeout = read_timeout
        self.unit_id = unit_id
        self.idle_reconnect = idle_reconnect
        self._sock: Optional[socket.socket] = None
        self._last_io = 0.0
        self._transaction = 0

    def connect(self, host: str, port: int = MODBUS_PORT) -> None:  # pylint: disable=W0221
        """Open the Modbus/TCP connection to the PM MB

        :param host: Hostname or IP address
        :param port: Modbus/TCP port
        """
        if self.is_connected():
            self.disconnect()
        self.host = host
        self.port = port
        if self._open():
            self.report_info(f"Connected to {host}:{port}")

    def _open(self) -> bool:
        """Open the socket to host and port, True on success"""
        try:
            self._sock = socket.create_connection((self.host, self.port),
                                                  timeout=self.read_timeout)
        except OSError as ex:
            self.report_error(f"Could not connect to {self.host}:{self.port}: {ex}")
            self._drop()
            return False
        self._last_io = time.monotonic()
        self._set_connected(True)
        return True

    def disconnect(self) -> None:
        """Close the Modbus/TCP connection"""
        if self._sock is not None:
            self._sock.close()
        self._sock = None
        self._set_connected(False)
        self.report_info("Disconnected")

    def _send_command(self, command: bytes, *args: Any, **kwargs: Any) -> bool:  # pylint: disable=W0221,W0613
        """Send one Modbus/TCP frame"""
        if self._sock is None or not self.is_connected():
            self.report_error("Device is not connected")
            return False
        with self.lock:
            try:
                self._sock.sendall(command)
            except OSError as ex:
                self.report_error(f"Failed to send Modbus request: {ex}")
                self._drop()
                return False
        return True

    def _read_reply(self) -> Union[bytes, None]:
        """Read one Modbus/TCP frame, header included"""
        if self._sock is None or not self.is_connected():
            self.report_error("Device is not connected")
            return None
        with self.lock:
            try:
                header = self._recv_exact(MBAP_HEADER.size)
                _, _, length, _ = MBAP_HEADER.unpack(header)
                reply = header + self._recv_exact(length - 1)
                self._last_io = time.monotonic()
                return reply
            except (OSError, ConnectionError) as ex:
                self.report_error(f"Failed to read Modbus reply: {ex}")
                self._drop()
                return None

    def _recv_exact(self, size: int) -> bytes:
        """Read exactly size bytes, raising ConnectionError if the peer closes"""
        assert self._sock is not None
        data = b""
        while len(data) < size:
            chunk = self._sock.recv(size - len(data))
            if not chunk:
                raise ConnectionError("connection closed by the device")
            data += chunk
        return data

    def _drop(self) -> None:
        """Forget a broken connection so the next call reports it"""
        if self._sock is not None:
            self._sock.close()
        self._sock = None
        self._set_connected(False)

    def _request(self, pdu: bytes) -> Optional[bytes]:
        """Send a request PDU and return the reply PDU, None on any failure"""
        with self.lock:
            if self.is_connected() and time.monotonic() - self._last_io > self.idle_reconnect:
                self._drop()
                self._open()
            self._transaction = (self._transaction + 1) & 0xFFFF
            frame = MBAP_HEADER.pack(self._transaction, 0, len(pdu) + 1, self.unit_id) + pdu
            if not self._send_command(frame):
                return None
            reply = self._read_reply()
        if reply is None:
            return None
        transaction = MBAP_HEADER.unpack(reply[:MBAP_HEADER.size])[0]
        body = reply[MBAP_HEADER.size:]
        if transaction != self._transaction or not body:
            self.report_error("Modbus reply does not match the request")
            return None
        if body[0] == pdu[0] | 0x80:
            self.report_error(f"Modbus exception {body[1]} for function {pdu[0]}")
            return None
        return body

    def read_registers(self, address: int, count: int = 1) -> Optional[List[int]]:
        """Read count holding registers starting at address"""
        body = self._request(struct.pack(">BHH", READ_HOLDING_REGISTERS, address, count))
        if body is None:
            return None
        if len(body) != 2 + 2 * count or body[1] != 2 * count:
            self.report_error(f"Short Modbus reply reading 0x{address:04X}")
            return None
        return list(struct.unpack(f">{count}H", body[2:]))

    def write_register(self, address: int, value: int) -> bool:
        """Write one holding register, True when the device echoes the write"""
        request = struct.pack(">BHH", WRITE_SINGLE_REGISTER, address, value)
        body = self._request(request)
        if body is None:
            return False
        if body != request:
            self.report_error(f"Modbus write to 0x{address:04X} was not acknowledged")
            return False
        return True

    def _read_one(self, address: int) -> Optional[int]:
        """Read a single register"""
        words = self.read_registers(address)
        return None if words is None else words[0]

    def _read_string(self, address: int) -> Optional[str]:
        """Read a String32 register block"""
        words = self.read_registers(address, STRING_REGISTERS)
        return None if words is None else decode_string(words)

    def initialize(self) -> bool:
        """Read the power module identity and the channel count of every module"""
        count = self._read_one(MODULE_COUNT)
        if count is None:
            return False
        channels = self.read_registers(MODULE_CHANNELS, count) if count else []
        model = self._read_string(PRODUCT_NAME)
        serial = self._read_string(SERIAL_NUMBER)
        version = self._read_string(FIRMWARE)
        if channels is None or model is None or serial is None or version is None:
            return False
        self.module_channels = channels
        self.outlet_count = sum(channels)
        self.model, self.serial, self.version = model, serial, version
        self.initialized = True
        self.report_info(f"{model}: {count} module(s), {self.outlet_count} channel(s)")
        return True

    def channel_offset(self, outlet: int) -> Optional[int]:
        """Return the register offset of channel outlet (1-based), None if out of range"""
        remaining = outlet
        for module, channels in enumerate(self.module_channels):
            if remaining <= channels:
                return module * SLOTS_PER_MODULE + remaining - 1
            remaining -= channels
        self.report_error(f"Channel {outlet} is outside 1..{self.outlet_count}")
        return None

    def _channel_register(self, base: int, outlet: int) -> Optional[int]:
        """Read the per-channel register at base for channel outlet"""
        offset = self.channel_offset(outlet) if outlet >= 1 else None
        return None if offset is None else self._read_one(base + offset)

    def outlet_status(self, outlet: int) -> Optional[bool]:
        """Return True when channel outlet is switched on"""
        value = self._channel_register(CHANNEL_CONTROL, outlet)
        return None if value is None else bool(value)

    def outlet_on(self, outlet: int) -> bool:
        """Switch channel outlet on"""
        return self._switch(outlet, True)

    def outlet_off(self, outlet: int) -> bool:
        """Switch channel outlet off"""
        return self._switch(outlet, False)

    def _switch(self, outlet: int, on: bool) -> bool:
        offset = self.channel_offset(outlet) if outlet >= 1 else None
        return offset is not None and self.write_register(CHANNEL_CONTROL + offset, int(on))

    def get_channel_current(self, outlet: int) -> Optional[float]:
        """Return the load current of channel outlet in A (100 mA resolution)"""
        value = self._channel_register(CHANNEL_CURRENT, outlet)
        return None if value is None else value * CHANNEL_CURRENT_SCALE

    def get_channel_status(self, outlet: int) -> Optional[int]:
        """Return the status bits of channel outlet

        Bit 0 80% warning, 1 overload, 2 short circuit, 3 hardware error,
        4 voltage error, 5 module current too high, 6 system current too high.
        """
        return self._channel_register(CHANNEL_STATUS, outlet)

    def get_nominal_current(self, outlet: int) -> Optional[int]:
        """Return the nominal (trip) current of channel outlet in A"""
        return self._channel_register(CHANNEL_NOMINAL, outlet)

    def set_nominal_current(self, outlet: int, amps: int) -> bool:
        """Set the nominal (trip) current of channel outlet in A"""
        offset = self.channel_offset(outlet) if outlet >= 1 else None
        return offset is not None and self.write_register(CHANNEL_NOMINAL + offset, amps)

    def reset_errors(self) -> bool:
        """Clear latched channel errors on every circuit breaker module"""
        return self.write_register(GLOBAL_ERROR_RESET, 1)

    def get_input_voltage(self) -> Optional[float]:
        """Return the supply voltage at the power module in V"""
        value = self._read_one(INPUT_VOLTAGE)
        return None if value is None else round(value * VOLTAGE_SCALE, 2)

    def get_total_current(self) -> Optional[float]:
        """Return the total system current in A"""
        value = self._read_one(TOTAL_CURRENT)
        return None if value is None else round(value * TOTAL_CURRENT_SCALE, 1)

    def get_temperature(self) -> Optional[int]:
        """Return the power module internal temperature in degrees C"""
        value = self._read_one(TEMPERATURE)
        return None if value is None else to_int16(value)

    def get_global_status(self) -> Optional[int]:
        """Return the global status bits

        Bit 0 undervoltage, 1 overvoltage, 2 channel error, 3 80% warning,
        4 system current too high.
        """
        return self._read_one(GLOBAL_STATUS)

    def get_atomic_value(self, item: str = "") -> Union[float, int, str, bool, None]:
        """Return one telemetry item

        Device items: model, serial, version, voltage, current, temperature,
        status. Channel items take the channel number as a suffix: state3,
        current3, status3, errors3, nominal3.
        """
        device = {
            "model": lambda: self.model,
            "serial": lambda: self.serial,
            "version": lambda: self.version,
            "voltage": self.get_input_voltage,
            "current": self.get_total_current,
            "temperature": self.get_temperature,
            "status": self.get_global_status,
        }
        if item in device:
            return device[item]()
        name = item.rstrip("0123456789")
        if name in CHANNEL_ITEMS and name != item:
            base, scale = CHANNEL_ITEMS[name]
            value = self._channel_register(base, int(item[len(name):]))
            if value is None:
                return None
            if name == "state":
                return bool(value)
            return value * scale if scale != 1.0 else value
        self.report_error(f"Unknown item '{item}'")
        return None
