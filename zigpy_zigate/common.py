import asyncio
import logging
import os
from pathlib import Path
import re
import sys
import time

from gpiozero import OutputDevice
from serialx import SerialException, list_serial_ports

LOGGER = logging.getLogger(__name__)

SYSFS_CHAR = Path("/sys/dev/char")

GPIO_PIN0 = 17
GPIO_PIN2 = 27


class UnclosableOutputDevice(OutputDevice):
    """
    `OutputDevice` that never closes its pins. Allows for the last-written pin state to
    be retained even after the `OutputDevice` is garbage collected.
    """

    def __init__(
        self, pin=None, *, active_high=True, initial_value=False, pin_factory=None
    ):
        super().__init__(
            pin,
            active_high=active_high,
            initial_value=initial_value,
            pin_factory=pin_factory,
        )
        self._pin.close = lambda *args, **kwargs: None
        self.pin_factory.close = lambda *args, **kwargs: None


def discover_port():
    """discover zigate port"""
    ports = list_serial_ports()
    devices = [p for p in ports if p.product and "ZiGate" in p.product]
    if devices:
        port = devices[0].device
        LOGGER.info("ZiGate found at %s", port)
    else:
        # PL2303 and CP2102, the USB to serial converters of the ZiGate USB-TTL
        devices = [
            p
            for p in ports
            if (p.vid, p.pid) == (0x067B, 0x2303) or "CP2102" in (p.product or "")
        ]
        if devices:
            port = devices[0].device
            LOGGER.info("ZiGate probably found at %s", port)
        else:
            LOGGER.error("Unable to find ZiGate using auto mode")
            raise SerialException("Unable to find Zigate using auto mode")
    return port


def is_pizigate(port):
    """detect pizigate"""
    # Suppose pizigate on /dev/ttyAMAx or /dev/serialx
    if port.startswith("pizigate:"):
        return True
    port = os.path.realpath(port)
    return re.match(r"/dev/(tty(S|AMA)|serial)\d+", port) is not None


def is_zigate_din(port):
    """detect zigate din"""
    port = os.path.realpath(port)
    if re.match(r"/dev/ttyUSB\d+", port):
        for device in list_serial_ports():
            if device.resolved_device == port:
                # The ZiGate+ has the same names, but another USB ID (0403:6015)
                return (
                    (device.vid, device.pid) == (0x0403, 0x6001)
                    and device.product == "ZiGate"
                    and device.manufacturer == "FTDI"
                )
    return False


def is_zigate_wifi(port):
    """detect zigate din"""
    return port.startswith("socket://")


def set_pizigate_running_mode():
    LOGGER.info("Put PiZiGate in running mode")

    gpio0 = UnclosableOutputDevice(pin=GPIO_PIN0, initial_value=None)
    gpio2 = UnclosableOutputDevice(pin=GPIO_PIN2, initial_value=None)

    gpio2.on()
    time.sleep(0.5)

    gpio0.off()
    time.sleep(0.5)

    gpio0.on()
    time.sleep(0.5)


def set_pizigate_flashing_mode():
    LOGGER.info("Put PiZiGate in flashing mode")

    gpio0 = UnclosableOutputDevice(pin=GPIO_PIN0, initial_value=None)
    gpio2 = UnclosableOutputDevice(pin=GPIO_PIN2, initial_value=None)

    gpio2.off()
    time.sleep(0.5)

    gpio0.off()
    time.sleep(0.5)

    gpio0.on()
    time.sleep(0.5)


def ftdi_set_bitmode(dev, bitmask):
    """
    Set mode for ZiGate DIN module
    """
    import usb

    BITMODE_CBUS = 0x20
    SIO_SET_BITMODE_REQUEST = 0x0B
    bmRequestType = usb.util.build_request_type(
        usb.util.CTRL_OUT, usb.util.CTRL_TYPE_VENDOR, usb.util.CTRL_RECIPIENT_DEVICE
    )
    wValue = bitmask | (BITMODE_CBUS << BITMODE_CBUS)
    dev.ctrl_transfer(bmRequestType, SIO_SET_BITMODE_REQUEST, wValue)


def find_zigatedin(port):
    """Find the USB device of the ZiGate DIN at a serial port"""
    import usb

    match = {"idVendor": 0x0403, "idProduct": 0x6001}
    if sys.platform == "linux":
        # Other FTDI adapters have the same USB ID, so look for the one of the port. Its
        # name can be a different one in a container, the device number can't.
        try:
            number = os.stat(port).st_rdev
            tty = SYSFS_CHAR / f"{os.major(number)}:{os.minor(number)}"
            usb_device = tty / "device/../.."
            match["bus"] = int((usb_device / "busnum").read_text())
            match["address"] = int((usb_device / "devnum").read_text())
        except OSError:
            raise RuntimeError(f"ZiGate DIN not found at {port}.") from None

    dev = usb.core.find(**match)
    if not dev:
        raise RuntimeError(f"ZiGate DIN not found at {port}.")
    return dev


def set_zigatedin_running_mode(port):
    dev = find_zigatedin(port)

    LOGGER.info("Put ZiGate DIN in running mode")
    ftdi_set_bitmode(dev, 0xC8)
    time.sleep(0.5)
    ftdi_set_bitmode(dev, 0xCC)
    time.sleep(0.5)


def set_zigatedin_flashing_mode(port):
    dev = find_zigatedin(port)

    LOGGER.info("Put ZiGate DIN in flashing mode")
    ftdi_set_bitmode(dev, 0x00)
    time.sleep(0.5)
    ftdi_set_bitmode(dev, 0xCC)
    time.sleep(0.5)
    ftdi_set_bitmode(dev, 0xC0)
    time.sleep(0.5)
    ftdi_set_bitmode(dev, 0xC4)
    time.sleep(0.5)
    ftdi_set_bitmode(dev, 0xCC)
    time.sleep(0.5)


def async_run_in_executor(function):
    """Decorator to make a sync function async."""

    async def replacement(*args):
        return await asyncio.get_running_loop().run_in_executor(None, function, *args)

    replacement._sync_func = function

    return replacement


# Create async version of all of the above functions
async_set_pizigate_running_mode = async_run_in_executor(set_pizigate_running_mode)
async_set_pizigate_flashing_mode = async_run_in_executor(set_pizigate_flashing_mode)
async_set_zigatedin_running_mode = async_run_in_executor(set_zigatedin_running_mode)
async_set_zigatedin_flashing_mode = async_run_in_executor(set_zigatedin_flashing_mode)
async_is_pizigate = async_run_in_executor(is_pizigate)
async_is_zigate_din = async_run_in_executor(is_zigate_din)
