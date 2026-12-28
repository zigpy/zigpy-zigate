import dataclasses
from unittest.mock import AsyncMock, MagicMock, call

import gpiozero
import pytest
from serialx import SerialException, SerialPortInfo
import zigpy.config

from zigpy_zigate import common, uart


@pytest.fixture
def gw():
    gw = uart.Gateway(MagicMock())
    gw._transport = MagicMock()
    return gw


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "port",
    ("/dev/null", "pizigate:/dev/ttyAMA0"),
)
async def test_connect(port, monkeypatch):
    monkeypatch.setattr(gpiozero.Device, "_default_pin_factory", MagicMock())

    api = MagicMock()

    async def mock_conn(loop, protocol_factory, url, **kwargs):
        protocol = protocol_factory()
        loop.call_soon(protocol.connection_made, None)
        assert url.startswith("/") is True
        return None, protocol

    monkeypatch.setattr(uart, "create_serial_connection", mock_conn)
    monkeypatch.setattr(common, "set_pizigate_running_mode", AsyncMock())
    DEVICE_CONFIG = zigpy.config.SCHEMA_DEVICE({zigpy.config.CONF_DEVICE_PATH: port})

    await uart.connect(DEVICE_CONFIG, api)


def test_send(gw):
    frame = b"\x01\x02\x150\x02\x10\x02\x114\x02\x10\x03"
    data = b"\x00"
    gw.send(0x0530, data)
    assert gw._transport.write.call_count == 1
    assert gw._transport.write.call_args[0][0] == frame


def test_close(gw):
    gw.close()
    assert gw._transport.close.call_count == 1


def test_connection_lost(gw):
    exc = RuntimeError()
    gw.connection_lost(exc)
    assert gw._api.connection_lost.mock_calls == [call(exc)]


def test_data_received_chunk_frame(gw):
    data = b"\x01\x80\x10\x02\x10\x02\x15\xaa\x02\x10\x02\x1f?\xf0\xff\x03"
    gw.data_received(data[:-4])
    assert gw._api.data_received.call_count == 0
    gw.data_received(data[-4:])
    assert gw._api.data_received.call_count == 1
    assert gw._api.data_received.call_args[0] == (0x8010, b"\x00\x0f?\xf0", 255)


def test_data_received_full_frame(gw):
    data = b"\x01\x80\x10\x02\x10\x02\x15\xaa\x02\x10\x02\x1f?\xf0\xff\x03"
    gw.data_received(data)
    assert gw._api.data_received.call_count == 1
    assert gw._api.data_received.call_args[0] == (0x8010, b"\x00\x0f?\xf0", 255)


def test_data_received_incomplete_frame(gw):
    data = b"~\x00\x00"
    gw.data_received(data)
    assert gw._api.data_received.call_count == 0


def test_data_received_runt_frame(gw):
    data = b"\x02\x44\xc0"
    gw.data_received(data)
    assert gw._api.data_received.call_count == 0


def test_data_received_extra(gw):
    data = b"\x01\x80\x10\x02\x10\x02\x15\xaa\x02\x10\x02\x1f?\xf0\xff\x03\x00"
    gw.data_received(data)
    assert gw._api.data_received.call_count == 1
    assert gw._api.data_received.call_args[0] == (0x8010, b"\x00\x0f?\xf0", 255)
    assert gw._buffer == b"\x00"


def test_data_received_wrong_checksum(gw):
    data = b"\x01\x80\x10\x02\x10\x02\x15\xab\x02\x10\x02\x1f?\xf0\xff\x03"
    gw.data_received(data)
    assert gw._api.data_received.call_count == 0


def test_unescape(gw):
    data = b"\x80\x10\x02\x10\x02\x15\xaa\x02\x10\x02\x1f?\xf0\xff"
    data_unescaped = b"\x80\x10\x00\x05\xaa\x00\x0f?\xf0\xff"
    r = gw._unescape(data)
    assert r == data_unescaped


def test_escape(gw):
    data = b"\x80\x10\x00\x05\xaa\x00\x0f?\xf0\xff"
    data_escaped = b"\x80\x10\x02\x10\x02\x15\xaa\x02\x10\x02\x1f?\xf0\xff"
    r = gw._escape(data)
    assert r == data_escaped


def test_checksum(gw):
    data = b"\x00\x0f?\xf0"
    checksum = 0xAA
    r = gw._checksum(b"\x80\x10", 5, 0xFF, data)
    assert r == checksum


@pytest.mark.parametrize(
    "port",
    ("/dev/ttyAMA0", "/dev/serial0", "pizigate:/dev/ttyAMA0"),
)
def test_is_pizigate(port):
    r = common.is_pizigate(port)
    assert r is True


def test_is_not_pizigate():
    port = "/dev/ttyUSB1"
    r = common.is_pizigate(port)
    assert r is False


@pytest.mark.parametrize(
    ("vid", "pid", "product"),
    (
        (0x0403, 0x6001, "ZiGate"),
        (0x067B, 0x2303, "USB-Serial Controller"),
        (0x10C4, 0xEA60, "CP2102 USB to UART Bridge Controller"),
    ),
)
def test_discover_port(vid, pid, product, monkeypatch):
    other = SerialPortInfo(
        device="/dev/ttyUSB0",
        resolved_device="/dev/ttyUSB0",
        vid=0x1A86,
        pid=0x7523,
        serial_number=None,
        manufacturer=None,
        product=None,
        bcd_device=None,
        interface_description=None,
        interface_num=None,
    )
    zigate = dataclasses.replace(
        other, device="/dev/ttyUSB1", vid=vid, pid=pid, product=product
    )
    monkeypatch.setattr(common, "list_serial_ports", lambda: [other, zigate])
    assert common.discover_port() == "/dev/ttyUSB1"

    monkeypatch.setattr(common, "list_serial_ports", lambda: [other])
    with pytest.raises(SerialException):
        common.discover_port()


def test_is_zigatedin(monkeypatch):
    port = "/dev/ttyUSB1"
    device = SerialPortInfo(
        device="/dev/serial/by-id/usb-FTDI_ZiGate-if00-port0",
        resolved_device=port,
        vid=0x0403,
        pid=0x6001,
        serial_number=None,
        manufacturer="FTDI",
        product="ZiGate",
        bcd_device=None,
        interface_description=None,
        interface_num=None,
    )
    monkeypatch.setattr(common, "list_serial_ports", lambda: [device])
    assert common.is_zigate_din(port) is True


def test_zigate_plus_is_not_zigatedin(monkeypatch):
    """Test the ZiGate+, which has the names of a ZiGate DIN."""
    port = "/dev/ttyUSB1"
    device = SerialPortInfo(
        device="/dev/serial/by-id/usb-FTDI_ZiGate_ZIGATE+-if00-port0",
        resolved_device=port,
        vid=0x0403,
        pid=0x6015,
        serial_number="ZIGATE+",
        manufacturer="FTDI",
        product="ZiGate",
        bcd_device=0x1000,
        interface_description="ZiGate",
        interface_num=0,
    )
    monkeypatch.setattr(common, "list_serial_ports", lambda: [device])
    assert common.is_zigate_din(port) is False


@pytest.mark.parametrize(
    "port",
    ("/dev/ttyUSB1", "/dev/ttyAMA0", "/dev/serial0"),
)
def test_is_not_zigatedin(port, monkeypatch):
    device = SerialPortInfo(
        device=port,
        resolved_device=port,
        vid=0x0403,
        pid=0x6001,
        serial_number=None,
        manufacturer="FTDI",
        product="Other",
        bcd_device=None,
        interface_description=None,
        interface_num=None,
    )
    monkeypatch.setattr(common, "list_serial_ports", lambda: [device])
    assert common.is_zigate_din(port) is False


def test_is_zigate_wifi():
    port = "socket://192.168.1.10:9999"
    r = common.is_zigate_wifi(port)
    assert r is True


def test_is_not_zigate_wifi():
    port = "/dev/ttyUSB1"
    r = common.is_zigate_wifi(port)
    assert r is False


def test_startup_gpio_toggling(monkeypatch):
    monkeypatch.setattr(gpiozero.Device, "_default_pin_factory", MagicMock())

    common.set_pizigate_running_mode()
    common.set_pizigate_flashing_mode()
