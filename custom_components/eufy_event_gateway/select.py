"""Camera and HomeBase selection controls for Eufy Mega Security.

The coordinator owns normalized device state, while these entities map Home
Assistant labels to gateway command values. Selection changes are published
from confirmed gateway responses and never represent optimistic local state.
"""

from __future__ import annotations

from typing import Any, ClassVar

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import EufyGatewayConfigEntry
from .client import GatewayClientError
from .const import ALARM_TONES, DOMAIN, GUARD_MODES, NVR_LAYOUT_CELLS, NVR_LAYOUTS
from .coordinator import EufyGatewayCoordinator
from .guard_mode_options import guard_mode_label, guard_mode_options
from .preferences import camera_preference_value
from .lock import EufyLockSettingEntity
from .entity import EufyGatewayEntity, EufyStationEntity


NIGHT_VISION_MODE_KEYS = {
    "Off": "off",
    "Colour": "colour",
    "Infrared": "infrared",
    "Auto night vision": "auto_night_vision",
    "Infrared on": "infrared_on",
    "Spotlight": "spotlight",
    "Standard": "standard",
    "Auto Infrared": "auto_infrared",
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EufyGatewayConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create reported night-vision and managed HomeBase selects."""
    coordinator = entry.runtime_data.coordinator
    known_lock_volumes: set[str] = set()
    known_lock_delays: set[str] = set()
    known_preferences: set[tuple[str, str]] = set()

    def add_preferences() -> None:
        for serial, lock in getattr(coordinator, "locks", {}).items():
            volume = lock.get("settings", {}).get("volume")
            if serial not in known_lock_volumes and type(volume) is int and 0 <= volume <= 3:
                known_lock_volumes.add(serial)
                async_add_entities([EufyLockVolumeSelect(coordinator, serial)])
            if serial not in known_lock_delays and "autoLockDelaySeconds" in lock.get("settings", {}):
                known_lock_delays.add(serial)
                async_add_entities([EufyLockAutoLockDelaySelect(coordinator, serial)])
        for serial, camera in coordinator.cameras.items():
            for name in ("watermark", "recordingQuality", "soundType", "streamingQuality"):
                key = (serial, name)
                if key not in known_preferences and camera_preference_value(camera, name) is not None:
                    known_preferences.add(key)
                    async_add_entities([EufyCameraPreferenceSelect(coordinator, serial, name)])

    add_preferences()
    entry.async_on_unload(coordinator.async_add_listener(add_preferences))
    registry = er.async_get(hass)
    known_stations: set[str] = set()
    known_night_vision: set[str] = set()
    known_streaming_quality: set[str] = set()
    known_nvr_views: set[str] = set()
    known_multiview_lenses: set[str] = set()
    known_layout_cells: set[str] = set()
    known_layouts: set[str] = set()

    def add_new() -> None:
        for serial, camera in coordinator.cameras.items():
            if camera.get("nvrViewOptions") and serial not in known_nvr_views:
                known_nvr_views.add(serial)
                async_add_entities([EufyNvrViewSelect(coordinator, serial)])
            if camera.get("nvrMultiViewLensOptions") and serial not in known_multiview_lenses:
                known_multiview_lenses.add(serial)
                async_add_entities([EufyNvrMultiViewLensSelect(coordinator, serial)])
            if camera.get("nvrLayoutLenses") in (1, 2) and serial not in known_layout_cells:
                known_layout_cells.add(serial)
                async_add_entities([EufyNvrLayoutCellSelect(coordinator, serial)])
                station = camera.get("stationSerial")
                if isinstance(station, str) and station and station not in known_layouts:
                    known_layouts.add(station)
                    async_add_entities([EufyNvrLayoutSelect(coordinator, station)])
            if camera.get("autoNightVisionControlSupported") is not True:
                continue
            obsolete_unique_id = f"{serial}_night_vision"
            for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
                if (
                    entity.domain == "select"
                    and entity.platform == DOMAIN
                    and entity.unique_id == obsolete_unique_id
                ):
                    registry.async_remove(entity.entity_id)
        serials = {
            serial
            for serial, station in coordinator.stations.items()
            if station.get("guardModeControlSupported") is True
        } - known_stations
        if serials:
            known_stations.update(serials)
            entities = []
            for serial in sorted(serials):
                entities.append(EufyGuardModeSelect(coordinator, serial))
                if coordinator.stations[serial].get("controlsSupported") is True:
                    entities.append(EufyAlarmToneSelect(coordinator, serial))
            async_add_entities(entities)
        camera_serials = {
            serial
            for serial, camera in coordinator.cameras.items()
            if camera.get("nightVisionControlSupported") is True
            and camera.get("nightVisionMode") in _night_vision_modes(camera)
        } - known_night_vision
        if camera_serials:
            known_night_vision.update(camera_serials)
            async_add_entities(
                EufyNightVisionSelect(coordinator, serial)
                for serial in sorted(camera_serials)
            )

        quality_serials = {
            serial
            for serial, camera in coordinator.cameras.items()
            if camera.get("streamingQualityControlSupported") is True
            and isinstance(camera.get("reportedSettings"), dict)
            and type(camera["reportedSettings"].get("streamingQualityTier")) is int
            and camera["reportedSettings"].get("streamingQualityTier")
            in _streaming_quality_modes(camera)
        } - known_streaming_quality
        if quality_serials:
            known_streaming_quality.update(quality_serials)
            async_add_entities(
                EufyStreamingQualitySelect(coordinator, serial)
                for serial in sorted(quality_serials)
            )

    add_new()
    entry.async_on_unload(coordinator.async_add_listener(add_new))


class EufyNightVisionSelect(EufyGatewayEntity, SelectEntity):
    """Expose reported night-vision modes for provider-supported camera routes."""

    _attr_translation_key = "camera_night_vision"

    def __init__(self, coordinator: EufyGatewayCoordinator, serial: str) -> None:
        """Bind the select to a camera with a confirmed control route."""
        EufyGatewayEntity.__init__(self, coordinator, serial)
        SelectEntity.__init__(self)
        self._attr_unique_id = f"{serial}_night_vision"

    @property
    def available(self) -> bool:
        """Withdraw a discovered select when its gateway admission is withdrawn."""
        return super().available and self.camera.get("nightVisionControlSupported") is True

    @property
    def current_option(self) -> str | None:
        """Return the camera-reported night-vision mode."""
        mode = self.camera.get("nightVisionMode")
        return _night_vision_modes(self.camera).get(mode) if isinstance(mode, int) else None

    @property
    def options(self) -> list[str]:
        """Return only the night modes this camera reports it can use."""
        return list(_night_vision_modes(self.camera).values())

    async def async_select_option(self, option: str) -> None:
        """Set the mode and publish it only after cloud readback confirms it."""
        mode = next(
            (value for value, label in _night_vision_modes(self.camera).items() if label == option),
            None,
        )
        if mode is None:
            raise HomeAssistantError(f"Unsupported night-vision mode: {option}")
        try:
            camera = await self.coordinator.client.set_camera_night_vision(
                self.serial, mode,
                **({"nvr": True} if self.camera.get("nvrLiveControlsSupported") is True else {}),
            )
            self.coordinator.async_set_camera(camera)
        except GatewayClientError as error:
            raise HomeAssistantError(
                f"Could not change night-vision mode: {error}"
            ) from error


def _night_vision_modes(camera: dict[str, Any]) -> dict[int, str]:
    """Return the camera-specific value and label pairs supplied by the gateway."""
    raw_modes = camera.get("nightVisionModes")
    if not isinstance(raw_modes, list):
        return {}
    modes: dict[int, str] = {}
    for raw_mode in raw_modes:
        if not isinstance(raw_mode, dict):
            continue
        value = raw_mode.get("value")
        name = raw_mode.get("name")
        if (
            isinstance(value, int)
            and not isinstance(value, bool)
            and isinstance(name, str)
            and name in NIGHT_VISION_MODE_KEYS
        ):
            modes[value] = NIGHT_VISION_MODE_KEYS[name]
    return modes


class EufyStreamingQualitySelect(EufyGatewayEntity, SelectEntity):
    """Expose an owned camera's live-quality preference using gateway-confirmed state.

    The coordinator owns state and discovery. This entity never changes recorded
    quality. A confirmed preference is not a measurement of delivered resolution.
    Experimental controls start disabled and are withdrawn when admission fails.
    An active-stream preference is accepted for that connection only. Its value
    becomes unknown when live view ends and does not describe a saved setting.
    """

    _attr_translation_key = "camera_streaming_quality"

    def __init__(self, coordinator: EufyGatewayCoordinator, serial: str) -> None:
        """Bind the select to one camera admitted by its provider."""
        EufyGatewayEntity.__init__(self, coordinator, serial)
        SelectEntity.__init__(self)
        self._attr_unique_id = f"{serial}_streaming_quality"
        if self.camera.get("model") == "T8170" or self.camera.get("streamingQualityControlScope") == "active_stream":
            self._attr_entity_registry_enabled_default = False
            self._attr_translation_key = "camera_streaming_quality_experimental"

    @property
    def available(self) -> bool:
        """Withdraw a discovered select when its gateway admission is withdrawn."""
        return super().available and self.camera.get("streamingQualityControlSupported") is True

    @property
    def current_option(self) -> str | None:
        """Return the fresh reported preference rather than an inferred video resolution."""
        settings = self.camera.get("reportedSettings")
        quality = settings.get("streamingQualityTier") if isinstance(settings, dict) else None
        if not isinstance(quality, int) or isinstance(quality, bool):
            return None
        return _streaming_quality_modes(self.camera).get(quality)

    @property
    def options(self) -> list[str]:
        """Return only the exact model's gateway-supplied native choices."""
        return list(_streaming_quality_modes(self.camera).values())

    async def async_select_option(self, option: str) -> None:
        """Publish device readback or a correlated active-stream reply, as the route requires."""
        quality = next(
            (value for value, label in _streaming_quality_modes(self.camera).items() if label == option),
            None,
        )
        if quality is None:
            raise HomeAssistantError(f"Unsupported streaming quality: {option}")
        try:
            camera = await self.coordinator.client.set_camera_streaming_quality(
                self.serial, quality,
                **({"nvr": True} if self.camera.get("nvrLiveControlsSupported") is True else {}),
            )
            self.coordinator.async_set_camera(camera)
        except GatewayClientError as error:
            raise HomeAssistantError(
                f"Could not change streaming quality: {error}"
            ) from error


def _streaming_quality_modes(camera: dict[str, Any]) -> dict[int, str]:
    """Validate exact native names before translating model-specific choices."""
    names = {
        "Auto": "auto", "HD (720P)": "hd",
        "Full HD (1080P)": "full_hd", "2K": "2k", "3K": "3k",
        "Medium": "medium", "High": "high", "Low": "low", "Highest": "highest", "Ultra 4K": "ultra_4k",
    }
    raw_modes = camera.get("streamingQualityModes")
    if not isinstance(raw_modes, list):
        return {}
    modes: dict[int, str] = {}
    for mode in raw_modes:
        if not isinstance(mode, dict):
            continue
        value, name = mode.get("value"), mode.get("name")
        if (
            isinstance(value, int)
            and not isinstance(value, bool)
            and (0 <= value <= 3 or value == 4 and name in ("Highest", "Ultra 4K")
                 and camera.get("model") == "T8416" and camera.get("nvrLiveControlsSupported") is True)
            and isinstance(name, str)
            and name in names
            and (name != "3K" or value == 3 and camera.get("model") == "T8170")
        ):
            modes[value] = names[name]
    return modes


class _GuardModeOptions(list[str]):
    """Expose canonical labels for one station snapshot to Home Assistant.

    Membership also accepts case variants of validated custom titles so the
    select service can dispatch them without changing published options.
    """

    def __init__(self, labels: dict[int, str]) -> None:
        """Index account-defined titles after shared collision validation."""
        super().__init__(labels.values())
        self._custom = {
            label.casefold(): mode
            for mode, label in labels.items()
            if mode in (3, 4, 5) and label != GUARD_MODES[mode]
        }

    def __contains__(self, option: object) -> bool:
        """Accept canonical tokens and unambiguous custom title variants."""
        return super().__contains__(option) or (
            isinstance(option, str) and self.custom_mode(option) is not None
        )

    def custom_mode(self, option: str) -> int | None:
        """Resolve a custom title without changing whitespace or state spelling."""
        return self._custom.get(option.casefold())


class EufyGuardModeSelect(EufyStationEntity, SelectEntity):
    """Expose the configured Eufy policy for one HomeBase.

    This entity intentionally reports the selected policy, including Schedule
    and Geofencing. The separate effective-mode sensor reports the mode that is
    active after those policies have been evaluated.
    """

    _attr_translation_key = "eufy_guard_mode_select"
    def __init__(self, coordinator: EufyGatewayCoordinator, serial: str) -> None:
        """Create a configured guard-mode select for one HomeBase."""
        EufyStationEntity.__init__(self, coordinator, serial)
        SelectEntity.__init__(self)
        self._attr_unique_id = f"{serial}_guard_mode"

    @property
    def options(self) -> list[str]:
        """Return built-in tokens plus confirmed account-defined custom names."""
        return _GuardModeOptions(guard_mode_options(self.station))

    @property
    def current_option(self) -> str | None:
        """Return the configured policy, not the effective scheduled mode."""
        mode = self.station.get("guardMode")
        return guard_mode_label(self.station, mode)

    async def async_select_option(self, option: str) -> None:
        """Set a guard policy and publish it only after gateway confirmation."""
        labels = guard_mode_options(self.station)
        mode = next((value for value, label in labels.items() if label == option), None)
        if mode is None:
            mode = _GuardModeOptions(labels).custom_mode(option)
        if mode is None:
            mode = next(
                (value for value, label in GUARD_MODES.items() if label == option), None
            )
        if mode is None:
            raise HomeAssistantError(f"Unsupported HomeBase guard mode: {option}")
        try:
            self.set_confirmed_station(
                await self.coordinator.client.set_station_guard_mode(self.serial, mode)
            )
        except GatewayClientError as error:
            raise HomeAssistantError(
                f"Could not change HomeBase guard mode: {error}"
            ) from error


class EufyAlarmToneSelect(EufyStationEntity, SelectEntity):
    """Expose and command the confirmed alarm sound for one HomeBase.

    The entity shares coordinator-owned station state with the other HomeBase
    controls and updates that state only from the gateway command response.
    """

    _attr_translation_key = "eufy_alarm_tone_select"
    _attr_options: ClassVar[list[str]] = list(ALARM_TONES.values())

    def __init__(self, coordinator: EufyGatewayCoordinator, serial: str) -> None:
        """Create an alarm-tone select for one HomeBase."""
        EufyStationEntity.__init__(self, coordinator, serial)
        SelectEntity.__init__(self)
        self._attr_unique_id = f"{serial}_alarm_tone"

    @property
    def current_option(self) -> str | None:
        """Return the confirmed alarm tone label."""
        tone = self.station.get("alarmTone")
        return ALARM_TONES.get(tone) if isinstance(tone, int) else None

    async def async_select_option(self, option: str) -> None:
        """Set the alarm tone and publish it only after gateway confirmation."""
        tone = next(
            (value for value, label in ALARM_TONES.items() if label == option), None
        )
        if tone is None:
            raise HomeAssistantError(f"Unsupported HomeBase alarm tone: {option}")
        try:
            self.set_confirmed_station(
                await self.coordinator.client.set_station_alarm_tone(self.serial, tone)
            )
        except GatewayClientError as error:
            raise HomeAssistantError(
                f"Could not change HomeBase alarm tone: {error}"
            ) from error


class EufyCameraPreferenceSelect(EufyGatewayEntity, SelectEntity):
    """Expose admitted native choices with confirmed state owned by the gateway."""

    def __init__(self, coordinator: EufyGatewayCoordinator, serial: str, name: str) -> None:
        """Bind a reviewed enum to one camera, preserving its native numeric values."""
        EufyGatewayEntity.__init__(self, coordinator, serial)
        SelectEntity.__init__(self)
        self.preference = name
        self._attr_unique_id = f"{serial}_preference_{name}"
        choices = {
            "watermark": ([0, 1, 2], ["off", "timestamp", "timestamp_logo"], "camera_watermark"),
            "recordingQuality": ([2, 3], ["medium", "high"], "camera_recording_quality"),
            "soundType": ([128, 256], ["all_sound", "crying"], "camera_sound_type"),
        }
        if coordinator.cameras.get(serial, {}).get("careMonitor") is True:
            choices["recordingQuality"] = ([1, 2, 3, 4], ["hd_720p", "full_hd_1080p", "two_k", "four_k"], "care_recording_quality")
            choices["streamingQuality"] = ([0, 1, 2, 3, 4], ["auto", "hd_720p", "full_hd_1080p", "two_k", "four_k"], "care_streaming_quality")
        self._values, self._attr_options, self._attr_translation_key = choices[name]

    @property
    def available(self) -> bool:
        """Require a current gateway preference route and readable state."""
        return super().available and self.current_option is not None

    @property
    def current_option(self) -> str | None:
        """Map only a known native value to its corresponding choice."""
        value = camera_preference_value(self.camera, self.preference)
        return self._attr_options[self._values.index(value)] if value in self._values else None

    async def async_select_option(self, option: str) -> None:
        """Publish a choice only after the gateway confirms it on the camera."""
        if option not in self._attr_options:
            raise HomeAssistantError("Unknown camera preference option")
        try:
            camera = await self.coordinator.client.set_camera_preference(self.serial, self.preference, self._values[self._attr_options.index(option)])
            self.coordinator.async_set_camera(camera)
        except GatewayClientError as error:
            raise HomeAssistantError(f"Could not change camera preference: {error}") from error


class EufyLockVolumeSelect(EufyLockSettingEntity, SelectEntity):
    """Expose audible E30 levels while leaving native mute outside write authority."""

    _attr_translation_key = "lock_volume"
    _attr_options = ["low", "medium", "high"]

    def __init__(self, coordinator: EufyGatewayCoordinator, serial: str) -> None:
        """Bind the volume control to the lock's shared settings observation."""
        super().__init__(coordinator, serial, "volume")

    @property
    def available(self) -> bool:
        """Keep the select unavailable while the native app has sound disabled."""
        return super().available and type(self.setting_value) is int and self.setting_value in (1, 2, 3)

    @property
    def current_option(self) -> str | None:
        """Translate only a reported audible enum."""
        value = self.setting_value
        return self._attr_options[value - 1] if type(value) is int and 1 <= value <= 3 else None

    async def async_select_option(self, option: str) -> None:
        """Await confirmed volume instead of optimistically changing the label."""
        if option not in self._attr_options:
            raise HomeAssistantError("Unsupported lock sound level")
        await self.async_set_setting(self._attr_options.index(option) + 1)


class EufyLockAutoLockDelaySelect(EufyLockSettingEntity, SelectEntity):
    """Expose reviewed E30 timer choices without changing automatic-lock enablement.

    The coordinator owns observations and expiry. The gateway preserves schedules
    and confirms each change before this entity publishes a selected option.
    """

    _attr_translation_key = "lock_auto_lock_delay"
    _attr_options = ["30", "60", "90", "120", "150", "180", "300"]

    def __init__(self, coordinator: EufyGatewayCoordinator, serial: str) -> None:
        """Bind the delay to the lock's device-settings observation lifetime."""
        super().__init__(coordinator, serial, "autoLockDelaySeconds")

    @property
    def available(self) -> bool:
        """Require fresh settings and a value represented by the reviewed choices."""
        return super().available and self.current_option is not None

    @property
    def current_option(self) -> str | None:
        """Keep unknown and unoffered native timers unavailable rather than rounding."""
        value = self.setting_value
        return str(value) if type(value) is int and str(value) in self._attr_options else None

    async def async_select_option(self, option: str) -> None:
        """Request a mapped integer and await the gateway's independent confirmation."""
        if option not in self._attr_options:
            raise HomeAssistantError("Unsupported auto-lock delay")
        await self.async_set_setting(int(option))


class EufyNvrMultiViewLensSelect(EufyGatewayEntity, SelectEntity):
    """Own the HA choice of which lens a camera shows in its NVR's multi-view cell.

    It is separate from Camera view, so the multi-view's cell never changes
    under a viewer. The gateway refuses a change while the multi-view is open,
    and holds the choice in memory until it restarts.
    """

    _attr_translation_key = "nvr_multiview_lens"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: EufyGatewayCoordinator, serial: str) -> None:
        """Bind the choice to one camera that offers two lenses for the multi-view."""
        EufyGatewayEntity.__init__(self, coordinator, serial)
        SelectEntity.__init__(self)
        self._attr_unique_id = f"{serial}_nvr_multiview_lens"

    @property
    def available(self) -> bool:
        """Withdraw the choice when the multi-view or this camera's cell is absent."""
        return super().available and bool(self.options)

    @property
    def options(self) -> list[str]:
        """Offer only the gateway's exact two-lens choice."""
        return ["fixed", "movable"] if self.camera.get("nvrMultiViewLensOptions") == ["Fixed", "Movable"] else []

    @property
    def current_option(self) -> str | None:
        """Return the chosen lens for the next multi-view call."""
        selected = self.camera.get("nvrMultiViewLens")
        return self.options[selected] if type(selected) is int and 0 <= selected < len(self.options) else None

    async def async_select_option(self, option: str) -> None:
        """Ask the gateway to change the choice, without optimism."""
        if option not in self.options:
            raise HomeAssistantError("Unavailable multi-view lens")
        try:
            camera = await self.coordinator.client.set_nvr_multiview_lens(self.serial, self.options.index(option))
            self.coordinator.async_set_camera(camera)
        except GatewayClientError as error:
            raise HomeAssistantError(str(error)) from error


class EufyNvrLayoutSelect(EufyStationEntity, SelectEntity):
    """Own the HA choice of layout for an NVR's Layout camera.

    Auto lets the gateway pick the layout with the fewest cells for the cameras
    chosen. A chosen layout too small for them is refused and the choice stays.
    The Layout camera owns the choice; this select changes it through that
    camera, so it is available only while the camera is enabled.
    """

    _attr_translation_key = "nvr_layout"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_entity_registry_enabled_default = False
    _attr_options = list(NVR_LAYOUTS)

    def __init__(self, coordinator: EufyGatewayCoordinator, serial: str) -> None:
        """Bind the choice to one NVR."""
        EufyStationEntity.__init__(self, coordinator, serial)
        SelectEntity.__init__(self)
        self._attr_unique_id = f"{serial}_nvr_layout"

    @property
    def available(self) -> bool:
        """Offer the choice while the NVR's Layout camera is there to take it."""
        camera = self.coordinator.nvr_layout_cameras.get(self.serial)
        return super().available and camera is not None and camera.available

    @property
    def current_option(self) -> str | None:
        """Return the layout chosen for the NVR's Layout camera."""
        return self.coordinator.nvr_layouts.get(self.serial, {}).get("layout", "auto")

    async def async_select_option(self, option: str) -> None:
        """Change the layout for every viewer, keeping the cameras chosen."""
        camera = self.coordinator.nvr_layout_cameras.get(self.serial)
        if option not in NVR_LAYOUTS or camera is None:
            raise HomeAssistantError("Unavailable layout")
        cells = [tuple(cell) for cell in self.coordinator.nvr_layouts.get(self.serial, {}).get("cells", [])]
        if option != "auto" and len(cells) > NVR_LAYOUT_CELLS[option]:
            raise HomeAssistantError(f"That layout holds {NVR_LAYOUT_CELLS[option]} cameras; {len(cells)} are chosen")
        await camera.async_apply_layout(option, cells)


class EufyNvrLayoutCellSelect(EufyGatewayEntity, SelectEntity):
    """Own whether a camera is in its NVR's Layout camera, and with which lens.

    Off or On, or for an S4 Off, Fixed or Movable. Cameras take cells in channel
    order, whatever order they are chosen in. The Layout camera owns the
    choice; this select changes it through that camera.
    """

    _attr_translation_key = "nvr_layout_cell"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: EufyGatewayCoordinator, serial: str) -> None:
        """Bind the choice to one camera a layout can hold."""
        EufyGatewayEntity.__init__(self, coordinator, serial)
        SelectEntity.__init__(self)
        self._attr_unique_id = f"{serial}_nvr_layout_cell"

    @property
    def _station(self) -> str | None:
        station = self.camera.get("stationSerial")
        return station if isinstance(station, str) and station else None

    @property
    def available(self) -> bool:
        """Offer the choice while the camera can be in a layout and the NVR's Layout camera is there."""
        camera = self.coordinator.nvr_layout_cameras.get(self._station or "")
        return super().available and bool(self.options) and camera is not None and camera.available

    @property
    def options(self) -> list[str]:
        """Off and On, or Off and each lens for a camera with two."""
        lenses = self.camera.get("nvrLayoutLenses")
        return ["off", "fixed", "movable"] if lenses == 2 else ["off", "on"] if lenses == 1 else []

    @property
    def current_option(self) -> str | None:
        """Return whether, and with which lens, this camera is in the layout."""
        for serial, lens in self.coordinator.nvr_layouts.get(self._station or "", {}).get("cells", []):
            if serial == self.serial:
                return (lens or "fixed") if "fixed" in self.options else "on"
        return "off" if self.options else None

    async def async_select_option(self, option: str) -> None:
        """Add, remove or change this camera's cell for every viewer."""
        camera = self.coordinator.nvr_layout_cameras.get(self._station or "")
        if option not in self.options or camera is None:
            raise HomeAssistantError("Unavailable layout choice")
        choice = self.coordinator.nvr_layouts.get(self._station or "", {"layout": "auto", "cells": []})
        cells = [tuple(cell) for cell in choice.get("cells", []) if cell[0] != self.serial]
        if option != "off":
            cells.append((self.serial, option if option in ("fixed", "movable") else None))
        await camera.async_apply_layout(choice.get("layout", "auto"), cells)


class EufyNvrViewSelect(EufyGatewayEntity, SelectEntity):
    """Own the HA choice for the next normal source, never a physical lens state.

    The gateway rejects changes while media or a control owns the camera. The
    coordinator replaces this in-memory preference only from gateway responses.
    """

    _attr_translation_key = "nvr_camera_view"

    def __init__(self, coordinator: EufyGatewayCoordinator, serial: str) -> None:
        """Bind the preference to one default-off exact model profile."""
        EufyGatewayEntity.__init__(self, coordinator, serial)
        SelectEntity.__init__(self)
        self._attr_unique_id = f"{serial}_nvr_camera_view"

    @property
    def available(self) -> bool:
        """Withdraw the choice when its experimental profile is absent."""
        return super().available and bool(self.options)

    @property
    def options(self) -> list[str]:
        """Map only the admitted model-specific choices."""
        labels = {"Fixed": "fixed", "Movable": "movable", "Both": "both", "Wide": "wide", "Telephoto": "telephoto"}
        raw = self.camera.get("nvrViewOptions")
        if raw not in (["Fixed", "Movable"], ["Fixed", "Movable", "Both"], ["Wide", "Telephoto"]):
            return []
        return [labels[value] for value in raw]

    @property
    def current_option(self) -> str | None:
        """Return the next-start preference, not an observed physical lens."""
        selected = self.camera.get("nvrSelectedView")
        return self.options[selected] if type(selected) is int and 0 <= selected < len(self.options) else None

    async def async_select_option(self, option: str) -> None:
        """Ask the gateway to change an idle source preference without optimism."""
        if option not in self.options:
            raise HomeAssistantError("Unavailable camera view")
        try:
            camera = await self.coordinator.client.set_nvr_view(self.serial, self.options.index(option))
            self.coordinator.async_set_camera(camera)
        except GatewayClientError as error:
            raise HomeAssistantError(str(error)) from error
