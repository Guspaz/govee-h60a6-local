"""Wi-Fi "Main Center off" for the H60A6 via DreamView streaming.

H60A6 firmware ignores `ptReal` segment frames over Wi-Fi LAN, but it accepts
DreamView ("razer") streaming frames of 12 zones: zones 0-10 drive the ambient
ring's RGB LEDs and zone 11 drives the main center panel.

Verified on hardware: streaming a black frame on top of a native `colorwc`
Kelvin white blanks the main panel (including its WW/CW LEDs) while the ring's
WW/CW LEDs keep shining, and `brightness` still dims the ring. A Kelvin
`colorwc` repaints the panel until the next frame. An RGB `colorwc` is blanked by
the frame too, so in RGB mode the ring color is streamed in the ring zones.
Disabling the stream does not repaint the panel; a native `colorwc` does.

Zone layout follows https://github.com/raulpetruta/ha-govee-ring.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant

from .protocol import GoveeState

if TYPE_CHECKING:
    from .transport import GoveeH60A6Client

_LOGGER = logging.getLogger(__name__)

STREAM_RING_ZONES = 11
STREAM_KEEPALIVE_S = 25.0


def build_panel_off_zone_colors(state: GoveeState) -> list[tuple[int, int, int]]:
    """Frame that blanks the main panel while leaving the ring showing the whole-light color.

    In Kelvin mode the ring zones stay black so the ring's native WW/CW LEDs are
    used; in RGB mode the ring zones carry the RGB color (global brightness still
    applies on top).
    """
    ring = (0, 0, 0) if state.color_temp_kelvin > 0 else state.rgb
    return [ring] * STREAM_RING_ZONES + [(0, 0, 0)]


class GoveeZoneStreamer:
    """Owns the DreamView stream used to keep the main panel dark over Wi-Fi."""

    def __init__(
        self, hass: HomeAssistant, client: GoveeH60A6Client, state: GoveeState
    ) -> None:
        self.hass = hass
        self.client = client
        self.state = state
        self.active = False
        # The light stays in stream mode (ignoring some colorwc right after power-on)
        # until told otherwise, even after frames stop; tracked separately from `active`.
        self.device_streaming = False
        # False until the first devStatus poll, so a restart can resume a dark panel
        self.polled = False
        # Held by callers around stream start/stop sequences so concurrent service
        # calls or polls cannot interleave them or orphan keepalive tasks.
        self.lock = asyncio.Lock()
        self._keepalive_task: asyncio.Task[None] | None = None

    async def async_push(self) -> None:
        """Send the panel-off frame, entering streaming mode first if needed."""
        if not self.active:
            await self.client.async_set_razer_mode(True)
            self.active = True
            self.device_streaming = True
            self._start_keepalive()
        # Sent twice: a lost frame would leave the panel lit until the next keepalive
        await self._async_send_frame()
        await self._async_send_frame()

    async def async_stop(self, *, send_disable: bool = True) -> None:
        """Stop keepalives and leave streaming mode (the panel stays dark until a `colorwc`)."""
        if self._keepalive_task is not None and not self._keepalive_task.done():
            self._keepalive_task.cancel()
            try:
                await self._keepalive_task
            except asyncio.CancelledError:
                pass
        self._keepalive_task = None
        self.active = False
        if send_disable and self.device_streaming:
            try:
                await self.client.async_set_razer_mode(False)
            except Exception as err:
                _LOGGER.debug("Failed to disable H60A6 zone stream: %s", err)
            else:
                self.device_streaming = False

    async def _async_send_frame(self) -> None:
        await self.client.async_send_razer_colors(
            build_panel_off_zone_colors(self.state), gradient=False
        )

    def _start_keepalive(self) -> None:
        if self._keepalive_task is not None and not self._keepalive_task.done():
            self._keepalive_task.cancel()
        create = getattr(self.hass, "async_create_background_task", None)
        if create is not None:
            self._keepalive_task = create(self._async_keepalive(), "govee_h60a6_zone_stream")
        else:
            self._keepalive_task = self.hass.async_create_task(self._async_keepalive())

    async def _async_keepalive(self) -> None:
        while True:
            await asyncio.sleep(STREAM_KEEPALIVE_S)
            try:
                await self._async_send_frame()
            except Exception as err:
                _LOGGER.debug("H60A6 zone stream keepalive failed (will retry): %s", err)
