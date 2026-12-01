"""Class for APC UPS units with a Network Management Card.

The UPS is read over SNMP (UDP port 161) using the APC PowerNet MIB
(enterprise 1.3.6.1.4.1.318).  Based on the hsUPS KTL dispatcher, which
read the same high precision battery, input and output OIDs over SNMP v1.

SNMP GET is done here with a small built-in BER encoder/decoder, so no
SNMP library is needed.  Only reading is supported.
"""
from __future__ import annotations

import os
import socket
import threading
from typing import Dict, List, Optional, Sequence, Tuple, Union

try:
    from hardware_device_base import HardwareSensorBase
except ModuleNotFoundError:
    from hardware_device_base.hardware_device_base import HardwareSensorBase  # type: ignore

Value = Union[int, str, None]

# APC PowerNet MIB: upsMIB.ups
UPS_OID = "1.3.6.1.4.1.318.1.1.1"

# Identity, read by initialize()
IDENT_OIDS = {
    "model": UPS_OID + ".1.1.1.0",      # upsBasicIdentModel
    "name": UPS_OID + ".1.1.2.0",       # upsBasicIdentName
    "version": UPS_OID + ".1.2.1.0",    # upsAdvIdentFirmwareRevision
    "serial": UPS_OID + ".1.2.3.0",     # upsAdvIdentSerialNumber
}

# Telemetry items: name -> (OID, scale).  Values are divided by scale.
# The high precision (.3) OIDs are the ones used by hsUPS.
UPS_ITEMS: Dict[str, Tuple[str, int]] = {
    "battery_capacity": (UPS_OID + ".2.3.1.0", 10),     # percent
    "battery_temperature": (UPS_OID + ".2.3.2.0", 10),  # deg C
    "battery_voltage": (UPS_OID + ".2.3.4.0", 10),      # VDC
    "input_voltage": (UPS_OID + ".3.3.1.0", 10),        # VAC
    "input_frequency": (UPS_OID + ".3.3.4.0", 10),      # Hz
    "output_voltage": (UPS_OID + ".4.3.1.0", 10),       # VAC
    "output_frequency": (UPS_OID + ".4.3.2.0", 10),     # Hz
    "output_load": (UPS_OID + ".4.3.3.0", 10),          # percent of capacity
    "output_current": (UPS_OID + ".4.3.4.0", 10),       # A
    "output_energy": (UPS_OID + ".4.3.6.0", 100),       # kWh
    "runtime_remaining": (UPS_OID + ".2.2.3.0", 100),   # s (TimeTicks)
    "battery_status": (UPS_OID + ".2.1.1.0", 1),        # see BATTERY_STATUS
    "output_status": (UPS_OID + ".4.1.1.0", 1),         # see OUTPUT_STATUS
}

# upsBasicBatteryStatus
BATTERY_STATUS = {1: "unknown", 2: "normal", 3: "low", 4: "fault"}

# upsBasicOutputStatus
OUTPUT_STATUS = {
    1: "unknown", 2: "onLine", 3: "onBattery", 4: "onSmartBoost",
    5: "timedSleeping", 6: "softwareBypass", 7: "off", 8: "rebooting",
    9: "switchedBypass", 10: "hardwareFailureBypass",
    11: "sleepingUntilPowerReturn", 12: "onSmartTrim", 13: "ecoMode",
    14: "hotStandby", 15: "onBatteryTest", 16: "emergencyStaticBypass",
    17: "staticBypassStandby", 18: "powerSavingMode", 19: "spotMode",
    20: "eConversion", 21: "chargerSpotmode", 22: "inverterSpotmode",
    23: "activeLoad", 24: "batteryDischargeSpotmode", 25: "inverterStandby",
    26: "chargerOnly",
}

ENUM_ITEMS = {"battery_status": BATTERY_STATUS, "output_status": OUTPUT_STATUS}

# ---------------------------------------------------------------------------
# Minimal BER encoding for SNMP v1/v2c GET
# ---------------------------------------------------------------------------

TAG_INTEGER = 0x02
TAG_OCTET_STRING = 0x04
TAG_NULL = 0x05
TAG_OID = 0x06
TAG_SEQUENCE = 0x30
TAG_IPADDRESS = 0x40
TAG_COUNTER32 = 0x41
TAG_GAUGE32 = 0x42
TAG_TIMETICKS = 0x43
TAG_COUNTER64 = 0x46
TAG_NO_SUCH_OBJECT = 0x80
TAG_NO_SUCH_INSTANCE = 0x81
TAG_END_OF_MIB_VIEW = 0x82
TAG_GET_REQUEST = 0xA0
TAG_RESPONSE = 0xA2

UNSIGNED_TAGS = (TAG_COUNTER32, TAG_GAUGE32, TAG_TIMETICKS, TAG_COUNTER64)
EXCEPTION_TAGS = (TAG_NO_SUCH_OBJECT, TAG_NO_SUCH_INSTANCE, TAG_END_OF_MIB_VIEW)

SNMP_ERRORS = {
    0: "noError", 1: "tooBig", 2: "noSuchName", 3: "badValue", 4: "readOnly",
    5: "genErr", 6: "noAccess", 7: "wrongType", 8: "wrongLength",
    9: "wrongEncoding", 10: "wrongValue", 11: "noCreation",
    12: "inconsistentValue", 13: "resourceUnavailable", 14: "commitFailed",
    15: "undoFailed", 16: "authorizationError", 17: "notWritable",
    18: "inconsistentName",
}

SNMP_VERSIONS = {"1": 0, "2c": 1}


class SnmpError(Exception):
    """Malformed or unexpected SNMP message"""


def _encode_length(length: int) -> bytes:
    if length < 0x80:
        return bytes([length])
    body = length.to_bytes((length.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(body)]) + body


def _tlv(tag: int, body: bytes) -> bytes:
    return bytes([tag]) + _encode_length(len(body)) + body


def encode_integer(value: int) -> bytes:
    """BER encode a signed INTEGER"""
    length = max(1, (value + (value < 0)).bit_length() // 8 + 1)
    return _tlv(TAG_INTEGER, value.to_bytes(length, "big", signed=True))


def encode_oid(oid: str) -> bytes:
    """BER encode an OBJECT IDENTIFIER given as dotted text"""
    arcs = [int(a) for a in oid.strip(".").split(".")]
    if len(arcs) < 2:
        raise ValueError(f"Invalid OID: {oid!r}")
    body = bytearray()
    for arc in [arcs[0] * 40 + arcs[1]] + arcs[2:]:
        chunk = [arc & 0x7F]
        arc >>= 7
        while arc:
            chunk.append(0x80 | (arc & 0x7F))
            arc >>= 7
        body.extend(reversed(chunk))
    return _tlv(TAG_OID, bytes(body))


def encode_get_request(community: str, oids: Sequence[str], request_id: int,
                       version: int = 0) -> bytes:
    """Build an SNMP GetRequest message"""
    varbinds = b"".join(_tlv(TAG_SEQUENCE, encode_oid(o) + _tlv(TAG_NULL, b""))
                        for o in oids)
    pdu = _tlv(TAG_GET_REQUEST, encode_integer(request_id) + encode_integer(0)
               + encode_integer(0) + _tlv(TAG_SEQUENCE, varbinds))
    return _tlv(TAG_SEQUENCE, encode_integer(version)
                + _tlv(TAG_OCTET_STRING, community.encode()) + pdu)


def _decode_tlv(data: bytes, pos: int) -> Tuple[int, bytes, int]:
    """Return (tag, body, next position) for the TLV at pos"""
    try:
        tag = data[pos]
        length = data[pos + 1]
        pos += 2
        if length & 0x80:
            n = length & 0x7F
            length = int.from_bytes(data[pos:pos + n], "big")
            pos += n
    except IndexError as ex:
        raise SnmpError("Truncated message") from ex
    if pos + length > len(data):
        raise SnmpError("Truncated message")
    return tag, data[pos:pos + length], pos + length


def _decode_sequence(data: bytes) -> List[Tuple[int, bytes]]:
    items = []
    pos = 0
    while pos < len(data):
        tag, body, pos = _decode_tlv(data, pos)
        items.append((tag, body))
    return items


def decode_oid(body: bytes) -> str:
    """Decode an OBJECT IDENTIFIER body to dotted text"""
    arcs: List[int] = []
    arc = 0
    for byte in body:
        arc = (arc << 7) | (byte & 0x7F)
        if not byte & 0x80:
            arcs.append(arc)
            arc = 0
    if not arcs:
        return ""
    first = min(arcs[0] // 40, 2)
    return ".".join(str(a) for a in [first, arcs[0] - first * 40] + arcs[1:])


def decode_value(tag: int, body: bytes) -> Value:  # pylint: disable=too-many-return-statements
    """Decode a varbind value; None for NULL and v2c exceptions"""
    if tag == TAG_INTEGER:
        return int.from_bytes(body, "big", signed=True)
    if tag in UNSIGNED_TAGS:
        return int.from_bytes(body, "big", signed=False)
    if tag == TAG_OCTET_STRING:
        return body.decode("latin-1")
    if tag == TAG_OID:
        return decode_oid(body)
    if tag == TAG_IPADDRESS:
        return ".".join(str(b) for b in body)
    if tag == TAG_NULL or tag in EXCEPTION_TAGS:
        return None
    return body.hex()


def decode_response(data: bytes) -> Tuple[int, int, int, List[Tuple[str, Value]]]:
    """Decode an SNMP Response message

    :return: (request id, error status, error index, [(oid, value), ...])
    """
    tag, body, _ = _decode_tlv(data, 0)
    if tag != TAG_SEQUENCE:
        raise SnmpError("Not an SNMP message")
    message = _decode_sequence(body)
    if len(message) != 3 or message[2][0] != TAG_RESPONSE:
        raise SnmpError("Not an SNMP Response")
    pdu = _decode_sequence(message[2][1])
    if len(pdu) != 4 or pdu[3][0] != TAG_SEQUENCE:
        raise SnmpError("Malformed Response PDU")
    request_id, error_status, error_index = (
        int.from_bytes(b, "big", signed=True) for _, b in pdu[:3])
    varbinds = []
    for vb_tag, vb_body in _decode_sequence(pdu[3][1]):
        if vb_tag != TAG_SEQUENCE:
            raise SnmpError("Malformed varbind")
        fields = _decode_sequence(vb_body)
        if len(fields) != 2 or fields[0][0] != TAG_OID:
            raise SnmpError("Malformed varbind")
        (_, oid), (value_tag, value) = fields  # pylint: disable=W0632
        varbinds.append((decode_oid(oid), decode_value(value_tag, value)))
    return request_id, error_status, error_index, varbinds


# pylint: disable=too-many-instance-attributes
class ApcUps(HardwareSensorBase):
    """Class for APC UPS units read over SNMP"""

    def __init__(self, log: bool = True,
                 logfile: str = __name__.rsplit(".", 1)[-1],
                 read_timeout: float = 1.0, retries: int = 1):

        super().__init__(log, logfile)

        # _get holds the lock across _send_command/_read_reply, which also lock
        self.lock = threading.RLock()

        # Device properties
        self.model: str = ""
        self.name: str = ""
        self.version: str = ""
        self.serial: str = ""

        # Connection params
        self.host: str = ""
        self.port: int = 0
        self.community: str = ""
        self.snmp_version: int = 0
        self.read_timeout = read_timeout
        self.retries = retries
        self._sock: Optional[socket.socket] = None
        self._request_id = int.from_bytes(os.urandom(3), "big")

    def connect(self, host: str, port: int = 161,  # pylint: disable=W0221
                community: str = "public", version: str = "1") -> None:
        """Open SNMP to the UPS and check that it answers

        :param host: Hostname or IP address of the Network Management Card
        :param port: SNMP UDP port
        :param community: SNMP read community
        :param version: SNMP version, "1" (as used by hsUPS) or "2c"
        """
        if self.is_connected():
            self.disconnect()
        if version not in SNMP_VERSIONS:
            self.report_error(f"Unsupported SNMP version {version!r}, "
                              f"valid: {', '.join(SNMP_VERSIONS)}")
            return

        self.host = host
        self.port = port
        self.community = community
        self.snmp_version = SNMP_VERSIONS[version]

        try:
            self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._sock.connect((host, port))
        except OSError as ex:
            self.report_error(f"Could not open SNMP to {host}:{port}: {ex}")
            self._close_socket()
            return

        # SNMP is connectionless, so check that the UPS answers
        self._set_connected(True)
        if self._get([IDENT_OIDS["model"]]) is None:
            self.report_error(f"No SNMP reply from {host}:{port}, "
                              "check host, community and that SNMP is enabled")
            self.disconnect()
            return
        self.report_info(f"Connected to {host}:{port}")

    def _close_socket(self) -> None:
        if self._sock is not None:
            self._sock.close()
        self._sock = None

    def disconnect(self) -> None:
        """Close the SNMP socket"""
        self._close_socket()
        self._set_connected(False)
        self.initialized = False
        self.report_info("Disconnected")

    def _send_command(self, command: bytes, *args, **kwargs) -> bool:  # pylint: disable=W0613
        """Send an encoded SNMP message"""
        if self._sock is None or not self.is_connected():
            self.report_error("Device is not connected")
            return False
        with self.lock:
            try:
                self._sock.send(command)
            except OSError as ex:
                self.report_error(f"Failed to send SNMP request: {ex}")
                return False
        return True

    def _read_reply(self) -> Union[bytes, None]:
        """Read one SNMP datagram, None on timeout"""
        if self._sock is None or not self.is_connected():
            self.report_error("Device is not connected")
            return None
        with self.lock:
            self._sock.settimeout(self.read_timeout)
            try:
                return self._sock.recv(65535)
            except socket.timeout:
                return None
            except OSError as ex:
                # e.g. ICMP port unreachable
                self.report_debug(f"SNMP read failed: {ex}")
                return None

    def _next_request_id(self) -> int:
        self._request_id = (self._request_id + 1) & 0x7FFFFFFF
        return self._request_id

    def _get(self, oids: Sequence[str]) -> Optional[Dict[str, Value]]:
        """SNMP GET of one or more OIDs

        :return: Dict of OID -> value, or None on failure
        """
        with self.lock:
            for _ in range(self.retries + 1):
                request_id = self._next_request_id()
                message = encode_get_request(self.community, oids, request_id,
                                             self.snmp_version)
                if not self._send_command(message):
                    return None
                while True:
                    reply = self._read_reply()
                    if reply is None:
                        break  # timeout, retry
                    try:
                        rid, error_status, error_index, varbinds = decode_response(reply)
                    except SnmpError as ex:
                        self.report_debug(f"Ignoring bad SNMP reply: {ex}")
                        continue
                    if rid != request_id:
                        continue  # stale reply to an earlier request
                    if error_status:
                        bad = oids[error_index - 1] if 0 < error_index <= len(oids) else ""
                        self.report_error(
                            f"SNMP error {SNMP_ERRORS.get(error_status, error_status)}"
                            + (f" for {bad}" if bad else ""))
                        return None
                    self.report_debug(f"Received: {varbinds}")
                    return {o.strip("."): v for o, v in varbinds}
        self.report_error(f"Timed out waiting for SNMP reply from {self.host}")
        return None

    def get_oid(self, oid: str) -> Value:
        """Read a raw value from any OID, e.g. one not in UPS_ITEMS"""
        if not self.is_connected():
            self.report_error("Device is not connected")
            return None
        values = self._get([oid])
        return None if values is None else values.get(oid.strip("."))

    def initialize(self) -> bool:
        """Read the UPS identity (model, name, firmware version, serial)"""
        if not self.is_connected():
            self.report_error("Device is not connected")
            self.initialized = False
            return False
        values = self._get(list(IDENT_OIDS.values()))
        if values is None:
            self.report_error("Could not read UPS identity")
            self.initialized = False
            return False
        for key, oid in IDENT_OIDS.items():
            setattr(self, key, str(values.get(oid) or "").strip())
        self.initialized = True
        self.report_info(f"Initialized {self.model or 'APC UPS'} '{self.name}', "
                         f"firmware {self.version or 'unknown'}")
        return True

    @staticmethod
    def _scale(item: str, raw: Value) -> Union[float, str, None]:
        """Convert a raw SNMP value to engineering units or a status name"""
        if raw is None:
            return None
        if item in ENUM_ITEMS:
            return ENUM_ITEMS[item].get(int(raw), f"unknown({raw})")
        return int(raw) / UPS_ITEMS[item][1]

    def get_values(self, items: Optional[Sequence[str]] = None
                   ) -> Optional[Dict[str, Union[float, str, None]]]:
        """Read several items in one SNMP request

        :param items: Item names from UPS_ITEMS, default all of them
        :return: Dict of item -> value, or None on failure
        """
        if not self.is_connected():
            self.report_error("Device is not connected")
            return None
        items = list(UPS_ITEMS) if items is None else list(items)
        unknown = [i for i in items if i not in UPS_ITEMS]
        if unknown:
            self.report_error(f"Unknown item(s) {', '.join(unknown)}, "
                              f"valid: {', '.join(UPS_ITEMS)}")
            return None
        values = self._get([UPS_ITEMS[i][0] for i in items])
        if values is None:
            return None
        try:
            return {i: self._scale(i, values.get(UPS_ITEMS[i][0])) for i in items}
        except (TypeError, ValueError) as ex:
            self.report_error(f"Unexpected SNMP value: {ex}")
            return None

    def get_atomic_value(self, item: str = "") -> Union[float, int, str, None]:
        """Get atomic values from the UPS

        Device items (cached by initialize()): model, name, version, serial.
        Telemetry items (read on each call): see UPS_ITEMS, e.g.
        battery_capacity, input_voltage, output_load, output_status.
        """
        if item in IDENT_OIDS:
            if not self.initialized:
                self.report_error("Device is not initialized")
                return None
            return getattr(self, item)
        if item not in UPS_ITEMS:
            self.report_error(f"Unknown item '{item}', valid: "
                              f"{', '.join(list(IDENT_OIDS) + list(UPS_ITEMS))}")
            return None
        values = self.get_values([item])
        return None if values is None else values[item]
