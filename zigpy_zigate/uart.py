from __future__ import annotations

import asyncio
import binascii
import logging
import struct
from typing import Any

import zigpy.config
from zigpy.serial import SerialProtocol, create_serial_connection

from . import common as c

LOGGER = logging.getLogger(__name__)


class Gateway(SerialProtocol):
    START = b"\x01"
    END = b"\x03"

    def __init__(self, api):
        super().__init__()
        self._api = api
        self.uses_pizigate_gpio = False

    def connection_lost(self, exc: Exception | None) -> None:
        """Port was closed expectedly or unexpectedly."""
        super().connection_lost(exc)

        if self._api is not None:
            self._api.connection_lost(exc)

    def close(self):
        super().close()
        self._api = None

    async def disconnect(self):
        # Cleared first: the lines may belong to a newer connection the next time
        release_gpio, self.uses_pizigate_gpio = self.uses_pizigate_gpio, False

        try:
            await super().disconnect()
        finally:
            if release_gpio:
                await asyncio.shield(c.async_release_pizigate_gpio())

    def send(self, cmd, data=b""):
        """Send data, taking care of escaping and framing"""
        LOGGER.debug("Send: 0x%04x %s", cmd, binascii.hexlify(data))
        length = len(data)
        byte_head = struct.pack("!HH", cmd, length)
        checksum = self._checksum(byte_head, data)
        frame = struct.pack(f"!HHB{length}s", cmd, length, checksum, data)
        LOGGER.debug("Frame to send: %s", frame)
        frame = self._escape(frame)
        LOGGER.debug("Frame escaped: %s", frame)
        self._transport.write(self.START + frame + self.END)

    def data_received(self, data):
        """Callback when there is data received from the uart"""
        super().data_received(data)
        endpos = self._buffer.find(self.END)
        while endpos != -1:
            startpos = self._buffer.rfind(self.START, 0, endpos)
            if startpos != -1 and startpos < endpos:
                frame = self._buffer[startpos : endpos + 1]
                frame = self._unescape(frame[1:-1])
                cmd, length, checksum, f_data, lqi = struct.unpack(
                    f"!HHB{len(frame) - 6}sB", frame
                )
                if len(frame) - 5 != length:
                    LOGGER.warning(
                        "Invalid length: %s, data: %s", length, len(frame) - 6
                    )
                    self._buffer = self._buffer[endpos + 1 :]
                    endpos = self._buffer.find(self.END)
                    continue
                if self._checksum(frame[:4], lqi, f_data) != checksum:
                    LOGGER.warning(
                        "Invalid checksum: %s, data: 0x%s",
                        checksum,
                        binascii.hexlify(frame).decode(),
                    )
                    self._buffer = self._buffer[endpos + 1 :]
                    endpos = self._buffer.find(self.END)
                    continue
                LOGGER.debug("Frame received: %s", binascii.hexlify(frame).decode())
                self._api.data_received(cmd, f_data, lqi)
            else:
                LOGGER.warning("Malformed packet received, ignore it")
            self._buffer = self._buffer[endpos + 1 :]
            endpos = self._buffer.find(self.END)

    def _unescape(self, data):
        flip = False
        ret = []
        for b in data:
            if flip:
                flip = False
                ret.append(b ^ 0x10)
            elif b == 0x02:
                flip = True
            else:
                ret.append(b)
        return bytes(ret)

    def _escape(self, data):
        ret = []
        for b in data:
            if b < 0x10:
                ret.extend([0x02, 0x10 ^ b])
            else:
                ret.append(b)
        return bytes(ret)

    def _checksum(self, *args):
        chcksum = 0
        for arg in args:
            if isinstance(arg, int):
                chcksum ^= arg
                continue
            for x in arg:
                chcksum ^= x
        return chcksum


async def _release_gpio_after(mode_switch: asyncio.Future) -> None:
    """Release the GPIO lines once the thread that switches the pins is done."""
    await asyncio.gather(mode_switch, return_exceptions=True)
    await c.async_release_pizigate_gpio()


async def connect(device_config: dict[str, Any], api, loop=None):
    loop = asyncio.get_running_loop()
    port = device_config[zigpy.config.CONF_DEVICE_PATH]
    protocol = Gateway(api)
    mode_switch = None

    try:
        if await c.async_is_pizigate(port):
            LOGGER.debug("PiZiGate detected")
            mode_switch = asyncio.ensure_future(c.async_set_pizigate_running_mode())
            # `wait` doesn't cancel it: the thread that switches the pins can't be stopped
            await asyncio.wait([mode_switch])
            mode_switch.result()
            port = port.replace("pizigate:", "", 1)
        elif await c.async_is_zigate_din(port):
            LOGGER.debug("ZiGate USB DIN detected")
            await c.async_set_zigatedin_running_mode()

        _, protocol = await create_serial_connection(
            loop,
            lambda: protocol,
            url=port,
            baudrate=device_config[zigpy.config.CONF_DEVICE_BAUDRATE],
            flow_control=device_config[zigpy.config.CONF_DEVICE_FLOW_CONTROL],
        )

        await protocol.wait_until_connected()
    except (Exception, asyncio.CancelledError):
        if mode_switch is not None:
            await asyncio.shield(_release_gpio_after(mode_switch))

        raise

    protocol.uses_pizigate_gpio = mode_switch is not None
    return protocol
