import dataclasses
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, call

import gpiozero
import pytest
from serialx import SerialException, SerialPortInfo
import usb.core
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


@pytest.fixture
def usb_devices(tmp_path, monkeypatch):
    """Two adapters with the USB ID of the ZiGate DIN, at /dev/null and /dev/zero."""
    devices = [
        SimpleNamespace(
            idVendor=0x0403, idProduct=0x6001, bus=1, address=4, ctrl_transfer=Mock()
        ),
        SimpleNamespace(
            idVendor=0x0403, idProduct=0x6001, bus=1, address=7, ctrl_transfer=Mock()
        ),
    ]

    for index, port in enumerate(("/dev/null", "/dev/zero")):
        device = devices[index]
        usb_device = tmp_path / f"devices/usb1/1-{index}"
        serial_port = usb_device / f"1-{index}:1.0/ttyUSB{index}"
        serial_port.mkdir(parents=True)
        (usb_device / "busnum").write_text(f"{device.bus}\n")
        (usb_device / "devnum").write_text(f"{device.address}\n")

        number = os.stat(port).st_rdev
        tty = tmp_path / f"dev/char/{os.major(number)}:{os.minor(number)}"
        tty.mkdir(parents=True)
        (tty / "device").symlink_to(serial_port)

    def find(**match):
        for device in devices:
            if all(getattr(device, key) == value for key, value in match.items()):
                return device
        return None

    monkeypatch.setattr(common, "SYSFS_CHAR", tmp_path / "dev/char")
    monkeypatch.setattr(common.sys, "platform", "linux")
    monkeypatch.setattr(common.time, "sleep", Mock())
    monkeypatch.setattr(usb.core, "find", find)
    return devices


@pytest.mark.parametrize(
    "set_mode", (common.set_zigatedin_running_mode, common.set_zigatedin_flashing_mode)
)
def test_set_zigatedin_mode(set_mode, usb_devices, tmp_path):
    """Test that only the mode of the ZiGate DIN at the port is changed."""
    link = tmp_path / "usb-FTDI_ZiGate-if00-port0"
    link.symlink_to("/dev/zero")

    for port in ("/dev/zero", str(link)):
        usb_devices[1].ctrl_transfer.reset_mock()
        set_mode(port)
        assert usb_devices[0].ctrl_transfer.call_count == 0
        assert usb_devices[1].ctrl_transfer.call_count > 0


def test_find_zigatedin_other_port(usb_devices):
    """Test ports that don't belong to a ZiGate DIN."""
    usb_devices[1].idProduct = 0x6015
    for port in ("/dev/zero", "/dev/full", "/dev/missing"):
        with pytest.raises(RuntimeError, match=port):
            common.find_zigatedin(port)


def test_find_zigatedin_without_sysfs(usb_devices, monkeypatch):
    """Test that only the USB ID is compared where there is no sysfs."""
    monkeypatch.setattr(common.sys, "platform", "darwin")
    assert common.find_zigatedin("/dev/cu.usbserial-1") is usb_devices[0]


async def test_connect_zigatedin(monkeypatch):
    """Test that the port is passed on to change the mode of the ZiGate DIN."""
    set_running_mode = AsyncMock()

    async def mock_conn(loop, protocol_factory, url, **kwargs):
        protocol = protocol_factory()
        loop.call_soon(protocol.connection_made, None)
        return None, protocol

    monkeypatch.setattr(uart, "create_serial_connection", mock_conn)
    monkeypatch.setattr(common, "async_is_zigate_din", AsyncMock(return_value=True))
    monkeypatch.setattr(common, "async_set_zigatedin_running_mode", set_running_mode)

    port = "/dev/ttyUSB1"
    config = zigpy.config.SCHEMA_DEVICE({zigpy.config.CONF_DEVICE_PATH: port})
    await uart.connect(config, MagicMock())
    assert set_running_mode.mock_calls == [call(port)]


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
