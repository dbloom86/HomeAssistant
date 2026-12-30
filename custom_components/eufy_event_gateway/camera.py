"""Camera entities backed by retained images and gateway-owned live streams.

The card image is a cheap read of the gateway's last-good JPEG. A live stream
or fresh snapshot is an explicit operation, because waking a battery camera
for every dashboard refresh would waste power and make the UI unreliable. The
entity never contacts Eufy directly: it asks the gateway for retained bytes,
a signed stream path, or a bounded capture/recording action.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
import logging
import os
import re
import secrets
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, is_dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import voluptuous as vol
from homeassistant.components.camera import (
    Camera,
    CameraEntityFeature,
    async_request_stream,
)
try:
    from homeassistant.components.camera import WebRTCAnswer, WebRTCError
except ImportError:
    WebRTCAnswer = None
    WebRTCError = None

try:
    from homeassistant.components.camera import CameraEntityCapabilities
except ImportError:
    CameraEntityCapabilities = None

from homeassistant.components.stream.const import CONF_USE_WALLCLOCK_AS_TIMESTAMPS
from homeassistant.const import CONF_FILENAME
from homeassistant.core import HomeAssistant, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.entity_platform import (
    AddEntitiesCallback,
    async_get_current_platform,
)
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.network import get_url
from homeassistant.helpers.restore_state import RestoreEntity, RestoredExtraData
from homeassistant.util import dt as dt_util

from . import EufyGatewayConfigEntry
from .client import GatewayClientError
from .coordinator import EufyGatewayCoordinator
from .image_cache import allow_retained_fallback, usable_image
from .entity import EufyGatewayEntity, EufyStationEntity
from .const import (
    CONF_FAST_NATIVE_HLS,
    CONF_H264_COMPATIBILITY,
    CONF_PLANNED_HLS_HANDOVER,
    CONF_SHORT_HLS_IDLE,
    DOMAIN,
    NVR_LAYOUTS,
)
from .playback_diagnostics import serialize_stream
from .hls_activity import HlsViewActivity

if TYPE_CHECKING:
    from homeassistant.components.stream import Stream
    from homeassistant.components.stream.core import StreamOutput

_LOGGER = logging.getLogger(__name__)

CONF_DURATION = "duration"
STREAM_SOURCE_REFRESH_INTERVAL = timedelta(minutes=5)
STREAM_URL_RENEWAL_TIMEOUT = 10
PLANNED_HLS_CHECK_INTERVAL = timedelta(seconds=5)
PLANNED_HLS_PREPARATION_TIMEOUT = 3
LIVE_VIEW_QUERY = "view"


def _cloud_day_window(day: str, zone: Any) -> tuple[int, int, int]:
    """Use true local midnights, resolving a gap's offset at its converted instant."""
    try:
        if type(day) is not str or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day) is None or zone is None:
            raise ValueError
        selected = date.fromisoformat(day)
        if not 2000 <= selected.year <= 2100:
            raise ValueError
        following = selected + timedelta(days=1)
        start = int(datetime(selected.year, selected.month, selected.day, tzinfo=zone, fold=0).timestamp())
        end = int(datetime(following.year, following.month, following.day, tzinfo=zone, fold=0).timestamp())
        if not 0 <= start < end <= 2**53 - 1 or end - start > 26 * 3600:
            raise ValueError
        offset = _cloud_local_offset(start, zone)
    except (ValueError, TypeError, OverflowError):
        raise HomeAssistantError("Invalid cloud metadata date or time zone") from None
    return start, end, offset


def _cloud_month_offset(month: str, zone: Any) -> int:
    """Keep the month hint offset fixed at its first local midnight."""
    if type(month) is not str or re.fullmatch(r"[0-9]{4}-[0-9]{2}", month) is None:
        raise HomeAssistantError("Invalid cloud metadata month")
    return _cloud_day_window(month + "-01", zone)[2]


def _cloud_local_offset(timestamp: int, zone: Any) -> int:
    """Return seconds east of UTC without loading a zone in the event loop."""
    delta = datetime.fromtimestamp(timestamp, zone).utcoffset()
    if delta is None:
        raise ValueError
    offset = int(delta.total_seconds())
    if abs(offset) > 50400 or offset % 60:
        raise ValueError
    return offset


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EufyGatewayConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create cameras now and when a push-only camera first appears."""
    coordinator = entry.runtime_data.coordinator
    known: set[str] = set()
    known_lenses: set[str] = set()
    known_main_lenses: set[str] = set()
    known_multiviews: set[str] = set()
    known_layouts: set[str] = set()
    live_modes: dict[str, bool] = {}
    reload_pending = False
    registry = er.async_get(hass)

    def add_new() -> None:
        nonlocal reload_pending
        for serial, enabled in live_modes.items():
            camera = coordinator.cameras.get(serial)
            if camera is not None and _live_talkback_camera(camera) != enabled:
                if not reload_pending:
                    reload_pending = True
                    hass.async_create_task(hass.config_entries.async_reload(entry.entry_id))
                return
        serials = set(coordinator.cameras) - known
        if serials:
            known.update(serials)
            live_modes.update({serial: _live_talkback_camera(coordinator.cameras[serial]) for serial in serials})
            entities = [
                (EufyGatewayLiveTalkbackCamera if _live_talkback_camera(coordinator.cameras[serial]) else EufyGatewayCamera)(
                    coordinator, serial,
                    short_hls_idle=entry.options.get(CONF_SHORT_HLS_IDLE) is True,
                    fast_native_hls=entry.options.get(CONF_FAST_NATIVE_HLS),
                    planned_hls_handover=entry.options.get(CONF_PLANNED_HLS_HANDOVER) is True,
                    h264_compatibility=entry.options.get(CONF_H264_COMPATIBILITY) is True,
                )
                for serial in sorted(serials)
            ]
            for serial in sorted(serials):
                legacy_id = registry.async_get_entity_id("camera", DOMAIN, f"{serial}_event_image")
                if legacy_id is None:
                    continue

                # Only upgrades retain these hidden compatibility cameras.
                # Entry setup migrates their visibility before platform loading.
                entities.append(EufyGatewayEventImage(coordinator, serial))
            async_add_entities(entities)

        for serial, camera in coordinator.cameras.items():
            if serial not in known_main_lenses and camera.get("mainLensViewSupported") is True:
                known_main_lenses.add(serial)
                async_add_entities([EufyGatewayMainLensCamera(coordinator, serial,
                    short_hls_idle=entry.options.get(CONF_SHORT_HLS_IDLE) is True)])

        for serial, station in coordinator.stations.items():

            # Only a gateway that offers the multi-view reports the field, true or false.
            if serial not in known_multiviews and isinstance(station.get("nvrMultiViewSupported"), bool):
                known_multiviews.add(serial)
                async_add_entities([EufyGatewayMultiViewCamera(coordinator, serial,
                    h264_compatibility=entry.options.get(CONF_H264_COMPATIBILITY) is True)])

            # Only a gateway that offers layouts says how many lenses each of the NVR's cameras can show in one.
            if (serial not in known_layouts and isinstance(station.get("nvrMultiViewSupported"), bool)
                    and any(camera.get("stationSerial") == serial and "nvrLayoutLenses" in camera for camera in coordinator.cameras.values())):
                known_layouts.add(serial)
                async_add_entities([EufyGatewayLayoutCamera(coordinator, serial,
                    h264_compatibility=entry.options.get(CONF_H264_COMPATIBILITY) is True)])

        for serial, camera in coordinator.cameras.items():
            if serial not in known_lenses and _shared_lens_profile(camera):
                known_lenses.add(serial)
                async_add_entities([
                    EufyGatewaySharedLensCamera(coordinator, serial, lens,
                        short_hls_idle=entry.options.get(CONF_SHORT_HLS_IDLE) is True,
                        h264_compatibility=entry.options.get(CONF_H264_COMPATIBILITY) is True)
                    for lens in ("fixed", "movable")
                ])

    add_new()
    entry.async_on_unload(coordinator.async_add_listener(add_new))

    platform = async_get_current_platform()
    platform.async_register_entity_service(
        "capture_snapshot",
        {vol.Required(CONF_FILENAME): cv.string},
        "async_capture_snapshot",
    )
    platform.async_register_entity_service(
        "play_audio",
        {vol.Required(CONF_FILENAME): cv.string},
        "async_play_audio",
    )
    platform.async_register_entity_service(
        "record_clip",
        {
            vol.Required(CONF_FILENAME): cv.string,
            vol.Optional(CONF_DURATION, default=15): vol.All(
                vol.Coerce(int), vol.Range(min=1, max=120)
            ),
        },
        "async_record_clip",
    )
    platform.async_register_entity_service(
        "get_stream_url",
        None,
        "async_get_stream_url",
        supports_response=SupportsResponse.ONLY,
    )
    platform.async_register_entity_service(
        "set_nvr_layout",
        {
            vol.Required("cameras"): vol.All(cv.entity_ids, vol.Length(min=1, max=9)),
            vol.Optional("layout"): vol.In(NVR_LAYOUTS),
            vol.Optional("lenses", default={}): {cv.entity_id: vol.In(("fixed", "movable"))},
        },
        "async_set_nvr_layout",
        supports_response=SupportsResponse.OPTIONAL,
    )

    platform.async_register_entity_service(
        "list_saved_event_history",
        {
            vol.Optional("page"): vol.All(int, vol.Range(min=1, max=2000)),
            vol.Optional("page_size"): vol.All(int, vol.Range(min=1, max=500)),
        },
        "async_list_saved_event_history",
        supports_response=SupportsResponse.ONLY,
    )
    platform.async_register_entity_service(
        "list_cloud_recordings",
        {vol.Required("day"): cv.string},
        "async_list_cloud_recordings",
        supports_response=SupportsResponse.ONLY,
    )
    platform.async_register_entity_service(
        "get_cloud_recording_dates",
        {vol.Required("month"): cv.string},
        "async_get_cloud_recording_dates",
        supports_response=SupportsResponse.ONLY,
    )


def _view_of(url: str) -> str | None:
    """Return the view mark a stream URL carries, if any."""
    return dict(parse_qsl(urlsplit(url).query)).get(LIVE_VIEW_QUERY)


def _with_view(url: str, view: str | None, handover: str | None = None) -> str:
    """Set the view and an optional one-time handover, preserving the signed token."""
    parts = urlsplit(url)
    query = [
        (key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key not in (LIVE_VIEW_QUERY, "handover")
    ]
    if view is not None:
        query.append((LIVE_VIEW_QUERY, view))
        if handover is not None:
            query.append(("handover", handover))
    return urlunsplit(parts._replace(query=urlencode(query)))


def _renew_view_url(previous_url: str, new_url: str) -> str:
    """Refresh the signed URL while keeping a ticket scoped to its original source."""
    previous = urlsplit(previous_url)
    renewed = urlsplit(new_url)
    ticket = (dict(parse_qsl(previous.query)).get("handover")
              if (previous.scheme, previous.netloc, previous.path)
              == (renewed.scheme, renewed.netloc, renewed.path) else None)
    return _with_view(new_url, _view_of(previous_url), ticket)


def _carries_audio(url: str) -> bool:
    """Return whether a gateway URL is a live audio transport rather than raw video."""
    return urlsplit(url).path.rsplit("/", 1)[-1] in ("live.ts", "live-native.ts")


def _new_view(url: str, tracked: bool = False) -> str:
    """Mark a person's new view.

    The hls1_ protocol starts protected before the first HA request report.
    An NVR call can move only after HA actually closes the old HTTP response.
    Reconnects and renewals keep the mark so a camera that lost the call cannot
    take it back. Preload and recording use unmarked URLs.
    """
    return _with_view(url, ("hls1_" if tracked else "") + secrets.token_urlsafe(16))


def _view_for(camera: Any, url: str) -> str:
    """Mark a person's new view, unless a recording's call is not yet protected.

    An unmarked view never takes an NVR call, so the gateway refuses it while
    another camera has the call. Views and recordings start on HA's one event
    loop, so no view can be marked between a recording starting and its hold.
    """
    if urlsplit(url).path.rsplit("/", 1)[-1] in ("live-fixed.h264", "live-movable.h264", "live-main.h264",
                                                  "live-fixed-native.annexb", "live-movable-native.annexb"):
        return _with_view(url, None)
    return (_new_view(url, camera.camera.get("hlsIdleHandoverSupported") is True) if camera.coordinator.client.live_view_handover_supported
            and getattr(camera.coordinator.client, "hls_view_idle_supported", False) is True
            and not camera.coordinator.recording_holds else _with_view(url, None))


class EufyGatewayCamera(EufyGatewayEntity, Camera):
    """Represent one camera with retained imagery and explicit media actions.

    The entity lives with a camera inventory record and reads shared stream
    state from the coordinator. The gateway owns camera wake-up, PPCS sessions,
    media retention, and signed stream access; Home Assistant owns destination
    path authorization and the final atomic recording write.
    """

    _attr_content_type = "image/jpeg"
    _track_live_audio = True

    # Home Assistant prefers any _attr_name to the translation key, so only the
    # camera itself sets one (None: the device's name). Panes keep their names.
    _named_by_device = True

    def __init__(
        self, coordinator: EufyGatewayCoordinator, serial: str,
        *, short_hls_idle: bool = False, h264_compatibility: bool = False, fast_native_hls: bool | None = None,
        planned_hls_handover: bool = False,
    ) -> None:
        """Bind playback options for this entity until the next entry reload."""
        EufyGatewayEntity.__init__(self, coordinator, serial)
        Camera.__init__(self)
        if self._named_by_device:
            self._attr_name = None
        self._attr_unique_id = f"{serial}_camera"
        self._published_snapshot_revision = self._snapshot_revision
        self._short_hls_idle = short_hls_idle
        self._native_video = not h264_compatibility
        self._fast_native_hls = fast_native_hls
        self._planned_hls_handover = planned_hls_handover
        self._hls_idle_stream: Stream | None = None
        self._hls_activity: HlsViewActivity | None = None
        self._stream_open_lock = asyncio.Lock()
        self._stream_source_refreshing = False
        self._cloud_metadata_busy = False

        # Raw video needs arrival timestamps. The source chosen for each stream
        # replaces this before Home Assistant reads it.
        self.stream_options[CONF_USE_WALLCLOCK_AS_TIMESTAMPS] = True

    def playback_diagnostic(self) -> dict[str, Any]:
        """Describe cached HA playback without requesting a URL or waking a camera.

        Only model/type and allowlisted observations leave this boundary. A
        failed observation must not prevent the rest of a diagnostics download.
        """
        try:
            model = self.camera.get("model")
            device_type = self.camera.get("deviceType")
            activity = {"installed": False}
            try:
                observer = getattr(self, "_hls_activity", None)
                outputs = self.stream.outputs() if self.stream is not None else {}
                if observer is not None and (outputs.get("hls") is observer.output
                        or self.stream is not None and self.stream is self._hls_idle_stream and not outputs):
                    activity = observer.diagnostic()
            except Exception:
                pass
            return {
                **serialize_stream(self.stream),
                "hls_activity": activity,
                "model": model if isinstance(model, str) and re.fullmatch(r"T[A-Z0-9-]{3,15}", model) else None,
                "device_type": device_type if type(device_type) is int and 0 <= device_type <= 65535 else None,
                "native_video": bool(self._native_video),
                "short_hls_idle": bool(self._short_hls_idle),
            }
        except Exception:
            return {"unavailable": True}

    async def async_list_saved_event_history(
        self, page: int | None = None, page_size: int | None = None
    ) -> dict[str, Any]:
        """Return a page of this camera's event timestamps without opening video."""
        try:
            return await self.coordinator.client.saved_event_history(self.serial, page=page, page_size=page_size)
        except GatewayClientError as error:
            raise HomeAssistantError(str(error)) from None

    async def async_list_cloud_recordings(self, day: str) -> dict[str, Any]:
        """Return activity times only, leaving media access to explicit Diagnostics."""
        if self._cloud_metadata_busy:
            raise HomeAssistantError("Cloud metadata request already in progress")
        self._cloud_metadata_busy = True
        try:
            start, end, offset = _cloud_day_window(day, dt_util.get_default_time_zone())
            try:
                result = await self.coordinator.client.cloud_recordings(self.serial, start, end, offset)
            except GatewayClientError as error:
                raise HomeAssistantError(str(error)) from None
            return {"day": day, "time_zone": self.hass.config.time_zone, "utc_offset_seconds": offset,
                    "window_start": start, "window_end": end, "recordings": result["records"],
                    "truncated": result["truncated"], "metadata_only": True}
        finally:
            self._cloud_metadata_busy = False

    async def async_get_cloud_recording_dates(self, month: str) -> dict[str, Any]:
        """Return unconfirmed day hints without starting media or refreshing inventory."""
        if self._cloud_metadata_busy:
            raise HomeAssistantError("Cloud metadata request already in progress")
        self._cloud_metadata_busy = True
        try:
            offset = _cloud_month_offset(month, dt_util.get_default_time_zone())
            try:
                result = await self.coordinator.client.cloud_recording_dates(self.serial, month, offset)
            except GatewayClientError as error:
                raise HomeAssistantError(str(error)) from None
            return {"month": month, "time_zone": self.hass.config.time_zone, "utc_offset_seconds": offset,
                    "days": result["days"], "hint_only": True}
        finally:
            self._cloud_metadata_busy = False

    async def async_create_stream(self) -> Stream | None:
        """Start the HLS startup deadline, with an optional shorter idle timeout.

        HA owns the stream, viewer traffic, timers and output cleanup. Wrapping
        this instance's public provider factory avoids creating an unwanted HLS
        output for a recording. Start HA's HLS timer before any segment arrives
        even when the optional timeout is off, so a failed startup cannot leave
        retries running indefinitely.
        Recorders, explicit timeouts and preload keep HA's own behaviour. The
        entry reload replaces this camera on opt-out.

        Faster startup applies to qualified camera profiles. It adjusts only the
        public settings on the first ordinary HLS output, after proving
        that HA's global settings are a different object. Active outputs,
        recordings, preload and unknown HA settings contracts retain defaults.
        """
        cached = self.stream

        # Retire a lost shared call before HA creates its replacement. A request
        # queued during retirement can only retire the stream it originally saw.
        async with self._stream_open_lock:
            if (cached is not None and self.stream is cached
                    and not cached.dynamic_stream_settings.preload_stream
                    and "recorder" not in cached.outputs() and not getattr(self, "_own_nvr_call", False)
                    and (self.camera.get("hlsIdleHandoverSupported") is True
                         and self.camera.get("stream", {}).get("state") in {"idle", "stopping", "error"}
                         or getattr(getattr(self, "_hls_activity", None), "expiring", False))):
                await cached.stop()
                if self.stream is cached:
                    self.stream = None
            cached = self.stream
            stream = await super().async_create_stream()
        if stream is None:
            return stream
        preload = stream.dynamic_stream_settings.preload_stream
        if stream is not cached and preload:
            stream.source = _with_view(stream.source, None)

        # A request while the worker is down is a person coming back to a camera
        # that lost its NVR call, so restart it now with a view that may take it.
        if stream is cached and not preload and not self._stream_source_refreshing and (not stream.outputs() or not stream.available):
            self._stream_source_refreshing = True
            try:
                source = await asyncio.wait_for(
                    self._async_stream_url(),
                    timeout=STREAM_URL_RENEWAL_TIMEOUT,
                )
                if self.hass is not None and self.stream is stream:
                    if stream.outputs():
                        if self.camera.get("hlsIdleHandoverSupported") is True:
                            stream.update_source(_view_for(self, source))
                        else:

                            # Ordinary reconnects retain the output and view mark.
                            # Restarting here would invalidate its browser playlist.
                            stream.source = _renew_view_url(stream.source, source)
                    else:
                        stream.source = _view_for(self, source)
            except (GatewayClientError, asyncio.TimeoutError):
                _LOGGER.debug("Stream URL renewal failed, keeping the previous URL")
            finally:
                self._stream_source_refreshing = False
        if stream is self._hls_idle_stream:
            return stream
        c31_hls = (self.camera.get("model") == "T817L"
                   and self.camera.get("deviceType") == 10031
                   and self.camera.get("stationSerial") in (None, "", self.serial))
        fast_native = self._fast_native_hls is True
        if self._fast_native_hls is None and self._native_video:
            station = self.coordinator.stations.get(self.camera.get("stationSerial"), {})
            fast_native = (station.get("model") == "T9000"
                           and (self.camera.get("model"), self.camera.get("deviceType"))
                           in (("T8172", 89), ("T8162", 26)))
        compatible_2c = False
        if (not self._native_video and self._fast_native_hls is not False
                and (self.camera.get("model"), self.camera.get("deviceType")) == ("T8113-Z", 8)
                and urlsplit(stream.source).path.endswith("/live.h264")):
            station = self.coordinator.stations.get(self.camera.get("stationSerial"), {})
            compatible_2c = station.get("model") in ("T8010", "T8030")
        fast_hls = (c31_hls or fast_native and self._native_video or compatible_2c) and stream is not cached
        add_provider = stream.add_provider

        def add_output(fmt: str, timeout: int | None = None) -> StreamOutput:
            """Arm the startup deadline when a consumer requests ordinary HLS."""
            if fmt != "hls":
                if _view_of(stream.source) is not None and stream.outputs():
                    raise HomeAssistantError("Recording protection is required before adding a recorder")
                stream.source = _with_view(stream.source, None)
            tune_first_output = (fast_hls and fmt == "hls" and timeout is None
                                 and not stream.outputs()
                                 and (not compatible_2c or not self.coordinator.recording_holds)
                                 and not stream.dynamic_stream_settings.preload_stream)
            provider = add_provider(
                fmt,
                timeout=(
                    60
                    if self._short_hls_idle and fmt == "hls" and timeout is None
                    else timeout
                ),
            )
            if tune_first_output:
                settings = getattr(provider, "stream_settings", None)
                hass_data = getattr(self.hass, "data", None)
                stream_data = hass_data.get("stream") if isinstance(hass_data, dict) else None
                global_settings = stream_data.get("settings") if isinstance(stream_data, dict) else None
                minimum = getattr(settings, "min_segment_duration", None)
                low_latency = getattr(settings, "ll_hls", None)
                if (global_settings is not None and settings is not global_settings
                        and type(settings).__module__ == "homeassistant.components.stream.core"
                        and type(settings).__name__ == "StreamSettings"
                        and (low_latency is True or
                             low_latency is False and self._fast_native_hls is True and self._native_video)
                        and type(minimum) is float and 1.9 < minimum <= 9.9):

                    # Use the camera's own settings before its worker starts.
                    # Ordinary HLS waits for full segments, so enable shorter
                    # ones there only when the user chose faster native startup.
                    try:
                        settings.min_segment_duration = 1.9
                    except (AttributeError, TypeError):
                        pass
            if fmt == "hls" and timeout is None:
                observer = getattr(self, "_hls_activity", None)
                if observer is None or observer.output is not provider:
                    if observer is not None:
                        observer.close()

                    def may_idle() -> bool:
                        """Retire healthy unused views, leaving recovery to HA's normal timeout.

                        A failed worker waits before reopening and marks itself
                        available before it has new segments. Quiet HLS requests
                        during that interval do not mean the viewer has left.
                        Once an error occurs, keep HA's ordinary idle timeout for
                        the rest of this stream's lifetime.
                        """
                        outputs = stream.outputs()
                        diagnostics = stream.get_diagnostics()
                        return (not diagnostics.get("worker_error", 0)
                                and not stream.dynamic_stream_settings.preload_stream
                                and not self.coordinator.recording_holds
                                and set(outputs) == {"hls"} and outputs["hls"] is provider
                                and (_view_of(stream.source) or "").startswith("hls1_"))

                    self._hls_activity = HlsViewActivity.install(provider, may_idle, lambda: stream.get_diagnostics())
                provider.idle_timer.start()
            return provider

        async_record = getattr(stream, "async_record", None)

        async def record(*args: Any, **kwargs: Any) -> None:
            """Hold a running view's NVR call before Home Assistant adds its recorder.

            The recorder shares the view's connection, so until the gateway holds
            that view another camera could take its call. No new view is marked
            from the moment the recording is asked for, and the recorder is added
            only after the gateway answers. A stream with no output yet opens
            unmarked, so it needs no hold.
            """
            observer = getattr(self, "_hls_activity", None)
            if observer is not None and observer.expiring:
                raise HomeAssistantError("The idle stream is closing, please reopen the view before recording")
            view = _view_of(stream.source)
            if view is not None and stream.outputs():
                hold = self._begin_recording_hold()
                await self._async_hold_view(view, hold)
                stream.source = _with_view(stream.source, None)
            await async_record(*args, **kwargs)

        stream.add_provider = add_output
        if async_record is not None:
            stream.async_record = record
        self._hls_idle_stream = stream
        return stream

    async def _async_get_supported_webrtc_provider(self, fn: Any) -> None:
        """Keep expiring gateway URLs on Home Assistant's renewing HLS worker.

        External providers such as go2rtc retain their own producer URL and do
        not consume this entity's periodic source renewal. After the gateway's
        normal session limit, reconnecting with that URL eventually fails its
        ten-minute signature. The base Camera lifecycle still owns provider
        registration and removal, but this source has no eligible provider.
        HLS preserves the selected native media profile and live audio choice.
        """
        return None

    async def async_added_to_hass(self) -> None:
        """Start updates and refresh credentials on Home Assistant's cached stream."""
        await super().async_added_to_hass()
        self.async_on_remove(self._close_hls_activity)
        if self._track_live_audio:
            self.coordinator.live_audio_changed[self.serial] = self._async_live_audio_changed
            self.async_on_remove(lambda: self.coordinator.live_audio_changed.pop(self.serial, None))
        self.async_on_remove(
            async_track_time_interval(
                self.hass,
                self._async_refresh_stream_source,
                STREAM_SOURCE_REFRESH_INTERVAL,
            )
        )

        if self._planned_hls_handover and self.camera.get("model") in {"T8600", "T8223"}:
            self.async_on_remove(
                async_track_time_interval(self.hass, self._async_plan_hls_handover, PLANNED_HLS_CHECK_INTERVAL)
            )

    def _hls_handover_allowed(self, stream: Stream) -> bool:
        """Require current, watched HLS output with an available worker and no recorder."""
        activity = self._hls_activity
        if (self.stream is not stream or activity is None or not stream.available
                or stream.dynamic_stream_settings.preload_stream or self.coordinator.recording_holds):
            return False
        outputs = stream.outputs()
        return set(outputs) == {"hls"} and outputs["hls"] is activity.output and activity.recently_watched()

    async def _async_plan_hls_handover(self, now: datetime) -> None:
        """Ask HA to restart its source while keeping the active HLS output."""
        del now
        stream = self.stream
        client = self.coordinator.client
        if (self.hass is None or stream is None or not client.planned_hls_handover_supported
                or self._stream_source_refreshing or not self._hls_handover_allowed(stream)):
            return
        previous = stream.source
        view = _view_of(previous)
        if view is None:
            return

        async def prepare() -> tuple[str, str] | None:
            """Obtain a scoped replacement ticket and matching signed media URL."""
            ticket = await client.prepare_planned_hls(self.serial, view)
            return (ticket, await self._async_stream_url()) if ticket is not None else None

        self._stream_source_refreshing = True
        try:
            replacement = await asyncio.wait_for(prepare(), timeout=PLANNED_HLS_PREPARATION_TIMEOUT)
            if replacement is None:
                return
            ticket, source = replacement
            if (self.hass is not None and self._hls_handover_allowed(stream) and stream.source == previous
                    and urlsplit(source).path == urlsplit(previous).path):
                stream.update_source(_with_view(source, view, ticket))
        except (GatewayClientError, asyncio.TimeoutError):
            _LOGGER.debug("Could not prepare a planned HLS handover")
        finally:
            self._stream_source_refreshing = False

    def _close_hls_activity(self) -> None:
        """Retire only this entity's observer while HA removes its streams."""
        if self._hls_activity is not None:
            self._hls_activity.close()
            self._hls_activity = None

    async def _async_refresh_stream_source(self, now: datetime) -> None:
        """Renew reconnect credentials only while a stream has a consumer.

        The gateway checks the signed URL only when a connection opens, so a
        running session does not need it. The new URL is stored for Home
        Assistant's next reconnect instead of passed to ``update_source``,
        which restarts the worker at once and would drop a healthy live view
        and wake the camera again every refresh interval.
        """
        del now
        stream = self.stream
        if self.hass is None or stream is None or self._stream_source_refreshing:
            return
        if not stream.outputs() and not stream.dynamic_stream_settings.preload_stream:
            return
        self._stream_source_refreshing = True
        try:
            source = await asyncio.wait_for(
                self._async_stream_url(), timeout=STREAM_URL_RENEWAL_TIMEOUT
            )
            if self.hass is not None and self.stream is stream and (
                stream.outputs() or stream.dynamic_stream_settings.preload_stream
            ):
                stream.source = _renew_view_url(stream.source, source)
        except (GatewayClientError, asyncio.TimeoutError):
            _LOGGER.debug("Stream URL renewal failed, keeping the previous URL")
        finally:
            self._stream_source_refreshing = False

    @property
    def _snapshot_revision(self) -> int | None:
        """Return the gateway revision used to invalidate HA's image proxy."""
        revision = (self.camera.get("snapshot") or {}).get("revision")
        return revision if isinstance(revision, int) else None

    @callback
    def _handle_coordinator_update(self) -> None:
        """Publish fresher retained-image state without invalidating stream workers.

        Snapshot revisions are atomic retained-media commits. The camera entity's
        access token also authenticates Home Assistant's stream endpoint, so it
        must remain stable while an idle worker can retain and retry that URL.
        Coordinator updates still publish the new revision and retained bytes.
        """
        revision = self._snapshot_revision
        if revision != self._published_snapshot_revision:
            self._published_snapshot_revision = revision
        super()._handle_coordinator_update()

    @property
    def available(self) -> bool:
        """Keep retained pictures readable while the gateway is temporarily offline."""
        return bool(self.camera)

    @property
    def supported_features(self) -> CameraEntityFeature:
        """Advertise streaming only when the gateway can control this camera."""
        if self.coordinator.last_update_success and self.camera.get("streamSupported"):
            return CameraEntityFeature.STREAM
        return CameraEntityFeature(0)

    @property
    def is_streaming(self) -> bool:
        """Reflect the gateway's shared stream state in the HA UI."""
        return self.camera.get("stream", {}).get("state") == "streaming"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose reported audio and camera settings without claiming physical behaviour.

        These are cloud configuration values, not live microphone activity or
        proof that a recording contains audio. Missing values remain absent.
        """
        settings = self.camera.get("audioSettings") or {}
        fields = {
            "microphoneEnabled": "reported_microphone_enabled",
            "speakerEnabled": "reported_speaker_enabled",
            "recordingEnabled": "reported_audio_recording_enabled",
            "speakerVolume": "reported_speaker_volume",
        }
        attributes = {
            attribute: settings[field]
            for field, attribute in fields.items()
            if settings.get(field) is not None
        }
        reported = self.camera.get("reportedSettings") or {}
        for field, attribute in (
            ("cameraEnabled", "reported_camera_enabled"),
            ("imageFlipped", "reported_image_flipped"),
            ("statusLedEnabled", "reported_status_indicator_enabled"),
            ("soundDetectionEnabled", "reported_sound_detection_enabled"),
            ("homebaseChimeEnabled", "reported_homebase_chime_enabled"),
            ("mechanicalChimeEnabled", "reported_mechanical_chime_enabled"),
            ("wideDynamicRangeEnabled", "reported_wide_dynamic_range_enabled"),
            ("highCompressionEncoding", "reported_high_compression_encoding"),
            ("recordingAutoStop", "reported_recording_auto_stop"),
            ("solarConnected24h", "reported_solar_connected_24h"),
            ("antiTheftDetectionEnabled", "reported_anti_theft_detection_enabled"),
            ("spotlightEnabled", "reported_spotlight_enabled"),
            ("manualFloodlightEnabled", "reported_manual_floodlight_enabled"),
        ):
            if isinstance(reported.get(field), bool):
                attributes[attribute] = reported[field]
        for field, attribute, maximum in (
            ("chimeVolume", "reported_chime_volume", 100),
            ("doorbellVideoQuality", "reported_doorbell_video_quality", 3),
            ("recordingDurationSeconds", "reported_recording_duration_seconds", 0xFFFFFFFF),
            ("recordingIntervalSeconds", "reported_recording_interval_seconds", 0xFFFFFFFF),
        ):
            value = reported.get(field)
            if type(value) is int and 0 <= value <= maximum:
                attributes[attribute] = value
        tracking = self.camera.get("aiTrackingEnabled")
        if (self.camera.get("model") == "T8E00" and self.camera.get("nvrLiveControlsSupported") is True
                and isinstance(tracking, bool)):
            attributes["reported_ai_tracking_enabled"] = tracking
        mode = reported.get("workingMode")
        if mode in ("Optimal Battery Life", "Optimal Surveillance", "Customize Recording"):
            attributes["reported_working_mode"] = mode
        c31_sound = (
            self.camera.get("model") == "T817L"
            and self.camera.get("deviceType") == 10031
            and self.camera.get("stationSerial") in (None, "", self.serial)
        )
        for field, attribute, allowed in (
            ("soundDetectionSensitivity", "reported_sound_detection_sensitivity", (1, 2, 3, 4, 5) if c31_sound else (1, 3, 5)),
            ("soundDetectionType", "reported_sound_detection_type", (128, 256) if c31_sound else (1, 2)),
            ("streamingQualityTier", "reported_streaming_quality_tier", (0, 1, 2, 3, 4) if self.camera.get("model") == "T8416" and self.camera.get("nvrLiveControlsSupported") is True else (0, 1, 2, 3)),
            ("recordingQualityTier", "reported_recording_quality_tier", (1, 2, 3)),
            ("notificationStyle", "reported_notification_style", (1, 2, 3)),
            ("watermarkMode", "reported_watermark_mode", (0, 1, 2)),
            ("motionSensitivityRaw", "reported_motion_sensitivity_raw", (1, 2, 3, 4, 5, 6, 7)),
        ):
            value = reported.get(field)
            if type(value) is int and value in allowed:
                attributes[attribute] = value
        ringtone = reported.get("ringtoneVolume")
        if type(ringtone) is int and 0 <= ringtone <= 100:
            attributes["reported_ringtone_volume"] = ringtone
        solar = reported.get("solarIntensity")
        if type(solar) in (int, float) and 0 <= solar <= 9007199254740991:
            attributes["reported_solar_intensity"] = solar
        update = self.camera.get("firmwareUpdateAvailable")
        if isinstance(update, bool):
            attributes["reported_firmware_update_available"] = update
        secondary = self.camera.get("firmwareSubVersion")
        if isinstance(secondary, str) and 0 < len(secondary) <= 100:
            attributes["reported_secondary_firmware"] = secondary
        return attributes

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes:
        """Return the retained JPEG without starting a new camera session."""

        # Home Assistant calls this for the card image. It is intentionally a
        # cheap retained-image read and does not wake a sleeping camera.
        return await self.coordinator.image_cache.async_image(
            self.serial, "snapshot",
            lambda: self.coordinator.client.snapshot(self.serial),
            allow_fallback=allow_retained_fallback(self.camera),
        )

    async def stream_source(self) -> str | None:
        """Return a short-lived gateway URL for HA's stream pipeline."""

        # The gateway returns a short-lived signed URL. Home Assistant's media
        # pipeline consumes it without receiving the gateway bearer token.
        if not self.camera.get("streamSupported"):
            return None

        # Raw video needs arrival timestamps. MPEG-TS supplies a shared
        # video/audio clock, which must survive Home Assistant's remux. Home
        # Assistant reads these options after obtaining this source, so take the
        # clock from the route the gateway actually returned.
        source = await self._async_stream_url()
        self.stream_options[CONF_USE_WALLCLOCK_AS_TIMESTAMPS] = not _carries_audio(source)
        return _view_for(self, source)

    def _begin_recording_hold(self) -> object:
        """Stop new views taking NVR calls until this recording's call is protected."""
        hold = object()
        self.coordinator.recording_holds.add(hold)
        return hold

    async def _async_hold_view(self, view: str, hold: object) -> None:
        """Confirm protection before sharing a view with a recorder.

        A local flag cannot revoke marked requests already in flight, or cover
        another integration instance. A failed or ambiguous hold must leave
        the source marked and reject recording so retries cannot bypass it.
        """
        try:
            try:
                held = await self.coordinator.client.hold_live_view(self.serial, view) is True
            except (GatewayClientError, ValueError):
                held = False
            if not held:
                raise HomeAssistantError("Could not protect the live view for recording, please retry")
        finally:
            self.coordinator.recording_holds.discard(hold)

    async def _async_stream_url(self) -> str:
        """Select the same source profile and audio choice for initial open and both renewals."""
        audio = self.coordinator.live_audio.get(self.serial, False)
        if self._native_video:
            return await self.coordinator.client.stream_url(self.serial, native=True, audio=audio)
        return await self.coordinator.client.stream_url(self.serial, audio=audio)

    async def _async_live_audio_changed(self) -> None:
        """Open the next view on the route the new Live audio choice selects.

        Home Assistant fixes a stream's source clock when it creates the stream,
        so the cached stream is stopped and dropped. WebRTC registers the source
        again on its next offer. Active and pending recordings reject the change
        without dropping their stream.
        """
        stream = self.stream
        if stream is None:
            return
        if "recorder" in stream.outputs() or self.coordinator.recording_holds:
            raise HomeAssistantError("Wait for the recording to finish before changing live audio")
        self.stream = None
        self._hls_idle_stream = None
        await stream.stop()

    async def async_get_stream_url(self) -> dict[str, str]:
        """Start Home Assistant's HLS provider and return its temporary URL.

        Home Assistant owns the external access token and clears it after the
        stream provider becomes idle. The gateway's private hostname and bearer
        token stay behind the existing camera stream boundary.
        """
        if not self.camera.get("streamSupported"):
            raise HomeAssistantError(
                "Live stream URL generation is unavailable for this camera"
            )
        path = await async_request_stream(self.hass, self.entity_id, "hls")
        return {
            "url": f"{get_url(self.hass)}{path}",
            "content_type": "application/vnd.apple.mpegurl",
        }

    async def async_capture_snapshot(self, filename: str) -> None:
        """Wake the camera and save a fresh frame to an allowlisted HA path."""
        if not self.camera.get("streamSupported"):
            raise HomeAssistantError(
                "Fresh snapshot capture is unavailable for this camera"
            )
        if not self.hass.config.is_allowed_path(filename):
            raise HomeAssistantError(
                f"Cannot write snapshot to {filename}. Use a Home Assistant "
                "allowlisted path ending in .jpg"
            )
        try:
            data = await self._async_capture_snapshot_image()
            if not usable_image(data):
                raise GatewayClientError("Gateway did not return a complete JPEG")
            await self.hass.async_add_executor_job(_atomic_write, filename, data)
        except (GatewayClientError, OSError) as error:
            raise HomeAssistantError(f"Could not capture snapshot: {error}") from error

    async def _async_capture_snapshot_image(self) -> bytes:
        """Fetch the whole-camera image for an explicit fresh save."""
        return await self.coordinator.client.capture_snapshot(self.serial)

    async def async_play_audio(self, filename: str) -> None:
        """Play a short native AAC file from a Home Assistant allowlisted path."""
        if self.camera.get("talkbackSupported") is not True:
            raise HomeAssistantError("Speaker playback is unavailable for this camera")
        if not self.hass.config.is_allowed_path(filename):
            raise HomeAssistantError("Speaker audio must use a Home Assistant allowlisted path")
        try:
            data = await self.hass.async_add_executor_job(_read_speaker_audio, filename)
            await self.coordinator.client.play_audio(self.serial, data)
        except (GatewayClientError, OSError, ValueError) as error:
            raise HomeAssistantError(f"Could not play speaker audio: {error}") from error

    async def async_record_clip(self, filename: str, duration: int) -> None:
        """Request a bounded MP4 and replace the destination only when complete."""
        if not self.camera.get("streamSupported"):
            raise HomeAssistantError("Clip recording is unavailable for this camera")
        if not self.hass.config.is_allowed_path(filename):
            raise HomeAssistantError(
                f"Cannot write recording to {filename}; no access to path"
            )
        try:
            data = await self.coordinator.client.record_clip(self.serial, duration)
            await self.hass.async_add_executor_job(_atomic_write, filename, data)
        except (GatewayClientError, OSError) as error:
            raise HomeAssistantError(f"Could not record clip: {error}") from error

    async def async_set_nvr_layout(self, cameras: list[str], layout: str | None = None,
                                   lenses: dict[str, str] | None = None) -> None:
        """Refuse a layout here: only an NVR's Layout camera takes one."""
        raise HomeAssistantError("Choose a layout on the NVR's Layout camera")


def _shared_lens_profile(camera: dict[str, Any]) -> bool:
    """Discover panes only for the gateway's exact experimental dual-lens profile."""
    return (camera.get("model") == "T8E00" and camera.get("nvrLiveControlsSupported") is True
            and camera.get("nvrViewOptions") == ["Fixed", "Movable", "Both"])


class EufyGatewaySharedLensCamera(EufyGatewayCamera):
    """Own one optional pane entity on the existing physical HA device.

    Each pane plays its lens's own native NVR call, unconverted. With H.264
    compatibility on, both panes share the camera's Both source and its 720p
    H.264 split instead. Image caches and HA stream workers are separate.
    They are video-only and unavailable outside Both view. HA's camera.record
    records the pane's protected stream, while the gateway clip service is
    refused because it records the full source.
    """

    _attr_entity_registry_enabled_default = False
    _track_live_audio = False
    _named_by_device = False

    def __init__(self, coordinator: EufyGatewayCoordinator, serial: str, lens: str, *,
                 short_hls_idle: bool = False, h264_compatibility: bool = False) -> None:
        """Bind one closed pane selector without modifying the device's view setting."""
        if lens not in ("fixed", "movable"):
            raise ValueError("Invalid shared lens")
        super().__init__(coordinator, serial, short_hls_idle=short_hls_idle, h264_compatibility=h264_compatibility)
        self._own_nvr_call = self._native_video
        self.lens = lens
        self._attr_unique_id = f"{serial}_shared_{lens}_camera"
        self._attr_translation_key = f"shared_{lens}"

    @property
    def available(self) -> bool:
        """Withdraw the pane when experimental admission or Both view disappears."""
        return (self.coordinator.last_update_success and _shared_lens_profile(self.camera)
                and self.camera.get("nvrSelectedView") == 2)

    @property
    def supported_features(self) -> CameraEntityFeature:
        """Offer streaming only while this exact shared layout is admitted."""
        return CameraEntityFeature.STREAM if self.available else CameraEntityFeature(0)

    async def _async_stream_url(self) -> str:
        """Select a video-only pane for initial open and every credential renewal."""
        if not self.available:
            raise GatewayClientError("Select Both view before opening a shared lens")
        if self._native_video:
            return await self.coordinator.client.shared_lens_stream_url(self.serial, self.lens, native=True)
        return await self.coordinator.client.shared_lens_stream_url(self.serial, self.lens)

    async def async_camera_image(self, width: int | None = None, height: int | None = None) -> bytes:
        """Use a pane-specific cache that can never borrow the whole-camera image."""
        return await self.coordinator.image_cache.async_image(self.serial, f"snapshot-{self.lens}",
            lambda: self.coordinator.client.shared_lens_snapshot(self.serial, self.lens))

    async def _async_capture_snapshot_image(self) -> bytes:
        """Fetch only the selected pane from the fresh camera frame."""
        if not self.available:
            raise HomeAssistantError("Select Both view before capturing a shared lens")
        return await self.coordinator.client.capture_snapshot(self.serial, lens=self.lens)

    async def async_record_clip(self, filename: str, duration: int) -> None:
        """Refuse the full-source gateway clip route for a pane-labelled recording."""
        raise HomeAssistantError("Use camera.record to record this shared lens")


async def _async_renew_nvr_view_source(
    camera: EufyGatewayMultiViewCamera | EufyGatewayLayoutCamera,
    stream: Stream,
    fetch: Callable[[], Awaitable[str]],
    lock: asyncio.Lock,
) -> None:
    """Share renewal and apply its URL only to the same cached view."""
    previous = stream.source
    async with lock:
        if camera.hass is None or camera.stream is not stream or stream.source != previous:
            return
        try:
            source = await asyncio.wait_for(fetch(), timeout=STREAM_URL_RENEWAL_TIMEOUT)
            if camera.hass is not None and camera.stream is stream and stream.source == previous:
                stream.source = source
        except (GatewayClientError, asyncio.TimeoutError):
            _LOGGER.debug("NVR view URL renewal failed, keeping the previous URL")


class EufyGatewayMultiViewCamera(EufyStationEntity, Camera):
    """Own one optional multi-view camera on an NVR's existing HA device.

    The gateway has the NVR stitch up to nine of its cameras into one H.265
    picture on one NVR call, shared by every viewer and passed through
    unconverted. HA's stream worker reads it like a native camera. With H.264
    compatibility on it is unavailable, since nothing converts it.
    """

    _attr_entity_registry_enabled_default = False
    _attr_translation_key = "multiview"
    _attr_content_type = "image/jpeg"

    def __init__(self, coordinator: EufyGatewayCoordinator, serial: str, *, h264_compatibility: bool = False) -> None:
        """Bind one NVR's multi-view until the next entry reload."""
        EufyStationEntity.__init__(self, coordinator, serial)
        Camera.__init__(self)
        self._attr_unique_id = f"{serial}_multiview_camera"
        self._h264_compatibility = h264_compatibility
        self._source_renewal_lock = asyncio.Lock()
        self._placeholder: bytes | None = None

        # Raw video carries no timestamps HA can use, so it times frames on arrival.
        self.stream_options[CONF_USE_WALLCLOCK_AS_TIMESTAMPS] = True

    @property
    def available(self) -> bool:
        """Offer the multi-view only while the gateway admits it and no conversion is asked for."""
        return (super().available and self.coordinator.last_update_success
                and self.station.get("nvrMultiViewSupported") is True and not self._h264_compatibility)

    @property
    def supported_features(self) -> CameraEntityFeature:
        """Stream only while the multi-view is available."""
        return CameraEntityFeature.STREAM if self.available else CameraEntityFeature(0)

    async def stream_source(self) -> str | None:
        """Return a short-lived signed URL for the NVR's multi-view."""
        if not self.available:
            return None
        return await self._async_multiview_url()

    async def _async_multiview_url(self) -> str:
        """Ask for the doorbell too while its switch is on and the gateway can wake one."""
        if (self.coordinator.multiview_doorbell.get(self.serial, False)
                and self.station.get("nvrMultiViewDoorbellSupported") is True):
            return await self.coordinator.client.multiview_stream_url(self.serial, doorbell=True)
        return await self.coordinator.client.multiview_stream_url(self.serial)

    async def async_create_stream(self) -> Stream | None:
        """Give a view that comes back to an unwatched stream a fresh URL before it starts.

        Home Assistant keeps the stream after the last viewer leaves and later
        starts it again with the URL it stored, which the gateway refuses once
        its token has expired. The timer renews only a watched stream, so a
        view that returns to one with no output, or whose worker is down, asks
        for a fresh URL here. A recording or preload keeps its source.
        """
        cached = self.stream
        stream = await super().async_create_stream()
        if (stream is None or stream is not cached
                or stream.dynamic_stream_settings.preload_stream or "recorder" in stream.outputs()
                or stream.outputs() and stream.available):
            return stream
        await _async_renew_nvr_view_source(self, stream, self._async_multiview_url, self._source_renewal_lock)
        return stream

    async def _async_doorbell_changed(self) -> None:
        """Open the next multi-view with the new doorbell choice.

        Home Assistant fixes a stream's source when it creates the stream, so a
        running one is stopped and dropped, and the next view starts afresh.
        A recording refuses the change without dropping its stream.
        """
        stream = self.stream
        if stream is None:
            return
        if "recorder" in stream.outputs():
            raise HomeAssistantError("Wait for the recording to finish before changing the multi-view doorbell")
        self.stream = None
        await stream.stop()

    async def async_camera_image(self, width: int | None = None, height: int | None = None) -> bytes:
        """Show the waiting picture: the grid has no retained still, and a still would need a call."""
        if self._placeholder is None:
            self._placeholder = await self.hass.async_add_executor_job(
                Path(__file__).with_name("waiting-image.jpg").read_bytes)
        return self._placeholder

    async def _async_get_supported_webrtc_provider(self, fn: Any) -> None:
        """Keep the expiring gateway URL on HA's renewing HLS worker, as the cameras do."""
        return None

    async def async_get_stream_url(self) -> dict[str, str]:
        """Start Home Assistant's HLS provider for the multi-view and return its temporary URL."""
        if not self.available:
            raise HomeAssistantError("The multi-view is unavailable")
        path = await async_request_stream(self.hass, self.entity_id, "hls")
        return {"url": f"{get_url(self.hass)}{path}", "content_type": "application/vnd.apple.mpegurl"}

    async def async_record_clip(self, filename: str, duration: int) -> None:
        """Refuse the gateway clip route, which records one camera's own source."""
        raise HomeAssistantError("Use camera.record to record the multi-view")

    async def async_capture_snapshot(self, filename: str) -> None:
        """Refuse a fresh capture: it would need a call of its own."""
        raise HomeAssistantError("Fresh snapshots are unavailable for the multi-view")

    async def async_play_audio(self, filename: str) -> None:
        """The multi-view has no speaker."""
        raise HomeAssistantError("Speaker playback is unavailable for the multi-view")

    async def async_set_nvr_layout(self, cameras: list[str], layout: str | None = None,
                                   lenses: dict[str, str] | None = None) -> None:
        """The multi-view always shows every camera it can; layouts are the Layout camera's."""
        raise HomeAssistantError("Choose a layout on the NVR's Layout camera")

    async def async_added_to_hass(self) -> None:
        """Renew the stream credentials while a stream has a consumer, and follow the doorbell choice."""
        await super().async_added_to_hass()
        self.async_on_remove(async_track_time_interval(
            self.hass, self._async_refresh_stream_source, STREAM_SOURCE_REFRESH_INTERVAL))
        self.coordinator.multiview_doorbell_changed[self.serial] = self._async_doorbell_changed
        self.async_on_remove(lambda: self.coordinator.multiview_doorbell_changed.pop(self.serial, None))

    async def _async_refresh_stream_source(self, now: datetime) -> None:
        """Store a fresh URL for HA's next reconnect, without restarting a running view."""
        del now
        stream = self.stream
        if stream is None or self._source_renewal_lock.locked():
            return
        if not stream.outputs() and not stream.dynamic_stream_settings.preload_stream:
            return
        await _async_renew_nvr_view_source(self, stream, self._async_multiview_url, self._source_renewal_lock)


def _layout_choice(value: Any) -> dict[str, Any] | None:
    """Accept a restored layout choice only in the shape the Layout camera saves."""
    if not isinstance(value, dict) or value.get("layout") not in NVR_LAYOUTS or not isinstance(value.get("cells"), list):
        return None
    cells = value["cells"]
    if len(cells) > 9 or not all(isinstance(cell, list) and len(cell) == 2 and type(cell[0]) is str and cell[0]
                                 and cell[1] in (None, "fixed", "movable") for cell in cells):
        return None
    return {"layout": value["layout"], "cells": [list(cell) for cell in cells]}


class EufyGatewayLayoutCamera(EufyStationEntity, Camera, RestoreEntity):
    """Own one optional layout camera on an NVR's existing HA device.

    It shows the cameras chosen with ``set_nvr_layout`` or the In layout
    selects, in the chosen layout (Auto: the cheapest for the count), as one
    native picture on one NVR call, passed through unconverted. Its attributes
    carry the cell map. The choice is Home Assistant's and survives restarts;
    the gateway keeps none, and places nothing until the stream opens. A new
    choice replaces the picture for every viewer: the last one wins.
    """

    _attr_entity_registry_enabled_default = False
    _attr_translation_key = "nvr_layout"
    _attr_content_type = "image/jpeg"

    def __init__(self, coordinator: EufyGatewayCoordinator, serial: str, *, h264_compatibility: bool = False) -> None:
        """Bind one NVR's layout until the next entry reload, with nothing chosen yet."""
        EufyStationEntity.__init__(self, coordinator, serial)
        Camera.__init__(self)
        self._attr_unique_id = f"{serial}_layout_camera"
        self._h264_compatibility = h264_compatibility
        self._choice: dict[str, Any] = {"layout": "auto", "cells": []}
        self._map: dict[str, Any] | None = None
        self._lock = asyncio.Lock()
        self._source_renewal_lock = asyncio.Lock()
        self._placeholder: bytes | None = None

        # Raw video carries no timestamps HA can use, so it times frames on arrival.
        self.stream_options[CONF_USE_WALLCLOCK_AS_TIMESTAMPS] = True

    @property
    def available(self) -> bool:
        """Offer layouts while the gateway admits them on this NVR and no conversion is asked for.

        It stays available with nothing chosen, so the action can choose.
        """
        return (super().available and self.coordinator.last_update_success and not self._h264_compatibility
                and any(camera.get("stationSerial") == self.serial and type(camera.get("nvrLayoutLenses")) is int
                        and camera["nvrLayoutLenses"] > 0 for camera in self.coordinator.cameras.values()))

    @property
    def supported_features(self) -> CameraEntityFeature:
        """Stream only once cameras are chosen."""
        return CameraEntityFeature.STREAM if self.available and self._choice["cells"] else CameraEntityFeature(0)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """The cell map: the layout, the stream's size, and which camera is in which cell."""
        return dict(self._map) if self._map else {}

    @property
    def extra_restore_state_data(self) -> RestoredExtraData:
        """Keep the choice by camera serial, which outlives entity renames."""
        return RestoredExtraData({"layout": self._choice["layout"], "cells": [list(cell) for cell in self._choice["cells"]]})

    async def stream_source(self) -> str | None:
        """Return a short-lived signed URL for the chosen layout."""
        if not self.available or not self._choice["cells"]:
            return None
        return await self._async_layout_url()

    async def _async_layout_url(self) -> str:
        """Ask the gateway to place the choice, keeping the cell map it answers with."""
        choice = self._choice
        answer = await self.coordinator.client.nvr_layout(
            self.serial, choice["layout"], [(serial, lens) for serial, lens in choice["cells"]])
        if choice is not self._choice:
            raise GatewayClientError("The NVR layout changed while its URL was being refreshed")
        cell_map = self._cell_map(answer)
        if cell_map != self._map:
            self._map = cell_map
            if self.hass is not None:
                self.async_write_ha_state()
        return answer["url"]

    def _cell_map(self, answer: dict[str, Any]) -> dict[str, Any]:
        """Name each cell's camera by its entity, never its serial."""
        registry = er.async_get(self.hass)
        return {**{key: answer[key] for key in ("layout", "width", "height", "rows", "columns")}, "cells": [
            {"entity_id": registry.async_get_entity_id("camera", DOMAIN, f"{cell['camera']}_camera"),
             **{key: cell[key] for key in ("lens", "row", "column", "x", "y", "width", "height")}}
            for cell in answer["cells"]]}

    async def async_set_nvr_layout(self, cameras: list[str], layout: str | None = None,
                                   lenses: dict[str, str] | None = None) -> dict[str, Any]:
        """Choose this NVR's cameras, with an S4's lens and optionally the layout, and return the cell map."""
        lenses = lenses or {}
        if set(lenses) - set(cameras):
            raise HomeAssistantError("A lens was given for a camera that isn't chosen")
        registry = er.async_get(self.hass)
        cells: list[tuple[str, str | None]] = []
        for entity_id in cameras:
            entry = registry.async_get(entity_id)
            serial = (entry.unique_id.removesuffix("_camera")
                      if entry is not None and entry.platform == DOMAIN and entry.domain == "camera" and entry.unique_id.endswith("_camera")
                      else None)
            if serial is None or self.coordinator.cameras.get(serial, {}).get("stationSerial") != self.serial:
                raise HomeAssistantError(f"{entity_id} is not a camera on this NVR")
            cells.append((serial, lenses.get(entity_id)))
        return await self.async_apply_layout(layout or self._choice["layout"], cells)

    async def async_apply_layout(self, layout: str, cells: list[tuple[str, str | None]]) -> dict[str, Any]:
        """Change the layout or cameras for every viewer once the gateway places them.

        Nothing is placed on the NVR here. Home Assistant fixes a stream's
        source when it creates the stream, so a running one is stopped and
        dropped, and the next view opens the new picture. A recording refuses
        the change without dropping its stream, and any refusal leaves the
        choice as it was.
        """
        async with self._lock:
            if not self.available:
                raise HomeAssistantError("Layouts are unavailable on this NVR")
            choice = {"layout": layout, "cells": [[serial, lens] for serial, lens in cells]}
            answer = None
            if cells:
                try:
                    answer = await self.coordinator.client.nvr_layout(self.serial, layout, list(cells))
                except GatewayClientError as error:
                    raise HomeAssistantError(f"Could not set the layout: {error}") from error
            if choice != self._choice:
                stream = self.stream
                if stream is not None and "recorder" in stream.outputs():
                    raise HomeAssistantError("Wait for the recording to finish before changing the layout")
                if stream is not None:
                    self.stream = None
                    await stream.stop()
                self._choice = choice
                self.coordinator.nvr_layouts[self.serial] = choice
            self._map = self._cell_map(answer) if answer else None
            self.async_write_ha_state()
            self.coordinator.async_update_listeners()
            return dict(self._map) if self._map else {}

    async def async_camera_image(self, width: int | None = None, height: int | None = None) -> bytes:
        """Show the waiting picture: a layout has no retained still, and a still would need a call."""
        if self._placeholder is None:
            self._placeholder = await self.hass.async_add_executor_job(
                Path(__file__).with_name("waiting-image.jpg").read_bytes)
        return self._placeholder

    async def _async_get_supported_webrtc_provider(self, fn: Any) -> None:
        """Keep the expiring gateway URL on HA's renewing HLS worker, as the cameras do."""
        return None

    async def async_get_stream_url(self) -> dict[str, str]:
        """Start Home Assistant's HLS provider for the layout and return its temporary URL."""
        if not self.available or not self._choice["cells"]:
            raise HomeAssistantError("Choose the layout's cameras first")
        path = await async_request_stream(self.hass, self.entity_id, "hls")
        return {"url": f"{get_url(self.hass)}{path}", "content_type": "application/vnd.apple.mpegurl"}

    async def async_record_clip(self, filename: str, duration: int) -> None:
        """Refuse the gateway clip route, which records one camera's own source."""
        raise HomeAssistantError("Use camera.record to record the layout")

    async def async_capture_snapshot(self, filename: str) -> None:
        """Refuse a fresh capture: it would need a call of its own."""
        raise HomeAssistantError("Fresh snapshots are unavailable for the layout")

    async def async_play_audio(self, filename: str) -> None:
        """A layout has no speaker."""
        raise HomeAssistantError("Speaker playback is unavailable for the layout")

    async def async_added_to_hass(self) -> None:
        """Restore the choice, register for the selects, and renew the stream credentials while watched."""
        await super().async_added_to_hass()
        last = await self.async_get_last_extra_data()
        restored = _layout_choice(last.as_dict() if last is not None else None)
        if restored is not None:
            self._choice = restored
        self.coordinator.nvr_layouts[self.serial] = self._choice
        self.coordinator.nvr_layout_cameras[self.serial] = self
        self.async_on_remove(self._async_unregister)
        self.async_on_remove(async_track_time_interval(
            self.hass, self._async_refresh_stream_source, STREAM_SOURCE_REFRESH_INTERVAL))
        if self._choice["cells"] and self.available:
            self.hass.async_create_task(self._async_restore_map())

    @callback
    def _async_unregister(self) -> None:
        """Let the selects know the Layout camera has gone."""
        if self.coordinator.nvr_layout_cameras.get(self.serial) is self:
            del self.coordinator.nvr_layout_cameras[self.serial]

    async def _async_restore_map(self) -> None:
        """Fill the cell map for a restored choice; nothing is placed on the NVR."""
        try:
            await self._async_layout_url()
        except GatewayClientError:
            _LOGGER.debug("Layout cell map unavailable after restore")

    async def _async_refresh_stream_source(self, now: datetime) -> None:
        """Store a fresh URL for HA's next reconnect, without restarting a running view."""
        del now
        stream = self.stream
        if stream is None or self._source_renewal_lock.locked():
            return
        if not stream.outputs() and not stream.dynamic_stream_settings.preload_stream:
            return
        await _async_renew_nvr_view_source(self, stream, self._async_layout_url, self._source_renewal_lock)

    async def async_create_stream(self) -> Stream | None:
        """Give a view that comes back to an unwatched stream a fresh URL before it starts.

        Home Assistant keeps the stream after the last viewer leaves and later
        starts it again with the URL it stored, which the gateway refuses once
        its token has expired. The timer renews only a watched stream, so a
        view that returns to one with no output, or whose worker is down, asks
        for a fresh URL here. A recording or preload keeps its source.
        """
        cached = self.stream
        stream = await super().async_create_stream()
        if (stream is None or stream is not cached
                or stream.dynamic_stream_settings.preload_stream or "recorder" in stream.outputs()
                or stream.outputs() and stream.available):
            return stream
        await _async_renew_nvr_view_source(self, stream, self._async_layout_url, self._source_renewal_lock)
        return stream


class EufyGatewayMainLensCamera(EufyGatewayCamera):
    """Own an opt-in E340 main-lens entity on the existing physical HA device.

    The gateway checks geometry and shares its existing source. This entity
    owns only its image cache and HA consumer, with no camera setting changes.
    The combined camera and its recordings keep their existing identity.
    """

    _named_by_device = False
    _attr_entity_registry_enabled_default = False
    _track_live_audio = False

    def __init__(self, coordinator: EufyGatewayCoordinator, serial: str, *, short_hls_idle: bool = False) -> None:
        """Bind a video-only main crop without inheriting the combined still cache."""
        super().__init__(coordinator, serial, short_hls_idle=short_hls_idle, h264_compatibility=True)
        self._attr_unique_id = f"{serial}_main_lens_camera"
        self._attr_translation_key = "main_lens_experimental"

    @property
    def available(self) -> bool:
        """Withdraw the entity when its exact gateway route loses admission."""
        return self.coordinator.last_update_success and self.camera.get("mainLensViewSupported") is True

    @property
    def supported_features(self) -> CameraEntityFeature:
        """Expose only the gateway's checked derived stream while admitted."""
        return CameraEntityFeature.STREAM if self.available else CameraEntityFeature(0)

    async def _async_stream_url(self) -> str:
        """Renew only the main-lens path, never falling back to the combined view."""
        if not self.available:
            raise GatewayClientError("Main lens view is unavailable")
        return await self.coordinator.client.shared_lens_stream_url(self.serial, "main")

    async def async_camera_image(self, width: int | None = None, height: int | None = None) -> bytes:
        """Read one retained crop without waking the camera or borrowing its full image."""
        return await self.coordinator.image_cache.async_image(self.serial, "snapshot-main",
            lambda: self.coordinator.client.shared_lens_snapshot(self.serial, "main"))

    async def async_capture_snapshot(self, filename: str) -> None:
        """Refuse a full-source capture saved under a main-lens entity name."""
        raise HomeAssistantError("Use the retained main-lens image or capture from the combined camera")

    async def async_record_clip(self, filename: str, duration: int) -> None:
        """Keep gateway clips combined, while camera.record may record this crop."""
        raise HomeAssistantError("Use camera.record to record the main lens")


class EufyGatewayEventImage(EufyGatewayEntity, Camera):
    """Expose the latest event picture without replacing the main camera still.

    One entity lives beside each discovered camera for the config entry
    lifetime. The gateway owns validation and durable retention, while this
    entity performs only authenticated reads and cache-token rotation.
    """

    _attr_translation_key = "event_image"
    _attr_content_type = "image/jpeg"

    def __init__(self, coordinator: EufyGatewayCoordinator, serial: str) -> None:
        """Create an event-image entity with its own stable unique ID."""
        EufyGatewayEntity.__init__(self, coordinator, serial)
        Camera.__init__(self)
        self._attr_unique_id = f"{serial}_event_image"
        self._published_event_image_revision = self._event_image_revision

    @property
    def available(self) -> bool:
        """Keep cached event or fallback pictures readable through gateway outages."""
        return bool(self.camera)

    @property
    def _event_image_revision(self) -> str | None:
        """Invalidate either the event image or its still fallback without mixing revisions."""
        for field in ("eventImage", "snapshot"):
            revision = (self.camera.get(field) or {}).get("revision")
            if isinstance(revision, int):
                return f"{field}:{revision}"
        return None

    @callback
    def _handle_coordinator_update(self) -> None:
        """Rotate the image token after the gateway commits a newer event picture."""
        revision = self._event_image_revision
        if revision != self._published_event_image_revision:
            self._published_event_image_revision = revision
            self.async_update_token()
        super()._handle_coordinator_update()

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes:
        """Return an event picture, retained still fallback, or explicit waiting image."""
        return await self.coordinator.image_cache.async_image(
            self.serial, "event-image",
            lambda: self.coordinator.client.event_image(self.serial),
            allow_fallback=allow_retained_fallback(self.camera),
        )


def _atomic_write(filename: str, data: bytes) -> None:
    """Replace a recording only after the complete MP4 has been written."""
    target = Path(filename)
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        dir=target.parent,
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(descriptor, "wb") as temporary_file:
            temporary_file.write(data)
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        os.replace(temporary_name, target)
    except BaseException:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise


def _read_speaker_audio(filename: str) -> bytes:
    """Read at most one bounded clip, leaving all caller-owned files untouched."""
    with open(filename, "rb") as source:
        data = source.read(320_001)
    if not data or len(data) > 320_000:
        raise ValueError("Speaker audio exceeds its size limit")
    return data



def _live_talkback_camera(camera: dict[str, Any]) -> bool:
    """Select WebRTC only for camera models admitted by the gateway's talkback route."""
    return (WebRTCAnswer is not None and WebRTCError is not None
            and camera.get("liveTalkbackEnabled") is True
            and (camera.get("model"), camera.get("deviceType"))
            in (("T817L", 10031), ("T8210", 7)))


@dataclass
class _LiveTalkbackSession:
    """Own one HA viewer's returned peer ID and candidates pending its answer."""

    gateway_id: str | None = None
    closed: bool = False
    candidates: list[dict[str, Any] | None] = field(default_factory=list)


class EufyGatewayLiveTalkbackCamera(EufyGatewayCamera):
    """Own native viewer signalling while the gateway owns its media and audio.

    Normal cameras keep their HLS class. Each HA session maps only to its own
    returned gateway ID. Pending offers and ICE are bounded, and removal closes
    known peers while a late answer retires itself. Microphone access belongs to
    HA's user-initiated HTTPS player, never to this entity.
    """

    def __init__(self, coordinator: EufyGatewayCoordinator, serial: str, **options: Any) -> None:
        """Bind the existing camera identity and initialise transient signalling."""
        self._talkback_sessions: dict[str, _LiveTalkbackSession] = {}
        self._talkback_offer_lock = asyncio.Lock()
        self._talkback_removed = False
        super().__init__(coordinator, serial, **options)
        if CameraEntityCapabilities is not None:
            self._attr_camera_entity_capabilities = CameraEntityCapabilities(two_way_audio=self.camera.get("liveTalkbackSupported") is True)

    @callback
    def _handle_coordinator_update(self) -> None:
        """Withdraw a muted or unready microphone while keeping the viewer available."""
        if CameraEntityCapabilities is not None:
            self._attr_camera_entity_capabilities = CameraEntityCapabilities(
                two_way_audio=self.camera.get("liveTalkbackSupported") is True
            )
        super()._handle_coordinator_update()

    async def async_handle_async_webrtc_offer(self, offer_sdp: str, session_id: str, send_message: Any) -> None:
        """Answer a normal HA camera offer and retire a superseded exact peer."""
        record = _LiveTalkbackSession()
        answered = False
        stage = "offer"
        try:
            async with self._talkback_offer_lock:
                if self._talkback_removed or not _live_talkback_camera(self.camera):
                    raise GatewayClientError("Live talkback unavailable")
                previous = self._talkback_sessions.get(session_id)
                if previous:
                    previous.closed = True
                    await self._async_close_talkback(previous)
                if len(self._talkback_sessions) >= 2 and session_id not in self._talkback_sessions:
                    raise GatewayClientError("Live talkback unavailable")
                self._talkback_sessions[session_id] = record
                answer = await self.coordinator.client.live_talkback_offer(self.serial, offer_sdp)
                record.gateway_id = answer["sessionId"]
                if record.closed or self._talkback_removed or not _live_talkback_camera(self.camera):
                    await self._async_close_talkback(record)
                    return
                stage = "candidate"
                for candidate in record.candidates:
                    await self.coordinator.client.live_talkback_candidate(self.serial, record.gateway_id, candidate)
                record.candidates.clear()
                stage = "answer"
                send_message(WebRTCAnswer(answer=answer["sdp"]))
                answered = True
        except asyncio.CancelledError:
            record.closed = True
            await self._async_close_talkback(record)
            raise
        except GatewayClientError:
            _LOGGER.warning("Live talkback failed: stage=%s", stage)
            record.closed = True
            await self._async_close_talkback(record)
            if not self._talkback_removed and WebRTCError is not None:
                send_message(WebRTCError(code="stream_failed", message="Live talkback couldn't start. Please reopen the view."))
        finally:
            if not answered:
                record.closed = True
                await self._async_close_talkback(record)
            if record.closed and self._talkback_sessions.get(session_id) is record:
                self._talkback_sessions.pop(session_id, None)

    async def async_on_webrtc_candidate(self, session_id: str, candidate: Any) -> None:
        """Queue early ICE for its pending offer, without forwarding it to another peer."""
        record = self._talkback_sessions.get(session_id)
        if record is None or record.closed or self._talkback_removed:
            return
        value = candidate
        if is_dataclass(candidate):
            value = {"candidate": getattr(candidate, "candidate", None)}
            for attribute, wire_key in (
                ("sdp_mid", "sdpMid"),
                ("sdp_m_line_index", "sdpMLineIndex"),
                ("user_fragment", "usernameFragment"),
            ):
                field_value = getattr(candidate, attribute, None)
                if field_value is not None:
                    value[wire_key] = field_value
        if value is not None and (not isinstance(value, dict) or not isinstance(value.get("candidate"), str)
                or len(value["candidate"]) > 2048):
            self.close_webrtc_session(session_id)
            return
        if record.gateway_id is None:
            if len(record.candidates) >= 32:
                self.close_webrtc_session(session_id)
                return
            record.candidates.append(dict(value) if value is not None else None)
        else:
            try:
                await self.coordinator.client.live_talkback_candidate(self.serial, record.gateway_id, value)
            except GatewayClientError:
                _LOGGER.warning("Live talkback failed: stage=candidate")
                self.close_webrtc_session(session_id)

    @callback
    def close_webrtc_session(self, session_id: str) -> None:
        """Close only this viewer, keeping a pending offer marked for late cleanup."""
        record = self._talkback_sessions.get(session_id)
        if record is None:
            return
        record.closed = True
        record.candidates.clear()
        if record.gateway_id:
            self._talkback_sessions.pop(session_id, None)
            self.hass.async_create_task(self._async_close_talkback(record))

    async def _async_close_talkback(self, record: _LiveTalkbackSession) -> None:
        """Retire one returned gateway ID without retrying microphone content."""
        if record.gateway_id:
            session, record.gateway_id = record.gateway_id, None
            try:
                await self.coordinator.client.close_live_talkback(self.serial, session)
            except GatewayClientError:
                _LOGGER.debug("Live talkback cleanup was not confirmed")

    async def async_will_remove_from_hass(self) -> None:
        """Stop known peers and make every late offer retire instead of publishing."""
        self._talkback_removed = True
        records = list(self._talkback_sessions.values())
        for record in records:
            record.closed = True
            record.candidates.clear()
        await asyncio.gather(*(self._async_close_talkback(record) for record in records))
        self._talkback_sessions.clear()
        await super().async_will_remove_from_hass()
