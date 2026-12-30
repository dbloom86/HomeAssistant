"""Confirmed camera switch controls for Eufy Mega Security.

The gateway owns protocol writes and cloud readback. This platform creates a
switch only when a camera reports the corresponding setting and has a complete
control route, then publishes state only from the confirmed gateway response.
"""

from __future__ import annotations

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from . import EufyGatewayConfigEntry
from .client import GatewayClientError
from .coordinator import EufyGatewayCoordinator
from .entity import EufyGatewayEntity, EufyStationEntity
from .preferences import camera_preference_value
from homeassistant.helpers.entity import EntityCategory
from .lock import EufyLockSettingEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EufyGatewayConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create reported camera switches as supported devices enter inventory."""
    coordinator = entry.runtime_data.coordinator
    known_lock_settings: set[tuple[str, str]] = set()
    known_chimes: set[str] = set()
    known_preferences: set[tuple[str, str]] = set()
    known_enabled: set[str] = set()
    known_motion: set[str] = set()
    known_audio_recording: set[str] = set()
    known_auto_night_vision: set[str] = set()
    known_live_audio: set[str] = set()
    known_multiview_doorbells: set[str] = set()

    def add_new() -> None:
        for serial, station in getattr(coordinator, "stations", {}).items():
            if serial not in known_multiview_doorbells and station.get("nvrMultiViewDoorbellSupported") is True:
                known_multiview_doorbells.add(serial)
                async_add_entities([EufyNvrMultiViewDoorbellSwitch(coordinator, serial)])
        for serial, lock in getattr(coordinator, "locks", {}).items():
            for setting in ("autoLock", "notifications", "lockedNotifications", "unlockedNotifications"):
                key = (serial, setting)
                if key not in known_lock_settings and type(lock.get("settings", {}).get(setting)) is bool:
                    known_lock_settings.add(key)
                    async_add_entities([EufyLockSettingSwitch(coordinator, serial, setting)])
        for serial, camera in coordinator.cameras.items():
            settings = camera.get("reportedSettings")
            if serial not in known_chimes and camera.get("homebaseChimeControlSupported") is True and isinstance(settings, dict) and type(settings.get("homebaseChimeEnabled")) is bool:
                known_chimes.add(serial)
                async_add_entities([EufyDoorbellChimeSwitch(coordinator, serial)])
            for name in ("microphone", "speaker", "imageFlipped", "preRecording", "soundDetection", "statusLed", "soundRoundLook", "enhanceLighting", "continuousRecording", "rtspPublication", "audioRecording", "motionDetection", "aiTracking", "cruise", "temperatureMonitoring"):
                key = (serial, name)
                if key not in known_preferences and camera_preference_value(camera, name) is not None:
                    known_preferences.add(key)
                    async_add_entities([EufyCameraPreferenceSwitch(coordinator, serial, name)])
        serials = {
            serial
            for serial, camera in coordinator.cameras.items()
            if camera.get("enableControlSupported") is True
            and isinstance(camera.get("enabled"), bool)
        } - known_enabled
        if serials:
            known_enabled.update(serials)
            async_add_entities(
                EufyCameraEnabledSwitch(coordinator, serial)
                for serial in sorted(serials)
            )
        motion_serials = {
            serial
            for serial, camera in coordinator.cameras.items()
            if camera.get("motionDetectionControlSupported") is True
            and isinstance(camera.get("motionDetectionEnabled"), bool)
        } - known_motion
        if motion_serials:
            known_motion.update(motion_serials)
            async_add_entities(
                EufyCameraMotionSwitch(coordinator, serial)
                for serial in sorted(motion_serials)
            )
        audio_serials = {
            serial
            for serial, camera in coordinator.cameras.items()
            if camera.get("audioRecordingControlSupported") is True
            and isinstance(camera.get("audioSettings"), dict)
            and isinstance(camera["audioSettings"].get("recordingEnabled"), bool)
        } - known_audio_recording
        if audio_serials:
            known_audio_recording.update(audio_serials)
            async_add_entities(
                EufyAudioRecordingSwitch(coordinator, serial)
                for serial in sorted(audio_serials)
            )
        live_audio_serials = {
            serial
            for serial, camera in coordinator.cameras.items()
            if camera.get("liveAudioSupported") is True and camera.get("streamSupported") is True
        } - known_live_audio
        if live_audio_serials:
            known_live_audio.update(live_audio_serials)
            async_add_entities(
                EufyLiveAudioSwitch(coordinator, serial)
                for serial in sorted(live_audio_serials)
            )
        auto_night_vision_serials = {
            serial
            for serial, camera in coordinator.cameras.items()
            if camera.get("autoNightVisionControlSupported") is True
            and isinstance(camera.get("autoNightVisionEnabled"), bool)
        } - known_auto_night_vision
        if auto_night_vision_serials:
            known_auto_night_vision.update(auto_night_vision_serials)
            async_add_entities(
                EufyAutoNightVisionSwitch(coordinator, serial)
                for serial in sorted(auto_night_vision_serials)
            )

    add_new()
    entry.async_on_unload(coordinator.async_add_listener(add_new))


class EufyCameraEnabledSwitch(EufyGatewayEntity, SwitchEntity):
    """Expose reported master enablement through the coordinator's confirmed writes.

    The exact C35 trial starts disabled. Its reported setting is separate from
    physical confirmation that the camera stopped or resumed monitoring. While
    its accepted change is pending, the C35 switch withdraws availability and
    refuses another request instead of encouraging a second click.
    """

    _attr_translation_key = "camera_enabled"

    def __init__(self, coordinator: EufyGatewayCoordinator, serial: str) -> None:
        """Bind the switch to a camera with a verified control route."""
        EufyGatewayEntity.__init__(self, coordinator, serial)
        SwitchEntity.__init__(self)
        self._attr_unique_id = f"{serial}_camera_enabled"
        if (self.camera.get("model") == "T8110" and self.camera.get("deviceType") == 10035) or (
            self.camera.get("model") == "T8171" and self.camera.get("deviceType") == 88
            and self.camera.get("stationSerial") not in (None, "", serial)
        ):
            self._attr_entity_registry_enabled_default = False
            self._attr_translation_key = "camera_enabled_experimental"

    @property
    def available(self) -> bool:
        """Withdraw a C35 switch until its accepted change finishes confirmation."""
        return (super().available and self.camera.get("enableControlSupported") is True
                and not self._c35_enablement_pending())

    def _c35_enablement_pending(self) -> bool:
        """Keep the pending guard specific to the exact experimental C35 identity."""
        return (self.camera.get("model") == "T8110"
                and self.camera.get("deviceType") == 10035
                and self.coordinator.camera_controls.pending(self.serial, "enabled"))

    @property
    def extra_state_attributes(self) -> dict[str, bool]:
        """Distinguish an accepted request from the confirmed switch value."""
        return {"setting_update_pending": self.coordinator.camera_controls.pending(
            self.serial, "enabled"
        )}

    @property
    def is_on(self) -> bool | None:
        """Return the latest camera-reported enablement state."""
        value = self.camera.get("enabled")
        return value if isinstance(value, bool) else None

    async def async_turn_on(self, **kwargs: object) -> None:
        """Accept camera enablement without waiting for confirmation."""
        await self._async_set_enabled(True)

    async def async_turn_off(self, **kwargs: object) -> None:
        """Accept camera disablement without waiting for confirmation."""
        await self._async_set_enabled(False)

    async def _async_set_enabled(self, enabled: bool) -> None:
        if self._c35_enablement_pending():
            raise HomeAssistantError(
                "The C35 setting change is still pending. No additional request was accepted."
            )
        self.coordinator.submit_camera_control(self.serial, "enabled", enabled)



class EufyCameraMotionSwitch(EufyGatewayEntity, SwitchEntity):
    """Expose the persistent camera motion-detection setting."""

    _attr_translation_key = "camera_motion_detection"

    def __init__(self, coordinator: EufyGatewayCoordinator, serial: str) -> None:
        """Bind the switch to a camera with verified motion control."""
        EufyGatewayEntity.__init__(self, coordinator, serial)
        SwitchEntity.__init__(self)
        self._attr_unique_id = f"{serial}_camera_motion_detection"

    @property
    def extra_state_attributes(self) -> dict[str, bool]:
        """Distinguish an accepted request from the confirmed switch value."""
        return {"setting_update_pending": self.coordinator.camera_controls.pending(
            self.serial, "motion"
        )}

    @property
    def is_on(self) -> bool | None:
        """Return the latest camera-reported motion setting."""
        value = self.camera.get("motionDetectionEnabled")
        return value if isinstance(value, bool) else None

    async def async_turn_on(self, **kwargs: object) -> None:
        """Accept motion enablement without optimistic state."""
        await self._async_set_motion(True)

    async def async_turn_off(self, **kwargs: object) -> None:
        """Accept motion disablement without optimistic state."""
        await self._async_set_motion(False)

    async def _async_set_motion(self, enabled: bool) -> None:
        self.coordinator.submit_camera_control(self.serial, "motion", enabled)



class EufyAudioRecordingSwitch(EufyGatewayEntity, SwitchEntity):
    """Expose the recorded-audio setting, with confirmed state owned by the gateway."""

    _attr_translation_key = "camera_audio_recording"

    def __init__(self, coordinator: EufyGatewayCoordinator, serial: str) -> None:
        """Bind the switch to a camera with verified recorded-audio control."""
        EufyGatewayEntity.__init__(self, coordinator, serial)
        SwitchEntity.__init__(self)
        self._attr_unique_id = f"{serial}_camera_audio_recording"
        if (self.camera.get("model") == "T8171" and self.camera.get("deviceType") == 88
            and self.camera.get("stationSerial") not in (None, "", serial)):
            self._attr_entity_registry_enabled_default = False
            self._attr_translation_key = "camera_audio_recording_experimental"

    @property
    def is_on(self) -> bool | None:
        """Return the latest camera-reported recorded-audio setting."""
        settings = self.camera.get("audioSettings")
        value = settings.get("recordingEnabled") if isinstance(settings, dict) else None
        return value if isinstance(value, bool) else None

    async def async_turn_on(self, **kwargs: object) -> None:
        """Enable audio recording and publish confirmed state."""
        await self._async_set_audio_recording(True)

    async def async_turn_off(self, **kwargs: object) -> None:
        """Disable audio recording and publish confirmed state."""
        await self._async_set_audio_recording(False)

    async def _async_set_audio_recording(self, enabled: bool) -> None:
        try:
            camera = await self.coordinator.client.set_camera_audio_recording(
                self.serial, enabled
            )
            self.coordinator.async_set_camera(camera)
        except GatewayClientError as error:
            raise HomeAssistantError(
                f"Could not change audio recording: {error}"
            ) from error


class EufyLiveAudioSwitch(EufyGatewayEntity, SwitchEntity, RestoreEntity):
    """Choose whether a camera's live views carry its sound, off by default.

    A Home Assistant choice, not a camera setting: nothing is written to the
    camera. Off, views open on the camera's video alone, which is fastest.
    On, they carry its audio. The change applies the next time a view opens.
    """

    _attr_translation_key = "camera_live_audio"

    def __init__(self, coordinator: EufyGatewayCoordinator, serial: str) -> None:
        """Bind admitted audio, keeping unconfirmed routes disabled and labelled."""
        EufyGatewayEntity.__init__(self, coordinator, serial)
        SwitchEntity.__init__(self)
        self._attr_unique_id = f"{serial}_camera_live_audio"
        if self.camera.get("liveAudioExperimental") is True:
            self._attr_translation_key = "camera_live_audio_experimental"
            self._attr_entity_registry_enabled_default = False

    async def async_added_to_hass(self) -> None:
        """Restore the last choice, or leave live audio off."""
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        await self.coordinator.async_set_live_audio(self.serial, last is not None and last.state == "on")

    @property
    def available(self) -> bool:
        """Stay usable while the gateway is briefly offline; the choice is local."""
        return bool(self.camera)

    @property
    def is_on(self) -> bool:
        """Return this camera's Live audio choice."""
        return self.coordinator.live_audio.get(self.serial, False)

    async def async_turn_on(self, **kwargs: object) -> None:
        """Carry sound from the next view on."""
        await self.coordinator.async_set_live_audio(self.serial, True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: object) -> None:
        """Open views on video alone from the next view on."""
        await self.coordinator.async_set_live_audio(self.serial, False)
        self.async_write_ha_state()


class EufyNvrMultiViewDoorbellSwitch(EufyStationEntity, SwitchEntity, RestoreEntity):
    """Choose whether an NVR's multi-view shows its doorbell, off by default.

    A Home Assistant choice, not an NVR or camera setting: nothing is written
    to either. A battery doorbell sleeps, and the NVR's grid doesn't wake it.
    On, each multi-view starts the doorbell alone for a few seconds to wake
    it, then shows it in its cell for as long as anyone watches, which uses
    its battery. Off, the doorbell is left out. The change applies the next
    time the multi-view opens.
    """

    _attr_translation_key = "nvr_multiview_doorbell"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: EufyGatewayCoordinator, serial: str) -> None:
        """Bind the choice to one NVR's multi-view."""
        EufyStationEntity.__init__(self, coordinator, serial)
        SwitchEntity.__init__(self)
        self._attr_unique_id = f"{serial}_multiview_doorbell"

    async def async_added_to_hass(self) -> None:
        """Restore the last choice, or leave the doorbell out."""
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        await self.coordinator.async_set_multiview_doorbell(self.serial, last is not None and last.state == "on")

    @property
    def available(self) -> bool:
        """Offer the choice while the NVR's multi-view can hold a doorbell; it is local, so a brief gateway gap doesn't hide it."""
        return self.station.get("nvrMultiViewDoorbellSupported") is True

    @property
    def is_on(self) -> bool:
        """Return this NVR's Multi-view doorbell choice."""
        return self.coordinator.multiview_doorbell.get(self.serial, False)

    async def async_turn_on(self, **kwargs: object) -> None:
        """Wake and show the doorbell from the next multi-view on."""
        await self.coordinator.async_set_multiview_doorbell(self.serial, True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: object) -> None:
        """Leave the doorbell out from the next multi-view on."""
        await self.coordinator.async_set_multiview_doorbell(self.serial, False)
        self.async_write_ha_state()


class EufyAutoNightVisionSwitch(EufyGatewayEntity, SwitchEntity):
    """Expose a doorbell's reported Auto night vision setting."""

    _attr_translation_key = "auto_night_vision"

    def __init__(self, coordinator: EufyGatewayCoordinator, serial: str) -> None:
        """Bind the switch to a doorbell with a confirmed control route."""
        EufyGatewayEntity.__init__(self, coordinator, serial)
        SwitchEntity.__init__(self)
        self._attr_unique_id = f"{serial}_auto_night_vision"

    @property
    def is_on(self) -> bool | None:
        """Return the latest doorbell-reported Auto night vision state."""
        value = self.camera.get("autoNightVisionEnabled")
        return value if isinstance(value, bool) else None

    async def async_turn_on(self, **kwargs: object) -> None:
        """Enable Auto night vision and publish only confirmed state."""
        await self._async_set_auto_night_vision(True)

    async def async_turn_off(self, **kwargs: object) -> None:
        """Disable Auto night vision and publish only confirmed state."""
        await self._async_set_auto_night_vision(False)

    async def _async_set_auto_night_vision(self, enabled: bool) -> None:
        try:
            camera = await self.coordinator.client.set_camera_night_vision(
                self.serial, 1 if enabled else 0
            )
            self.coordinator.async_set_camera(camera)
        except GatewayClientError as error:
            raise HomeAssistantError(
                f"Could not change Auto night vision: {error}"
            ) from error


class EufyCameraPreferenceSwitch(EufyGatewayEntity, SwitchEntity):
    """Expose one admitted preference for this camera's coordinator lifetime.

    The gateway owns validation and state confirmation. Instances keep only the
    selected preference name and never publish optimistic state.
    """

    def __init__(self, coordinator: EufyGatewayCoordinator, serial: str, name: str) -> None:
        """Bind one supported preference to its camera."""
        EufyGatewayEntity.__init__(self, coordinator, serial)
        SwitchEntity.__init__(self)
        self.preference = name
        self._attr_unique_id = f"{serial}_preference_{name}"
        translation_name = {"imageFlipped": "image_flipped", "preRecording": "pre_recording", "soundDetection": "sound_detection", "statusLed": "status_led", "soundRoundLook": "sound_round_look", "enhanceLighting": "enhance_lighting", "continuousRecording": "continuous_recording", "rtspPublication": "rtsp_publication", "audioRecording": "audio_recording", "motionDetection": "motion_detection", "aiTracking": "ai_tracking", "cruise": "auto_cruise", "temperatureMonitoring": "temperature_monitoring"}.get(name, name)
        self._attr_translation_key = f"camera_{translation_name}"

    @property
    def available(self) -> bool:
        """Hide stale control admission when topology or reported state changes."""
        return super().available and camera_preference_value(self.camera, self.preference) is not None

    @property
    def is_on(self) -> bool | None:
        """Return confirmed state, preserving unknown values."""
        value = camera_preference_value(self.camera, self.preference)
        return bool(value) if value is not None else None

    async def async_turn_on(self, **kwargs: object) -> None:
        """Enable the admitted preference and publish confirmed state."""
        await self._async_set(1)

    async def async_turn_off(self, **kwargs: object) -> None:
        """Disable the admitted preference and publish confirmed state."""
        await self._async_set(0)

    async def _async_set(self, value: int) -> None:
        try:
            camera = await self.coordinator.client.set_camera_preference(self.serial, self.preference, value)
            self.coordinator.async_set_camera(camera)
        except GatewayClientError as error:
            raise HomeAssistantError(f"Could not change camera preference: {error}") from error


class EufyLockSettingSwitch(EufyLockSettingEntity, SwitchEntity):
    """Expose confirmed E30 booleans without owning vendor connections or retries."""

    def __init__(self, coordinator: EufyGatewayCoordinator, serial: str, setting: str) -> None:
        """Give each switch a distinct name under the same lock device."""
        super().__init__(coordinator, serial, setting)
        self._attr_translation_key = {"autoLock": "lock_auto_lock", "notifications": "lock_notifications",
                                      "lockedNotifications": "lock_locked_notifications",
                                      "unlockedNotifications": "lock_unlocked_notifications"}[setting]

    @property
    def is_on(self) -> bool | None:
        """Preserve unknown values instead of displaying them as off."""
        value = self.setting_value
        return value if type(value) is bool else None

    async def async_turn_on(self, **kwargs) -> None:
        """Request and await an independently confirmed enable."""
        await self.async_set_setting(True)

    async def async_turn_off(self, **kwargs) -> None:
        """Request and await an independently confirmed disable."""
        await self.async_set_setting(False)


class EufyDoorbellChimeSwitch(EufyGatewayEntity, SwitchEntity):
    """Control the reviewed HomeBase doorbell chime without altering detection.

    The coordinator owns confirmed state. Quiet-hours automations identify this
    exact control using its fixed attribute and never infer it from an entity name.
    """

    _attr_translation_key = "doorbell_homebase_chime"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: EufyGatewayCoordinator, serial: str) -> None:
        """Group the independent chime control under its physical doorbell."""
        EufyGatewayEntity.__init__(self, coordinator, serial)
        SwitchEntity.__init__(self)
        self._attr_unique_id = f"{serial}_homebase_chime"

    @property
    def extra_state_attributes(self) -> dict[str, str]:
        """Allow the quiet-hours blueprint to reject other integration switches."""
        return {"eufy_control": "homebase_doorbell_chime"}

    @property
    def is_on(self) -> bool | None:
        """Return only confirmed boolean chime state."""
        settings = self.camera.get("reportedSettings")
        value = settings.get("homebaseChimeEnabled") if isinstance(settings, dict) else None
        return value if type(value) is bool else None

    @property
    def available(self) -> bool:
        """Reject unknown chime state or a route no longer admitted by the gateway."""
        return super().available and self.camera.get("homebaseChimeControlSupported") is True and self.is_on is not None

    async def async_turn_on(self, **kwargs: object) -> None:
        """Enable the HomeBase chime and await fresh readback."""
        await self._async_set(True)

    async def async_turn_off(self, **kwargs: object) -> None:
        """Silence the HomeBase chime while preserving recording and detection."""
        await self._async_set(False)

    async def _async_set(self, enabled: bool) -> None:
        try:
            camera = await self.coordinator.client.set_camera_setting(self.serial, "homebaseChime", enabled)
            self.coordinator.async_set_camera(camera)
        except GatewayClientError as error:
            if error.code == "outcome_unknown":
                camera = {**self.camera, "reportedSettings": {**(self.camera.get("reportedSettings") or {}), "homebaseChimeEnabled": None}}
                self.coordinator.async_set_camera(camera)
            raise HomeAssistantError(str(error)) from error
