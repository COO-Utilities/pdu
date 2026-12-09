""" Basic tests for caparoc_pm_mb against a simulated PM MB """
# pylint: disable=redefined-outer-name,too-few-public-methods
import socketserver
import socket
import struct
import threading
import time

import pytest

from src import caparoc_pm_mb as cap
from src.caparoc_pm_mb import CaparocPmMb, decode_string, to_int16


def encode_string(text):
    """ pack text into a String32 register block """
    raw = text.encode().ljust(2 * cap.STRING_REGISTERS, b"\x00")
    return list(struct.unpack(f">{cap.STRING_REGISTERS}H", raw))


class FakePmMb:
    """
    Simulated PM MB register space with one 4-channel and one 2-channel module.
    Reads of unmapped registers answer exception 2 (illegal data address).
    """

    def __init__(self):
        self.connections = 0
        self.idle_timeout = None
        self.registers = {
            cap.MODULE_COUNT: 2, cap.MODULE_CHANNELS: 4, cap.MODULE_CHANNELS + 1: 2,
            cap.GLOBAL_STATUS: 0, cap.TOTAL_CURRENT: 15, cap.INPUT_VOLTAGE: 2345,
            cap.TEMPERATURE: 0xFFFB, cap.GLOBAL_ERROR_RESET: 0,
        }
        for base, text in ((cap.PRODUCT_NAME, "CAPAROC PM MB"),
                           (cap.SERIAL_NUMBER, "1380067749"), (cap.FIRMWARE, "1.0.0")):
            for i, word in enumerate(encode_string(text)):
                self.registers[base + i] = word
        for offset in (0, 1, 2, 3, 4, 5):
            self.registers[cap.CHANNEL_CONTROL + offset] = 0
            self.registers[cap.CHANNEL_CURRENT + offset] = 100 * offset
            self.registers[cap.CHANNEL_STATUS + offset] = 0
            self.registers[cap.CHANNEL_ERRORS + offset] = 0
            self.registers[cap.CHANNEL_NOMINAL + offset] = 4
        self.writes = []
        self.port = 0

    def answer(self, pdu):
        """ return the reply PDU for a request PDU """
        function, address, value = struct.unpack(">BHH", pdu)
        if function == cap.READ_HOLDING_REGISTERS:
            span = range(address, address + value)
            if any(a not in self.registers for a in span):
                return bytes([function | 0x80, 2])
            words = [self.registers[a] for a in span]
            return bytes([function, 2 * value]) + struct.pack(f">{value}H", *words)
        if function == cap.WRITE_SINGLE_REGISTER:
            if address not in self.registers:
                return bytes([function | 0x80, 2])
            self.registers[address] = value
            self.writes.append((address, value))
            return pdu
        return bytes([function | 0x80, 1])


@pytest.fixture
def fake():
    """ a fake PM MB served on a local port """
    device = FakePmMb()

    class Handler(socketserver.BaseRequestHandler):
        """ answer Modbus/TCP frames until the client closes """
        def handle(self):
            device.connections += 1
            self.request.settimeout(device.idle_timeout)
            while True:
                try:
                    header = self.request.recv(7)
                except socket.timeout:
                    return
                if len(header) < 7:
                    return
                transaction, _, length, unit = struct.unpack(">HHHB", header)
                reply = device.answer(self.request.recv(length - 1))
                self.request.sendall(struct.pack(">HHHB", transaction, 0,
                                                 len(reply) + 1, unit) + reply)

    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    device.port = server.server_address[1]
    yield device
    server.shutdown()
    server.server_close()


@pytest.fixture
def pdu(fake):
    """ a connected, initialized driver """
    driver = CaparocPmMb(log=False)
    driver.connect("127.0.0.1", fake.port)
    assert driver.initialize()
    yield driver
    driver.disconnect()


def test_helpers():
    """ string and signed decoding """
    assert decode_string(encode_string("CAPAROC")) == "CAPAROC"
    assert to_int16(0xFFFB) == -5
    assert to_int16(27) == 27


def test_connect_failure():
    """ a refused connection leaves the driver disconnected """
    driver = CaparocPmMb(log=False, read_timeout=0.5)
    driver.connect("127.0.0.1", 1)
    assert not driver.is_connected()
    assert driver.outlet_status(1) is None


def test_idle_reconnect(fake):
    """ a connection idle past the device's timeout is reopened before the next request """
    fake.idle_timeout = 0.3
    driver = CaparocPmMb(log=False, idle_reconnect=0.2)
    driver.connect("127.0.0.1", fake.port)
    assert driver.get_input_voltage() == 23.45
    time.sleep(0.5)
    assert driver.get_input_voltage() == 23.45
    assert fake.connections == 2
    driver.disconnect()


def test_initialize(pdu):
    """ identity and channel layout """
    assert pdu.model == "CAPAROC PM MB"
    assert pdu.serial == "1380067749"
    assert pdu.version == "1.0.0"
    assert pdu.module_channels == [4, 2]
    assert pdu.outlet_count == 6


def test_channel_offset(pdu):
    """ channels of the second module start at its own four-register slot """
    assert pdu.channel_offset(1) == 0
    assert pdu.channel_offset(4) == 3
    assert pdu.channel_offset(5) == 4
    assert pdu.channel_offset(6) == 5
    assert pdu.channel_offset(7) is None


def test_switching(fake, pdu):
    """ on/off write the channel control register and read back """
    assert pdu.outlet_on(5)
    assert fake.writes == [(cap.CHANNEL_CONTROL + 4, 1)]
    assert pdu.outlet_status(5) is True
    assert pdu.outlet_off(5)
    assert pdu.outlet_status(5) is False
    assert not pdu.outlet_on(7)
    assert not pdu.outlet_on(0)


def test_device_values(pdu):
    """ scaling of the power module values """
    assert pdu.get_input_voltage() == 23.45
    assert pdu.get_total_current() == 1.5
    assert pdu.get_temperature() == -5
    assert pdu.get_global_status() == 0


def test_channel_values(fake, pdu):
    """ per-channel current, nominal current and error reset """
    assert pdu.get_channel_current(3) == pytest.approx(0.2)
    assert pdu.get_nominal_current(2) == 4
    assert pdu.set_nominal_current(2, 3)
    assert pdu.get_nominal_current(2) == 3
    assert pdu.reset_errors()
    assert fake.writes[-1] == (cap.GLOBAL_ERROR_RESET, 1)


def test_atomic_values(pdu):
    """ generic getter for device and channel items """
    assert pdu.get_atomic_value("model") == "CAPAROC PM MB"
    assert pdu.get_atomic_value("voltage") == 23.45
    assert pdu.get_atomic_value("state1") is False
    assert pdu.get_atomic_value("current2") == pytest.approx(0.1)
    assert pdu.get_atomic_value("nominal6") == 4
    assert pdu.get_atomic_value("state9") is None
    assert pdu.get_atomic_value("bogus") is None


def test_exception_reply(fake, pdu):
    """ a Modbus exception reply is reported as a failed read """
    del fake.registers[cap.TEMPERATURE]
    assert pdu.get_temperature() is None
    assert pdu.is_connected()
