import asyncio
import threading
from unittest.mock import AsyncMock, MagicMock, call

import pytest
from serialx import SerialPortInfo
import zigpy.config

from zigpy_zigate import common, gpio, uart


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
    api = MagicMock()

    async def mock_conn(loop, protocol_factory, url, **kwargs):
        protocol = protocol_factory()
        loop.call_soon(protocol.connection_made, None)
        assert url.startswith("/") is True
        return None, protocol

    monkeypatch.setattr(uart, "create_serial_connection", mock_conn)
    monkeypatch.setattr(common, "async_set_pizigate_running_mode", AsyncMock())
    DEVICE_CONFIG = zigpy.config.SCHEMA_DEVICE({zigpy.config.CONF_DEVICE_PATH: port})

    await uart.connect(DEVICE_CONFIG, api)


@pytest.fixture
def pizigate(monkeypatch):
    """Fake PiZiGate connection, recording the GPIO release."""
    mocks = MagicMock()

    async def mock_conn(loop, protocol_factory, url, **kwargs):
        protocol = protocol_factory()
        transport = MagicMock()
        transport.close.side_effect = lambda: protocol.connection_lost(None)
        protocol.connection_made(transport)
        return transport, protocol

    mocks.connect = AsyncMock(side_effect=mock_conn)
    monkeypatch.setattr(uart, "create_serial_connection", mocks.connect)
    monkeypatch.setattr(gpio, "set_value", mocks.set_value)
    monkeypatch.setattr(gpio, "release", mocks.release)
    monkeypatch.setattr(common.time, "sleep", mocks.sleep)
    return mocks


def device_config(port):
    return zigpy.config.SCHEMA_DEVICE({zigpy.config.CONF_DEVICE_PATH: port})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("port", "releases"), (("/dev/null", 0), ("pizigate:/dev/ttyAMA0", 1))
)
async def test_disconnect_releases_gpio(port, releases, pizigate):
    gateway = await uart.connect(device_config(port), MagicMock())
    assert pizigate.release.call_count == 0

    pizigate.release.side_effect = lambda: (
        gateway._transport is None or pytest.fail("released before the port was closed")
    )
    await gateway.disconnect()
    assert pizigate.release.call_count == releases

    # a second call must not release the lines of a newer connection
    await gateway.disconnect()
    assert pizigate.release.call_count == releases


@pytest.mark.asyncio
async def test_cancelled_disconnect_releases_gpio(pizigate):
    gateway = await uart.connect(device_config("pizigate:/dev/ttyAMA0"), MagicMock())
    gateway._transport.close.side_effect = None  # the port never closes

    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(gateway.disconnect(), 0.05)

    assert pizigate.release.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("port", "releases"), (("/dev/null", 0), ("pizigate:/dev/ttyAMA0", 1))
)
async def test_failed_connect_releases_gpio(port, releases, pizigate):
    pizigate.connect.side_effect = OSError("no such port")

    with pytest.raises(OSError, match="no such port"):
        await uart.connect(device_config(port), MagicMock())

    assert pizigate.release.call_count == releases


@pytest.mark.asyncio
@pytest.mark.parametrize("cancellations", [1, 2])
async def test_cancelled_connect_releases_gpio_after_mode_switch(
    cancellations, pizigate
):
    switching = threading.Event()
    resume = threading.Event()

    def block(_):
        switching.set()
        assert resume.wait(5)

    pizigate.sleep.side_effect = block

    task = asyncio.create_task(
        uart.connect(device_config("pizigate:/dev/ttyAMA0"), MagicMock())
    )
    await asyncio.get_running_loop().run_in_executor(None, switching.wait, 5)

    for _ in range(cancellations):
        task.cancel()
        await asyncio.sleep(0.05)

    assert pizigate.release.call_count == 0
    resume.set()

    with pytest.raises(asyncio.CancelledError):
        await task

    async with asyncio.timeout(5):
        while not pizigate.release.called:
            await asyncio.sleep(0.01)

    # the pins are only released once the mode switch in the other thread is done
    assert pizigate.mock_calls[-1] == call.release()
    assert pizigate.set_value.call_count == 3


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


def test_is_zigatedin(monkeypatch):
    port = "/dev/ttyUSB1"
    device = SerialPortInfo(
        device=port,
        resolved_device=port,
        vid=None,
        pid=None,
        serial_number=None,
        manufacturer="FTDI",
        product="ZiGate",
        bcd_device=None,
        interface_description=None,
        interface_num=None,
    )
    monkeypatch.setattr(common, "list_serial_ports", lambda: [device])
    assert common.is_zigate_din(port) is True


@pytest.mark.parametrize(
    "port",
    ("/dev/ttyUSB1", "/dev/ttyAMA0", "/dev/serial0"),
)
def test_is_not_zigatedin(port, monkeypatch):
    device = SerialPortInfo(
        device=port,
        resolved_device=port,
        vid=None,
        pid=None,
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
    manager = MagicMock()
    monkeypatch.setattr(gpio, "set_value", manager.set_value)
    monkeypatch.setattr(common.time, "sleep", manager.sleep)

    common.set_pizigate_running_mode()
    assert manager.mock_calls == [
        call.set_value(27, True),
        call.sleep(0.5),
        call.set_value(17, False),
        call.sleep(0.5),
        call.set_value(17, True),
        call.sleep(0.5),
    ]

    manager.reset_mock()
    common.set_pizigate_flashing_mode()
    assert manager.mock_calls == [
        call.set_value(27, False),
        call.sleep(0.5),
        call.set_value(17, False),
        call.sleep(0.5),
        call.set_value(17, True),
        call.sleep(0.5),
    ]
