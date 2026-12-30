"""Authenticated HTTP and SSE client for the local Eufy Mega Security gateway.

Home Assistant talks only to this client. It validates the gateway's JSON
shapes, translates HTTP and transport failures into integration exceptions,
keeps the bearer token in request headers, and parses the SSE stream into
normalized dictionaries. It does not know how Mega login, push notifications,
PPCS packets, or camera media work inside the gateway process.
"""

from __future__ import annotations

import calendar
import json
import re
from datetime import datetime
from urllib.parse import quote, urlencode, urlsplit, unquote, parse_qsl
from collections.abc import AsyncIterator
from typing import Any

from aiohttp import ClientError, ClientResponseError, ClientSession, ClientTimeout


def _cloud_offset_valid(value: Any) -> bool:
    """Admit only whole-minute UTC offsets, including negative offsets."""
    return type(value) is int and abs(value) <= 50400 and value % 60 == 0


def _cloud_month_valid(value: Any) -> bool:
    """Reject coerced or non-ASCII calendar inputs before an HTTP request."""
    return (type(value) is str and re.fullmatch(r"[0-9]{4}-[0-9]{2}", value) is not None
            and 2000 <= int(value[:4]) <= 2100 and 1 <= int(value[5:]) <= 12)


class GatewayClientError(Exception):
    """Report a gateway failure with optional HTTP status and fixed command code."""

    def __init__(self, message: str, *, status: int | None = None, code: str | None = None) -> None:
        """Retain structured failure facts without requiring callers to parse prose."""
        super().__init__(message)
        self.status = status
        self.code = code


class GatewayAuthenticationError(GatewayClientError):
    """Distinguish a rejected gateway token from general connectivity failures."""


class GatewayClient:
    """Provide the integration's sole HTTP and SSE boundary to the gateway.

    One instance is owned by a config entry's coordinator and uses Home
    Assistant's shared HTTP session for its entire lifetime. It validates the
    portions of gateway responses consumed by entities and never handles Eufy
    account credentials or vendor protocol payloads. The inventory response
    negotiates live-view handover for this instance, defaulting off for older
    gateways so they keep their existing recording behaviour.
    """

    def __init__(
        self, session: ClientSession, base_url: str, api_token: str = ""
    ) -> None:
        """Create a client from HA's shared HTTP session and gateway settings."""
        self.live_view_handover_supported = False
        self.hls_view_idle_supported = False
        self.planned_hls_handover_supported = False
        self._session = session
        self.base_url = base_url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {api_token}"} if api_token else {}

    async def saved_event_history(
        self, serial: str, *, page: int | None = None, page_size: int | None = None
    ) -> dict[str, Any]:
        """Read current-day timestamps and require a matching echo for explicit paging."""
        paged = page is not None or page_size is not None
        page = 1 if page is None else page
        page_size = 100 if page_size is None else page_size
        if type(page) is not int or not 1 <= page <= 2000 or type(page_size) is not int or not 1 <= page_size <= 500:
            raise GatewayClientError("Invalid saved history page")
        path = f"/api/cameras/{quote(serial, safe='')}/saved-event-history"
        if paged:
            path += "?" + urlencode({"page": page, "page_size": page_size})
        try:
            payload = await self._json(
                path, method="POST", timeout=70
            )
        except ValueError:
            raise GatewayClientError("Gateway returned invalid saved event history") from None
        events = payload.get("events")
        if type(payload.get("truncated")) is not bool or not isinstance(events, list) or len(events) > page_size:
            raise GatewayClientError("Gateway returned invalid saved event history")
        result = []
        for event in events:
            if not isinstance(event, dict):
                raise GatewayClientError("Gateway returned invalid saved event history")
            local_time = event.get("local_start_time")
            utc_time = event.get("utc_start_time")
            trigger = event.get("trigger_type")
            if (not isinstance(local_time, str)
                    or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}", local_time)
                    or utc_time is not None and (not isinstance(utc_time, str)
                        or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z", utc_time))
                    or trigger is not None and (type(trigger) is not int or not 0 <= trigger <= 65535)):
                raise GatewayClientError("Gateway returned invalid saved event history")
            result.append({"local_start_time": local_time, "utc_start_time": utc_time, "trigger_type": trigger})
        history = {"events": result, "truncated": payload["truncated"]}
        if paged:
            if (type(payload.get("page")) is not int or payload["page"] != page
                    or type(payload.get("page_size")) is not int or payload["page_size"] != page_size
                    or type(payload.get("has_more")) is not bool
                    or payload["has_more"] and (len(result) != page_size or not payload["truncated"])):
                raise GatewayClientError("Gateway did not return the requested saved event page. Update the EMS app.")
            history.update(page=page, page_size=page_size, has_more=payload["has_more"])
        return history

    async def cloud_recordings(self, serial: str, start: int, end: int, offset: int) -> dict[str, Any]:
        """Read one local day's metadata, dropping vendor identities and media references."""
        if (type(serial) is not str or not serial or type(start) is not int
                or type(end) is not int or not 0 <= start < end <= 2**53 - 1
                or end - start > 26 * 3600 or not _cloud_offset_valid(offset)):
            raise GatewayClientError("Invalid cloud metadata request")
        query = urlencode({"start": start, "end": end, "timezone_offset": offset, "count": 1000})
        payload = await self._cloud_metadata_request(f"/api/cameras/{quote(serial, safe='')}/cloud-history?{query}")
        if (not isinstance(payload, dict) or set(payload) != {"records", "mediaPlaybackAvailable"}
                or payload["mediaPlaybackAvailable"] is not False or not isinstance(payload["records"], list)
                or len(payload["records"]) > 1000):
            raise GatewayClientError("Gateway returned invalid cloud metadata")
        seen: set[str] = set()
        rows: list[tuple[int, int, str, bool]] = []
        for row in payload["records"]:
            if (not isinstance(row, dict) or type(row.get("id")) is not str
                    or not 1 <= len(row["id"]) <= 128 or row["id"] in seen
                    or type(row.get("startTime")) is not int or type(row.get("endTime")) is not int
                    or not 0 <= row["startTime"] <= row["endTime"] <= 2**53 - 1
                    or type(row.get("hasCloudMedia")) is not bool):
                raise GatewayClientError("Gateway returned invalid cloud metadata")
            seen.add(row["id"])
            if row["startTime"] < end and row["endTime"] >= start:
                rows.append((row["startTime"], row["endTime"], row["id"], row["hasCloudMedia"]))
        return {"records": [{"start_time": begin, "end_time": finish, "has_cloud_media": media}
                            for begin, finish, _identity, media in sorted(rows)],
                "truncated": len(payload["records"]) == 1000}

    async def cloud_recording_dates(self, serial: str, month: str, offset: int) -> dict[str, Any]:
        """Read unconfirmed calendar hints without returning recording references."""
        if type(serial) is not str or not serial or not _cloud_month_valid(month) or not _cloud_offset_valid(offset):
            raise GatewayClientError("Invalid cloud metadata request")
        query = urlencode({"month": month, "offset": offset})
        payload = await self._cloud_metadata_request(f"/api/cameras/{quote(serial, safe='')}/cloud-calendar?{query}")
        if (not isinstance(payload, dict) or set(payload) != {"month", "days"}
                or payload["month"] != month or not isinstance(payload["days"], list)):
            raise GatewayClientError("Gateway returned invalid cloud metadata")
        maximum = calendar.monthrange(int(month[:4]), int(month[5:]))[1]
        previous = 0
        for day in payload["days"]:
            if type(day) is not int or not previous < day <= maximum:
                raise GatewayClientError("Gateway returned invalid cloud metadata")
            previous = day
        return {"month": month, "days": list(payload["days"])}

    async def _cloud_metadata_request(self, path: str) -> dict[str, Any]:
        """Keep transport details private while preserving gateway authentication failures."""
        try:
            return await self._json(path, timeout=45)
        except (GatewayClientError, ClientError, TimeoutError, ValueError) as error:
            status = getattr(error, "status", None)
            status = status if type(status) is int and 100 <= status <= 599 else None
            code = getattr(error, "code", None)
            code = code if code in ("unavailable", "busy", "rate_limited", "outcome_unknown", "disabled") else None
            if status == 401:
                raise GatewayAuthenticationError("Gateway rejected the API token", status=401) from None
            if status in (404, 501) or code == "disabled":
                message = "Cloud metadata is unavailable on this gateway"
            elif status in (409, 502) or code in ("busy", "rate_limited"):
                message = "Cloud metadata is not available now, try again later"
            else:
                message = "Cloud metadata request failed"
            raise GatewayClientError(message, status=status, code=code) from None

    async def cameras(self) -> list[dict[str, Any]]:
        """Fetch every normalized camera state used to create or update entities."""
        payload = await self._json("/api/cameras")
        cameras = payload.get("cameras")
        if not isinstance(cameras, list):
            raise GatewayClientError("Gateway returned an invalid camera list")
        self.live_view_handover_supported = payload.get("liveViewHandoverSupported") is True
        self.hls_view_idle_supported = payload.get("hlsViewIdleSupported") is True
        self.planned_hls_handover_supported = payload.get("plannedHlsHandoverSupported") is True
        return [
            camera
            for camera in cameras
            if isinstance(camera, dict) and isinstance(camera.get("serial"), str)
        ]

    async def stations(self) -> list[dict[str, Any]]:
        """Fetch the HomeBase stations known to the gateway."""
        payload = await self._json("/api/stations")
        stations = payload.get("stations")
        if not isinstance(stations, list):
            raise GatewayClientError("Gateway returned an invalid station list")
        return [
            station
            for station in stations
            if isinstance(station, dict) and isinstance(station.get("serial"), str)
        ]

    async def sensors(self) -> list[dict[str, Any]]:
        """Fetch standalone sensors, tolerating an older gateway during upgrades.

        A missing endpoint is treated as an empty inventory so Home Assistant
        can update before the add-on without making the existing entry fail.
        Other gateway errors remain visible to the coordinator.
        """
        try:
            payload = await self._json("/api/sensors")
        except GatewayClientError as error:
            if error.status == 404:
                return []
            raise
        sensors = payload.get("sensors")
        if not isinstance(sensors, list):
            raise GatewayClientError("Gateway returned an invalid sensor list")
        return [
            sensor
            for sensor in sensors
            if isinstance(sensor, dict) and isinstance(sensor.get("serial"), str)
        ]

    async def locks(self) -> list[dict[str, Any]]:
        """Read cached opt-in locks, tolerating older gateways without this endpoint."""
        try:
            payload = await self._json("/api/locks")
        except GatewayClientError as error:
            if error.status == 404:
                return []
            raise
        locks = payload.get("locks")
        if not isinstance(locks, list):
            raise GatewayClientError("Gateway returned an invalid lock list")
        return [self._lock_state(lock) for lock in locks]

    async def set_lock_state(self, serial: str, locked: bool) -> dict[str, Any]:
        """Request one absolute action and return only device-confirmed state."""
        payload = await self._json(
            f"/api/locks/{quote(serial, safe='')}/state", method="POST",
            payload={"locked": locked}, timeout=60,
        )
        state = self._lock_state(payload.get("lock"))
        if state.get("readOnly") is True:
            raise GatewayClientError("Read-only lock observations cannot confirm a motor command")
        return state

    async def set_lock_setting(self, serial: str, setting: str, value: bool | int) -> dict[str, Any]:
        """Wait for the gateway's independent setting readback, without optimistic state."""
        payload = await self._json(
            f"/api/locks/{quote(serial, safe='')}/settings", method="POST",
            payload={"setting": setting, "value": value}, timeout=100,
        )
        state = self._lock_state(payload.get("lock"))
        raw = payload.get("lock")
        if not isinstance(raw, dict) or not isinstance(raw.get("settings"), dict) or "settings" not in state:
            raise GatewayClientError("Gateway returned invalid lock settings")
        if setting == "autoLockDelaySeconds" and state["settings"].get(setting) != value:
            raise GatewayClientError("Gateway did not confirm the auto-lock delay")
        return state

    async def refresh_lock(self, serial: str) -> dict[str, Any]:
        """Request a throttled read-only lock query rather than using cached state."""
        payload = await self._json(
            f"/api/locks/{quote(serial, safe='')}/refresh", method="POST", payload={}, timeout=60,
        )
        return self._lock_state(payload.get("lock"))

    @staticmethod
    def _lock_state(value: Any) -> dict[str, Any]:
        """Project only normalized public facts, rejecting ambiguous command results."""
        if (not isinstance(value, dict) or not isinstance(value.get("serial"), str)
                or value.get("model") not in ("T85F1", "T8520", "T8520J11", "T8520S", "T85L0", "T8506", "T8502")
                or value.get("state") not in ("locked", "unlocked", "unknown")
                or not isinstance(value.get("available"), bool)):
            raise GatewayClientError("Gateway returned invalid lock state")
        state = {key: value.get(key) for key in (
            "serial", "name", "model", "state", "available", "batteryPercent", "stateObservedAt"
        )}
        parent = value.get("stationSerial")
        if isinstance(parent, str) and 0 < len(parent) <= 128 and parent.strip() == parent:
            state["stationSerial"] = parent
        if "firmware" in value:
            version = value["firmware"]
            state["firmware"] = version.strip() if isinstance(version, str) and len(version) <= 100 and version.strip() else None
        if value["model"] != "T85F1":
            source = value.get("observationSource")
            expected_source = "device_query" if value["model"] == "T85L0" else "cloud_inventory"
            if value.get("readOnly") is not True or source != expected_source:
                raise GatewayClientError("Gateway returned an invalid read-only lock profile")
            battery = state["batteryPercent"]
            if battery is not None and (type(battery) is not int or not 0 <= battery <= 100):
                raise GatewayClientError("Gateway returned an invalid reported lock battery")
            if state["stateObservedAt"] is not None and not isinstance(state["stateObservedAt"], str):
                raise GatewayClientError("Gateway returned an invalid lock observation time")
            state["readOnly"] = True
            state["observationSource"] = source
            if source == "cloud_inventory":
                return state
        elif value.get("readOnly") is not None or value.get("observationSource") is not None:
            raise GatewayClientError("Gateway returned an invalid E30 lock profile")
        event = value.get("lastEvent")
        if (isinstance(event, dict) and set(event) == {"action", "method", "userName", "receivedAt"}
                and event.get("action") in ("locked", "unlocked")
                and event.get("method") in ("manual", "automatic", "keypad", "passcode", "fingerprint",
                                            "app", "temporary_passcode", "nfc")):
            name, stamp = event["userName"], event["receivedAt"]
            valid_name = name is None or (isinstance(name, str) and 0 < len(name) <= 100
                                         and name.strip() == name
                                         and not any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in name))
            try:
                received = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                valid_time = received.tzinfo is not None
            except (TypeError, ValueError, AttributeError):
                valid_time = False
            if valid_name and valid_time:
                state["lastEvent"] = {"action": event["action"], "method": event["method"],
                                      "userName": None if event["method"] in ("manual", "automatic", "keypad") else name,
                                      "receivedAt": stamp}
        if state.get("readOnly"):
            if "keypadLockoutAt" in value:
                stamp = value["keypadLockoutAt"]
                try:
                    valid_time = datetime.fromisoformat(stamp.replace("Z", "+00:00")).tzinfo is not None
                except (TypeError, ValueError, AttributeError):
                    valid_time = False
                state["keypadLockoutAt"] = stamp if valid_time else None
            return state
        settings = value.get("settings")
        if isinstance(settings, dict):
            booleans = ("autoLock", "notifications", "lockedNotifications", "unlockedNotifications")
            volume = settings.get("volume")
            valid = all(key in settings for key in ("volume", *booleans, "observedAt", "notificationsObservedAt"))
            valid = valid and (volume is None or (type(volume) is int and 0 <= volume <= 3))
            valid = valid and all(settings.get(key) is None or type(settings[key]) is bool for key in booleans)
            valid = valid and all(settings.get(key) is None or isinstance(settings[key], str) for key in ("observedAt", "notificationsObservedAt"))
            if valid:
                state["settings"] = {key: settings.get(key) for key in ("volume", *booleans, "observedAt", "notificationsObservedAt")}
                if "autoLockDelaySeconds" in settings:
                    delay = settings["autoLockDelaySeconds"]
                    state["settings"]["autoLockDelaySeconds"] = delay if type(delay) is int and 1 <= delay <= 3600 else None
        return state

    async def stored_recordings(self, serial: str, date: str) -> list[dict[str, Any]]:
        """List a day of camera-owned event clips using opaque gateway references."""
        payload = await self._json(
            f"/api/cameras/{quote(serial, safe='')}/recordings?date={quote(date, safe='')}",
            timeout=60,
        )
        records = payload.get("records")
        if not isinstance(records, list) or any(
            not isinstance(record, dict)
            or not isinstance(record.get("id"), str)
            or not re.fullmatch(r"[a-f0-9]{64}", record["id"])
            or not isinstance(record.get("startTime"), str)
            for record in records
        ):
            raise GatewayClientError("Gateway returned invalid recordings")
        return records

    async def prepare_recording(self, serial: str, record_id: str) -> None:
        """Wait for a bounded camera download and full media verification."""
        result = await self._json(
            f"/api/cameras/{quote(serial, safe='')}/recordings/{record_id}/prepare",
            method="POST", timeout=120,
        )
        if result.get("ready") is not True:
            raise GatewayClientError("Recording was not prepared")

    async def recording_media(
        self, serial: str, record_id: str, byte_range: str | None = None,
        *, head: bool = False,
    ) -> tuple[int, bytes, dict[str, str]]:
        """Read only prepared MP4 bytes, retaining authentication inside HA.

        A single browser range is forwarded for seeking. The gateway owns the
        expiring cache and the client limits each response to 32 MiB.
        """
        headers = dict(self._headers)
        if byte_range is not None:
            if len(byte_range) > 64 or not re.fullmatch(r"bytes=\d*-\d*", byte_range):
                raise GatewayClientError("Invalid recording byte range")
            headers["Range"] = byte_range
        path = f"/api/cameras/{quote(serial, safe='')}/recordings/{record_id}/video"
        try:
            async with self._session.request(
                "HEAD" if head else "GET", self._url(path), headers=headers,
                timeout=ClientTimeout(total=60),
            ) as response:
                if response.status not in (200, 206, 416, 404):
                    self._raise_for_status(response)
                    raise GatewayClientError("Unexpected recording response")
                forwarded = {
                    key: response.headers[key]
                    for key in ("Content-Type", "Content-Range", "Content-Length", "Accept-Ranges")
                    if key in response.headers
                }
                forwarded["Cache-Control"] = "no-store"
                if response.status in (404, 416) or head:
                    return response.status, b"", forwarded
                if response.headers.get("Content-Type", "").split(";")[0] != "video/mp4":
                    raise GatewayClientError("Gateway returned invalid recording media")
                chunks = []
                length = 0
                async for chunk in response.content.iter_chunked(65536):
                    length += len(chunk)
                    if length > 32 * 1024 * 1024:
                        raise GatewayClientError("Recording response exceeded its limit")
                    chunks.append(chunk)
                return response.status, b"".join(chunks), forwarded
        except (ClientError, TimeoutError) as error:
            raise GatewayClientError("Recording gateway request failed") from error

    async def diagnostic_summary(self) -> dict[str, Any]:
        """Fetch the gateway's projected cross-device metadata without private media."""
        return await self._json("/api/diagnostics/summary")

    async def catalogue_evidence(self) -> dict[str, Any]:
        """Fetch the gateway's privacy-safe device catalogue evidence."""
        return await self._json("/api/diagnostics/catalogue-evidence")

    async def event_delivery_diagnostic(self) -> dict[str, Any]:
        """Fetch process-lifetime push transport counters without payload data."""

        return await self._json("/api/diagnostics/event-delivery")

    async def station(self, serial: str) -> dict[str, Any]:
        """Fetch one HomeBase state by serial for an explicit readback."""
        payload = await self._json(f"/api/stations/{serial}")
        station = payload.get("station", payload)
        if not isinstance(station, dict) or not isinstance(station.get("serial"), str):
            raise GatewayClientError("Gateway returned an invalid station response")
        return station

    async def set_station_guard_mode(self, serial: str, mode: int) -> dict[str, Any]:
        """Set a station's configured guard mode and return confirmed state."""
        return await self._station_command(
            f"/api/stations/{serial}/guard-mode", {"mode": mode}
        )

    async def set_station_alarm_volume(self, serial: str, value: int) -> dict[str, Any]:
        """Set a station's alarm volume and return confirmed state."""
        return await self._station_command(
            f"/api/stations/{serial}/alarm-volume", {"value": value}
        )

    async def set_station_prompt_volume(
        self, serial: str, value: int
    ) -> dict[str, Any]:
        """Set a station's prompt volume and return confirmed state."""
        return await self._station_command(
            f"/api/stations/{serial}/prompt-volume", {"value": value}
        )

    async def set_station_alarm_tone(self, serial: str, value: int) -> dict[str, Any]:
        """Set a station's alarm tone and return confirmed state."""
        return await self._station_command(
            f"/api/stations/{serial}/alarm-tone", {"value": value}
        )

    async def set_station_siren(self, serial: str, duration: int) -> dict[str, Any]:
        """Trigger or stop a HomeBase siren for the requested duration."""
        return await self._station_command(
            f"/api/stations/{serial}/siren", {"duration": duration}
        )

    async def snapshot(self, serial: str, *, live_revision: int | None = None) -> bytes | None:
        """Read a retained still, or verify the exact revision requested by a fresh save."""
        path = f"/api/cameras/{quote(serial, safe='')}/snapshot"
        if live_revision is not None:
            path += f"?live_revision={live_revision}"
        try:
            async with self._session.get(self._url(path), headers=self._headers) as response:
                if response.status == 404:
                    return None
                self._raise_for_status(response)
                if live_revision is not None and response.headers.get("ETag") != f'"{live_revision}"':
                    raise GatewayClientError("The captured camera frame is no longer available")
                return await response.read()
        except (ClientError, TimeoutError) as error:
            raise GatewayClientError(str(error)) from error

    async def shared_lens_snapshot(
        self, serial: str, lens: str, *, live_revision: int | None = None
    ) -> bytes | None:
        """Read one pane and verify its live revision when saving a fresh frame."""
        if lens not in ("fixed", "movable", "main"):
            raise GatewayClientError("Invalid shared lens")
        path = f"/api/cameras/{quote(serial, safe='')}/snapshot-{lens}"
        if live_revision is not None:
            path += f"?live_revision={live_revision}"
        try:
            async with self._session.get(self._url(path), headers=self._headers) as response:
                self._raise_for_status(response)
                if live_revision is not None and response.headers.get("ETag") != f'"{live_revision}"':
                    raise GatewayClientError("The captured camera frame is no longer available")
                return await response.read()
        except (ClientError, TimeoutError) as error:
            raise GatewayClientError(str(error)) from error

    async def shared_lens_stream_url(self, serial: str, lens: str, *, native: bool = False) -> str:
        """Require an explicit pane response, never retrying against a normal stream.

        Native asks for the lens's own unconverted call. A gateway that predates
        native panes refuses that request, and the pane falls back to its
        compatible H.264 route. Every response must name the requested pane.
        """
        if lens not in ("fixed", "movable", "main"):
            raise GatewayClientError("Invalid shared lens")
        if lens == "main" and native:
            raise GatewayClientError("Main lens requires the checked crop")
        token_path = f"/api/cameras/{quote(serial, safe='')}/stream-token"
        if native:
            try:
                payload = await self._json(token_path, method="POST",
                                           payload={"profile": "native", "audio": "off", "lens": lens})
            except GatewayClientError as error:
                if error.status != 400:
                    raise
                native = False
        if not native:
            payload = await self._json(token_path, method="POST",
                                       payload={"profile": "compatible", "audio": "off", "lens": lens})
        if not isinstance(payload, dict) or native and payload.get("profile") != "native":
            raise GatewayClientError("Gateway returned an invalid shared lens path")
        path = payload.get("path")
        if not isinstance(path, str) or payload.get("lens") != lens or "\\" in path:
            raise GatewayClientError("Gateway returned an invalid shared lens path")
        parts = urlsplit(path)
        media = f"live-{lens}-native.annexb" if native else f"live-{lens}.h264"
        if (parts.scheme or parts.netloc or parts.fragment
                or parts.path != f"/api/cameras/{quote(serial, safe='')}/{media}"):
            raise GatewayClientError("Gateway returned an invalid shared lens path")
        return self._url(path)

    async def multiview_stream_url(self, station: str, *, doorbell: bool = False) -> str:
        """Ask for one NVR's native multi-view, never falling back to another route.

        The multi-view is native video only. Every response must name the
        requested NVR's multi-view route and the native profile. With
        ``doorbell`` it must be the route that wakes and shows the NVR's
        doorbell, and without it the route that leaves the doorbell out.
        """
        request = {"profile": "native", "audio": "off", **({"doorbell": "on"} if doorbell else {})}
        payload = await self._json(f"/api/stations/{quote(station, safe='')}/stream-token", method="POST", payload=request)
        if (not isinstance(payload, dict) or payload.get("profile") != "native" or payload.get("view") != "multiview"
                or (payload.get("doorbell") == "on") is not doorbell):
            raise GatewayClientError("Gateway returned an invalid multi-view path")
        path = payload.get("path")
        if not isinstance(path, str) or "\\" in path:
            raise GatewayClientError("Gateway returned an invalid multi-view path")
        parts = urlsplit(path)
        media = "live-multiview-doorbell-native.annexb" if doorbell else "live-multiview-native.annexb"
        if (parts.scheme or parts.netloc or parts.fragment
                or parts.path != f"/api/stations/{quote(station, safe='')}/{media}"):
            raise GatewayClientError("Gateway returned an invalid multi-view path")
        return self._url(path)

    async def nvr_layout(self, station: str, layout: str, cells: list[tuple[str, str | None]]) -> dict[str, Any]:
        """Place a layout of one NVR's cameras, returning its signed route and cell map.

        Nothing starts on the NVR until the route is opened. Every response must
        name this NVR's own layout route, the native profile and one cell for
        each camera asked for. A refusal keeps only the gateway's own message.
        """
        try:
            payload = await self._json(
                f"/api/stations/{quote(station, safe='')}/layout-stream-token", method="POST",
                payload={"layout": layout, "cells": [{"camera": camera, **({"lens": lens} if lens else {})} for camera, lens in cells]})
        except GatewayClientError as error:
            if error.status == 409:
                raise GatewayClientError(str(error).removeprefix("Gateway returned HTTP 409: "), status=409) from None
            raise
        invalid = GatewayClientError("Gateway returned an invalid layout")
        if (not isinstance(payload, dict) or payload.get("profile") != "native" or payload.get("view") != "layout"
                or payload.get("layout") not in ("single", "stacked_2", "stacked_3", "grid_2x2", "grid_3x3") or not isinstance(payload.get("path"), str) or "\\" in payload["path"]):
            raise invalid
        parts = urlsplit(payload["path"])
        if (parts.scheme or parts.netloc or parts.fragment
                or parts.path != f"/api/stations/{quote(station, safe='')}/live-layout-native.annexb"):
            raise invalid
        sized = payload["layout"] != "single"
        dimensions = [payload.get(key) for key in ("width", "height")]
        grid = [payload.get(key) for key in ("rows", "columns")]
        if (not all(type(value) is int and value > 0 for value in grid)
                or not all(type(value) is int and value > 0 if sized else value is None for value in dimensions)):
            raise invalid
        asked = {camera for camera, _lens in cells}
        placed = payload.get("cells")
        if not isinstance(placed, list) or len(placed) != len(cells):
            raise invalid
        map_cells = []
        for cell in placed:
            if (not isinstance(cell, dict) or cell.get("camera") not in asked or cell.get("lens") not in (None, "fixed", "movable")
                    or not all(type(cell.get(key)) is int and cell[key] >= 0 for key in ("row", "column", "x", "y"))
                    or not all(type(cell.get(key)) is int and cell[key] > 0 if sized else cell.get(key) is None for key in ("width", "height"))):
                raise invalid
            map_cells.append({key: cell[key] for key in ("camera", "lens", "row", "column", "x", "y", "width", "height")})
        return {"url": self._url(payload["path"]), "layout": payload["layout"], "width": dimensions[0], "height": dimensions[1],
                "rows": grid[0], "columns": grid[1], "cells": map_cells}

    async def event_image(self, serial: str) -> bytes | None:
        """Read the latest event picture, returning None before one arrives."""
        try:
            async with self._session.get(
                self._url(f"/api/cameras/{serial}/event-image"),
                headers=self._headers,
            ) as response:
                if response.status == 404:
                    return None
                self._raise_for_status(response)
                return await response.read()
        except (ClientError, TimeoutError) as error:
            raise GatewayClientError(str(error)) from error

    async def stream_url(self, serial: str, *, native: bool = False, audio: bool | None = None) -> str:
        """Create a signed viewer URL, validating the opt-in native boundary.

        Every returned source must belong to the requested camera and profile.
        Compatible calls without an audio choice retain the empty POST. An audio
        choice asks for the camera's live audio, or
        for video only; a gateway that predates it refuses the field, and the
        request is repeated without it. Native responses fail closed when an
        older gateway ignores the profile.
        """
        choice = {} if audio is None else {"audio": "on" if audio else "off"}
        if not native:
            if choice:
                try:
                    payload = await self._json(f"/api/cameras/{quote(serial, safe='')}/stream-token", method="POST", payload=choice)
                except GatewayClientError as error:
                    if error.status != 400:
                        raise
                    payload = await self._json(f"/api/cameras/{quote(serial, safe='')}/stream-token", method="POST")
            else:
                payload = await self._json(f"/api/cameras/{quote(serial, safe='')}/stream-token", method="POST")
            try:
                path = payload.get("path")
                if not isinstance(path, str) or "\\" in path or "//" in path or ".." in path:
                    raise ValueError
                parts = urlsplit(path)
                if parts.scheme or parts.netloc or parts.fragment or re.search(r"%(?![0-9a-fA-F]{2})", parts.path):
                    raise ValueError
                segments = [unquote(segment, errors="strict") for segment in parts.path.split("/")]
                if segments[:4] != ["", "api", "cameras", serial] or len(segments) != 5 \
                        or segments[4] not in ("live.h264", "live.ts"):
                    raise ValueError
                query = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True) if parts.query else []
                if len(query) > 1 or any(key != "access_token" or not value for key, value in query):
                    raise ValueError
            except (ValueError, TypeError, AttributeError, UnicodeError):
                raise GatewayClientError("Gateway returned an invalid compatible stream response") from None
            return self._url(path)
        try:
            token_path = f"/api/cameras/{quote(serial, safe='')}/stream-token"
            try:
                payload = await self._json(token_path, method="POST", payload={"profile": "native", **choice})
            except GatewayClientError as error:
                if not choice or error.status != 400:
                    raise
                payload = await self._json(token_path, method="POST", payload={"profile": "native"})
            if not isinstance(payload, dict) or payload.get("profile") != "native":
                raise ValueError
            path = payload.get("path")
            if not isinstance(path, str) or "\\" in path or "//" in path or ".." in path:
                raise ValueError
            parts = urlsplit(path)
            if parts.scheme or parts.netloc or parts.fragment or re.search(r"%(?![0-9a-fA-F]{2})", parts.path):
                raise ValueError
            segments = [unquote(segment, errors="strict") for segment in parts.path.split("/")]
            if segments[:4] != ["", "api", "cameras", serial] or len(segments) != 5 \
                    or segments[4] not in ("live-native.annexb", "live-native.ts"):
                raise ValueError
            query = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True) if parts.query else []
            if len(query) > 1 or any(key != "access_token" for key, _ in query):
                raise ValueError
            if self._headers and not query:
                raise ValueError
            if query and re.fullmatch(r"native\.(0|[1-9][0-9]{0,15})\.[A-Za-z0-9_-]{43}", query[0][1]) is None:
                raise ValueError
        except (ValueError, TypeError, AttributeError, GatewayClientError):
            raise GatewayClientError("Gateway returned an invalid native stream response") from None
        return self._url(path)

    async def prepare_planned_hls(self, serial: str, view: str) -> str | None:
        """Request a short-lived replacement ticket for the current view."""
        payload = await self._json(
            f"/api/cameras/{quote(serial, safe='')}/planned-hls", method="POST",
            payload={"view": view}, timeout=3,
        )
        ticket = payload.get("handover")
        return ticket if isinstance(ticket, str) and re.fullmatch(r"[A-Za-z0-9_-]{24}", ticket) else None

    async def hold_live_view(self, serial: str, view: str) -> bool:
        """Keep an NVR call with a marked view that Home Assistant now records from."""
        payload = await self._json(
            f"/api/cameras/{quote(serial, safe='')}/live-view-hold", method="POST",
            payload={"view": view}, timeout=5,
        )
        return payload.get("held") is True

    async def capture_snapshot(self, serial: str, *, lens: str | None = None) -> bytes:
        """Capture the exact live frame, optionally fetching one admitted NVR pane."""
        if lens not in (None, "fixed", "movable"):
            raise GatewayClientError("Invalid shared lens for a fresh capture")
        response = await self._json(f"/api/cameras/{quote(serial, safe='')}/capture-snapshot", method="POST")
        snapshot = response.get("snapshot")
        revision = snapshot.get("revision") if isinstance(snapshot, dict) and snapshot.get("source") == "live" else None
        if type(revision) is not int or revision < 1:
            raise GatewayClientError("Gateway did not report a fresh camera frame")
        if lens is None:
            data = await self.snapshot(serial, live_revision=revision)
        else:
            data = await self.shared_lens_snapshot(serial, lens, live_revision=revision)
        if data is None:
            raise GatewayClientError("The captured camera frame is no longer available")
        return data

    async def live_talkback_offer(self, serial: str, sdp: str) -> dict[str, str]:
        """Negotiate one transient browser peer without retaining its SDP."""
        if not isinstance(sdp, str) or len(sdp.encode()) > 65536:
            raise GatewayClientError("Invalid live talkback offer")
        payload = await self._json(
            f"/api/cameras/{quote(serial, safe='')}/live-talkback", method="POST",
            payload={"sdp": sdp}, timeout=20,
        )
        session = payload.get("sessionId")
        answer = payload.get("sdp")
        valid_session = isinstance(session, str) and re.fullmatch(r"[a-f0-9]{32}", session) is not None
        if (not valid_session or not isinstance(answer, str) or not answer.startswith("v=0")
                or len(answer.encode()) > 65536):
            if valid_session:
                try:
                    await self.close_live_talkback(serial, session)
                except GatewayClientError:
                    pass
            raise GatewayClientError("Gateway returned invalid live talkback negotiation")
        return {"sessionId": session, "sdp": answer}

    async def live_talkback_candidate(self, serial: str, session: str, candidate: dict[str, Any] | None) -> None:
        """Forward a bounded browser ICE candidate only to its returned peer ID."""
        if not isinstance(session, str) or re.fullmatch(r"[a-f0-9]{32}", session) is None:
            raise GatewayClientError("Invalid live talkback session")
        await self._json(
            f"/api/cameras/{quote(serial, safe='')}/live-talkback/{session}", method="PATCH",
            payload={"candidate": candidate}, timeout=10,
        )

    async def close_live_talkback(self, serial: str, session: str) -> None:
        """Wait for the exact peer's speaker, encoders and source consumer to retire."""
        if not isinstance(session, str) or re.fullmatch(r"[a-f0-9]{32}", session) is None:
            raise GatewayClientError("Invalid live talkback session")
        try:
            await self._json(
                f"/api/cameras/{quote(serial, safe='')}/live-talkback/{session}", method="DELETE", timeout=15,
            )
        except GatewayClientError as error:
            if error.status != 409:
                raise

    async def set_camera_enabled(
        self, serial: str, enabled: bool
    ) -> dict[str, Any]:
        """Set camera enablement and return the gateway's confirmed state."""
        camera = await self._json(
            f"/api/cameras/{serial}/enabled",
            method="POST",
            payload={"enabled": enabled},
        )
        if not isinstance(camera.get("serial"), str):
            raise GatewayClientError("Gateway returned an invalid camera response")
        return camera

    async def set_camera_motion_detection(
        self, serial: str, enabled: bool
    ) -> dict[str, Any]:
        """Allow the gateway's 90-second motion confirmation scope to finish."""
        camera = await self._json(
            f"/api/cameras/{serial}/motion-detection",
            method="POST",
            payload={"enabled": enabled},
            timeout=120,
        )
        if not isinstance(camera.get("serial"), str):
            raise GatewayClientError("Gateway returned an invalid camera response")
        return camera

    async def set_camera_setting(self, serial: str, setting: str, value: bool | int) -> dict[str, Any]:
        """Await an independently confirmed setting within the gateway's 90-second deadline."""
        field = {"motionSensitivity": "motionSensitivityStep", "homebaseChime": "homebaseChimeEnabled", "lightBrightness": "lightBrightness", "manualFloodlight": "manualFloodlightEnabled"}.get(setting)
        if field is None:
            raise GatewayClientError("Unsupported camera setting", code="unavailable")
        try:
            camera = await self._json(
                f"/api/cameras/{quote(serial, safe='')}/settings", method="POST",
                payload={"setting": setting, "value": value}, timeout=140,
            )
        except GatewayClientError as error:
            if error.status is None and error.code is None:
                raise GatewayClientError("Camera setting outcome is unknown", code="outcome_unknown") from error
            raise
        observed = camera.get("reportedSettings", {}).get(field) if isinstance(camera, dict) and isinstance(camera.get("reportedSettings"), dict) else None
        if not isinstance(camera, dict) or camera.get("serial") != serial or type(observed) is not type(value) or observed != value:
            raise GatewayClientError("Gateway did not confirm the camera setting", code="outcome_unknown")
        return camera

    async def set_camera_preference(self, serial: str, name: str, value: int) -> dict[str, Any]:
        """Write an admitted preference and return the gateway's fresh confirmed state."""
        camera = await self._json(f"/api/cameras/{serial}/preferences", method="POST", payload={"preference": name, "value": value}, timeout=120)
        if not isinstance(camera.get("serial"), str):
            raise GatewayClientError("Gateway returned an invalid camera response")
        return camera

    async def set_camera_audio_recording(
        self, serial: str, enabled: bool
    ) -> dict[str, Any]:
        """Set recorded audio independently of the microphone and return confirmed gateway state."""
        camera = await self._json(
            f"/api/cameras/{serial}/audio-recording",
            method="POST",
            payload={"enabled": enabled},
        )
        if not isinstance(camera.get("serial"), str):
            raise GatewayClientError("Gateway returned an invalid camera response")
        return camera

    async def set_camera_streaming_quality(
        self, serial: str, quality: int, *, nvr: bool = False
    ) -> dict[str, Any]:
        """Set live quality independently of recorded-video quality, returning confirmed state."""
        camera = await self._json(
            f"/api/cameras/{serial}/streaming-quality",
            method="POST",
            payload={"quality": quality}, timeout=120 if nvr else 60, nvr=nvr,
        )
        if not isinstance(camera.get("serial"), str) or nvr and camera.get("serial") != serial:
            raise GatewayClientError("Request outcome is unknown. Check Eufy before trying again." if nvr else "Gateway returned an invalid camera response", code="outcome_unknown" if nvr else None)
        return camera

    async def set_camera_guard_mode(self, serial: str, mode: int) -> dict[str, Any]:
        """Set a standalone camera guard mode and return confirmed state."""
        camera = await self._json(
            f"/api/cameras/{serial}/guard-mode",
            method="POST",
            payload={"mode": mode},
        )
        if not isinstance(camera.get("serial"), str):
            raise GatewayClientError("Gateway returned an invalid camera response")
        return camera

    async def refresh_camera_capabilities(self, serial: str) -> dict[str, Any]:
        """Refresh one eligible direct camera's safe on-device capability reads."""
        camera = await self._json(
            f"/api/cameras/{serial}/refresh-capabilities", method="POST"
        )
        if not isinstance(camera.get("serial"), str):
            raise GatewayClientError("Gateway returned an invalid camera response")
        return camera

    async def set_camera_night_vision(
        self, serial: str, mode: int, *, nvr: bool = False
    ) -> dict[str, Any]:
        """Set a camera's night-vision mode and return confirmed gateway state."""
        camera = await self._json(
            f"/api/cameras/{serial}/night-vision",
            method="POST",
            payload={"mode": mode}, timeout=120 if nvr else 60, nvr=nvr,
        )
        if not isinstance(camera.get("serial"), str) or nvr and camera.get("serial") != serial:
            raise GatewayClientError("Request outcome is unknown. Check Eufy before trying again." if nvr else "Gateway returned an invalid camera response", code="outcome_unknown" if nvr else None)
        return camera

    async def perform_nvr_live_control(self, serial: str, direction: str | None = None, level: int | None = None) -> dict[str, Any]:
        """Build one finite request, with no retry after an uncertain response."""
        if direction in ("left", "right", "up", "down") and level is None:
            payload = {"kind": "pan", "direction": direction}
        elif direction is None and type(level) is int and level in (1, 2, 3):
            payload = {"kind": "zoom", "level": level}
        else:
            raise GatewayClientError("Unavailable NVR action", code="unavailable")
        result = await self._json(f"/api/cameras/{serial}/nvr-live-control", method="POST", payload=payload, timeout=120, nvr=True)
        if result.get("outcome") != "request_accepted" or result.get("physicalConfirmationRequired") is not True:
            raise GatewayClientError("Request outcome is unknown. Check Eufy before trying again.", code="outcome_unknown")
        return {"outcome": "request_accepted", "physicalConfirmationRequired": True}

    async def set_nvr_view(self, serial: str, view: int) -> dict[str, Any]:
        """Change the idle camera's next-stream preference, owned by the gateway."""
        if type(view) is not int or view not in (0, 1, 2):
            raise GatewayClientError("Unavailable NVR view", code="unavailable")
        camera = await self._json(f"/api/cameras/{serial}/nvr-view", method="POST", payload={"view": view}, timeout=120, nvr=True)
        if camera.get("serial") != serial:
            raise GatewayClientError("Request outcome is unknown. Check Eufy before trying again.", code="outcome_unknown")
        return camera

    async def set_nvr_multiview_lens(self, serial: str, lens: int) -> dict[str, Any]:
        """Choose the lens a camera shows in its NVR's multi-view cell, owned by the gateway."""
        if type(lens) is not int or lens not in (0, 1):
            raise GatewayClientError("Unavailable multi-view lens", code="unavailable")
        camera = await self._json(f"/api/cameras/{serial}/nvr-multiview-lens", method="POST", payload={"lens": lens}, nvr=True)
        if camera.get("serial") != serial:
            raise GatewayClientError("Request outcome is unknown. Check Eufy before trying again.", code="outcome_unknown")
        return camera

    async def set_camera_siren(self, serial: str, duration: int) -> None:
        """Trigger or stop a camera siren using a device-side duration."""
        await self._json(
            f"/api/cameras/{serial}/siren",
            method="POST",
            payload={"duration": duration},
        )

    async def set_camera_light(self, serial: str, enabled: bool) -> None:
        """Send a momentary manual-light action without inventing persistent state."""
        await self._json(
            f"/api/cameras/{serial}/light",
            method="POST",
            payload={"enabled": enabled},
        )

    async def quick_responses(self, serial: str) -> list[dict[str, Any]]:
        """Read saved reply metadata without retrieving audio or storage paths."""
        result = await self._json(f"/api/cameras/{quote(serial, safe='')}/quick-responses", timeout=65)
        replies = result.get("replies")
        if not isinstance(replies, list) or len(replies) > 6:
            raise GatewayClientError("Saved reply list unavailable")
        seen: set[int] = set()
        for reply in replies:
            if (not isinstance(reply, dict) or set(reply) != {"id", "name", "custom"}
                    or type(reply["id"]) is not int or reply["id"] not in (1, 2, 3, 100, 101, 102)
                    or reply["id"] in seen or not isinstance(reply["name"], str)
                    or not reply["name"].strip() or len(reply["name"]) > 80
                    or any(ord(char) < 32 or ord(char) == 127 for char in reply["name"])
                    or type(reply["custom"]) is not bool or reply["custom"] != (reply["id"] >= 100)):
                raise GatewayClientError("Saved reply list unavailable")
            seen.add(reply["id"])
        return replies

    async def play_quick_response(self, serial: str, reply_id: int) -> None:
        """Dispatch once. A lost acknowledgement must never cause automatic replay."""
        if type(reply_id) is not int or reply_id not in (1, 2, 3, 100, 101, 102):
            raise GatewayClientError("Choose one saved reply")
        result = await self._json(f"/api/cameras/{quote(serial, safe='')}/quick-responses", method="POST",
                                  payload={"id": reply_id}, timeout=65)
        if result != {"outcome": "acknowledged", "physicalConfirmationRequired": True}:
            raise GatewayClientError("Playback outcome is unknown. Check before trying again.")

    async def pan_camera(self, serial: str, direction: str) -> None:
        """Send one direct movement click without retrying an unknown outcome."""
        if direction not in ("left", "right", "up", "down"):
            raise GatewayClientError("Choose one camera direction")
        try:
            result = await self._json(
                f"/api/cameras/{serial}/pan", method="POST",
                payload={"direction": direction}, timeout=60,
            )
        except GatewayAuthenticationError:
            raise
        except (GatewayClientError, ValueError):
            raise GatewayClientError("Movement outcome is unknown. Check the camera before trying again.") from None
        if result.get("outcome") != "acknowledged" or result.get("physicalConfirmationRequired") is not True:
            raise GatewayClientError("Movement outcome is unknown. Check the camera before trying again.")

    async def camera_preset_positions(self, serial: str) -> list[dict[str, Any]]:
        """Return enabled-slot metadata without retaining names or thumbnails."""
        payload = await self._json(f"/api/cameras/{serial}/preset-positions")
        positions = payload.get("positions")
        if not isinstance(positions, list):
            raise GatewayClientError("Gateway returned invalid preset positions")
        return [
            position
            for position in positions
            if isinstance(position, dict)
            and isinstance(position.get("index"), int)
            and not isinstance(position.get("index"), bool)
            and isinstance(position.get("enabled"), bool)
            and isinstance(position.get("isDefault"), bool)
        ]

    async def select_camera_preset_position(self, serial: str, index: int) -> None:
        """Move once to a gateway-validated stored camera position."""
        await self._json(
            f"/api/cameras/{serial}/preset-position",
            method="POST",
            payload={"index": index},
        )

    async def set_camera_ai_tracking(self, serial: str, enabled: bool, *, nvr: bool = False) -> None:
        """Send the physically verified AI-tracking action without local state."""
        await self._json(
            f"/api/cameras/{serial}/ai-tracking",
            method="POST",
            payload={"enabled": enabled}, timeout=120 if nvr else 60, nvr=nvr,
        )

    async def set_camera_auto_cruise(self, serial: str, enabled: bool) -> None:
        """Send the physically verified automatic-cruise action without state."""
        await self._json(
            f"/api/cameras/{serial}/auto-cruise",
            method="POST",
            payload={"enabled": enabled},
        )

    async def play_audio(self, serial: str, data: bytes) -> None:
        """Submit a bounded AAC clip without sending local filenames to the gateway."""
        if not data or len(data) > 320_000:
            raise GatewayClientError("Speaker audio exceeds its size limit")
        try:
            async with self._session.post(
                self._url(f"/api/cameras/{serial}/speaker-audio"),
                headers={**self._headers, "Content-Type": "audio/aac"},
                data=data,
                timeout=ClientTimeout(total=70),
            ) as response:
                self._raise_for_status(response)
                result = await response.json(content_type=None)
                if not isinstance(result, dict) or result.get("ok") is not True:
                    raise GatewayClientError("Gateway did not complete speaker playback")
        except (ClientError, TimeoutError, ValueError) as error:
            raise GatewayClientError("Speaker playback failed") from error

    async def record_clip(self, serial: str, duration: int) -> bytes:
        """Request a bounded MP4 and reject a response that is not an MP4 file."""
        try:
            async with self._session.post(
                self._url(f"/api/cameras/{serial}/record.mp4"),
                headers=self._headers,
                json={"duration": duration},
                timeout=ClientTimeout(total=duration + 50),
            ) as response:
                self._raise_for_status(response)
                data = await response.read()
                if len(data) < 12 or data[4:8] != b"ftyp":
                    raise GatewayClientError(
                        "Gateway returned an invalid MP4 recording"
                    )
                return data
        except (ClientError, TimeoutError) as error:
            if isinstance(error, GatewayClientError):
                raise
            raise GatewayClientError(str(error)) from error

    async def events(self) -> AsyncIterator[dict[str, Any]]:
        """Yield events without a total lifetime limit, failing a silent connection.

        The gateway sends a heartbeat every fifteen seconds. Three silent
        heartbeat intervals return control to the coordinator's reconnect loop.
        """
        try:
            async with self._session.get(
                self._url("/api/events"), headers=self._headers,
                timeout=ClientTimeout(total=None, sock_read=45),
            ) as response:
                self._raise_for_status(response)
                data_lines: list[str] = []
                async for raw_line in response.content:
                    line = raw_line.decode("utf-8").rstrip("\r\n")
                    if line == "":
                        if data_lines:
                            try:
                                value = json.loads("\n".join(data_lines))
                            except json.JSONDecodeError:
                                value = None
                            if isinstance(value, dict):
                                yield value
                        data_lines.clear()
                    elif line.startswith("data:"):
                        data_lines.append(line[5:].lstrip())
        except (ClientError, TimeoutError) as error:
            if isinstance(error, GatewayClientError):
                raise
            raise GatewayClientError(str(error)) from error

    async def _station_command(
        self, path: str, payload: dict[str, int]
    ) -> dict[str, Any]:
        """Send a station command and extract its confirmed station state."""
        response = await self._json(path, method="POST", payload=payload)
        station = response.get("station", response)
        if not isinstance(station, dict) or not isinstance(station.get("serial"), str):
            raise GatewayClientError("Gateway returned an invalid station response")
        return station

    async def _json(
        self, path: str, method: str = "GET", payload: dict[str, Any] | None = None,
        *, timeout: int = 60, nvr: bool = False,
    ) -> dict[str, Any]:
        """Send a JSON request and require an object-shaped response body."""
        try:
            request_kwargs: dict[str, Any] = {"headers": self._headers, "timeout": ClientTimeout(total=timeout)}
            if payload is not None:
                request_kwargs["json"] = payload
            async with self._session.request(
                method, self._url(path), **request_kwargs
            ) as response:
                if response.status >= 400 and response.status != 401:
                    try:
                        error_payload = await response.json()
                    except (ClientError, ValueError):
                        error_payload = None
                    if nvr:
                        code = error_payload.get("code") if isinstance(error_payload, dict) else None
                        code = code if code in ("unavailable", "busy", "rate_limited", "outcome_unknown", "disabled") else "outcome_unknown"
                        raise GatewayClientError(f"NVR control {code}", status=response.status, code=code) from None
                    detail = (
                        error_payload.get("error")
                        if isinstance(error_payload, dict)
                        else None
                    )
                    if isinstance(detail, str) and detail and len(detail) <= 300:
                        raise GatewayClientError(
                            f"Gateway returned HTTP {response.status}: {detail}",
                            status=response.status, code=error_payload.get("code") if error_payload.get("code") in ("unavailable", "busy", "rate_limited", "outcome_unknown", "disabled") else None
                        )
                self._raise_for_status(response)
                payload = await response.json()
                if not isinstance(payload, dict):
                    raise GatewayClientError("Request outcome is unknown. Check Eufy before trying again." if nvr else "Gateway returned an invalid response", code="outcome_unknown" if nvr else None)
                return payload
        except (ClientError, TimeoutError) as error:
            if isinstance(error, GatewayClientError):
                raise
            if nvr:
                raise GatewayClientError("Request outcome is unknown. Check Eufy before trying again.", code="outcome_unknown") from None
            raise GatewayClientError(str(error)) from error

        except ValueError:
            if nvr:
                raise GatewayClientError("Request outcome is unknown. Check Eufy before trying again.", code="outcome_unknown") from None
            raise

    def _url(self, path: str) -> str:
        """Resolve a gateway-owned absolute API path against the configured URL."""
        return f"{self.base_url}{path}"

    @staticmethod
    def _raise_for_status(response: Any) -> None:
        """Translate HTTP failures into stable integration exception types."""
        if response.status == 401:
            raise GatewayAuthenticationError("Gateway rejected the API token", status=401)
        try:
            response.raise_for_status()
        except ClientResponseError as error:
            raise GatewayClientError(f"Gateway returned HTTP {error.status}", status=error.status) from error
