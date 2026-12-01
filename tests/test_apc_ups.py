""" Basic tests for apc_ups """
# pylint: disable=redefined-outer-name
import socket
import threading

import pytest

from src.apc_ups import (
    ApcUps, IDENT_OIDS, UPS_ITEMS, TAG_COUNTER32, TAG_GAUGE32, TAG_GET_REQUEST,
    TAG_INTEGER, TAG_NO_SUCH_OBJECT, TAG_NULL, TAG_OCTET_STRING, TAG_RESPONSE,
    TAG_SEQUENCE, TAG_TIMETICKS, _decode_sequence, _decode_tlv, _tlv,
    decode_oid, decode_response, decode_value, encode_get_request,
    encode_integer, encode_oid,
)

COMMUNITY = "secret"

MIB = {
    IDENT_OIDS["model"]: (TAG_OCTET_STRING, "Smart-UPS 1500"),
    IDENT_OIDS["name"]: (TAG_OCTET_STRING, "hispec-ups"),
    IDENT_OIDS["version"]: (TAG_OCTET_STRING, "UPS 09.3 (ID18)"),
    IDENT_OIDS["serial"]: (TAG_OCTET_STRING, "AS1234567890"),
    UPS_ITEMS["battery_capacity"][0]: (TAG_GAUGE32, 1000),
    UPS_ITEMS["battery_temperature"][0]: (TAG_GAUGE32, 253),
    UPS_ITEMS["battery_voltage"][0]: (TAG_GAUGE32, 274),
    UPS_ITEMS["input_voltage"][0]: (TAG_GAUGE32, 1203),
    UPS_ITEMS["input_frequency"][0]: (TAG_GAUGE32, 600),
    UPS_ITEMS["output_voltage"][0]: (TAG_GAUGE32, 1200),
    UPS_ITEMS["output_frequency"][0]: (TAG_GAUGE32, 600),
    UPS_ITEMS["output_load"][0]: (TAG_GAUGE32, 215),
    UPS_ITEMS["output_current"][0]: (TAG_GAUGE32, 32),
    UPS_ITEMS["output_energy"][0]: (TAG_COUNTER32, 123456),
    UPS_ITEMS["runtime_remaining"][0]: (TAG_TIMETICKS, 360000),
    UPS_ITEMS["battery_status"][0]: (TAG_INTEGER, 2),
    UPS_ITEMS["output_status"][0]: (TAG_INTEGER, 3),
}


def encode_value(tag, value):
    """ encode a varbind value for the fake agent """
    if tag == TAG_OCTET_STRING:
        return _tlv(tag, value.encode())
    if tag == TAG_INTEGER:
        return encode_integer(value)
    return _tlv(tag, value.to_bytes(max(1, (value.bit_length() + 8) // 8), "big"))


class FakeAgent:  # pylint: disable=too-many-instance-attributes
    """
    Simulated APC NMC SNMP agent on a localhost UDP port that:
    - answers GetRequests from MIB
    - ignores the wrong community (like a real agent)
    - replies noSuchName (v1) or noSuchObject (v2c) for unknown OIDs
    - can drop requests or send a stale reply first
    """

    def __init__(self, mib):
        self.mib = dict(mib)
        self.requests = []
        self.drop = 0
        self.stale = False
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.settimeout(0.1)
        self.port = self.sock.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        while not self._stop.is_set():
            try:
                data, addr = self.sock.recvfrom(65535)
            except socket.timeout:
                continue
            reply = self.respond(data)
            if reply is None:
                continue
            if self.drop:
                self.drop -= 1
                continue
            if self.stale:
                self.stale = False
                self.sock.sendto(self._response(0, 0, 0, 0, b""), addr)
            self.sock.sendto(reply, addr)

    @staticmethod
    def _response(version, request_id, error_status, error_index, varbinds):
        pdu = _tlv(TAG_RESPONSE, encode_integer(request_id) + encode_integer(error_status)
                   + encode_integer(error_index) + _tlv(TAG_SEQUENCE, varbinds))
        return _tlv(TAG_SEQUENCE, encode_integer(version)
                    + _tlv(TAG_OCTET_STRING, COMMUNITY.encode()) + pdu)

    def respond(self, data):  # pylint: disable=too-many-locals,unbalanced-tuple-unpacking
        """ return the response message for a GetRequest """
        _, body, _ = _decode_tlv(data, 0)
        (_, version), (_, community), (pdu_tag, pdu) = _decode_sequence(body)  # pylint: disable=W0632
        assert pdu_tag == TAG_GET_REQUEST
        if community.decode() != COMMUNITY:
            return None
        version = int.from_bytes(version, "big")
        fields = _decode_sequence(pdu)
        request_id = int.from_bytes(fields[0][1], "big")
        oids = []
        for _, vb in _decode_sequence(fields[3][1]):
            (_, oid), (null_tag, _) = _decode_sequence(vb)  # pylint: disable=W0632
            assert null_tag == TAG_NULL
            oids.append(decode_oid(oid))
        self.requests.append(oids)
        varbinds = b""
        for n, oid in enumerate(oids, start=1):
            if oid in self.mib:
                value = encode_value(*self.mib[oid])
            elif version == 0:
                return self._response(version, request_id, 2, n, b"")
            else:
                value = _tlv(TAG_NO_SUCH_OBJECT, b"")
            varbinds += _tlv(TAG_SEQUENCE, encode_oid(oid) + value)
        return self._response(version, request_id, 0, 0, varbinds)

    def close(self):
        """ stop the agent """
        self._stop.set()
        self._thread.join()
        self.sock.close()


@pytest.fixture
def agent():
    """ running fake agent """
    a = FakeAgent(MIB)
    yield a
    a.close()


@pytest.fixture
def ups(agent):
    """ connected, initialized ApcUps """
    u = ApcUps(log=False, read_timeout=0.2)
    u.connect("127.0.0.1", port=agent.port, community=COMMUNITY)
    assert u.is_connected()
    assert u.initialize()
    yield u
    u.disconnect()


def test_oid_round_trip():
    """ OID encoding with multi-byte arcs """
    for oid in ("1.3.6.1.4.1.318.1.1.1.4.3.6.0", "1.3.6.1.2.1.1.1.0", "2.999.3"):
        _, body, _ = _decode_tlv(encode_oid(oid), 0)
        assert decode_oid(body) == oid
    assert encode_oid("1.3.6.1.4.1.318")[-2:] == bytes([0x82, 0x3E])


@pytest.mark.parametrize("value", [0, 1, 127, 128, 255, 256, -1, -128, -129, 2**31 - 1])
def test_integer_round_trip(value):
    """ signed INTEGER encoding is minimal and reversible """
    tag, body, _ = _decode_tlv(encode_integer(value), 0)
    assert tag == TAG_INTEGER
    assert decode_value(tag, body) == value


def test_unsigned_values():
    """ Gauge32 with the top bit set is not negative """
    assert decode_value(TAG_GAUGE32, b"\x00\xff\xff\xff\xff") == 2**32 - 1
    assert decode_value(TAG_TIMETICKS, b"\x05\x7e\x40") == 360000


def test_get_request_matches_reference():
    """ GetRequest bytes match a hand-checked v1 message """
    msg = encode_get_request("public", ["1.3.6.1.2.1.1.1.0"], 1)
    assert msg.hex() == ("302602010004067075626c6963a019020101020100020100"
                         "300e300c06082b060102010101000500")


def test_decode_response_long_length():
    """ long-form lengths (>127 bytes) decode """
    long_name = "x" * 200
    agent = FakeAgent({IDENT_OIDS["name"]: (TAG_OCTET_STRING, long_name)})
    try:
        request = encode_get_request(COMMUNITY, [IDENT_OIDS["name"]], 42)
        rid, status, _, varbinds = decode_response(agent.respond(request))
    finally:
        agent.close()
    assert (rid, status) == (42, 0)
    assert varbinds == [(IDENT_OIDS["name"], long_name)]


def test_initialize(ups):
    """ identity is cached """
    assert ups.get_atomic_value("model") == "Smart-UPS 1500"
    assert ups.get_atomic_value("name") == "hispec-ups"
    assert ups.get_atomic_value("version") == "UPS 09.3 (ID18)"
    assert ups.get_atomic_value("serial") == "AS1234567890"


@pytest.mark.parametrize("item,expected", [
    ("battery_capacity", 100.0),
    ("battery_temperature", 25.3),
    ("battery_voltage", 27.4),
    ("input_voltage", 120.3),
    ("input_frequency", 60.0),
    ("output_voltage", 120.0),
    ("output_frequency", 60.0),
    ("output_load", 21.5),
    ("output_current", 3.2),
    ("output_energy", 1234.56),
    ("runtime_remaining", 3600.0),
    ("battery_status", "normal"),
    ("output_status", "onBattery"),
])
def test_atomic_values(ups, item, expected):
    """ telemetry is scaled to engineering units """
    assert ups.get_atomic_value(item) == pytest.approx(expected)


def test_get_values_one_request(ups, agent):
    """ get_values reads every item in a single GET """
    agent.requests.clear()
    values = ups.get_values()
    assert len(agent.requests) == 1
    assert set(values) == set(UPS_ITEMS)
    assert values["output_load"] == pytest.approx(21.5)


def test_unknown_item(ups):
    """ unknown items are rejected without a request """
    assert ups.get_atomic_value("bogus") is None
    assert "Unknown item" in ups.get_status()[1]
    assert ups.get_values(["battery_capacity", "bogus"]) is None


def test_no_such_name_v1(ups, agent):
    """ v1 error status is reported with the failing OID """
    del agent.mib[UPS_ITEMS["output_energy"][0]]
    assert ups.get_atomic_value("output_energy") is None
    assert "noSuchName" in ups.get_status()[1]
    assert UPS_ITEMS["output_energy"][0] in ups.get_status()[1]


def test_no_such_object_v2c(agent):
    """ v2c exceptions give None for that item only """
    del agent.mib[UPS_ITEMS["output_energy"][0]]
    u = ApcUps(log=False, read_timeout=0.2)
    u.connect("127.0.0.1", port=agent.port, community=COMMUNITY, version="2c")
    assert u.is_connected()
    values = u.get_values(["output_energy", "output_load"])
    assert values == {"output_energy": None, "output_load": pytest.approx(21.5)}
    u.disconnect()


def test_retry_after_drop(ups, agent):
    """ a dropped request is retried """
    agent.drop = 1
    assert ups.get_atomic_value("input_voltage") == pytest.approx(120.3)


def test_timeout(ups, agent):
    """ no reply after retries """
    agent.drop = 5
    assert ups.get_atomic_value("input_voltage") is None
    assert "Timed out" in ups.get_status()[1]


def test_stale_reply_ignored(ups, agent):
    """ a reply with the wrong request id is skipped """
    agent.stale = True
    assert ups.get_atomic_value("output_voltage") == pytest.approx(120.0)


def test_raw_oid(ups):
    """ get_oid reads any OID, with or without a leading dot """
    assert ups.get_oid("." + IDENT_OIDS["model"]) == "Smart-UPS 1500"


def test_wrong_community(agent):
    """ the agent ignores a wrong community, so connect fails """
    u = ApcUps(log=False, read_timeout=0.1, retries=0)
    u.connect("127.0.0.1", port=agent.port, community="wrong")
    assert not u.is_connected()
    assert u.get_atomic_value("input_voltage") is None


def test_not_initialized(agent):
    """ identity items need initialize() """
    u = ApcUps(log=False, read_timeout=0.2)
    u.connect("127.0.0.1", port=agent.port, community=COMMUNITY)
    assert u.get_atomic_value("model") is None
    assert u.get_atomic_value("battery_capacity") == pytest.approx(100.0)
    u.disconnect()


def test_bad_version():
    """ only v1 and v2c """
    u = ApcUps(log=False)
    u.connect("127.0.0.1", version="3")
    assert not u.is_connected()
