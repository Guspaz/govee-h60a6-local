"""Integration tests for UDP LAN hub, BLE fallback, coordinator, and HA entities."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
import importlib.util
import json
from pathlib import Path
import socket
import sys
import types
from typing import Any
import unittest
import unittest.mock

ROOT = Path(__file__).resolve().parent.parent
COMP_DIR = ROOT / "custom_components" / "govee_h60a6_local"


def _free_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class MockGoveeDeviceProtocol(asyncio.DatagramProtocol):
    """Emulates a real Govee H60A6 responding to UDP LAN commands on localhost."""

    def __init__(self, reply_port: int) -> None:
        self.reply_port = reply_port
        self.transport: asyncio.DatagramTransport | None = None
        self.on_off = 0
        self.brightness = 80
        self.color = {"r": 255, "g": 255, "b": 255}
        self.kelvin = 4000
        self.received_commands: list[dict[str, Any]] = []
        self.drop_packets = False
        # Commands named here are received but ignored once each, like a flaky light
        self.ignore_cmds: list[str] = []
        # While a stream frame is in effect, devStatus reports its first zone, not colorwc
        self.frame_color: dict[str, int] | None = None
        self.reply_delay = 0.0

    @property
    def panel_lit(self) -> bool:
        return bool(self.on_off) and self.frame_color is None

    def _status_reply(self) -> bytes:
        streamed = self.frame_color is not None
        return json.dumps(
            {
                "msg": {
                    "cmd": "devStatus",
                    "data": {
                        "onOff": self.on_off,
                        "brightness": self.brightness,
                        "color": self.frame_color if streamed else self.color,
                        "colorTemInKelvin": 0 if streamed else self.kelvin,
                    },
                }
            }
        ).encode("utf-8")

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if self.drop_packets or self.transport is None:
            return
        msg = json.loads(data.decode("utf-8"))["msg"]
        self.received_commands.append(msg)
        cmd = msg["cmd"]
        payload = msg.get("data", {})
        if cmd in self.ignore_cmds:
            self.ignore_cmds.remove(cmd)
            return

        if cmd == "turn":
            self.on_off = int(payload["value"])
        elif cmd == "brightness":
            self.brightness = int(payload["value"])
        elif cmd == "colorwc":
            self.color = dict(payload["color"])
            self.kelvin = int(payload.get("colorTemInKelvin", 0))
            self.frame_color = None
        elif cmd == "razer":
            frame = base64.b64decode(payload["pt"])
            if frame[3] == 0xB0:
                self.frame_color = {"r": frame[6], "g": frame[7], "b": frame[8]}
        elif cmd == "devStatus":
            asyncio.get_running_loop().call_later(
                self.reply_delay,
                self.transport.sendto,
                self._status_reply(),
                (addr[0], self.reply_port),
            )
        elif cmd == "scan":
            reply = json.dumps(
                {
                    "msg": {
                        "cmd": "scan",
                        "data": {
                            "ip": "127.0.0.1",
                            "device": "AA:BB:CC:DD:EE:FF:00:11",
                            "sku": "H60A6",
                            "bleVersionHard": "3.01.01",
                            "bleVersionSoft": "1.03.01",
                            "wifiVersionHard": "1.00.10",
                            "wifiVersionSoft": "1.00.45",
                        },
                    }
                }
            ).encode("utf-8")
            self.transport.sendto(reply, (addr[0], self.reply_port))


def _last_razer_zones(device: MockGoveeDeviceProtocol) -> list[tuple[int, int, int]]:
    """Decode the zone colors of the most recent DreamView `0xB0` frame sent to the mock."""
    import base64

    for msg in reversed(device.received_commands):
        if msg["cmd"] != "razer":
            continue
        frame = base64.b64decode(msg["data"]["pt"])
        if frame[3] != 0xB0:
            continue
        count = frame[5]
        return [tuple(frame[6 + 3 * i : 9 + 3 * i]) for i in range(count)]  # type: ignore[misc]
    raise AssertionError("no DreamView color frame was sent")


class FakeBleClient:
    """In-memory fake BleakClient recording 20-byte writes."""

    def __init__(self) -> None:
        self.is_connected = False
        self.written: list[tuple[str, bytes]] = []

    async def connect(self) -> None:
        self.is_connected = True

    async def disconnect(self) -> None:
        self.is_connected = False

    async def start_notify(self, _uuid: str, _cb: Any) -> None:
        return None

    async def write_gatt_char(self, uuid: str, data: bytes, response: bool = False) -> None:
        self.written.append((uuid, bytes(data)))


def _install_ha_stubs() -> None:
    """Install lightweight Home Assistant stubs so HA entity modules can be tested directly."""
    if "homeassistant" in sys.modules:
        return

    def _make_mod(name: str) -> types.ModuleType:
        mod = types.ModuleType(name)
        sys.modules[name] = mod
        return mod

    ha = _make_mod("homeassistant")
    _make_mod("homeassistant.config_entries")
    _make_mod("homeassistant.const")
    _make_mod("homeassistant.core")
    _make_mod("homeassistant.exceptions")
    _make_mod("homeassistant.helpers")
    _make_mod("homeassistant.helpers.config_validation")
    _make_mod("homeassistant.helpers.device_registry")
    _make_mod("homeassistant.helpers.entity_platform")
    _make_mod("homeassistant.helpers.restore_state")
    _make_mod("homeassistant.helpers.update_coordinator")
    _make_mod("homeassistant.components")
    _make_mod("homeassistant.components.light")
    _make_mod("homeassistant.components.sensor")
    _make_mod("homeassistant.components.button")
    _make_mod("homeassistant.data_entry_flow")

    # Minimal voluptuous stub if not installed
    if "voluptuous" not in sys.modules:
        vol = _make_mod("voluptuous")
        vol.Schema = lambda x: x
        vol.Optional = lambda k, default=None: k
        vol.Required = lambda k, default=None: k
        vol.All = lambda *a: a
        vol.Coerce = lambda t: t
        vol.Range = lambda **kw: kw
        vol.In = lambda x: x
        vol.ExactSequence = lambda x: x

    # homeassistant.const
    const_mod = sys.modules["homeassistant.const"]
    const_mod.CONF_NAME = "name"

    class Platform:
        LIGHT = "light"
        SENSOR = "sensor"
        BUTTON = "button"

    class EntityCategory:
        DIAGNOSTIC = "diagnostic"

    const_mod.Platform = Platform
    const_mod.EntityCategory = EntityCategory

    # homeassistant.config_entries
    ce_mod = sys.modules["homeassistant.config_entries"]

    @dataclass
    class ConfigEntry:
        entry_id: str
        data: dict[str, Any]
        options: dict[str, Any] = field(default_factory=dict)
        unique_id: str | None = None

    ce_mod.ConfigEntry = ConfigEntry
    ce_mod.ConfigFlow = type("ConfigFlow", (), {})
    ce_mod.OptionsFlow = type("OptionsFlow", (), {})

    # homeassistant.core
    core_mod = sys.modules["homeassistant.core"]

    class HomeAssistant:
        def __init__(self) -> None:
            self.data: dict[str, Any] = {}

        def async_create_task(self, coro: Any) -> asyncio.Task[Any]:
            return asyncio.create_task(coro)

    core_mod.HomeAssistant = HomeAssistant
    core_mod.ServiceCall = type("ServiceCall", (), {})
    core_mod.callback = lambda fn: fn

    # homeassistant.exceptions
    exc_mod = sys.modules["homeassistant.exceptions"]
    exc_mod.HomeAssistantError = type("HomeAssistantError", (Exception,), {})

    # homeassistant.helpers
    cv_mod = sys.modules["homeassistant.helpers.config_validation"]
    cv_mod.string = str
    cv_mod.boolean = bool
    cv_mod.ensure_list = lambda x: x if isinstance(x, list) else [x]

    dr_mod = sys.modules["homeassistant.helpers.device_registry"]
    dr_mod.DeviceInfo = dict

    ep_mod = sys.modules["homeassistant.helpers.entity_platform"]
    ep_mod.AddEntitiesCallback = Any

    uc_mod = sys.modules["homeassistant.helpers.update_coordinator"]
    uc_mod.UpdateFailed = type("UpdateFailed", (Exception,), {})

    class DataUpdateCoordinator:
        def __class_getitem__(cls, _item: Any) -> Any:
            return cls

        def __init__(self, hass: Any, logger: Any, *, name: str, update_interval: Any) -> None:
            self.hass = hass
            self.logger = logger
            self.name = name
            self.update_interval = update_interval
            self.data: Any = None

        async def async_request_refresh(self) -> None:
            self.data = await self._async_update_data()

        async def async_refresh(self) -> None:
            try:
                self.data = await self._async_update_data()
            except uc_mod.UpdateFailed:
                pass

        def async_set_updated_data(self, data: Any) -> None:
            self.data = data

    class CoordinatorEntity:
        def __class_getitem__(cls, _item: Any) -> Any:
            return cls

        def __init__(self, coordinator: Any) -> None:
            self.coordinator = coordinator

    uc_mod.DataUpdateCoordinator = DataUpdateCoordinator
    uc_mod.CoordinatorEntity = CoordinatorEntity

    rs_mod = sys.modules["homeassistant.helpers.restore_state"]

    class RestoreEntity:
        async def async_added_to_hass(self) -> None:
            return None

        async def async_get_last_state(self) -> Any:
            return None

    rs_mod.RestoreEntity = RestoreEntity

    # light, sensor, button
    light_mod = sys.modules["homeassistant.components.light"]
    light_mod.ATTR_BRIGHTNESS = "brightness"
    light_mod.ATTR_COLOR_TEMP_KELVIN = "color_temp_kelvin"
    light_mod.ATTR_EFFECT = "effect"
    light_mod.ATTR_RGB_COLOR = "rgb_color"
    light_mod.ATTR_TRANSITION = "transition"

    class ColorMode:
        RGB = "rgb"
        COLOR_TEMP = "color_temp"

    class LightEntityFeature:
        EFFECT = 4
        TRANSITION = 32

    light_mod.ColorMode = ColorMode
    light_mod.LightEntityFeature = LightEntityFeature
    light_mod.LightEntity = type("LightEntity", (), {})

    sys.modules["homeassistant.components.sensor"].SensorEntity = type("SensorEntity", (), {})
    sys.modules["homeassistant.components.button"].ButtonEntity = type("ButtonEntity", (), {})
    sys.modules["homeassistant.data_entry_flow"].FlowResult = dict
    ha.config_entries = ce_mod


class TestTransportAndEntities(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        _install_ha_stubs()
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))

        self.listen_port = _free_udp_port()
        self.cmd_port = _free_udp_port()
        self.disc_port = _free_udp_port()

        loop = asyncio.get_running_loop()
        self.mock_device = MockGoveeDeviceProtocol(reply_port=self.listen_port)
        self.dev_transport, _ = await loop.create_datagram_endpoint(
            lambda: self.mock_device,
            local_addr=("127.0.0.1", self.cmd_port),
        )
        self.disc_transport, _ = await loop.create_datagram_endpoint(
            lambda: self.mock_device,
            local_addr=("127.0.0.1", self.disc_port),
        )

        from custom_components.govee_h60a6_local.transport import GoveeLanHub

        self.hub = GoveeLanHub(
            listen_port=self.listen_port,
            command_port=self.cmd_port,
            discovery_port=self.disc_port,
            bind_host="127.0.0.1",
        )
        await self.hub.async_start()

        from custom_components.govee_h60a6_local import coordinator as coordinator_mod

        # Check commands almost immediately, so the checks also run in every other test
        delay_patch = unittest.mock.patch.object(coordinator_mod, "CHECK_DELAY_S", 0.01)
        delay_patch.start()
        self.addCleanup(delay_patch.stop)

    async def asyncTearDown(self) -> None:
        await self.hub.async_stop(force=True)
        self.dev_transport.close()
        self.disc_transport.close()

    async def test_wifi_preferred_full_lifecycle_and_ble_fallback(self) -> None:
        from custom_components.govee_h60a6_local.const import TRANSPORT_WIFI_PREFERRED
        from custom_components.govee_h60a6_local.transport import (
            GoveeBleTransport,
            GoveeH60A6Client,
        )

        fake_ble = FakeBleClient()
        ble_transport = GoveeBleTransport(
            "AA:BB:CC:DD:EE:FF",
            idle_timeout=0,
            client_factory=lambda: fake_ble,
        )
        client = GoveeH60A6Client(
            host="127.0.0.1",
            hub=self.hub,
            ble_transport=ble_transport,
            transport_mode=TRANSPORT_WIFI_PREFERRED,
            command_delay_ms=0,
            lan_timeout=0.3,
        )

        # 1. Discovery over localhost unicast
        found = await self.hub.async_discover(timeout=0.2, unicast_host="127.0.0.1")
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].sku, "H60A6")

        # 2. Commands go over Wi-Fi LAN while healthy
        self.assertEqual(await client.async_turn(True), "wifi")
        self.assertEqual(await client.async_set_rgb(10, 200, 255), "wifi")
        self.assertEqual(await client.async_set_brightness(65), "wifi")
        await asyncio.sleep(0.05)

        status = await client.async_get_status()
        assert status is not None
        self.assertTrue(status.is_on)
        self.assertEqual(status.brightness, 65)
        self.assertEqual(status.rgb, (10, 200, 255))
        self.assertEqual(status.color_temp_kelvin, 0)

        # 3. Color temperature update via colorwc (Wi-Fi)
        self.assertEqual(await client.async_set_color_temp(2700), "wifi")
        await asyncio.sleep(0.05)
        status = await client.async_get_status()
        assert status is not None
        self.assertEqual(status.color_temp_kelvin, 2700)

        # 3b. Segment/ring & scene packets prefer BLE automatically when BLE is configured
        # because H60A6 ignores ptReal over Wi-Fi UDP 4003.
        self.assertEqual(
            await client.async_set_segment_color(255, 0, 128, 0x0FFF), "ble"
        )
        self.assertGreaterEqual(len(fake_ble.written), 1)
        ble_writes_before_outage = len(fake_ble.written)

        # 4. Simulate Wi-Fi outage -> 2 failed devStatus polls trigger BLE fallback
        self.mock_device.drop_packets = True
        self.assertIsNone(await client.async_get_status())
        self.assertIsNone(await client.async_get_status())
        self.assertEqual(client.active_transport, "ble")

        used = await client.async_set_rgb(255, 50, 0)
        self.assertEqual(used, "ble")
        self.assertEqual(len(fake_ble.written), ble_writes_before_outage + 1)
        self.assertEqual(
            fake_ble.written[-1][1][:7], bytes([0x33, 0x05, 0x15, 0x01, 255, 50, 0])
        )
        self.assertEqual(fake_ble.written[-1][1][12:14], bytes([0xFF, 0x1F]))

        # 5. Wi-Fi recovers -> devStatus succeeds and switches back to Wi-Fi!
        self.mock_device.drop_packets = False
        status = await client.async_get_status()
        assert status is not None
        self.assertEqual(client.active_transport, "wifi")
        self.assertEqual(await client.async_turn(False), "wifi")

        await client.async_close()

    async def test_status_poll_is_paced_with_commands(self) -> None:
        """devStatus polls wait out the command gap instead of landing right after a command."""
        import time

        from custom_components.govee_h60a6_local.const import TRANSPORT_WIFI_ONLY
        from custom_components.govee_h60a6_local.transport import GoveeH60A6Client

        client = GoveeH60A6Client(
            host="127.0.0.1",
            hub=self.hub,
            transport_mode=TRANSPORT_WIFI_ONLY,
            command_delay_ms=150,
            lan_timeout=0.5,
        )
        sent_at: list[float] = []
        original = self.hub.send_command

        def record(host: str, payload: bytes) -> None:
            sent_at.append(time.monotonic())
            original(host, payload)

        self.hub.send_command = record  # type: ignore[method-assign]
        try:
            await asyncio.gather(client.async_set_brightness(50), client.async_get_status())
        finally:
            self.hub.send_command = original  # type: ignore[method-assign]
        self.assertEqual(len(sent_at), 2)
        self.assertGreaterEqual(sent_at[1] - sent_at[0], 0.14)

    async def test_coordinator_and_entities_end_to_end(self) -> None:
        from homeassistant.components.light import (
            ATTR_BRIGHTNESS,
            ATTR_COLOR_TEMP_KELVIN,
            ATTR_EFFECT,
            ATTR_RGB_COLOR,
            ColorMode,
        )
        from homeassistant.config_entries import ConfigEntry
        from homeassistant.core import HomeAssistant

        from custom_components.govee_h60a6_local.button import (
            GoveeH60A6RefreshButton,
            GoveeH60A6StopEffectButton,
        )
        from custom_components.govee_h60a6_local.const import (
            CONF_HOST,
            CONF_TRANSPORT_MODE,
            TRANSPORT_WIFI_ONLY,
        )
        from custom_components.govee_h60a6_local.coordinator import GoveeH60A6Coordinator
        from custom_components.govee_h60a6_local.light import (
            GoveeH60A6CenterLight,
            GoveeH60A6MainLight,
            GoveeH60A6RingLight,
            GoveeH60A6SegmentLight,
        )
        from custom_components.govee_h60a6_local.sensor import GoveeH60A6TransportSensor
        from custom_components.govee_h60a6_local.transport import GoveeH60A6Client

        hass = HomeAssistant()
        entry = ConfigEntry(
            entry_id="test_h60a6",
            data={CONF_HOST: "127.0.0.1", CONF_TRANSPORT_MODE: TRANSPORT_WIFI_ONLY},
            unique_id="h60a6_unique",
        )
        client = GoveeH60A6Client(
            host="127.0.0.1",
            hub=self.hub,
            transport_mode=TRANSPORT_WIFI_ONLY,
            command_delay_ms=0,
            lan_timeout=0.5,
        )
        coord = GoveeH60A6Coordinator(hass, entry, client, poll_interval=60)
        await coord.async_request_refresh()

        main_light = GoveeH60A6MainLight(coord)
        center_light = GoveeH60A6CenterLight(coord)
        ring_light = GoveeH60A6RingLight(coord)
        seg3_light = GoveeH60A6SegmentLight(coord, 3)
        transport_sensor = GoveeH60A6TransportSensor(coord)
        refresh_btn = GoveeH60A6RefreshButton(coord)
        stop_btn = GoveeH60A6StopEffectButton(coord)

        self.assertEqual(transport_sensor.native_value, "wifi")
        self.assertFalse(main_light.is_on)

        # Turn on main light with RGB + brightness
        await main_light.async_turn_on(
            **{ATTR_RGB_COLOR: (255, 0, 128), ATTR_BRIGHTNESS: 204}
        )
        self.assertTrue(main_light.is_on)
        self.assertEqual(main_light.color_mode, ColorMode.RGB)
        self.assertEqual(main_light.rgb_color, (255, 0, 128))
        self.assertEqual(coord.state.brightness, 80)

        # Switch to Kelvin color temp
        await main_light.async_turn_on(**{ATTR_COLOR_TEMP_KELVIN: 3200})
        self.assertEqual(main_light.color_mode, ColorMode.COLOR_TEMP)
        self.assertEqual(main_light.color_temp_kelvin, 3200)
        self.assertIsNone(main_light.rgb_color)

        # Over Wi-Fi only, the ring follows the whole-light color (native colorwc)
        await ring_light.async_turn_on(**{ATTR_RGB_COLOR: (0, 255, 200), ATTR_BRIGHTNESS: 255})
        self.assertTrue(ring_light.is_on)
        self.assertEqual(ring_light.rgb_color, (0, 255, 200))
        await asyncio.sleep(0.05)
        self.assertEqual(self.mock_device.color, {"r": 0, "g": 255, "b": 200})

        # Main center on with a color is a whole-light command; off blanks only the panel
        await center_light.async_turn_on(**{ATTR_RGB_COLOR: (64, 128, 255), ATTR_BRIGHTNESS: 191})
        self.assertTrue(center_light.is_on)
        self.assertEqual(center_light.rgb_color, (64, 128, 255))
        self.assertEqual(coord.state.segments[12].brightness, 75)
        await center_light.async_turn_off()
        self.assertFalse(center_light.is_on)
        self.assertTrue(ring_light.is_on)
        await asyncio.sleep(0.05)
        self.assertFalse(any(m["cmd"] == "ptReal" for m in self.mock_device.received_commands))
        self.assertEqual(
            _last_razer_zones(self.mock_device), [(64, 128, 255)] * 11 + [(0, 0, 0)]
        )

        # Verify all 75 scene_param-backed scenes (0xA3 + single/multi-chunk 0xA4) are exposed while no-param scenes remain omitted
        self.assertIn("Scene: Sunrise", main_light.effect_list)
        self.assertIn("Scene: Aurora", main_light.effect_list)
        self.assertIn("Scene: Rainbow", main_light.effect_list)
        self.assertIn("Scene: Ocean", main_light.effect_list)
        self.assertNotIn("Scene: Illumination", main_light.effect_list)
        await main_light.async_turn_on(**{ATTR_EFFECT: "Scene: Rainbow"})
        self.assertEqual(main_light.effect, "Scene: Rainbow")
        await main_light.async_turn_on(**{ATTR_EFFECT: "Aurora Pulse"})
        self.assertEqual(main_light.effect, "Aurora Pulse")
        await stop_btn.async_press()
        self.assertIsNone(main_light.effect)

        # Trigger Razer streaming service helper
        await coord.async_set_razer_segments([(255, 0, 0), (0, 255, 0), (0, 0, 255)])
        await asyncio.sleep(0.05)
        razer_cmds = [m for m in self.mock_device.received_commands if m["cmd"] == "razer"]
        self.assertGreaterEqual(len(razer_cmds), 2)

        # Refresh button syncs cleanly from emulated device
        await refresh_btn.async_press()
        await coord.async_shutdown_tasks()

    async def test_segment_and_ring_remember_color_across_off_on(self) -> None:
        """Turning a segment or ambient ring off and on remembers its previous color & brightness."""
        from homeassistant.components.light import ATTR_BRIGHTNESS, ATTR_RGB_COLOR
        from homeassistant.config_entries import ConfigEntry
        from homeassistant.core import HomeAssistant

        from custom_components.govee_h60a6_local.const import (
            CONF_BLE_ADDRESS,
            CONF_HOST,
            CONF_TRANSPORT_MODE,
            TRANSPORT_WIFI_PREFERRED,
        )
        from custom_components.govee_h60a6_local.coordinator import GoveeH60A6Coordinator
        from custom_components.govee_h60a6_local.light import (
            GoveeH60A6CenterLight,
            GoveeH60A6MainLight,
            GoveeH60A6RingLight,
            GoveeH60A6SegmentLight,
        )
        from custom_components.govee_h60a6_local.transport import (
            GoveeBleTransport,
            GoveeH60A6Client,
        )

        # ptReal segment frames only reach the H60A6 over BLE (Wi-Fi-only uses zone streaming)
        fake_ble = FakeBleClient()
        hass = HomeAssistant()
        entry = ConfigEntry(
            entry_id="test_memory",
            data={
                CONF_HOST: "127.0.0.1",
                CONF_BLE_ADDRESS: "AA:BB:CC:DD:EE:FF",
                CONF_TRANSPORT_MODE: TRANSPORT_WIFI_PREFERRED,
            },
            unique_id="h60a6_memory",
        )
        client = GoveeH60A6Client(
            host="127.0.0.1",
            hub=self.hub,
            ble_transport=GoveeBleTransport(
                "AA:BB:CC:DD:EE:FF", idle_timeout=0, client_factory=lambda: fake_ble
            ),
            transport_mode=TRANSPORT_WIFI_PREFERRED,
            command_delay_ms=0,
            lan_timeout=0.5,
        )

        def ptreal_sent() -> list[bytes]:
            return [data for _uuid, data in fake_ble.written if data[0] == 0x33]

        coord = GoveeH60A6Coordinator(hass, entry, client, poll_interval=60)
        await coord.async_request_refresh()

        main_light = GoveeH60A6MainLight(coord)
        center_light = GoveeH60A6CenterLight(coord)
        ring_light = GoveeH60A6RingLight(coord)
        seg1_light = GoveeH60A6SegmentLight(coord, 1)
        seg2_light = GoveeH60A6SegmentLight(coord, 2)
        seg3_light = GoveeH60A6SegmentLight(coord, 3)

        # 1. Setting whole-light RGB syncs segments so turning seg 3 off/on keeps RED, not white
        await main_light.async_turn_on(**{ATTR_RGB_COLOR: (255, 0, 0)})
        await seg3_light.async_turn_off()
        fake_ble.written.clear()
        await seg3_light.async_turn_on()
        await asyncio.sleep(0.05)
        ptreal_pkts = ptreal_sent()
        self.assertTrue(
            any(
                pkt[0:7] == bytes([0x33, 0x05, 0x15, 0x01, 255, 0, 0])
                and pkt[12:14] == bytes([0x04, 0x00])
                for pkt in ptreal_pkts
            )
        )

        # 2. Setting seg 3 to custom RGB + 50% brightness, turning OFF, then ON restores it
        await seg3_light.async_turn_on(**{ATTR_RGB_COLOR: (0, 255, 128), ATTR_BRIGHTNESS: 128})
        await seg3_light.async_turn_off()
        fake_ble.written.clear()
        await seg3_light.async_turn_on()
        await asyncio.sleep(0.05)
        self.assertEqual(seg3_light.rgb_color, (0, 255, 128))
        self.assertEqual(coord.state.segments[2].brightness, 50)
        ptreal_pkts = ptreal_sent()
        # 50% of (0, 255, 128) = (0, 128, 64) on segment 3 (bitmask 0x0004 -> 04 00)
        self.assertTrue(
            any(
                pkt[0:7] == bytes([0x33, 0x05, 0x15, 0x01, 0, 128, 64])
                and pkt[12:14] == bytes([0x04, 0x00])
                for pkt in ptreal_pkts
            )
        )

        # 3. Ring off/on restores per-segment colors (seg1=RED, seg2=BLUE) & leaves center untouched
        await center_light.async_turn_on(**{ATTR_RGB_COLOR: (10, 20, 30), ATTR_BRIGHTNESS: 255})
        await seg1_light.async_turn_on(**{ATTR_RGB_COLOR: (255, 0, 0), ATTR_BRIGHTNESS: 255})
        await seg2_light.async_turn_on(**{ATTR_RGB_COLOR: (0, 0, 255), ATTR_BRIGHTNESS: 255})
        await ring_light.async_turn_off()
        self.assertTrue(center_light.is_on)
        self.assertEqual(center_light.rgb_color, (10, 20, 30))

        fake_ble.written.clear()
        await ring_light.async_turn_on()
        await asyncio.sleep(0.05)
        self.assertEqual(seg1_light.rgb_color, (255, 0, 0))
        self.assertEqual(seg2_light.rgb_color, (0, 0, 255))
        self.assertEqual(center_light.rgb_color, (10, 20, 30))
        ptreal_pkts = ptreal_sent()
        self.assertTrue(
            any(
                pkt[0:7] == bytes([0x33, 0x05, 0x15, 0x01, 0, 0, 255])
                and (int.from_bytes(pkt[12:14], "little") & 0x0002)
                for pkt in ptreal_pkts
            )
        )

        # 4. Center & Ring Kelvin white-channel control & off/on memory
        from homeassistant.components.light import ATTR_COLOR_TEMP_KELVIN, ColorMode

        fake_ble.written.clear()
        await center_light.async_turn_on(**{ATTR_COLOR_TEMP_KELVIN: 4000, ATTR_BRIGHTNESS: 255})
        self.assertEqual(center_light.color_mode, ColorMode.COLOR_TEMP)
        self.assertEqual(center_light.color_temp_kelvin, 4000)
        self.assertIsNone(center_light.rgb_color)
        await center_light.async_turn_off()
        fake_ble.written.clear()
        await center_light.async_turn_on()
        await asyncio.sleep(0.05)
        self.assertEqual(center_light.color_mode, ColorMode.COLOR_TEMP)
        self.assertEqual(center_light.color_temp_kelvin, 4000)
        ptreal_pkts = ptreal_sent()
        # 4000 == 0x0FA0 on segment 13 (0x1000 -> LE 00 10)
        self.assertTrue(
            any(
                pkt[0:9] == bytes([0x33, 0x05, 0x15, 0x01, 0xFF, 0xFF, 0xFF, 0x0F, 0xA0])
                and pkt[12:14] == bytes([0x00, 0x10])
                for pkt in ptreal_pkts
            )
        )

        await ring_light.async_turn_on(**{ATTR_COLOR_TEMP_KELVIN: 2700})
        self.assertEqual(ring_light.color_mode, ColorMode.COLOR_TEMP)
        self.assertEqual(ring_light.color_temp_kelvin, 2700)

        # Regression: after setting whole-light & ring Kelvin, toggling individual seg 3
        # OFF/ON must emit only single-segment RGB (00 00 kelvin, bitmask 0x0004), never 33 05 15 02
        await main_light.async_turn_on(**{ATTR_COLOR_TEMP_KELVIN: 4000})
        await ring_light.async_turn_on(**{ATTR_COLOR_TEMP_KELVIN: 2700})
        await seg3_light.async_turn_off()
        await asyncio.sleep(0.05)
        fake_ble.written.clear()
        await seg3_light.async_turn_on()
        await asyncio.sleep(0.05)
        ptreal_pkts = ptreal_sent()
        self.assertEqual(len(ptreal_pkts), 1)
        self.assertEqual(ptreal_pkts[0][0:4], bytes([0x33, 0x05, 0x15, 0x01]))
        self.assertEqual(ptreal_pkts[0][7:9], bytes([0x00, 0x00]))
        self.assertEqual(ptreal_pkts[0][12:14], bytes([0x04, 0x00]))
        self.assertFalse(any(pkt[0:4] == bytes([0x33, 0x05, 0x15, 0x02]) for pkt in ptreal_pkts))
        await coord.async_shutdown_tasks()

    async def test_wifi_only_main_center_off_keeps_ring_white(self) -> None:
        """Without BLE, Main Center off blanks only the panel over Wi-Fi, keeping the ring's white LEDs."""
        import base64

        from homeassistant.components.light import (
            ATTR_BRIGHTNESS,
            ATTR_COLOR_TEMP_KELVIN,
            ATTR_RGB_COLOR,
        )
        from homeassistant.config_entries import ConfigEntry
        from homeassistant.core import HomeAssistant

        from custom_components.govee_h60a6_local.const import (
            CONF_HOST,
            CONF_TRANSPORT_MODE,
            TRANSPORT_WIFI_ONLY,
        )
        from custom_components.govee_h60a6_local.coordinator import GoveeH60A6Coordinator
        from custom_components.govee_h60a6_local.light import (
            GoveeH60A6CenterLight,
            GoveeH60A6MainLight,
            GoveeH60A6RingLight,
        )
        from custom_components.govee_h60a6_local.transport import GoveeH60A6Client

        def make_coord() -> GoveeH60A6Coordinator:
            entry = ConfigEntry(
                entry_id="test_stream",
                data={CONF_HOST: "127.0.0.1", CONF_TRANSPORT_MODE: TRANSPORT_WIFI_ONLY},
                unique_id="h60a6_stream",
            )
            client = GoveeH60A6Client(
                host="127.0.0.1",
                hub=self.hub,
                transport_mode=TRANSPORT_WIFI_ONLY,
                command_delay_ms=0,
                lan_timeout=0.5,
            )
            return GoveeH60A6Coordinator(HomeAssistant(), entry, client, poll_interval=60)

        def sent() -> list[tuple[str, Any]]:
            out: list[tuple[str, Any]] = []
            for m in self.mock_device.received_commands:
                if m["cmd"] == "razer":
                    frame = base64.b64decode(m["data"]["pt"])
                    out.append(("razer_on" if frame[4] else "razer_off", None) if frame[3] == 0xB1 else ("frame", None))
                elif m["cmd"] in ("turn", "brightness"):
                    out.append((m["cmd"], m["data"]["value"]))
                elif m["cmd"] == "colorwc":
                    c = m["data"]["color"]
                    out.append(("colorwc", ((c["r"], c["g"], c["b"]), m["data"]["colorTemInKelvin"])))
            return out

        coord = make_coord()
        await coord.async_request_refresh()
        main_light = GoveeH60A6MainLight(coord)
        center_light = GoveeH60A6CenterLight(coord)
        ring_light = GoveeH60A6RingLight(coord)

        await main_light.async_turn_on(**{ATTR_COLOR_TEMP_KELVIN: 4000, ATTR_BRIGHTNESS: 255})
        await asyncio.sleep(0.05)
        self.assertFalse(coord.zone_stream.active)

        # 1. Main Center off streams an all-black frame on top of the native Kelvin white
        self.mock_device.received_commands.clear()
        await center_light.async_turn_off()
        await asyncio.sleep(0.05)
        self.assertTrue(coord.zone_stream.active)
        self.assertEqual(sent(), [("razer_on", None), ("frame", None), ("frame", None)])
        self.assertEqual(_last_razer_zones(self.mock_device), [(0, 0, 0)] * 12)
        self.assertFalse(center_light.is_on)
        self.assertTrue(ring_light.is_on)
        self.assertTrue(main_light.is_on)

        # 2. While streaming, devStatus reports black; the tracked white and Main Center off are kept
        await coord.async_request_refresh()
        self.assertFalse(center_light.is_on)
        self.assertEqual(ring_light.color_temp_kelvin, 4000)

        # 3. Ring brightness / Kelvin use native commands, then re-blank the panel
        self.mock_device.received_commands.clear()
        await ring_light.async_turn_on(**{ATTR_BRIGHTNESS: 128})
        await ring_light.async_turn_on(**{ATTR_COLOR_TEMP_KELVIN: 2700})
        await asyncio.sleep(0.05)
        self.assertEqual(
            sent(),
            [
                ("brightness", 50),
                ("brightness", 50),
                ("frame", None),
                ("frame", None),
                ("colorwc", ((0, 0, 0), 2700)),
                ("colorwc", ((0, 0, 0), 2700)),
                ("frame", None),
                ("frame", None),
            ],
        )
        self.assertEqual(ring_light.color_temp_kelvin, 2700)
        self.assertEqual(coord.state.ring.brightness, 50)
        self.assertFalse(center_light.is_on)

        # 4. Ring-only off isn't possible over Wi-Fi and is ignored
        self.mock_device.received_commands.clear()
        await ring_light.async_turn_off()
        await asyncio.sleep(0.05)
        self.assertEqual(sent(), [])
        self.assertTrue(ring_light.is_on)

        # 5. Main off keeps Main Center off, so a later ring turn-on is ring-only
        await main_light.async_turn_off()
        await asyncio.sleep(0.05)
        self.assertFalse(coord.zone_stream.active)
        self.mock_device.received_commands.clear()
        await ring_light.async_turn_on()
        await asyncio.sleep(0.05)
        self.assertEqual(
            sent(),
            [
                ("razer_on", None),
                ("frame", None),
                ("frame", None),
                ("turn", 1),
                ("turn", 1),
                ("frame", None),
                ("frame", None),
            ],
        )
        self.assertTrue(ring_light.is_on)
        self.assertFalse(center_light.is_on)

        # 6. After an HA restart, the first poll re-blanks and recovers the ring's color
        await coord.async_shutdown_tasks()
        coord = make_coord()
        main_light = GoveeH60A6MainLight(coord)
        center_light = GoveeH60A6CenterLight(coord)
        ring_light = GoveeH60A6RingLight(coord)

        async def last_ring_state() -> Any:
            return types.SimpleNamespace(
                state="on",
                attributes={
                    "rgb_color": (255, 174, 84),
                    "color_temp_kelvin": 2700,
                    "brightness": 128,
                    "ring_enabled": True,
                },
            )

        async def last_center_state() -> Any:
            return types.SimpleNamespace(state="off", attributes={"segment_enabled": False})

        ring_light.async_get_last_state = last_ring_state  # type: ignore[method-assign]
        center_light.async_get_last_state = last_center_state  # type: ignore[method-assign]
        await ring_light.async_added_to_hass()
        await center_light.async_added_to_hass()
        self.mock_device.received_commands.clear()
        await coord.async_request_refresh()
        await asyncio.sleep(0.05)
        self.assertTrue(coord.zone_stream.active)
        self.assertEqual(sent(), [("razer_on", None), ("frame", None), ("frame", None)])
        self.assertFalse(center_light.is_on)
        self.assertEqual(main_light.color_temp_kelvin, 2700)

        # 7. Any main-light command relights the whole fixture (colorwc repaints the panel)
        self.mock_device.received_commands.clear()
        await main_light.async_turn_on(**{ATTR_BRIGHTNESS: 255})
        await asyncio.sleep(0.05)
        self.assertFalse(coord.zone_stream.active)
        self.assertEqual(
            sent(),
            [
                ("razer_off", None),
                ("colorwc", ((0, 0, 0), 2700)),
                ("colorwc", ((0, 0, 0), 2700)),
                ("brightness", 100),
                ("brightness", 100),
            ],
        )
        self.assertTrue(center_light.is_on)

        # 8. Concurrent commands enter streaming only once
        self.mock_device.received_commands.clear()
        await asyncio.gather(
            center_light.async_turn_off(),
            ring_light.async_turn_on(**{ATTR_RGB_COLOR: (255, 0, 0)}),
        )
        await asyncio.sleep(0.05)
        self.assertEqual(sum(1 for kind, _ in sent() if kind == "razer_on"), 1)
        # RGB is blanked by the frame too, so the ring color is streamed in the ring zones
        self.assertEqual(
            _last_razer_zones(self.mock_device), [(255, 0, 0)] * 11 + [(0, 0, 0)]
        )

        # 9. Turned on elsewhere: the panel stays dark until something sends a new color
        await main_light.async_turn_off()
        await asyncio.sleep(0.05)
        self.mock_device.on_off = 1
        await coord.async_request_refresh()
        self.assertTrue(main_light.is_on)
        self.assertFalse(center_light.is_on)
        self.assertTrue(coord.zone_stream.active)
        await asyncio.sleep(0.05)
        self.mock_device.frame_color = None
        self.mock_device.kelvin = 5000
        await coord.async_request_refresh()
        self.assertTrue(center_light.is_on)
        self.assertEqual(main_light.color_temp_kelvin, 5000)
        self.assertFalse(coord.zone_stream.active)

        # 10. A single missed poll keeps the light available and Main Center off
        from homeassistant.helpers.update_coordinator import UpdateFailed

        await center_light.async_turn_off()
        await asyncio.sleep(0.05)
        self.assertTrue(coord.zone_stream.active)
        self.mock_device.drop_packets = True
        await coord.async_request_refresh()
        self.assertTrue(main_light.available)
        self.mock_device.drop_packets = False
        await coord.async_request_refresh()
        self.assertFalse(center_light.is_on)
        self.assertTrue(coord.zone_stream.active)

        async def outage() -> None:
            self.mock_device.drop_packets = True
            await coord.async_request_refresh()
            await coord.async_request_refresh()
            with self.assertRaises(UpdateFailed):
                await coord.async_request_refresh()
            self.assertFalse(main_light.available)
            self.mock_device.drop_packets = False

        # An outage without a power cut leaves the light ring-only, and HA agrees
        await outage()
        await coord.async_request_refresh()
        self.assertTrue(main_light.available)
        self.assertFalse(center_light.is_on)
        self.assertEqual(main_light.color_temp_kelvin, 5000)

        # A wall-switch power cycle relights the panel
        await outage()
        self.mock_device.frame_color = None
        self.mock_device.received_commands.clear()
        await coord.async_request_refresh()
        await asyncio.sleep(0.05)
        self.assertTrue(center_light.is_on)
        self.assertFalse(coord.zone_stream.active)
        self.assertIn(("razer_off", None), sent())

        # 10b. If streaming ended without the light being told, turning off still ends it
        await center_light.async_turn_off()
        await coord.zone_stream.async_stop(send_disable=False)
        coord.state.segments[12].is_on = True
        await asyncio.sleep(0.05)
        self.mock_device.received_commands.clear()
        await main_light.async_turn_off()
        await asyncio.sleep(0.05)
        self.assertEqual(
            sent(), [("turn", 0), ("turn", 0), ("razer_off", None), ("razer_off", None)]
        )
        self.assertFalse(coord.zone_stream.device_streaming)

        # 11. Ring-only from off sends every color/brightness command and frame twice
        await main_light.async_turn_off()
        await center_light.async_turn_off()
        await asyncio.sleep(0.05)
        self.mock_device.received_commands.clear()
        await ring_light.async_turn_on(**{ATTR_COLOR_TEMP_KELVIN: 3000, ATTR_BRIGHTNESS: 51})
        await asyncio.sleep(0.05)
        self.assertEqual(
            sent(),
            [
                ("razer_on", None),
                ("frame", None),
                ("frame", None),
                ("turn", 1),
                ("turn", 1),
                ("brightness", 20),
                ("brightness", 20),
                ("colorwc", ((0, 0, 0), 3000)),
                ("colorwc", ((0, 0, 0), 3000)),
                ("frame", None),
                ("frame", None),
            ],
        )
        await coord.async_shutdown_tasks()

    async def test_wifi_missed_commands_are_corrected(self) -> None:
        """A command the light ignored is re-sent; a change made elsewhere is accepted."""
        from homeassistant.components.light import ATTR_BRIGHTNESS, ATTR_COLOR_TEMP_KELVIN
        from homeassistant.config_entries import ConfigEntry
        from homeassistant.core import HomeAssistant

        from custom_components.govee_h60a6_local import coordinator as coordinator_mod
        from custom_components.govee_h60a6_local.const import (
            CONF_HOST,
            CONF_TRANSPORT_MODE,
            TRANSPORT_WIFI_ONLY,
        )
        from custom_components.govee_h60a6_local.light import (
            GoveeH60A6CenterLight,
            GoveeH60A6MainLight,
            GoveeH60A6RingLight,
        )
        from custom_components.govee_h60a6_local.transport import GoveeH60A6Client

        delay = 0.15
        with unittest.mock.patch.multiple(
            coordinator_mod, CHECK_DELAY_S=delay, CHECK_TIMEOUT_S=0.1
        ):
            client = GoveeH60A6Client(
                host="127.0.0.1",
                hub=self.hub,
                transport_mode=TRANSPORT_WIFI_ONLY,
                command_delay_ms=0,
                lan_timeout=0.5,
            )
            coord = coordinator_mod.GoveeH60A6Coordinator(
                HomeAssistant(),
                ConfigEntry(
                    entry_id="test_verify",
                    data={CONF_HOST: "127.0.0.1", CONF_TRANSPORT_MODE: TRANSPORT_WIFI_ONLY},
                ),
                client,
                poll_interval=60,
            )
            await coord.async_request_refresh()
            main_light = GoveeH60A6MainLight(coord)
            ring_light = GoveeH60A6RingLight(coord)
            center_light = GoveeH60A6CenterLight(coord)
            await main_light.async_turn_on(**{ATTR_COLOR_TEMP_KELVIN: 4000, ATTR_BRIGHTNESS: 255})
            await asyncio.sleep(delay + 0.2)

            # 1. Both copies of the color command ignored -> re-sent after the check
            self.mock_device.ignore_cmds = ["colorwc", "colorwc"]
            await main_light.async_turn_on(**{ATTR_COLOR_TEMP_KELVIN: 2700})
            await asyncio.sleep(0.05)
            self.assertEqual(self.mock_device.kelvin, 4000)
            await asyncio.sleep(delay + 0.2)
            self.assertEqual(self.mock_device.kelvin, 2700)
            self.assertEqual(main_light.color_temp_kelvin, 2700)

            # 2. Changed elsewhere (e.g. Govee app) before the check -> accepted, not overridden
            await main_light.async_turn_on(**{ATTR_COLOR_TEMP_KELVIN: 3000})
            await asyncio.sleep(0.05)
            self.mock_device.kelvin = 5000
            await asyncio.sleep(delay + 0.2)
            self.assertEqual(self.mock_device.kelvin, 5000)
            self.assertEqual(main_light.color_temp_kelvin, 5000)

            # 3. Ring-only: a missed brightness is re-sent and the panel re-blanked
            await center_light.async_turn_off()
            await asyncio.sleep(delay + 0.2)
            self.mock_device.ignore_cmds = ["brightness", "brightness"]
            await ring_light.async_turn_on(**{ATTR_BRIGHTNESS: 128})
            await asyncio.sleep(0.05)
            self.assertEqual(self.mock_device.brightness, 100)
            self.mock_device.received_commands.clear()
            await asyncio.sleep(delay + 0.2)
            self.assertEqual(self.mock_device.brightness, 50)
            self.assertTrue(
                any(m["cmd"] == "razer" for m in self.mock_device.received_commands)
            )
            self.assertFalse(center_light.is_on)

            # 4. A missed power-off is re-sent
            self.mock_device.ignore_cmds = ["turn", "turn"]
            await main_light.async_turn_off()
            await asyncio.sleep(0.05)
            self.assertEqual(self.mock_device.on_off, 1)
            await asyncio.sleep(delay + 0.2)
            self.assertEqual(self.mock_device.on_off, 0)
            self.assertFalse(main_light.is_on)

            # 5. A newer command without its own check (fade-off) cancels the older check
            await main_light.async_turn_on(**{ATTR_BRIGHTNESS: 255})
            await coord.async_turn_off(transition=0.5)
            await asyncio.sleep(delay + 0.6)
            self.assertEqual(self.mock_device.on_off, 0)

            # 6. If every check goes unanswered, a later poll doesn't re-send the command
            await main_light.async_turn_on(**{ATTR_BRIGHTNESS: 255})
            self.mock_device.drop_packets = True
            await asyncio.sleep(1.0)
            self.mock_device.drop_packets = False
            self.mock_device.on_off = 0  # then turned off in the Govee app
            await coord.async_request_refresh()
            await asyncio.sleep(0.05)
            self.assertEqual(self.mock_device.on_off, 0)
            self.assertFalse(main_light.is_on)

            # 7. A lost status reply doesn't stop the check
            await main_light.async_turn_on(**{ATTR_COLOR_TEMP_KELVIN: 6500})
            await asyncio.sleep(delay + 0.1)
            self.mock_device.ignore_cmds = ["colorwc", "colorwc", "devStatus"]
            await main_light.async_turn_on(**{ATTR_COLOR_TEMP_KELVIN: 2700})
            await asyncio.sleep(delay * 2 + 0.3)
            self.assertEqual(self.mock_device.kelvin, 2700)

            # 8. A miss is still caught when another command follows before the check
            self.mock_device.ignore_cmds = ["colorwc", "colorwc"]
            await main_light.async_turn_on(**{ATTR_COLOR_TEMP_KELVIN: 4000})
            await asyncio.sleep(0.02)
            await main_light.async_turn_on(**{ATTR_BRIGHTNESS: 77})
            await asyncio.sleep(delay + 0.1)
            self.assertEqual(self.mock_device.kelvin, 4000)
            self.assertEqual(main_light.color_temp_kelvin, 4000)

            # 9. A missed Main Center off is re-sent
            self.mock_device.ignore_cmds = ["razer"] * 3
            await center_light.async_turn_off()
            await asyncio.sleep(0.02)
            self.assertTrue(self.mock_device.panel_lit)
            await asyncio.sleep(delay + 0.1)
            self.assertFalse(self.mock_device.panel_lit)
            self.assertFalse(center_light.is_on)

            # 10. A light that keeps ignoring a command is shown as it really is
            await main_light.async_turn_on(**{ATTR_COLOR_TEMP_KELVIN: 4000})
            await asyncio.sleep(delay + 0.1)
            self.mock_device.ignore_cmds = ["colorwc"] * 6
            await main_light.async_turn_on(**{ATTR_COLOR_TEMP_KELVIN: 2700})
            await asyncio.sleep(delay * 3 + 0.2)
            self.assertEqual(self.mock_device.ignore_cmds, [])
            self.assertEqual(main_light.color_temp_kelvin, 4000)
            await coord.async_shutdown_tasks()

    async def test_wifi_status_replies_do_not_override_newer_commands(self) -> None:
        """Late or missed status replies never flip the state HA shows after a command."""
        from homeassistant.config_entries import ConfigEntry
        from homeassistant.core import HomeAssistant

        from custom_components.govee_h60a6_local.coordinator import GoveeH60A6Coordinator
        from custom_components.govee_h60a6_local.transport import GoveeH60A6Client

        client = GoveeH60A6Client(
            host="127.0.0.1",
            hub=self.hub,
            transport_mode="wifi_only",
            command_delay_ms=0,
            lan_timeout=0.3,
        )
        coord = GoveeH60A6Coordinator(
            HomeAssistant(), ConfigEntry(entry_id="late", data={}), client, scenes={}
        )
        await coord.async_request_refresh()
        await coord.async_turn_on(brightness_pct=40, color_temp_kelvin=2700)
        await coord.async_set_center(is_on=False)
        await asyncio.sleep(0.05)

        for turn_on in (False, True):
            self.mock_device.reply_delay = 0.15
            poll = asyncio.create_task(coord.async_request_refresh())
            await asyncio.sleep(0.02)
            if turn_on:
                await coord.async_set_ring(is_on=True, brightness_pct=20)
            else:
                await coord.async_turn_off()
            self.mock_device.reply_delay = 0.0
            await poll
            self.assertEqual(coord.state.is_on, turn_on)
            self.assertFalse(coord.state.segments[12].is_on)
            self.assertEqual(coord.zone_stream.active, turn_on)
            await asyncio.sleep(0.05)
            self.assertEqual(coord.state.is_on, turn_on)

        # One missed poll, then a command that sends nothing, must not mark it unavailable
        await coord.async_turn_off()
        await asyncio.sleep(0.05)
        self.mock_device.ignore_cmds = ["devStatus"]
        await coord.async_request_refresh()
        await coord.async_set_center(is_on=False)
        self.assertTrue(coord.state.available)
        await coord.async_shutdown_tasks()

    async def test_port_in_use_falls_back_to_wifi_send_only(self) -> None:
        """Reproduce EADDRINUSE on UDP 4002 and verify send-only Wi-Fi still works."""
        from custom_components.govee_h60a6_local.const import TRANSPORT_WIFI_PREFERRED
        from custom_components.govee_h60a6_local.transport import (
            GoveeH60A6Client,
            GoveeLanHub,
        )

        # Occupy a port exclusively (without SO_REUSEPORT), matching another HA integration
        busy_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        busy_sock.bind(("127.0.0.1", 0))
        busy_port = busy_sock.getsockname()[1]

        hub = GoveeLanHub(
            listen_port=busy_port,
            command_port=self.cmd_port,
            discovery_port=self.disc_port,
            bind_host="127.0.0.1",
        )
        try:
            await hub.async_start()
            self.assertTrue(hub.is_running)
            self.assertFalse(hub.receive_enabled)
            self.assertNotEqual(hub.bound_port, busy_port)

            client = GoveeH60A6Client(
                host="127.0.0.1",
                hub=hub,
                transport_mode=TRANSPORT_WIFI_PREFERRED,
                command_delay_ms=0,
            )
            # Status poll stays healthy in send-only mode without failing
            self.assertIsNone(await client.async_get_status())
            self.assertEqual(client.active_transport, "wifi_send_only")

            # Outbound Wi-Fi control commands to port 4003 still reach the light!
            await client.async_turn(True)
            await client.async_set_rgb(0, 128, 255)
            await asyncio.sleep(0.05)

            self.assertEqual(self.mock_device.on_off, 1)
            self.assertEqual(self.mock_device.color, {"r": 0, "g": 128, "b": 255})
            self.assertEqual(client.active_transport, "wifi_send_only")
        finally:
            await hub.async_stop(force=True)
            busy_sock.close()

    async def test_ring_segment_sync_ble_failure_whole_light_and_restore(self) -> None:
        """Verify BLE errors do not fall back to Wi-Fi ptReal, whole-light/devStatus updates sync segments, and RestoreEntity handles restart while OFF."""
        from homeassistant.components.light import ATTR_BRIGHTNESS, ATTR_RGB_COLOR
        from homeassistant.config_entries import ConfigEntry
        from homeassistant.core import HomeAssistant

        from custom_components.govee_h60a6_local.const import (
            CONF_BLE_ADDRESS,
            CONF_HOST,
            CONF_TRANSPORT_MODE,
            TRANSPORT_WIFI_PREFERRED,
        )
        from custom_components.govee_h60a6_local.coordinator import GoveeH60A6Coordinator
        from custom_components.govee_h60a6_local.light import (
            GoveeH60A6MainLight,
            GoveeH60A6RingLight,
            GoveeH60A6SegmentLight,
        )
        from custom_components.govee_h60a6_local.transport import (
            GoveeBleTransport,
            GoveeH60A6Client,
            GoveeTransportError,
        )

        class FailingBleClient(FakeBleClient):
            def __init__(self) -> None:
                super().__init__()
                self.fail_writes = True

            async def write_gatt_char(
                self, uuid: str, data: bytes, response: bool = False
            ) -> None:
                if self.fail_writes:
                    raise RuntimeError("BLE write timed out")
                await super().write_gatt_char(uuid, data, response=response)

        fake_ble = FailingBleClient()
        ble_transport = GoveeBleTransport(
            "AA:BB:CC:DD:EE:FF",
            idle_timeout=0,
            client_factory=lambda: fake_ble,
        )
        hass = HomeAssistant()
        entry = ConfigEntry(
            entry_id="test_sync",
            data={
                CONF_HOST: "127.0.0.1",
                CONF_BLE_ADDRESS: "AA:BB:CC:DD:EE:FF",
                CONF_TRANSPORT_MODE: TRANSPORT_WIFI_PREFERRED,
            },
            unique_id="h60a6_sync",
        )
        client = GoveeH60A6Client(
            host="127.0.0.1",
            hub=self.hub,
            ble_transport=ble_transport,
            transport_mode=TRANSPORT_WIFI_PREFERRED,
            command_delay_ms=0,
            lan_timeout=0.5,
        )
        coord = GoveeH60A6Coordinator(hass, entry, client, poll_interval=60)
        self.mock_device.on_off = 1
        await coord.async_request_refresh()

        main_light = GoveeH60A6MainLight(coord)
        ring_light = GoveeH60A6RingLight(coord)
        seg3_light = GoveeH60A6SegmentLight(coord, 3)

        # 1. Failing BLE write must raise GoveeTransportError, NOT emit Wi-Fi ptReal,
        # and leave seg3_light.is_on unchanged (True).
        self.mock_device.received_commands.clear()
        with self.assertRaises(GoveeTransportError):
            await seg3_light.async_turn_off()
        await asyncio.sleep(0.05)
        self.assertFalse(
            any(m["cmd"] == "ptReal" for m in self.mock_device.received_commands)
        )
        self.assertTrue(seg3_light.is_on)

        # 2. Succeeding BLE turn-off updates seg3, then whole-light RGB turns seg3 & ring back ON at 100%
        fake_ble.fail_writes = False
        await seg3_light.async_turn_on(**{ATTR_RGB_COLOR: (10, 20, 30), ATTR_BRIGHTNESS: 64})
        await seg3_light.async_turn_off()
        await ring_light.async_turn_off()
        self.assertFalse(seg3_light.is_on)
        self.assertFalse(ring_light.is_on)

        await main_light.async_turn_on(**{ATTR_RGB_COLOR: (0, 200, 255)})
        await asyncio.sleep(0.05)
        self.assertTrue(ring_light.is_on)
        self.assertTrue(seg3_light.is_on)
        self.assertEqual(seg3_light.rgb_color, (0, 200, 255))
        self.assertEqual(coord.state.segments[2].brightness, 100)

        # Whole-light dimmer updates ring, ring segments, and center brightness in HA state
        await main_light.async_turn_on(**{ATTR_BRIGHTNESS: 102})
        await asyncio.sleep(0.05)
        self.assertEqual(coord.state.ring.brightness, 40)
        self.assertEqual(coord.state.segments[2].brightness, 40)
        self.assertEqual(coord.state.segments[12].brightness, 40)

        # 3. External devStatus color change re-syncs ring and segments
        await seg3_light.async_turn_off()
        self.assertFalse(seg3_light.is_on)
        self.mock_device.color = {"r": 255, "g": 100, "b": 0}
        self.mock_device.kelvin = 0
        await coord.async_request_refresh()
        self.assertTrue(seg3_light.is_on)
        self.assertEqual(seg3_light.rgb_color, (255, 100, 0))
        self.assertEqual(coord.state.segments[2].brightness, 100)

        # 4. RestoreEntity while main light is OFF:
        #    without segment_enabled, seg3 stays ON; with segment_enabled=False, it honors False.
        coord.state.is_on = False
        coord.state.segments[2].is_on = True
        mock_last_state = types.SimpleNamespace(
            state="off",
            attributes={"rgb_color": (12, 34, 56), "brightness": 128},
        )

        async def _get_last_no_flag() -> Any:
            return mock_last_state

        seg3_light.async_get_last_state = _get_last_no_flag  # type: ignore[method-assign]
        await seg3_light.async_added_to_hass()
        self.assertTrue(coord.state.segments[2].is_on)
        self.assertEqual(seg3_light.rgb_color, (12, 34, 56))
        self.assertEqual(seg3_light.extra_state_attributes, {"segment_enabled": True})

        mock_last_state_disabled = types.SimpleNamespace(
            state="off",
            attributes={
                "rgb_color": (12, 34, 56),
                "brightness": 128,
                "segment_enabled": False,
            },
        )

        async def _get_last_disabled() -> Any:
            return mock_last_state_disabled

        seg3_light.async_get_last_state = _get_last_disabled  # type: ignore[method-assign]
        await seg3_light.async_added_to_hass()
        self.assertFalse(coord.state.segments[2].is_on)
        self.assertEqual(seg3_light.extra_state_attributes, {"segment_enabled": False})

        await coord.async_shutdown_tasks()

    async def test_refresh_status_button_queries_ble_state(self) -> None:
        """Refresh Status pulls power, brightness, scene, center & ring segments via BLE 0xAC."""
        from homeassistant.config_entries import ConfigEntry
        from homeassistant.core import HomeAssistant

        from custom_components.govee_h60a6_local.button import GoveeH60A6RefreshButton
        from custom_components.govee_h60a6_local.const import (
            BLE_WRITE_CHAR_UUID,
            CONF_BLE_ADDRESS,
            CONF_TRANSPORT_MODE,
            TRANSPORT_BLE_ONLY,
        )
        from custom_components.govee_h60a6_local.coordinator import GoveeH60A6Coordinator
        from custom_components.govee_h60a6_local.light import (
            GoveeH60A6CenterLight,
            GoveeH60A6MainLight,
            GoveeH60A6RingLight,
            GoveeH60A6SegmentLight,
        )
        from custom_components.govee_h60a6_local.protocol import (
            build_ble_status_query_packet,
        )
        from custom_components.govee_h60a6_local.transport import (
            GoveeBleTransport,
            GoveeH60A6Client,
        )

        # Real H60A6 BLE 0xAC status notification frames captured from Govee app (Scene: Christmas 19093 @ 95%)
        christmas_ac_frames = [
            bytes.fromhex("ac000a000b030001010104015f050304954a072f"),
            bytes.fromhex("ac010706b5e77e6813d4071110b4e77e6813d4ab"),
            bytes.fromhex("ac02ea3b0100310104030000070d11d413687e83"),
            bytes.fromhex("ac03e7b40100310104031104001e0f0f120700d4"),
            bytes.fromhex("ac04640000800f00231000000080000000800070"),
            bytes.fromhex("ac05000080000000804102020130020101a5116f"),
            bytes.fromhex("ac060164ff653b64ff653b64ff653b28ff653be7"),
            bytes.fromhex("ac07a5110228ff653b28ff653b28ff653b28ff43"),
            bytes.fromhex("ac08653ba5110364ff653b28ff653b28ff653b88"),
            bytes.fromhex("acff28ff653ba5050401ff653b000000000000de"),
        ]

        class StatusBleClient(FakeBleClient):
            def __init__(self) -> None:
                super().__init__()
                self.notify_cb: Any = None

            async def start_notify(self, _uuid: str, cb: Any) -> None:
                self.notify_cb = cb

            async def write_gatt_char(
                self, uuid: str, data: bytes, response: bool = False
            ) -> None:
                await super().write_gatt_char(uuid, data, response=response)
                if uuid == BLE_WRITE_CHAR_UUID and data == build_ble_status_query_packet():
                    assert self.notify_cb is not None
                    for frame in christmas_ac_frames:
                        self.notify_cb(None, bytearray(frame))

        fake_ble = StatusBleClient()
        ble_transport = GoveeBleTransport(
            "AA:BB:CC:DD:EE:FF",
            idle_timeout=0,
            client_factory=lambda: fake_ble,
        )
        hass = HomeAssistant()
        entry = ConfigEntry(
            entry_id="test_ble_refresh",
            data={
                CONF_BLE_ADDRESS: "AA:BB:CC:DD:EE:FF",
                CONF_TRANSPORT_MODE: TRANSPORT_BLE_ONLY,
            },
            unique_id="h60a6_ble_refresh",
        )
        client = GoveeH60A6Client(
            host=None,
            ble_transport=ble_transport,
            transport_mode=TRANSPORT_BLE_ONLY,
            command_delay_ms=0,
        )
        coord = GoveeH60A6Coordinator(hass, entry, client, poll_interval=60)
        main_light = GoveeH60A6MainLight(coord)
        center_light = GoveeH60A6CenterLight(coord)
        ring_light = GoveeH60A6RingLight(coord)
        seg3_light = GoveeH60A6SegmentLight(coord, 3)
        seg4_light = GoveeH60A6SegmentLight(coord, 4)
        refresh_btn = GoveeH60A6RefreshButton(coord)

        self.assertFalse(main_light.is_on)
        await refresh_btn.async_press()

        self.assertTrue(main_light.is_on)
        self.assertEqual(coord.state.brightness, 95)
        self.assertEqual(main_light.effect, "Scene: Christmas")
        self.assertTrue(center_light.is_on)
        self.assertEqual(center_light.rgb_color, (255, 101, 59))
        self.assertTrue(ring_light.is_on)
        self.assertTrue(seg3_light.is_on)
        self.assertEqual(seg3_light.rgb_color, (255, 101, 59))
        self.assertEqual(coord.state.segments[2].brightness, 100)
        self.assertEqual(coord.state.segments[3].brightness, 40)
        self.assertTrue(seg4_light.is_on)

        await coord.async_shutdown_tasks()

    async def test_main_light_turn_on_reliability(self) -> None:
        """Main light turn_on sends redundant UDP power and restores illumination if all segments were off."""
        from homeassistant.config_entries import ConfigEntry
        from homeassistant.core import HomeAssistant

        from custom_components.govee_h60a6_local.const import (
            CONF_HOST,
            CONF_TRANSPORT_MODE,
            TRANSPORT_WIFI_ONLY,
        )
        from custom_components.govee_h60a6_local.coordinator import GoveeH60A6Coordinator
        from custom_components.govee_h60a6_local.light import (
            GoveeH60A6CenterLight,
            GoveeH60A6MainLight,
            GoveeH60A6RingLight,
        )
        from custom_components.govee_h60a6_local.transport import GoveeH60A6Client

        hass = HomeAssistant()
        entry = ConfigEntry(
            entry_id="test_reliability",
            data={CONF_HOST: "127.0.0.1", CONF_TRANSPORT_MODE: TRANSPORT_WIFI_ONLY},
            unique_id="h60a6_reliability",
        )
        client = GoveeH60A6Client(
            host="127.0.0.1",
            hub=self.hub,
            transport_mode=TRANSPORT_WIFI_ONLY,
            command_delay_ms=0,
            lan_timeout=0.5,
        )
        coord = GoveeH60A6Coordinator(hass, entry, client, poll_interval=60)
        await coord.async_request_refresh()

        main_light = GoveeH60A6MainLight(coord)
        center_light = GoveeH60A6CenterLight(coord)
        ring_light = GoveeH60A6RingLight(coord)

        # 1. Wi-Fi turn(True) sends 2 UDP turn packets for sleep-wake reliability
        self.mock_device.received_commands.clear()
        await client.async_turn(True)
        await asyncio.sleep(0.05)
        turn_cmds = [
            m for m in self.mock_device.received_commands if m["cmd"] == "turn"
        ]
        self.assertEqual(len(turn_cmds), 2)
        self.assertTrue(all(m["data"]["value"] == 1 for m in turn_cmds))

        # 2. Turning off both ring and center, turning main off, then turning main back ON
        #    sends `turn(1)` + `colorwc` to restore illumination instead of staying black
        await ring_light.async_turn_off()
        await center_light.async_turn_off()
        await main_light.async_turn_off()
        await asyncio.sleep(0.05)
        self.assertFalse(ring_light.is_on)
        self.assertFalse(center_light.is_on)

        self.mock_device.received_commands.clear()
        await main_light.async_turn_on()
        await asyncio.sleep(0.05)
        self.assertTrue(main_light.is_on)
        self.assertTrue(ring_light.is_on)
        self.assertTrue(center_light.is_on)
        self.assertTrue(
            any(m["cmd"] == "turn" and m["data"]["value"] == 1 for m in self.mock_device.received_commands)
        )
        self.assertTrue(
            any(m["cmd"] == "colorwc" for m in self.mock_device.received_commands)
        )

        await coord.async_shutdown_tasks()

    async def test_async_load_h60a6_scenes_uses_aiofiles(self) -> None:
        """async_load_h60a6_scenes uses aiofiles when present, caches results, and feeds coordinator."""
        from unittest import mock
        from homeassistant.config_entries import ConfigEntry
        from homeassistant.core import HomeAssistant

        from custom_components.govee_h60a6_local import scenes as scenes_mod
        from custom_components.govee_h60a6_local.const import (
            CONF_HOST,
            CONF_TRANSPORT_MODE,
            TRANSPORT_WIFI_ONLY,
        )
        from custom_components.govee_h60a6_local.coordinator import GoveeH60A6Coordinator
        from custom_components.govee_h60a6_local.transport import GoveeH60A6Client

        opened_paths: list[str] = []

        class _FakeAsyncFile:
            def __init__(self, path: str, mode: str = "r", encoding: str = "utf-8") -> None:
                self._path = path
                self._mode = mode
                self._encoding = encoding

            async def __aenter__(self) -> "_FakeAsyncFile":
                opened_paths.append(self._path)
                return self

            async def __aexit__(self, *_args: Any) -> None:
                return None

            async def read(self) -> str:
                with open(self._path, self._mode, encoding=self._encoding) as fp:
                    return fp.read()

        fake_aiofiles = types.ModuleType("aiofiles")
        fake_aiofiles.open = lambda path, mode="r", encoding="utf-8": _FakeAsyncFile(  # type: ignore[attr-defined]
            path, mode, encoding
        )

        # Reset module cache so aiofiles path is exercised cleanly
        scenes_mod._CACHED_SCENES = None
        with mock.patch.dict(sys.modules, {"aiofiles": fake_aiofiles}):
            loaded = await scenes_mod.async_load_h60a6_scenes()
            self.assertEqual(len(loaded), 86)
            self.assertIn("Scene: Sunrise", loaded)
            self.assertEqual(len(opened_paths), 1)
            self.assertEqual(opened_paths[0], scenes_mod.SCENES_FILE)

            # Second call uses in-memory cache without reopening file
            loaded_cached = await scenes_mod.async_load_h60a6_scenes()
            self.assertEqual(len(loaded_cached), 86)
            self.assertEqual(len(opened_paths), 1)

            # Missing file falls back cleanly to built-in NATIVE_SCENES without raising
            missing = await scenes_mod.async_load_h60a6_scenes(
                "/tmp/nonexistent_h60a6_scenes_file.json"
            )
            self.assertIn("Scene: Aurora", missing)

        # Preloaded scenes passed to coordinator avoid calling sync load_h60a6_scenes
        hass = HomeAssistant()
        entry = ConfigEntry(
            entry_id="test_preloaded_scenes",
            data={CONF_HOST: "127.0.0.1", CONF_TRANSPORT_MODE: TRANSPORT_WIFI_ONLY},
            unique_id="h60a6_preloaded_scenes",
        )
        client = GoveeH60A6Client(
            host="127.0.0.1",
            hub=self.hub,
            transport_mode=TRANSPORT_WIFI_ONLY,
            command_delay_ms=0,
        )
        with mock.patch(
            "custom_components.govee_h60a6_local.coordinator.load_h60a6_scenes",
            side_effect=AssertionError("sync load should not be called"),
        ):
            coord = GoveeH60A6Coordinator(hass, entry, client, scenes=loaded)
        self.assertEqual(len(coord.scenes), 86)
        await coord.async_shutdown_tasks()


if __name__ == "__main__":
    unittest.main()
