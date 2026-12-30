import functools
from operator import xor
import os
import struct
import sys
import termios
import threading
import tty
from unittest.mock import patch

import pytest
from serialx import SerialPortInfo

from zigpy_zigate.tools import flasher

FLASH_SIZE = 0x140
MAC = bytes.fromhex("00158d0001020304")


class FakeBootloader:
    """Bootloader of the ZiGate's JN5168, on a pseudo-terminal."""

    def __init__(self) -> None:
        self.master, slave = os.openpty()
        tty.setraw(slave)
        self.slave = slave
        self.path = os.ttyname(slave)
        self.flash = bytearray(b"\xff" * FLASH_SIZE)
        # The size of the firmware is part of its header
        self.flash[0x20:0x24] = struct.pack(">L", FLASH_SIZE)
        self.requests: list[int] = []
        self.speed = termios.B38400

        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _read(self, length: int) -> bytes:
        data = b""
        while len(data) < length:
            data += os.read(self.master, length - len(data))
        return data

    def _run(self) -> None:
        while True:
            try:
                frame = self._read(self._read(1)[0])
            except OSError:
                return

            # A request at the wrong baudrate is garbage to the bootloader
            if termios.tcgetattr(self.slave)[5] != self.speed:
                continue

            request, data = frame[0], frame[1:-1]
            self.requests.append(request)
            response = b"\x00" + self._handle(request, data)
            message = bytes([len(response) + 2, request + 1]) + response
            os.write(self.master, message + bytes([functools.reduce(xor, message)]))

    def _handle(self, request: int, data: bytes) -> bytes:
        if request == 0x07:
            self.flash = bytearray(b"\xff" * FLASH_SIZE)
        elif request == 0x09:
            (address,) = struct.unpack("<L", data[:4])
            self.flash[address : address + len(data) - 4] = data[4:]
        elif request == 0x0B:
            address, length = struct.unpack("<LH", data)
            return bytes(self.flash[address : address + length])
        elif request == 0x1F:
            return MAC
        elif request == 0x25:
            return b"\xcc\xee"
        elif request == 0x32:
            return struct.pack("!L", flasher.ZIGATE_CHIP_ID)
        elif request == 0x27:
            # The response is still sent at the old baudrate
            self.speed = {26: termios.B38400, 9: termios.B115200}[data[0]]

        return b""

    def close(self) -> None:
        os.close(self.slave)
        self._thread.join(timeout=1)
        os.close(self.master)


@pytest.fixture
def bootloader():
    bootloader = FakeBootloader()
    yield bootloader
    bootloader.close()


def test_flash_write_and_save(bootloader, tmp_path):
    """Test writing a firmware and reading it back."""
    firmware = bytearray(os.urandom(FLASH_SIZE))
    firmware[0x20:0x24] = struct.pack(">L", FLASH_SIZE)
    image = tmp_path / "firmware.bin"
    image.write_bytes(flasher.ZIGATE_BINARY_VERSION + firmware)

    flasher.flash(bootloader.path, write=image)
    assert bootloader.flash == firmware

    backup = tmp_path / "backup.bin"
    flasher.flash(bootloader.path, save=backup)
    assert backup.read_bytes() == image.read_bytes()

    # The port is closed with the baudrate that the bootloader starts with
    assert bootloader.requests[0] == bootloader.requests[-1] == 0x27


def test_read_response_timeout():
    """Test that a missing or incomplete response is no response."""
    master, slave = os.openpty()
    tty.setraw(slave)

    ser = flasher.Serial(os.ttyname(slave), 38400, read_timeout=0.05)
    ser.open()

    assert flasher.read_response(ser) is None

    os.write(master, b"\x03\x28")
    assert flasher.read_response(ser) is None

    os.write(master, b"\x03\x28\x00\x2b")
    assert flasher.read_response(ser).ok

    ser.close()
    os.close(slave)
    os.close(master)


@pytest.mark.parametrize(
    "path", ["/dev/ttyUSB0", "/dev/serial/by-id/usb-FTDI_ZiGate-if00-port0"]
)
def test_main_port(path):
    """Test that a port can be given with either of its names."""
    port = SerialPortInfo(
        device="/dev/serial/by-id/usb-FTDI_ZiGate-if00-port0",
        resolved_device="/dev/ttyUSB0",
        vid=None,
        pid=None,
        serial_number=None,
        manufacturer="FTDI",
        product="ZiGate",
        bcd_device=None,
        interface_description=None,
        interface_num=None,
    )

    with (
        patch.object(flasher, "list_serial_ports", return_value=[port]),
        patch.object(flasher, "upgrade_firmware") as upgrade_firmware,
        patch.object(flasher.c, "set_zigatedin_flashing_mode") as set_flashing_mode,
        patch.object(flasher.c, "set_zigatedin_running_mode") as set_running_mode,
        patch.object(sys, "argv", ["flasher", "-p", path, "--upgrade", "--din"]),
    ):
        flasher.main()

    upgrade_firmware.assert_called_once_with(path)
    set_flashing_mode.assert_called_once_with(path)
    set_running_mode.assert_called_once_with(path)


@pytest.mark.parametrize(
    ("option", "helper"),
    [
        ("--din", "set_zigatedin_running_mode"),
        ("--gpio", "set_pizigate_running_mode"),
    ],
)
@pytest.mark.parametrize("action", [["--upgrade"], ["--save", "backup.bin"]])
def test_running_mode_after_failure(option, helper, action):
    """Test that the ZiGate is put back into running mode if the port can't be opened."""
    path = "/dev/ttyUSB0"
    port = SerialPortInfo(path, path, *[None] * 8)

    with (
        patch.object(flasher, "list_serial_ports", return_value=[port]),
        patch.object(flasher, "open_port", side_effect=PermissionError),
        patch.object(flasher.c, "set_zigatedin_flashing_mode"),
        patch.object(flasher.c, "set_pizigate_flashing_mode"),
        patch.object(flasher.c, helper) as set_running_mode,
        patch.object(sys, "argv", ["flasher", "-p", path, option, *action]),
        pytest.raises(SystemExit),
    ):
        flasher.main()

    assert set_running_mode.call_count == 1


def test_upgrade_without_backup():
    """Test that no firmware is written if the port can't be opened for the backup."""
    with (
        patch.object(flasher, "open_port", side_effect=PermissionError) as open_port,
        patch.object(flasher, "download_latest") as download_latest,
        pytest.raises(SystemExit),
    ):
        flasher.upgrade_firmware("/dev/ttyUSB0")

    assert open_port.call_count == 1
    assert download_latest.call_count == 0
