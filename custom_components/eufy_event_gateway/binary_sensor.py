"""Event, charging, connectivity, and contact sensors for Eufy Mega Security.

The gateway holds transient detection state long enough for an SSE update to
reach Home Assistant. These entities mirror the normalized detection fields and
capability-backed device state; they do not poll Eufy, decode push payloads, or
infer events locally. The coordinator owns updates, while device identity and
availability come from ``entity.py``.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import EufyGatewayConfigEntry
from .const import DOMAIN
from .coordinator import EufyGatewayCoordinator
from .lock import EufyLockEntity
from .entity import EufyGatewayEntity, EufySecuritySensorEntity, EufyStationEntity


DETECTION_KINDS = (
    "motion", "person", "stranger", "pet", "vehicle", "dog", "crying", "sound",
    "packageDelivered", "packageTaken", "packageStranded",
)


def sync_detection_registry(
    registry: er.EntityRegistry, entry_id: str, serial: str, supported: Any
) -> None:
    """Retain detection entries while applying an explicit gateway event profile.

    The caller excludes care monitors, whose motion, crying, sound and pet IDs
    belong to standalone care sensors. Their legacy camera entries also remain
    untouched. Only this entry's default-enabled detection entities are managed.
    User and device disables, custom names, IDs and options remain untouched.
    Home Assistant may schedule its own reload after an integration disable is
    cleared. Repeated identical calls make no registry updates.
    """
    if not isinstance(supported, list):
        return
    for kind in DETECTION_KINDS:
        entity_id = registry.async_get_entity_id(
            "binary_sensor", DOMAIN, f"{serial}_{kind}"
        )
        entity = registry.async_get(entity_id) if entity_id else None
        if entity is None or entity.config_entry_id != entry_id:
            continue
        if kind not in supported and entity.disabled_by is None:
            registry.async_update_entity(
                entity_id, disabled_by=er.RegistryEntryDisabler.INTEGRATION
            )
        elif kind in supported and entity.disabled_by == er.RegistryEntryDisabler.INTEGRATION:
            registry.async_update_entity(entity_id, disabled_by=None)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EufyGatewayConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create capability-backed binary entities as devices enter inventory."""
    coordinator = entry.runtime_data.coordinator
    registry = er.async_get(hass)
    known_cameras: set[str] = set()
    known_stations: set[str] = set()
    known_sensors: set[str] = set()
    known_read_only_locks: set[str] = set()
    known_sensor_health: set[tuple[str, str]] = set()
    applied_profiles: dict[str, tuple[str, ...] | None] = {}

    def add_new() -> None:
        for serial, sensor in coordinator.sensors.items():
            for kind in ("connected", "batteryLow"):
                identity = (serial, kind)
                if kind in sensor.get("capabilities", []) and identity not in known_sensor_health:
                    known_sensor_health.add(identity)
                    async_add_entities([EufySensorHealth(coordinator, serial, kind)])
        read_only_locks = {
            serial for serial, state in coordinator.locks.items()
            if state.get("readOnly") is True
        } - known_read_only_locks
        known_read_only_locks.update(read_only_locks)
        if read_only_locks:
            async_add_entities([
                EufyReportedLockState(coordinator, serial)
                for serial in sorted(read_only_locks)
            ])
        for serial, camera in coordinator.cameras.items():
            if camera.get("careMonitor") is True:
                continue
            supported = camera.get("supportedDetections")
            profile = tuple(supported) if isinstance(supported, list) else None
            if serial not in applied_profiles or applied_profiles[serial] != profile:
                sync_detection_registry(registry, entry.entry_id, serial, supported)
                applied_profiles[serial] = profile
        serials = set(coordinator.cameras) - known_cameras
        if serials:
            known_cameras.update(serials)
            entities = []
            for serial in sorted(serials):
                if not coordinator.cameras[serial].get("doorbellSupported"):
                    stale_entity_id = registry.async_get_entity_id(
                        "binary_sensor", DOMAIN, f"{serial}_doorbell"
                    )
                    if stale_entity_id:
                        registry.async_remove(stale_entity_id)
                supported = coordinator.cameras[serial].get("supportedDetections")
                kinds = DETECTION_KINDS
                entities.extend(
                    EufyDetectionSensor(coordinator, serial, kind)
                    for kind in kinds if not isinstance(supported, list) or kind in supported
                )
                if coordinator.cameras[serial].get("doorbellSupported"):
                    entities.append(
                        EufyDetectionSensor(coordinator, serial, "doorbell")
                    )
                battery = coordinator.cameras[serial].get("battery") or {}
                if "charging" in battery.get("supported", []):
                    entities.append(EufyCameraChargingSensor(coordinator, serial))
            async_add_entities(entities)

        station_serials = set(coordinator.stations) - known_stations
        if station_serials:
            known_stations.update(station_serials)
            entities = []
            for serial in sorted(station_serials):
                station = coordinator.stations[serial]
                if station.get("controlsSupported") is True:
                    entities.append(EufyStationConnectionSensor(coordinator, serial))
                else:
                    entities.append(EufyStationCameraRouteSensor(coordinator, serial))
            async_add_entities(entities)

        sensor_serials = set(coordinator.sensors) - known_sensors
        if sensor_serials:
            known_sensors.update(sensor_serials)
            entities = []
            for serial in sorted(sensor_serials):
                capabilities = coordinator.sensors[serial].get("capabilities", [])
                if "contact" in capabilities:
                    entities.append(
                        EufyStandaloneBinarySensor(coordinator, serial, "contact")
                    )
                for kind in ("motion", "crying", "sound", "pet", "babyLeft", "babyEntered", "temperatureHigh", "temperatureLow", "careAreaLeft", "careAreaEntered", "babyActivity"):
                    if kind in capabilities:
                        entities.append(EufyStandaloneBinarySensor(coordinator, serial, kind))
            async_add_entities(entities)

    add_new()
    entry.async_on_unload(coordinator.async_add_listener(add_new))


class EufyReportedLockState(EufyLockEntity, BinarySensorEntity):
    """Expose cached lock status without offering a motor service.

    The coordinator owns inventory and cache expiry. This entity reports the
    lock's cloud value only and never queries, locks or unlocks the device.
    """

    _attr_translation_key = "reported_lock_state"
    _attr_device_class = BinarySensorDeviceClass.LOCK

    def __init__(self, coordinator: EufyGatewayCoordinator, serial: str) -> None:
        """Keep a stable sensor identity separate from a future actuating lock entity."""
        super().__init__(coordinator, serial)
        self._attr_unique_id = f"{serial}_reported_lock_state"

    @property
    def available(self) -> bool:
        """Retire this read-only entity if the gateway replaces its profile."""
        return super().available and self.lock_state.get("readOnly") is True

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Add reported access context when the profile receives change notifications."""
        attributes = super().extra_state_attributes
        event = self.lock_state.get("lastEvent")
        if isinstance(event, dict):
            attributes.update({"last_event_action": event["action"], "last_event_method": event["method"],
                               "last_event_user": event["userName"], "last_event_received_at": event["receivedAt"]})
        return attributes

    @property
    def is_on(self) -> bool | None:
        """Home Assistant's lock binary sensor is on for unlocked, off for locked."""
        value = self.lock_state.get("state")
        if value == "unlocked":
            return True
        if value == "locked":
            return False
        return None


class EufyDetectionSensor(EufyGatewayEntity, BinarySensorEntity):
    """Expose one transient gateway detection flag for a camera lifetime.

    The gateway owns event expiry and sends the resulting state over SSE. This
    entity only selects one normalized transient field and never starts
    a camera session to determine whether an event occurred.
    """

    def __init__(
        self, coordinator: EufyGatewayCoordinator, serial: str, kind: str
    ) -> None:
        """Bind the sensor to a camera serial and detection kind."""
        super().__init__(coordinator, serial)
        self.kind = kind
        self._attr_unique_id = f"{serial}_{kind}"
        self._attr_translation_key = {
            "motion": "motion_detection",
            "person": "person_detection",
            "doorbell": "doorbell_press",
            "stranger": "stranger_detection",
            "pet": "pet_detection",
            "vehicle": "vehicle_detection",
            "dog": "dog_detection",
            "crying": "crying_detection",
            "sound": "sound_detection",
            "packageDelivered": "package_delivered",
            "packageTaken": "package_taken",
            "packageStranded": "package_stranded",
        }[kind]
        self._attr_device_class = {
            "motion": BinarySensorDeviceClass.MOTION,
            "person": BinarySensorDeviceClass.OCCUPANCY,
            "doorbell": None,
            "stranger": BinarySensorDeviceClass.OCCUPANCY,
            "pet": BinarySensorDeviceClass.OCCUPANCY,
            "vehicle": BinarySensorDeviceClass.OCCUPANCY,
            "dog": BinarySensorDeviceClass.OCCUPANCY,
            "crying": BinarySensorDeviceClass.SOUND,
            "sound": BinarySensorDeviceClass.SOUND,
            "packageDelivered": BinarySensorDeviceClass.OCCUPANCY,
            "packageTaken": BinarySensorDeviceClass.OCCUPANCY,
            "packageStranded": BinarySensorDeviceClass.PROBLEM,
        }[kind]
        if kind == "doorbell":
            self._attr_icon = "mdi:doorbell"

    @property
    def available(self) -> bool:
        """Mark an existing doorbell sensor unavailable when admission is withdrawn."""
        return super().available and (
            self.kind != "doorbell" or self.camera.get("doorbellSupported") is True
        )

    @property
    def is_on(self) -> bool:
        """Return the current normalized detection flag from coordinator data."""
        field = "doorbellPressed" if self.kind == "doorbell" else f"{self.kind}Detected"
        return bool(self.camera.get(field))


class EufyCameraChargingSensor(EufyGatewayEntity, BinarySensorEntity):
    """Expose gateway-decoded charging state for a camera or doorbell.

    The entity is created only when inventory advertises charging support and
    preserves an unknown state until the gateway has decoded a valid value.
    """

    _attr_translation_key = "battery_charging"
    _attr_device_class = BinarySensorDeviceClass.BATTERY_CHARGING
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: EufyGatewayCoordinator, serial: str) -> None:
        """Create a stable charging entity for one camera."""
        EufyGatewayEntity.__init__(self, coordinator, serial)
        BinarySensorEntity.__init__(self)
        self._attr_unique_id = f"{serial}_battery_charging"

    @property
    def is_on(self) -> bool | None:
        """Return charging state, preserving unknown when no valid value arrived."""
        value = (self.camera.get("battery") or {}).get("charging")
        return value if isinstance(value, bool) else None


class EufyStandaloneBinarySensor(EufySecuritySensorEntity, BinarySensorEntity):
    """Expose one capability-backed state for a standalone security sensor.

    Contact state remains active until the next settled open/closed event.
    Care states are recent notifications that expire in the gateway. Off means
    no recent notification is retained, rather than a continuous room reading.
    """

    def __init__(
        self, coordinator: EufyGatewayCoordinator, serial: str, kind: str
    ) -> None:
        """Bind a capability-backed binary state to one standalone sensor."""
        EufySecuritySensorEntity.__init__(self, coordinator, serial)
        BinarySensorEntity.__init__(self)
        self.kind = kind
        self._attr_unique_id = f"{serial}_{kind}"
        self._attr_translation_key = {
            "contact": "contact_sensor",
            "motion": "motion_detection",
            "crying": "crying_detection",
            "sound": "sound_detection",
            "pet": "pet_detection", "babyLeft": "baby_left", "babyEntered": "baby_entered",
            "temperatureHigh": "temperature_high", "temperatureLow": "temperature_low",
            "careAreaLeft": "care_area_left", "careAreaEntered": "care_area_entered", "babyActivity": "baby_activity",
        }[kind]
        self._attr_device_class = {
            "contact": BinarySensorDeviceClass.OPENING,
            "motion": BinarySensorDeviceClass.MOTION,
            "crying": BinarySensorDeviceClass.SOUND,
            "sound": BinarySensorDeviceClass.SOUND,
            "pet": BinarySensorDeviceClass.OCCUPANCY, "babyLeft": None, "babyEntered": None,
            "temperatureHigh": None, "temperatureLow": None, "careAreaLeft": None, "careAreaEntered": None, "babyActivity": None,
        }[kind]

    @property
    def available(self) -> bool:
        """Withdraw care entities when inventory no longer advertises the kind."""
        return super().available and self.kind in self.sensor.get("capabilities", [])

    @property
    def is_on(self) -> bool | None:
        """Return normalized open or motion state without inventing unknown values."""
        field = "contactOpen" if self.kind == "contact" else f"{self.kind}Detected"
        value = self.sensor.get(field)
        return value if isinstance(value, bool) else None


class EufySensorHealth(EufySecuritySensorEntity, BinarySensorEntity):
    """Expose reported accessory health without deriving it from missing values.

    The coordinator owns freshness. These diagnostic entities remain separate
    from settled contact state and never query or change the physical sensor.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: EufyGatewayCoordinator, serial: str, kind: str) -> None:
        """Bind one advertised health field to its stable accessory identity."""
        super().__init__(coordinator, serial)
        self.kind = kind
        self._attr_unique_id = f"{serial}_{kind}"
        self._attr_translation_key = "sensor_connection" if kind == "connected" else "sensor_battery_low"
        self._attr_device_class = (BinarySensorDeviceClass.CONNECTIVITY
                                   if kind == "connected" else BinarySensorDeviceClass.BATTERY)

    @property
    def available(self) -> bool:
        """Withdraw the reading when its gateway capability is no longer present."""
        return super().available and self.kind in self.sensor.get("capabilities", [])

    @property
    def is_on(self) -> bool | None:
        """Return only an explicit boolean, preserving unknown health."""
        value = self.sensor.get(self.kind)
        return value if isinstance(value, bool) else None


class EufyStationConnectionSensor(EufyStationEntity, BinarySensorEntity):
    """Expose HomeBase PPCS reachability independently from inventory presence.

    A station may remain known and therefore have available entities while its
    command channel is disconnected. This diagnostic keeps those two concepts
    separate for dashboards and automations.
    """

    _attr_translation_key = "eufy_station_connection"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: EufyGatewayCoordinator, serial: str) -> None:
        """Create a connectivity diagnostic for one HomeBase."""
        EufyStationEntity.__init__(self, coordinator, serial)
        BinarySensorEntity.__init__(self)
        self._attr_unique_id = f"{serial}_connection"

    @property
    def is_on(self) -> bool:
        """Return whether the gateway reports the station command channel connected."""
        return bool(self.station.get("connected"))


class EufyStationCameraRouteSensor(EufyStationEntity, BinarySensorEntity):
    """Expose whether an unverified HomeBase can route child-camera media.

    This diagnostic is intentionally narrower than station connectivity. It
    reports inventory, PPCS, and DSK prerequisites only and does not imply that
    HomeBase state reads or commands are supported.
    """

    _attr_translation_key = "eufy_station_camera_route"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: EufyGatewayCoordinator, serial: str) -> None:
        """Create a child-camera route diagnostic for one discovered HomeBase."""
        EufyStationEntity.__init__(self, coordinator, serial)
        BinarySensorEntity.__init__(self)
        self._attr_unique_id = f"{serial}_camera_route"

    @property
    def is_on(self) -> bool:
        """Return whether child-camera transport prerequisites are ready."""
        return bool(self.station.get("cameraRouteReady"))
