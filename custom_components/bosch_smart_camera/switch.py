"""Bosch Smart Home Camera — Switch Platform.

Creates switch entities per camera:
  • {Name} Live Stream  — ON = live stream active, OFF = stopped
                          Turning ON: opens PUT /connection REMOTE, sets stream_source
                          to rtsps://:443 (30fps H.264 + AAC audio).
                          Stays ON until manually turned OFF.
                          Turning OFF clears the session immediately.
                          Default: OFF (no live stream on startup).

  • {Name} Audio        — ON = stream includes audio (AAC), OFF = video-only
                          Affects the rtsps:// URL used by go2rtc / WebRTC.
                          If live stream is active, re-opens the connection.
                          Default: OFF (silent stream; avoids unexpected audio).

  • {Name} Privacy Mode — ON = privacy mode active (camera off / lens covered).
                          Uses Bosch cloud API: PUT /v11/video_inputs/{id}/privacy.
                          No SHC local API needed — works without SHC configured.

  • {Name} Camera Light — ON = camera indicator LED on, OFF = LED off.
                          Only available if camera supports light (featureSupport.light).
                          Uses Bosch cloud API: PUT /v11/video_inputs/{id}/lighting_override.
                          No SHC local API needed — works without SHC configured.

  • {Name} Notifications — ON = notifications enabled (FOLLOW_CAMERA_SCHEDULE or ON_CAMERA_SCHEDULE),
                           OFF = ALWAYS_OFF.
                           Uses Bosch cloud API: PUT /v11/video_inputs/{id}/enable_notifications.
                           State is read from /v11/video_inputs (notificationsEnabledStatus field).
                           Three-state aware: both FOLLOW_CAMERA_SCHEDULE and ON_CAMERA_SCHEDULE
                           are treated as ON. Turning ON always sends FOLLOW_CAMERA_SCHEDULE.
                           No SHC local API needed.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, NoReturn
from urllib.parse import urlsplit, urlunsplit

from bosch_shc_camera_client.cameras import BoschCameraError, fetch_json
from bosch_shc_camera_client.settings import put_setting
from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
)
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import BoschCameraCoordinator, get_options, ldi_rest
from .cloud_ssl import async_get_bosch_cloud_session
from .const import CLOUD_API, DOMAIN, STREAM_START_SKIPPED
from .dynamic_devices import register_dynamic_camera_listener
from .guards import (
    _INDOOR_HW,
    _get_cam_lock,
    _is_gen2_indoor,
    _warn_if_privacy_on,
    async_require_admin,
    raise_write_failed,
    skip_write_without_cloud_block,
)
from .ldi_local import (
    ldi_privacy_on,
    ldi_probe_ok,
    ldi_serviceable,
    ldi_setting,
    ldi_wanted,
    merge_local_into_cfg,
    note_cloud_write,
)
from .session_state import FloatFieldView

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0


def _redact_rtsp_creds(url: str) -> str:
    """Strip userinfo credentials from an RTSP(S) URL before it reaches a log.

    The LOCAL proxy / Digest credentials are embedded in the netloc userinfo
    (``user:password@host``); the rest of the URL (host, port, path, stream
    params) carries no secret. We replace the userinfo with ``***:***`` so the
    line stays useful for debugging without writing credentials to the log —
    HA logs are routinely pasted into forum bug reports. Mirrors the
    never-log-creds principle of the __init__ RTSPS sanitiser (CWE-312).
    """
    if not url:
        return ""
    parsed = urlsplit(url)
    if "@" not in parsed.netloc:
        return url
    host_part = parsed.netloc.rsplit("@", 1)[1]
    return urlunsplit(
        (
            parsed.scheme,
            f"***:***@{host_part}",
            parsed.path,
            parsed.query,
            parsed.fragment,
        )
    )


# ─────────────────────────────────────────────────────────────────────────────
class _BoschSwitchBase(CoordinatorEntity, SwitchEntity):  # type: ignore[misc]
    """Shared base for Bosch camera switch entities."""

    _attr_has_entity_name = True

    def __init__(
        self, coordinator: BoschCameraCoordinator, cam_id: str, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator)
        self._cam_id = cam_id
        self._entry = entry

        info = coordinator.data.get(cam_id, {}).get("info", {})
        self._cam_title = info.get("title", cam_id)
        self._model = info.get("hardwareVersion", "CAMERA")
        from .models import get_display_name

        self._model_name = get_display_name(self._model)
        self._fw = info.get("firmwareVersion", "")
        self._mac = info.get("macAddress", "")

    def _local_bool(self, key: str | None) -> bool | None:
        """The camera's own value for `key` (local interface), else None."""
        if key is None:
            return None
        value = ldi_setting(self.coordinator, self._cam_id, key)
        return value if isinstance(value, bool) else None

    def _local_available(self, key: str | None) -> bool:
        """True when the camera answers locally with its own value for `key`.

        Keeps a setting visible while the cloud copy is missing (privacy
        mode, cloud outage).
        """
        return self._local_bool(key) is not None and ldi_probe_ok(
            self.coordinator, self._cam_id
        )

    async def _async_apply_toggle(
        self,
        endpoint: str,
        body: dict[str, Any],
        cache: dict[str, Any],
        set_at: dict[str, float] | FloatFieldView,
        cache_value: Any,
        label: str = "",
    ) -> None:
        """PUT `endpoint`; on success, cache `cache_value` + stamp `set_at`.

        Shared by the simple boolean-toggle switches (privacy sound,
        timestamp overlay, status LED, alarm arming, …) that were previously
        each copy-pasting this same write→cache→set_at→write_ha_state
        sequence with only the endpoint/body/cache dicts differing. `cache`
        and `set_at` are the coordinator's existing per-feature dicts/views
        passed by reference (other modules read them directly by name), so
        this does not change any external cache identity — only removes the
        duplication of the write sequence itself. `set_at` accepts either a
        bare dict or a `FloatFieldView` (Session-State-Facade Slice 1, see
        session_state.py) — both support `[cam_id] = value`.
        """
        success = await self.coordinator.async_put_camera(self._cam_id, endpoint, body)
        if success:
            cache[self._cam_id] = cache_value
            set_at[self._cam_id] = time.monotonic()
        self.async_write_ha_state()
        if not success:
            raise_write_failed(label or endpoint, self._cam_title)

    async def _require_admin(self) -> None:
        """Reject the call unless the calling user is a resolvable admin.

        Only used by entities whose ON state has a physical/safety
        consequence beyond the usual "toggle a camera setting" — the panic
        siren and the intrusion-system arm/disarm switch. `self._context` is
        set by HA's entity-service dispatcher via `async_set_context()`
        right before the service call reaches here, so it reflects the
        actual calling user for this call — not stale state.

        Calls with a context but no user_id (automations, scripts, scenes)
        are rejected by default. The opt-in option `allow_automation_siren`
        (GitHub #89, vibration sensor → siren) lets them through, the way
        HA core's own admin-service helper does. Always rejected: no
        context at all, an unresolvable user_id, and a resolved non-admin
        user. Services in `services.py` keep the strict guard.
        """
        try:
            await async_require_admin(
                self.hass,
                self._context,
                allow_system_origin=bool(
                    (getattr(self.coordinator, "options", None) or {}).get(
                        "allow_automation_siren", False
                    )
                ),
            )
        except Unauthorized as err:
            err.entity_id = self.entity_id
            raise

    def _warn_write_failed(self, feature: str, desired_label: str) -> NoReturn:
        """Log a total write failure, then raise it to the caller.

        The setters (shc.py) never raise, so the entity is the one that turns
        a total failure across every fallback path into a
        `HomeAssistantError` (quality-scale action-exceptions). The log line
        stays; `is_on` is untouched (still the last cached state).
        """
        _LOGGER.warning(
            "%s toggle for %s (%s) failed on all paths — state unchanged",
            feature,
            self._cam_title,
            desired_label,
        )
        raise_write_failed(feature, self._cam_title)

    @property
    def available(self) -> bool:
        """Base availability: coordinator running AND camera is ONLINE.

        Prevents automation triggers and service calls from reaching cameras
        that are currently offline or unreachable. Cloud-only switches
        (BoschPrivacyModeSwitch, BoschNotificationsSwitch, notification type
        switches) override this to skip the per-camera online check, since
        those API calls go through the Bosch cloud and succeed even when
        the camera itself is unreachable.
        """
        return (  # type: ignore[no-any-return]
            self.coordinator.last_update_success
            and self.coordinator.is_camera_online(self._cam_id)
        )

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._cam_id)},
            name=f"Bosch {self._cam_title}",
            manufacturer="Bosch",
            model=self._model_name,
            sw_version=self._fw,
            connections={("mac", self._mac)} if self._mac else set(),
        )


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up switch entities for each camera."""
    opts = get_options(config_entry)

    coordinator = config_entry.runtime_data

    def _build_entities_for_cam(cam_id: str) -> list[Any]:
        cam_info = coordinator.data.get(cam_id, {}).get("info", {})
        cam_entities: list[Any] = [
            BoschLiveStreamSwitch(coordinator, cam_id, config_entry),
            BoschAudioSwitch(coordinator, cam_id, config_entry),
            # Privacy mode — always available via cloud API (no SHC needed)
            BoschPrivacyModeSwitch(coordinator, cam_id, config_entry),
        ]
        # Camera light — only if cloud API reports featureSupport.light = True.
        # Do NOT fall back to "SHC configured" — cameras without a physical light
        # (e.g. CAMERA_360 indoor) would otherwise get a spurious light switch.
        has_light = (cam_info.get("featureSupport") or {}).get("light", False)
        if has_light:
            cam_entities.append(
                BoschCameraLightSwitch(coordinator, cam_id, config_entry)
            )
            cam_entities.append(
                BoschFrontLightSwitch(coordinator, cam_id, config_entry)
            )
            cam_entities.append(
                BoschWallwasherSwitch(coordinator, cam_id, config_entry)
            )
        # Notifications — available for all cameras via cloud API
        cam_entities.append(BoschNotificationsSwitch(coordinator, cam_id, config_entry))
        # Motion detection toggle — available for all cameras via cloud API
        cam_entities.append(BoschMotionEnabledSwitch(coordinator, cam_id, config_entry))
        # Record sound toggle — available for all cameras via cloud API
        cam_entities.append(BoschRecordSoundSwitch(coordinator, cam_id, config_entry))
        # Auto-follow — only for cameras with panLimit > 0 (CAMERA_360)
        pan_limit = (cam_info.get("featureSupport") or {}).get("panLimit", 0)
        if pan_limit:
            cam_entities.append(
                BoschAutoFollowSwitch(coordinator, cam_id, config_entry)
            )
        # Intercom (two-way audio) — gated on the `enable_intercom` option so
        # the option toggle has actual effect. Legacy users who enabled the
        # entity via the UI keep it (registry already has the entry); new
        # users see nothing until they enable the option explicitly.
        intercom_uid = f"bosch_shc_camera_{cam_id}_intercom"
        intercom_in_registry = (
            er.async_get(hass).async_get_entity_id("switch", DOMAIN, intercom_uid)
            is not None
        )
        if opts.get("enable_intercom", False) or intercom_in_registry:
            cam_entities.append(BoschIntercomSwitch(coordinator, cam_id, config_entry))
        # Privacy sound — only for cameras where the endpoint returns 200 (not 442)
        # Indoor CAMERA_360 (Gen1) + HOME_Eyes_Indoor (Gen2) support it; outdoor returns 442.
        hw_version = cam_info.get("hardwareVersion", "")
        if hw_version in (
            "CAMERA_360",
            "INDOOR",
            "HOME_Eyes_Indoor",
            "CAMERA_INDOOR_GEN2",
        ):
            cam_entities.append(
                BoschPrivacySoundSwitch(coordinator, cam_id, config_entry)
            )
        # Timestamp overlay — available for all cameras
        cam_entities.append(BoschTimestampSwitch(coordinator, cam_id, config_entry))
        # Status LED — Gen2 cameras only
        from .models import get_model_config

        if get_model_config(hw_version).generation >= 2:
            cam_entities.append(BoschStatusLedSwitch(coordinator, cam_id, config_entry))
            cam_entities.append(
                BoschIntrusionDetectionSwitch(coordinator, cam_id, config_entry)
            )
        # Light switches — Gen2 cameras with light hardware only (Outdoor II).
        # Indoor II has no controllable light, so these could never work.
        _model_cfg = get_model_config(hw_version)
        if _model_cfg.generation >= 2 and _model_cfg.has_light:
            cam_entities.append(
                BoschMotionLightSwitch(coordinator, cam_id, config_entry)
            )
            cam_entities.append(
                BoschAmbientLightSwitch(coordinator, cam_id, config_entry)
            )
            cam_entities.append(
                BoschSoftLightFadingSwitch(coordinator, cam_id, config_entry)
            )
        # Notification type toggles — person is cloud AI (all cameras);
        # audio gated on featureSupport.sound (API-reported, not hardcoded by model).
        has_sound = (cam_info.get("featureSupport") or {}).get("sound", False)
        for ntype in ("movement", "person", "trouble", "cameraAlarm", "troubleEmail"):
            cam_entities.append(
                BoschNotificationTypeSwitch(coordinator, cam_id, config_entry, ntype)
            )
        if has_sound:
            cam_entities.append(
                BoschNotificationTypeSwitch(coordinator, cam_id, config_entry, "audio")
            )
        # Gen2 Audio-Plus sound analytics — glass-break + fire/smoke detection
        # (cloud audioDetectionConfig). Gated on featureSupport.sound; the entity
        # stays unavailable until the camera returns the config (the feature is
        # Audio-Plus subscription-dependent).
        if get_model_config(hw_version).generation >= 2 and has_sound:
            cam_entities.append(
                BoschGlassBreakDetectionSwitch(coordinator, cam_id, config_entry)
            )
            cam_entities.append(
                BoschFireAlarmDetectionSwitch(coordinator, cam_id, config_entry)
            )
        # Gen2 Indoor II — alarm system (integrated 75 dB siren)
        if hw_version in ("HOME_Eyes_Indoor", "CAMERA_INDOOR_GEN2"):
            cam_entities.append(
                BoschAlarmSystemArmSwitch(coordinator, cam_id, config_entry)
            )
            cam_entities.append(BoschAlarmModeSwitch(coordinator, cam_id, config_entry))
            cam_entities.append(BoschPreAlarmSwitch(coordinator, cam_id, config_entry))
        # Gen2 panic-alarm — manual siren trigger via PUT /panic_alarm.
        # Gen1 keeps the auto-stop button in button.py (BoschAcousticAlarmButton).
        if get_model_config(hw_version).generation >= 2:
            cam_entities.append(
                BoschPanicAlarmSwitch(coordinator, cam_id, config_entry)
            )
        # Image rotation 180° — only for indoor cameras (Gen1 360 + Gen2 Indoor II).
        # Outdoor cameras have a fixed mounting orientation by design and don't
        # need this. The switch is purely client-side display state — the card
        # applies CSS transform, the snapshot path applies PIL rotation, and
        # (for Gen1 360) the pan slider sign is inverted.
        if hw_version in _INDOOR_HW:
            cam_entities.append(
                BoschImageRotation180Switch(coordinator, cam_id, config_entry)
            )
        # Mini-NVR recording switch — opt-in via integration option `enable_nvr`.
        # Disabled by default; user enables in options, then toggles per camera.
        if opts.get("enable_nvr", False):
            cam_entities.append(
                BoschNvrRecordingSwitch(coordinator, cam_id, config_entry)
            )
            # Opt-out for the native FCM-triggered event→clip assembly —
            # default ON (backward compatible); installs that orchestrate
            # their own clip-saving externally can turn this off per camera
            # while the pre-roll ring keeps running for their own consumer.
            cam_entities.append(
                BoschNvrEventClipSwitch(coordinator, cam_id, config_entry)
            )
        # External stream URL exposure — per-camera opt-in for Frigate / BlueIris users.
        # The switch is always registered (default OFF, disabled in entity registry by
        # default); user enables in HA UI per camera, then the two stream_url sensors
        # populate. Avoids entity-spam on installs that don't need external recorders.
        cam_entities.append(
            BoschExternalStreamSwitch(coordinator, cam_id, config_entry)
        )
        # Frigate / external-recorder persistent credential-free RTSP endpoints.
        # Two per-camera switches (High = inst=1, Low = inst=2); each publishes
        # its frigate_url_* sensor and starts the always-on front-door on demand.
        # Always registered (default OFF, disabled in entity registry), gated by
        # the global `frigate_endpoints_enabled` option.
        cam_entities.append(BoschFrigateHighSwitch(coordinator, cam_id, config_entry))
        cam_entities.append(BoschFrigateLowSwitch(coordinator, cam_id, config_entry))
        # AI Camera Analysis per-camera opt-out — always registered (see
        # BoschAiAnalysisSwitch docstring), independent of the global
        # `ai_analysis_enabled` master option.
        cam_entities.append(BoschAiAnalysisSwitch(coordinator, cam_id, config_entry))
        return cam_entities

    known_cam_ids: set[str] = set(coordinator.data)
    entities: list[Any] = []
    for cam_id in known_cam_ids:
        entities.extend(_build_entities_for_cam(cam_id))
    async_add_entities(entities, update_before_add=False)

    # Quality-Scale Gold `dynamic-devices`.
    config_entry.async_on_unload(
        register_dynamic_camera_listener(
            coordinator, known_cam_ids, async_add_entities, _build_entities_for_cam
        )
    )


# ─────────────────────────────────────────────────────────────────────────────
class BoschLiveStreamSwitch(_BoschSwitchBase):
    """Switch: ON = user explicitly requested a live stream, OFF = idle.

    State is driven by the coordinator's `user_intent_streams` set, NOT
    the internal `live_connections` dict. HA Core opens streams in the
    background for Lovelace card preload, Cast / `play_stream`, and
    snapshot fetch — each populates `live_connections` but does not
    reflect explicit user intent. The switch tracks intent separately so
    those auto-opens don't flip the visible state.

    Stays ON until manually turned OFF, privacy mode engages, or HA
    restarts (intent is not RestoreEntity-persisted).
    """

    # The (redacted) RTSP/proxy URLs rotate on every reconnect — recording
    # them churns the `state_attributes` table with no history value.
    _unrecorded_attributes = frozenset({"rtsps_url", "proxy_snap_url"})

    def __init__(
        self, coordinator: BoschCameraCoordinator, cam_id: str, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, cam_id, entry)
        self._attr_unique_id = f"bosch_shc_live_{cam_id.lower()}"
        self._attr_translation_key = "live_stream"

    async def async_added_to_hass(self) -> None:
        """Register with the coordinator so `tear_down_live_stream` can
        push the cleared state to HA immediately. Without the registry the
        UI shows a stale "on" until the next coordinator tick."""
        await super().async_added_to_hass()
        self.coordinator.live_stream_entities[self._cam_id] = self

    async def async_will_remove_from_hass(self) -> None:
        self.coordinator.live_stream_entities.pop(self._cam_id, None)
        await super().async_will_remove_from_hass()

    @property
    def is_on(self) -> bool:
        """True if the user explicitly turned the live stream on."""
        return self._cam_id in self.coordinator.user_intent_streams

    @property
    def available(self) -> bool:
        """Unavailable while privacy mode is active or the LOCAL keepalive loop has stalled.

        Also unavailable during firmware install — the camera reboots and no
        stream can start on a rebooting endpoint.
        """
        is_updating = getattr(self.coordinator, "is_updating", None)
        if is_updating is not None and is_updating(self._cam_id):
            return False
        if not (super().available or ldi_serviceable(self.coordinator, self._cam_id)):
            return False
        if bool(
            self.coordinator.shc_state_cache.get(self._cam_id, {}).get("privacy_mode")
        ):
            return False
        return not self.coordinator.is_session_stale(self._cam_id)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        live = self.coordinator.live_connections.get(self._cam_id, {})
        conn_type = live.get("_connection_type", "REMOTE") if live else ""
        return {
            "connection_type": conn_type,
            "rtsps_url": _redact_rtsp_creds(live.get("rtspsUrl", "")),
            "proxy_snap_url": live.get("proxyUrl", ""),
        }

    # Minimum seconds between stream ON attempts per camera.
    _STREAM_COOLDOWN = 5

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Open a new live proxy connection."""
        # Block stream start if privacy mode is active (camera shutter is closed)
        if bool(
            self.coordinator.shc_state_cache.get(self._cam_id, {}).get("privacy_mode")
        ):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="stream_start_blocked_privacy_mode",
                translation_placeholders={"camera": self._cam_title},
            )
        # SENTINEL_RULE: "never stopped" is float("-inf"), not 0 — the prior
        # `last_off > 0` guard worked but was fragile; -inf makes elapsed huge
        # so the first-ever turn-on is never falsely blocked.
        last_off = getattr(self, "_last_stream_off", float("-inf"))
        elapsed = time.monotonic() - last_off
        if elapsed < self._STREAM_COOLDOWN:
            _LOGGER.warning(
                "Stream ON for %s blocked — cooldown %.0fs remaining",
                self._cam_title,
                self._STREAM_COOLDOWN - elapsed,
            )
            return
        _LOGGER.info("Live stream ON for %s", self._cam_title)
        # Mark user intent BEFORE the connection attempt — async_create_stream
        # auto-opens (Cast / play_stream / Lovelace) can race with this turn-on
        # and we want the switch to read "on" immediately while we work.
        self.coordinator.user_intent_streams.add(self._cam_id)
        # No explicit cleanup needed — try_live_connection() sends a new
        # PUT /connection which automatically replaces any stale session.
        result = await self.coordinator.try_live_connection(self._cam_id)
        if result is STREAM_START_SKIPPED:
            # A start for this camera is already in flight (second card, a
            # Lovelace auto-open, or a play_stream racing this user toggle).
            # That start will publish the session — this is NOT a failure.
            # Keep the user intent we set above, do NOT log a failure or
            # record a (false) stream error, and reflect the optimistic
            # "on" state.
            _LOGGER.debug(
                "Live stream start for %s coalesced into an in-progress start",
                self._cam_title,
            )
            self.async_write_ha_state()
            return
        if result:
            conn_type = result.get("_connection_type", "REMOTE")
            _LOGGER.info(
                "Live stream active for %s (%s) — %s",
                self._cam_title,
                conn_type,
                _redact_rtsp_creds(result.get("rtspsUrl", "")),
            )
            # Schedule health check — if the LOCAL stream isn't actually
            # producing HLS segments after ~60s and still not after ~120s,
            # record errors and restart. After enough errors the next
            # try_live_connection() falls through to REMOTE automatically
            # via the max_stream_errors gate.
            # Track the task on the coordinator so async_unload_entry cancels
            # it during integration reload; otherwise a stale check from a
            # previous session can fire against a fresh coordinator and start
            # a second renewal loop alongside the user-triggered one.
            if conn_type == "LOCAL":
                hc_task = self.hass.async_create_task(
                    self._stream_health_watchdog(self._cam_id)
                )
                self.coordinator.bg_tasks.add(hc_task)
                hc_task.add_done_callback(self.coordinator.bg_tasks.discard)
        else:
            _LOGGER.warning(
                "Live stream failed for %s — check HA logs", self._cam_title
            )
            # Revert the intent we set before the attempt — the open failed,
            # the switch should not be left at "on" while the underlying
            # session is dead.
            self.coordinator.user_intent_streams.discard(self._cam_id)
            self.coordinator.record_stream_error(self._cam_id)
        self.async_write_ha_state()

    async def _stream_health_watchdog(self, cam_id: str) -> None:
        """Watchdog for a LOCAL stream: verify HA's stream component is
        actually producing HLS output.

        Runs two checks (60s, 120s after the live URL was exposed). At each
        tick:
          * stop early if the stream was turned off or already switched to
            REMOTE — nothing to watch.
          * ask HA's `Stream` object whether it's `available` — that flag
            flips True only when the FFmpeg worker has produced its first
            segment. A Stream object that exists but whose `available` is
            False means FFmpeg started and then died, which is exactly the
            failure mode (yellow → brief blue → yellow cycle).
          * when no `Stream` object exists yet (nobody has ever requested
            HLS — the common case for a WebRTC-only/mobile viewer, since
            WebRTC never touches HA's Stream component), fall back to
            go2rtc's own consumer count instead of assuming nobody is
            watching — see `_stream_health_state`'s docstring for the full
            rationale.

        On a healthy tick the watchdog clears the coordinator error counter
        and exits. On a failing tick it records a stream error, tears the
        LOCAL session down, and calls try_live_connection() again — which
        will go directly to REMOTE once `max_stream_errors` is reached.
        Two failed ticks in a row therefore escalate to Cloud within ~2 min
        without any hard-coded time gate.
        """

        def _is_local_active() -> bool:
            live = self.coordinator.live_connections.get(cam_id, {})
            return bool(live) and live.get("_connection_type") == "LOCAL"

        async def _stream_health_state() -> str:
            # Four-state classifier so we don't conflate "no consumer at
            # all" with "stream object exists but is unhealthy" or "a
            # WebRTC-only viewer we have no HLS signal for". Returns:
            #   "no_consumer"  — no HLS Stream object AND go2rtc confirms
            #     zero consumers (WebRTC/RTSP/MSE). Nobody is watching;
            #     restarting the LOCAL session would help nobody.
            #   "healthy"      — Stream.available is True (worker producing).
            #   "unhealthy"    — Stream object exists but available is False
            #     (FFmpeg started and died, or never produced first segment).
            #   "webrtc_only"  — no HLS Stream object, but go2rtc reports an
            #     active consumer (or is unreachable, so we can't rule one
            #     out). WebRTC never touches HA's Stream component, so a
            #     mobile/WebRTC-only viewer leaves cam_entity.stream at None
            #     for the entire session — the old "no_consumer" bucket
            #     wrongly caught this and gave up watching after the very
            #     first tick, leaving a WebRTC-only session with zero
            #     backend health monitoring — the card's own client-side
            #     dead-track recovery can itself be suppressed while the
            #     tab is hidden, so nothing else was catching a session
            #     that died silently in the background.
            cam_entity = self.coordinator.camera_entities.get(cam_id)
            if not cam_entity:
                return "no_consumer"
            stream = getattr(cam_entity, "stream", None)
            if stream is not None:
                return (
                    "healthy"
                    if bool(getattr(stream, "available", False))
                    else "unhealthy"
                )
            count = await self.coordinator.go2rtc_consumer_count(cam_id)
            # None == go2rtc unreachable, can't rule out a consumer — treat
            # like has_active_consumer() does elsewhere: unknown ⇒ don't
            # assume idle.
            return "no_consumer" if count == 0 else "webrtc_only"

        # Track the generation of the session this watchdog instance is
        # currently watching. Without this, a renewal/rescue mid-window
        # (heartbeat cred rotation, a 401-rescue reconnect) that tears down
        # this session and opens a fresh one still reports `_connection_type
        # == "LOCAL"` via `_is_local_active()` — so this watchdog would keep
        # ticking as if nothing happened, misattributing a still-settling
        # new session's state to error/success counters that were meant for
        # the OLD generation's outcome. No other code path re-spawns this
        # watchdog after a mid-session renewal (only async_turn_on does), so
        # simply bailing out on a generation change would leave the renewed
        # session with NO monitoring at all — worse than the misattribution
        # bug. Instead: re-baseline to the new generation and keep
        # watching, resetting the "seen a consumer" tracking since that
        # belongs to the old session's observation window, not this one.
        # Same generation-tracking pattern as session_renewal.py's keepalive
        # loop.
        watched_generation = self.coordinator.get_session(cam_id).generation
        had_webrtc_only_consumer = False
        for idx, delay in enumerate((60, 60)):  # 60s, then another 60s → ~2 min total
            await asyncio.sleep(delay)
            if not _is_local_active():
                return
            current_generation = self.coordinator.get_session(cam_id).generation
            if current_generation != watched_generation:
                _LOGGER.debug(
                    "Stream health watchdog: %s session renewed mid-watch "
                    "(gen %d→%d) — re-baselining to the new session instead "
                    "of attributing its state to the old one",
                    cam_id[:8],
                    watched_generation,
                    current_generation,
                )
                watched_generation = current_generation
                had_webrtc_only_consumer = False
                continue
            state = await _stream_health_state()
            if state == "healthy":
                self.coordinator.record_stream_success(cam_id)
                return
            if state == "webrtc_only":
                # A go2rtc consumer (WebRTC/RTSP/MSE) is attached but we have
                # no HLS-based health signal for it. Keep watching through
                # the second tick instead of giving up now.
                had_webrtc_only_consumer = True
                if idx == 1:
                    # Still a confirmed (or unconfirmed-but-not-ruled-out)
                    # consumer at the FINAL tick too — continuity across the
                    # full ~2 min window is decent evidence the LOCAL
                    # producer is fine (matches has_active_consumer()'s
                    # existing use of consumer presence as a liveness proxy
                    # elsewhere). Clear the error counter like the "healthy"
                    # path does — a two-tick-confirmed WebRTC viewer is a
                    # genuine positive signal, don't leave a stale error
                    # count from some earlier unrelated failure sitting
                    # there to trip the threshold sooner than it should.
                    self.coordinator.record_stream_success(cam_id)
                    return
                _LOGGER.debug(
                    "Stream health watchdog: %s LOCAL session has a go2rtc "
                    "consumer (WebRTC/RTSP/MSE) but no HLS signal — "
                    "continuing to watch",
                    cam_id[:8],
                )
                continue
            if state == "no_consumer" and not had_webrtc_only_consumer:
                # Confirmed zero go2rtc consumers AND no HLS Stream object —
                # nobody is reading bytes, restarting would help nobody.
                _LOGGER.debug(
                    "Stream health watchdog: %s LOCAL session up but no "
                    "consumer connected — skipping health check (frontend "
                    "card may be unmounted)",
                    cam_id[:8],
                )
                return
            if state == "no_consumer" and had_webrtc_only_consumer:
                # A go2rtc consumer was confirmed at the previous tick but is
                # gone now, with HLS never established either. This is
                # AMBIGUOUS — it looks identical whether the viewer simply
                # closed the tab/app (the common case, LOCAL is perfectly
                # fine) or the WebRTC session died silently with no
                # client-side fallback ever kicking in (e.g. recovery logic
                # suppressed while backgrounded). Do NOT treat this like a
                # confirmed-unhealthy HLS session: no tear-down/reconnect,
                # and only a single gradual error (never saturate straight
                # to forced-REMOTE) — forcing REMOTE here would punish the
                # common "viewer stopped watching" case with up to 30 min of
                # degraded/cloud-routed streaming for no reason, and could
                # even sabotage a legitimate WebRTC→HLS client-side recovery
                # still in flight. This just nudges the same gradual
                # per-model error counter a real HLS failure would.
                _LOGGER.debug(
                    "Stream health watchdog: %s go2rtc consumer seen earlier "
                    "but gone now, HLS never established — recording a soft "
                    "error (ambiguous: viewer left vs. silent failure)",
                    cam_id[:8],
                )
                self.coordinator.record_stream_error(cam_id)
                return
            # On the second consecutive failure (~2 min with no healthy
            # output), escalate: saturate the error counter so the next
            # try_live_connection() is forced to REMOTE regardless of the
            # per-model threshold. Single failure still follows the normal
            # gradual-escalation path via record_stream_error().
            #
            # Dedup against handle_stream_worker_error (stream_lifecycle.py):
            # that handler reacts to HA's own "Error from stream worker" log
            # line and unconditionally calls record_stream_error() on EVERY
            # single worker crash, independent of this watchdog. Both
            # mechanisms can observe the SAME underlying FFmpeg crash within
            # this watchdog's narrow 2-tick post-connect window — the worker-
            # error listener reacts near-instantly, this watchdog only polls
            # every 60s. Without this guard the same crash could be counted
            # twice, saturating max_stream_errors in roughly half the
            # configured number of genuine incidents. stream_error_at is
            # updated by every
            # record_stream_error() call regardless of caller — a very
            # recent update at the moment THIS tick fires (before this tick
            # has recorded anything itself) is a strong signal the same
            # crash was already counted elsewhere this interval.
            recent_external_error = (
                time.monotonic()
                - self.coordinator.stream_error_at.get(cam_id, float("-inf"))
            ) < 55
            is_final = idx == 1
            live_now = self.coordinator.live_connections.get(cam_id, {})
            if live_now.get("_ldi"):
                # Local-only session: rebuild locally, never saturate the
                # counter that would force a REMOTE session.
                _LOGGER.warning(
                    "Stream health watchdog: %s local data interface stream "
                    "not healthy at %ds — rebuilding locally",
                    cam_id[:8],
                    delay,
                )
            elif is_final:
                if recent_external_error:
                    _LOGGER.debug(
                        "Stream health watchdog: %s already recorded an "
                        "error this interval (likely the worker-error "
                        "listener) — skipping duplicate saturation",
                        cam_id[:8],
                    )
                else:
                    cfg = self.coordinator.get_model_config(cam_id)
                    self.coordinator.stream_error_count[cam_id] = cfg.max_stream_errors
                    _LOGGER.warning(
                        "Stream health watchdog: %s LOCAL stream still not healthy "
                        "after ~2 min — forcing REMOTE fallback",
                        cam_id[:8],
                    )
            elif recent_external_error:
                _LOGGER.debug(
                    "Stream health watchdog: %s already recorded an error "
                    "this interval (likely the worker-error listener) — "
                    "skipping duplicate soft error, still restarting",
                    cam_id[:8],
                )
            else:
                self.coordinator.record_stream_error(cam_id)
                _LOGGER.warning(
                    "Stream health watchdog: %s LOCAL stream not healthy at %ds — "
                    "recording error and restarting",
                    cam_id[:8],
                    delay,
                )
            self.coordinator.live_connections.pop(cam_id, None)
            await self.coordinator.stop_tls_proxy(cam_id)
            # Re-check user intent after the 60s sleep + tear-down: user
            # may have toggled the switch OFF in the meantime, in which
            # case `tear_down_live_stream` already cleared the intent.
            # Without this guard the watchdog re-opens the stream against
            # the user's wishes.
            if cam_id not in self.coordinator.user_intent_streams:
                _LOGGER.debug(
                    "Stream health watchdog: %s — user intent gone, skipping reconnect",
                    cam_id[:8],
                )
                return
            result = await self.coordinator.try_live_connection(cam_id)
            if result:
                _LOGGER.info(
                    "Stream health watchdog: %s restarted as %s",
                    cam_id[:8],
                    result.get("_connection_type", "?"),
                )
                # If we fell back to REMOTE, stop watching — REMOTE has no
                # pre-warm dependency and no LOCAL-specific failure modes.
                if result.get("_connection_type") != "LOCAL":
                    self.async_write_ha_state()
                    return
            self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Clear the live session and stop the TLS proxy."""
        self._last_stream_off = time.monotonic()
        _LOGGER.info("Live stream OFF for %s", self._cam_title)
        # Drop user intent first — health watchdog scheduled by the
        # previous turn_on may still be sleeping and must see the cleared
        # intent when it wakes up, otherwise it re-opens the stream after
        # user OFF if the OFF landed mid-sleep.
        self.coordinator.user_intent_streams.discard(self._cam_id)
        # Shared teardown: cancels renewal task, pops live_connections,
        # stops TLS proxy + go2rtc, stops HA's camera.stream so
        # stream_worker can't auto-restart against the dead proxy.
        await self.coordinator.tear_down_live_stream(self._cam_id)
        # Update state immediately so the UI reflects OFF without waiting
        # for the coordinator refresh that follows.
        self.async_write_ha_state()
        self.hass.async_create_task(self.coordinator.async_request_refresh())


# ─────────────────────────────────────────────────────────────────────────────
class BoschAudioSwitch(_BoschSwitchBase, RestoreEntity):  # type: ignore[misc]
    """Switch: ON = live audio plays, OFF = muted. Synced across every session.

    The live stream ALWAYS carries the AAC track now (≈ negligible bandwidth), so
    this is a lightweight, automatable MUTE preference that the Lovelace card
    applies to its <video> element (video.muted). Toggling it does NOT re-open the
    stream and HA pushes the change to every open card, so mute/unmute is instant
    and consistent across devices. Paired with number.<cam>audio_volume (volume).

    This switch is the SINGLE source of truth for mute/unmute: its state persists
    across restarts via RestoreEntity, so a user's choice always wins over any
    implicit default (the card re-reads it on every stream start). There is no
    forced default-on — a brand-new camera that has never been toggled starts
    muted (OFF, no unexpected audio); the user's first toggle then sticks forever.
    """

    def __init__(
        self, coordinator: BoschCameraCoordinator, cam_id: str, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, cam_id, entry)
        self._attr_unique_id = f"bosch_shc_audio_{cam_id.lower()}"
        self._attr_translation_key = "audio"
        self._attr_entity_category = EntityCategory.CONFIG
        # First-install seed: muted. The persisted state (restored in
        # async_added_to_hass) overrides this for any camera the user has toggled.
        coordinator.audio_enabled.setdefault(cam_id, False)

    @property
    def available(self) -> bool:
        """Local-only mute preference: usable without the cloud when the camera
        is served over its local data interface."""
        return ldi_serviceable(self.coordinator, self._cam_id) or bool(
            super().available
        )

    @property
    def is_on(self) -> bool:
        return self.coordinator.audio_enabled.get(self._cam_id, False)  # type: ignore[no-any-return]

    async def async_added_to_hass(self) -> None:
        # Restore the user's last mute/unmute choice so the switch survives
        # restarts and remains the authoritative state (no default-on reset).
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None and last.state in ("on", "off"):
            self.coordinator.audio_enabled[self._cam_id] = last.state == "on"
            _LOGGER.debug(
                "audio: restored %s for %s from previous state",
                last.state,
                self._cam_id[:8],
            )

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Unmute — the card applies it to video.muted; no stream re-open."""
        _LOGGER.info("Audio ON (unmute) for %s", self._cam_title)
        self.coordinator.audio_enabled[self._cam_id] = True
        # is_on reads the audio_enabled dict, so write state immediately for an
        # instant, non-stale toggle that HA then pushes to every card (#22).
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Mute — the card applies it to video.muted; no stream re-open."""
        _LOGGER.info("Audio OFF (mute) for %s", self._cam_title)
        self.coordinator.audio_enabled[self._cam_id] = False
        self.async_write_ha_state()


# ─────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True, kw_only=True)
class BoschDelegatedSwitchEntityDescription(SwitchEntityDescription):  # type: ignore[misc]
    """Describes a Bosch camera switch whose entire write path is delegated to
    a `shc.py` cloud-setter coroutine (reached via `SHCCoordinatorMixin`) that
    already owns the full endpoint selection, Gen1-vs-Gen2 branching,
    dual-endpoint writes (e.g. wallwasher's brightness-restore + topdown PUT),
    lock/SHC-fallback cascade, and cache-write logic.

    Unlike `BoschSwitchEntityDescription` (which owns the PUT itself via
    `_async_apply_toggle`), these switches never touch an endpoint or a
    request body directly — they only read one field out of
    `coordinator.shc_state_cache[cam_id]` and call `write_fn`, which returns
    a plain success bool the entity turns into a `_warn_write_failed()` call
    on failure. `write_fn` closes over the coordinator method plus any extra
    positional args (e.g. the `component` string for
    `async_cloud_set_light_component`), so the same generic entity covers
    both 2-arg (`async_cloud_set_camera_light`) and 3-arg
    (`async_cloud_set_light_component`) cloud setters without change — the
    coordinator-side write logic (Gen1/Gen2 branching, brightness
    save/restore, SHC fallback) is completely untouched by this refactor.

    `require_online=False` + `require_field_present=True` reproduces
    `BoschNotificationsSwitch`'s one genuine behavioral difference from its
    3 siblings: cloud-only availability (no `is_camera_online()` gate) that
    instead gates on the cache already holding a value. `is_on_transform`,
    when set, is Notifications' three-state-to-bool mapping — the other 3
    switches read a plain bool straight out of the cache.
    """

    unique_id_prefix: str = ""
    shc_field: str = ""
    is_on_transform: Callable[[Any], bool] | None = None
    write_fn: Callable[[BoschCameraCoordinator, str, bool], Awaitable[bool]] | None = (
        None
    )
    write_fail_label: str = ""
    require_online: bool = True
    require_field_present: bool = False


class BoschDelegatedSwitchEntity(_BoschSwitchBase):
    """Generic Bosch camera switch driven by a
    `BoschDelegatedSwitchEntityDescription` — see its docstring for the
    delegated-write model and the one genuine divergence
    (`require_online`/`require_field_present`/`is_on_transform`).
    """

    entity_description: BoschDelegatedSwitchEntityDescription

    def __init__(
        self,
        coordinator: BoschCameraCoordinator,
        cam_id: str,
        entry: ConfigEntry,
        description: BoschDelegatedSwitchEntityDescription,
    ) -> None:
        super().__init__(coordinator, cam_id, entry)
        self.entity_description = description
        self._attr_unique_id = f"{description.unique_id_prefix}_{cam_id.lower()}"
        self._attr_translation_key = description.translation_key
        if description.entity_category is not None:
            self._attr_entity_category = description.entity_category

    @property
    def _raw_cache_value(self) -> Any:
        return self.coordinator.shc_state_cache.get(self._cam_id, {}).get(
            self.entity_description.shc_field
        )

    @property
    def is_on(self) -> bool | None:
        raw = self._raw_cache_value
        if raw is None:
            return None
        transform = self.entity_description.is_on_transform
        if transform is not None:
            return transform(raw)
        return raw  # type: ignore[no-any-return]  # correct at runtime; cache is Any-typed

    @property
    def available(self) -> bool:
        description = self.entity_description
        if not self.coordinator.last_update_success:
            return False
        if description.require_online and not self.coordinator.is_camera_online(
            self._cam_id
        ):
            return False
        if description.require_field_present and self._raw_cache_value is None:
            return False
        return True

    async def _apply(self, desired: bool) -> None:
        description = self.entity_description
        if description.write_fn is None:
            raise NotImplementedError
        success = await description.write_fn(self.coordinator, self._cam_id, desired)
        if not success:
            self._warn_write_failed(
                description.write_fail_label, "ON" if desired else "OFF"
            )

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._apply(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._apply(False)


CAMERA_LIGHT_DESCRIPTION = BoschDelegatedSwitchEntityDescription(
    key="camera_light",
    translation_key="camera_light",
    unique_id_prefix="bosch_shc_light",
    shc_field="camera_light",
    write_fn=lambda coord, cam_id, val: coord.async_cloud_set_camera_light(cam_id, val),
    write_fail_label="Camera light",
)

FRONT_LIGHT_DESCRIPTION = BoschDelegatedSwitchEntityDescription(
    key="front_light",
    translation_key="front_light",
    entity_category=EntityCategory.CONFIG,
    unique_id_prefix="bosch_shc_front_light",
    shc_field="front_light",
    write_fn=lambda coord, cam_id, val: coord.async_cloud_set_light_component(
        cam_id, "front", val
    ),
    write_fail_label="Front light",
)

WALLWASHER_DESCRIPTION = BoschDelegatedSwitchEntityDescription(
    key="wallwasher",
    translation_key="wallwasher",
    entity_category=EntityCategory.CONFIG,
    unique_id_prefix="bosch_shc_wallwasher",
    shc_field="wallwasher",
    write_fn=lambda coord, cam_id, val: coord.async_cloud_set_light_component(
        cam_id, "wallwasher", val
    ),
    write_fail_label="Wallwasher",
)

# Both FOLLOW_CAMERA_SCHEDULE and ON_CAMERA_SCHEDULE map to switch state ON;
# only ALWAYS_OFF (or an unfetched None) is OFF/unknown.
_NOTIFICATIONS_ON_STATES: frozenset[str] = frozenset(
    {"FOLLOW_CAMERA_SCHEDULE", "ON_CAMERA_SCHEDULE"}
)

NOTIFICATIONS_DESCRIPTION = BoschDelegatedSwitchEntityDescription(
    key="notifications",
    translation_key="notifications",
    entity_category=EntityCategory.CONFIG,
    unique_id_prefix="bosch_shc_notifications",
    shc_field="notifications_status",
    is_on_transform=lambda status: status in _NOTIFICATIONS_ON_STATES,
    write_fn=lambda coord, cam_id, val: coord.async_cloud_set_notifications(
        cam_id, val
    ),
    write_fail_label="Notifications",
    require_online=False,
    require_field_present=True,
)


# ─────────────────────────────────────────────────────────────────────────────
class BoschCameraLightSwitch(BoschDelegatedSwitchEntity):
    """Switch: ON = camera indicator LED on, OFF = LED off.

    Only registered for cameras with featureSupport.light = True (from cloud API).
    State is read from cloud API featureStatus (frontIlluminatorInGeneralLightOn).
    Write (turn on/off) uses Bosch cloud API: PUT /v11/video_inputs/{id}/lighting_override.
    No SHC local API needed — works without SHC configured.
    """

    def __init__(
        self, coordinator: BoschCameraCoordinator, cam_id: str, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, cam_id, entry, CAMERA_LIGHT_DESCRIPTION)


# ─────────────────────────────────────────────────────────────────────────────
class BoschFrontLightSwitch(BoschDelegatedSwitchEntity):
    """Switch: front spotlight on/off (independent of wallwasher).

    Uses cloud API: PUT /v11/video_inputs/{id}/lighting_override
    Only registered for cameras with featureSupport.light = True.
    """

    def __init__(
        self, coordinator: BoschCameraCoordinator, cam_id: str, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, cam_id, entry, FRONT_LIGHT_DESCRIPTION)


# ─────────────────────────────────────────────────────────────────────────────
class BoschWallwasherSwitch(BoschDelegatedSwitchEntity):
    """Switch: top + bottom ambient lights on/off (independent of front light).

    Gen1: Uses cloud API: PUT /v11/video_inputs/{id}/lighting_override (wallwasherOn)
    Gen2: Uses cloud API: PUT /v11/video_inputs/{id}/lighting/switch/topdown (enabled)
    Only registered for cameras with featureSupport.light = True.
    """

    def __init__(
        self, coordinator: BoschCameraCoordinator, cam_id: str, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, cam_id, entry, WALLWASHER_DESCRIPTION)


# ─────────────────────────────────────────────────────────────────────────────
class BoschPrivacyModeSwitch(_BoschSwitchBase):
    """Switch: ON = privacy mode active (camera off / shutter closed), OFF = camera active.

    Uses the Bosch cloud API: PUT /v11/video_inputs/{id}/privacy
    No SHC local API required — works without SHC configured.
    State is read from the /v11/video_inputs response (privacyMode field).
    Falls back to SHC API if cloud call fails and SHC is configured.
    """

    def __init__(
        self, coordinator: BoschCameraCoordinator, cam_id: str, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, cam_id, entry)
        self._attr_unique_id = f"bosch_shc_privacy_{cam_id.lower()}"
        self._attr_translation_key = "privacy_mode"
        # Debounce/coalesce state: a toggle that arrives during the cooldown /
        # warm-up window is remembered here (latest wins) and applied once the
        # window clears — instead of raising into the caller (which would
        # abort an automation's remaining steps).
        self._pending_privacy: bool | None = None
        self._pending_apply_task: asyncio.Task[None] | None = None

    @property
    def is_on(self) -> bool | None:
        """True when privacy mode is ON (camera blocked/shuttered).

        Read from cloud API response (privacyMode field in /v11/video_inputs).
        Available immediately without SHC configured. While a toggle is deferred
        (cooldown/warm-up), reflect the pending (intended) state so the card's
        optimistic flip stays correct until the write lands — no snap-back.
        """
        if self._pending_privacy is not None:
            return self._pending_privacy
        # Cloud poll failed: the cached cloud flag may be hours old. A camera
        # read locally answers for itself (local REST probe), so show that.
        if not self.coordinator.last_update_success and ldi_wanted(
            self.coordinator, self._cam_id
        ):
            local = ldi_privacy_on(self.coordinator, self._cam_id)
            if local is not None:
                return local
        return self.coordinator.shc_state_cache.get(self._cam_id, {}).get(  # type: ignore[no-any-return]  # value is correct at runtime; HA/external source is Any-typed
            "privacy_mode"
        )

    @property
    def available(self) -> bool:
        """Available whenever a write would actually go through.

        Three viable paths:
          1. Cloud healthy and we have a known privacy state → primary path.
          2. Cloud unhealthy BUT camera is LAN-reachable AND Gen2 → the
             coordinator's `async_cloud_set_privacy_mode` already falls back
             to `rcp_local_write_privacy` which talks directly to the camera
             on port 443 without any Bosch infrastructure. Works even on a
             cold start when the in-memory cache is empty — `is_on` returns
             `None` (HA renders "unknown"), but the user can still toggle.
          3. We are inside the post-write grace window — the camera has not
             completed its cred-rotation reboot yet but a fresh write would
             still queue and succeed once the session re-opens.

        Without (2) the switch goes grey for the duration of every Bosch
        cloud 5xx burst, even though the user can still toggle privacy via
        the official app on the same LAN. The pre-v12.4.10 "must have
        cached state" gate caused that grey-out after every HA restart that
        landed during a cloud outage — fixed below by letting LAN
        reachability stand on its own merits.

        Exception: during firmware install the camera reboots — neither
        cloud nor LAN path will accept writes for several minutes. Flip
        unavailable until the slow-tier poll clears the `updating` flag.
        """
        is_updating = getattr(self.coordinator, "is_updating", None)
        if is_updating is not None and is_updating(self._cam_id):
            return False
        cache = self.coordinator.shc_state_cache.get(self._cam_id, {})
        has_cached_state = cache.get("privacy_mode") is not None
        if self.coordinator.last_update_success and has_cached_state:
            return True
        # Cloud unhealthy — fall back to LAN reachability for Gen2 cams.
        # Intentionally does NOT require cached state: a cold start during
        # cloud-503 leaves the cache empty, but the LAN RCP write path
        # still succeeds. `is_on` will return None until the next live
        # state is observed, HA renders that as "unknown", toggles work.
        is_lan_reachable = getattr(self.coordinator, "is_lan_reachable", None)
        if is_lan_reachable is None:
            return False
        if not bool(is_lan_reachable(self._cam_id)):
            return False
        # Gate the LAN fallback to cams that actually have a working LAN
        # RCP write surface. Gen2 known: yes. Gen1 known: no (no local
        # rcp.xml endpoint). Hardware-version unknown (cold start during
        # cloud outage, hw_version cache empty + device-registry stale):
        # let the user try — the write either succeeds (Gen2) or fails
        # cleanly (Gen1, no LAN endpoint), and not gating means the user
        # can recover privacy/light on a Gen2 cam during a multi-hour
        # cloud outage without waiting for hw_version to backfill (e.g. a
        # Bosch maintenance window where hw_version never gets populated).
        from .shc import _is_gen2

        if _is_gen2(self.coordinator, self._cam_id):
            return True
        hw = self.coordinator.hw_version.get(self._cam_id)
        if hw in (None, "", "CAMERA"):
            # Hardware version not yet known — allow the toggle, the LAN
            # write will short-circuit for Gen1 (no rcp.xml endpoint).
            return True
        return False

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Extra attributes including RCP-sourced privacy state for cross-validation.

        rcp_state: privacy mask byte[1] from RCP command 0x0d00 (1=ON, 0=OFF, None=unavailable).
        This supplements the REST API privacy state with a direct camera-side reading.
        The switch logic (is_on) remains driven by the REST API only.
        """
        rcp_raw = self.coordinator.rcp_privacy_cache.get(self._cam_id)
        return {
            "rcp_state": rcp_raw,
        }

    # Minimum seconds between privacy mode changes per camera.
    # Rapid toggling can stress the camera firmware (red LED / reboot).
    _PRIVACY_COOLDOWN = 5
    # When a toggle arrives during the cooldown / warm-up, the desired state is
    # deferred and re-checked this often, giving up after the cap (warm-up can
    # take ~30 s; the cap guards against a stuck `is_stream_warming`).
    _PRIVACY_PENDING_POLL = 1.0
    _PRIVACY_PENDING_MAX_WAIT = 90.0

    def _check_cooldown(self) -> bool:
        """Return True if cooldown period has passed, False if too soon."""
        # Block during stream warm-up (TLS proxy + encoder init)
        if self.coordinator.is_stream_warming(self._cam_id):
            _LOGGER.warning(
                "Privacy toggle for %s blocked — stream is warming up",
                self._cam_title,
            )
            return False
        # Block rapid toggles
        # SENTINEL_RULE: "never set" must be float("-inf"), never 0 — on a freshly
        # booted host time.monotonic() can be < _PRIVACY_COOLDOWN, and a 0 default
        # would make `monotonic() - 0` look like a recent toggle and falsely block
        # the very first privacy change (the stream cooldown guards this with
        # `last_off > 0`; this path had no such guard).
        last = self.coordinator.privacy_set_at.get(self._cam_id, float("-inf"))
        elapsed = time.monotonic() - last
        if elapsed < self._PRIVACY_COOLDOWN:
            remaining = self._PRIVACY_COOLDOWN - elapsed
            _LOGGER.warning(
                "Privacy toggle for %s blocked — cooldown %.0fs remaining (prevents camera stress)",
                self._cam_title,
                remaining,
            )
            return False
        return True

    def _cooldown_message(self) -> str:
        """Human-facing reason the privacy toggle is currently blocked.

        Raised to the caller (and surfaced by the Lovelace card's rollback) so a
        rejected toggle is never silently swallowed — which previously left the
        card optimistically flipped to the wrong state for 8 s and made the
        button look like it had hung (RkcCorian, #27).
        """
        if self.coordinator.is_stream_warming(self._cam_id):
            return (
                f"Cannot toggle privacy for {self._cam_title} yet — the live "
                "stream is still starting. Try again in a few seconds."
            )
        # SENTINEL_RULE: "never set" must be float("-inf"), never 0 — on a freshly
        # booted host time.monotonic() can be < _PRIVACY_COOLDOWN, and a 0 default
        # would make `monotonic() - 0` look like a recent toggle and falsely block
        # the very first privacy change (the stream cooldown guards this with
        # `last_off > 0`; this path had no such guard).
        last = self.coordinator.privacy_set_at.get(self._cam_id, float("-inf"))
        remaining = max(1, round(self._PRIVACY_COOLDOWN - (time.monotonic() - last)))
        return (
            f"Privacy for {self._cam_title} was just changed — please wait "
            f"{remaining}s before toggling again (protects the camera from "
            "rapid switching)."
        )

    def _privacy_block_remaining(self) -> float:
        """Seconds to wait before a privacy write is allowed (0.0 = now).

        Returns the poll interval while the stream is still warming up (its end
        is not known up front) and the exact remaining cooldown after a recent
        toggle. Silent counterpart to `_check_cooldown` for the deferred loop.
        """
        if self.coordinator.is_stream_warming(self._cam_id):
            return self._PRIVACY_PENDING_POLL
        # SENTINEL_RULE: "never set" is float("-inf"), never 0.
        last = self.coordinator.privacy_set_at.get(self._cam_id, float("-inf"))
        remaining = self._PRIVACY_COOLDOWN - (time.monotonic() - last)
        return remaining if remaining > 0 else 0.0

    async def _apply_privacy(self, desired: bool) -> None:
        """Perform the actual privacy write (and stop the stream when enabling).

        Stops any active live stream on enable — the camera can't stream while
        the shutter is closed; the shared teardown cancels the renewal task and
        stops HA's camera.stream so the worker doesn't auto-restart against the
        now-dead TLS proxy (HTTP 443 privacy-gated).
        """
        if desired and self._cam_id in self.coordinator.live_connections:
            _LOGGER.info(
                "Privacy ON for %s — stopping active live stream", self._cam_title
            )
            await self.coordinator.tear_down_live_stream(self._cam_id)
        success = await self.coordinator.async_cloud_set_privacy_mode(
            self._cam_id, desired
        )
        if not success:
            # The cascade (cloud → Gen2 LOCAL RCP → SHC) itself never raises;
            # a total failure is logged here and raised as a translated
            # HomeAssistantError below. An automation step that fails stops
            # the automation unless it uses `continue_on_error: true`.
            _LOGGER.warning(
                "Privacy toggle for %s (%s) failed on all paths "
                "(cloud+local RCP+SHC) — state unchanged",
                self._cam_title,
                "ON" if desired else "OFF",
            )
            raise_write_failed("Privacy mode", self._cam_title)

    async def _flush_pending_privacy(self) -> None:
        """Apply whatever the latest pending desired state is, then clear it."""
        desired = self._pending_privacy
        self._pending_privacy = None
        if desired is not None:
            await self._apply_privacy(desired)

    async def _pending_privacy_loop(self) -> None:
        """Wait out the cooldown / warm-up, then apply the latest pending state.

        Coalescing: `_pending_privacy` is overwritten by later toggles, so the
        most recent intent wins. Never raises into a service caller.
        """
        waited = 0.0
        try:
            while waited < self._PRIVACY_PENDING_MAX_WAIT:
                remaining = self._privacy_block_remaining()
                if remaining <= 0:
                    break
                delay = min(remaining, self._PRIVACY_PENDING_POLL)
                await asyncio.sleep(delay)
                waited += delay
            else:
                _LOGGER.warning(
                    "Privacy toggle for %s still blocked after %.0fs — applying now",
                    self._cam_title,
                    waited,
                )
            await self._flush_pending_privacy()
        except asyncio.CancelledError:
            raise
        except Exception as err:
            # Deferred best-effort apply — surface the failure, don't crash the
            # background loop task.
            _LOGGER.warning(
                "Privacy deferred apply for %s failed: %s", self._cam_title, err
            )
        finally:
            self._pending_apply_task = None
            self.async_write_ha_state()

    async def _request_privacy(self, desired: bool) -> None:
        """Set privacy to `desired`, debouncing/coalescing during cooldown.

        Apply immediately when allowed; otherwise remember the latest desired
        state and apply it once the cooldown / warm-up clears. An immediate
        write that no path accepts raises HomeAssistantError (action-
        exceptions); a deferred write runs in a background task, where the
        failure is only logged. The card's optimistic flip stays correct
        because `is_on` reflects the pending state until the write lands.
        """
        self._pending_privacy = desired
        if self._privacy_block_remaining() <= 0:
            await self._flush_pending_privacy()
            return
        _LOGGER.debug(
            "Privacy toggle for %s deferred — applying %s once cooldown/warm-up clears",
            self._cam_title,
            "ON" if desired else "OFF",
        )
        self.async_write_ha_state()  # reflect the intended state immediately
        if self._pending_apply_task is None or self._pending_apply_task.done():
            self._pending_apply_task = self.hass.async_create_task(
                self._pending_privacy_loop(),
                name=f"bosch_privacy_pending_{self._cam_id[:8]}",
            )

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable privacy mode — camera turns off / shutter closes."""
        await self._request_privacy(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disable privacy mode — camera turns back on."""
        await self._request_privacy(False)

    async def async_will_remove_from_hass(self) -> None:
        """Cancel a pending deferred-apply task on entity removal/reload."""
        task = self._pending_apply_task
        if task is not None and not task.done():
            task.cancel()
        await super().async_will_remove_from_hass()


# ─────────────────────────────────────────────────────────────────────────────
class BoschNotificationsSwitch(BoschDelegatedSwitchEntity):
    """Switch: ON = notifications enabled (FOLLOW_CAMERA_SCHEDULE or ON_CAMERA_SCHEDULE), OFF = ALWAYS_OFF.

    Three-state aware: the API can return FOLLOW_CAMERA_SCHEDULE, ON_CAMERA_SCHEDULE, or ALWAYS_OFF.
    Both "ON" variants are treated as switch state = True.
    Turning ON always sends FOLLOW_CAMERA_SCHEDULE.

    Uses Bosch cloud API: PUT /v11/video_inputs/{id}/enable_notifications.
    State is read from the /v11/video_inputs response (notificationsEnabledStatus field).
    No SHC local API required. Cloud-only: available without camera being
    ONLINE (`NOTIFICATIONS_DESCRIPTION.require_online=False`) — overrides the
    base class `is_camera_online()` guard intentionally.
    """

    def __init__(
        self, coordinator: BoschCameraCoordinator, cam_id: str, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, cam_id, entry, NOTIFICATIONS_DESCRIPTION)


# ─────────────────────────────────────────────────────────────────────────────
class BoschMotionEnabledSwitch(_BoschSwitchBase):
    """Toggle motion detection on/off.

    KNOWN LIMITATION: The camera firmware has an internal IVA rules engine that
    enforces motion detection settings independently. Changes via this switch
    (cloud API PUT /motion) are accepted but may be reverted within ~1 second
    by the camera's on-device automation rules. Settings controlled via the SHC
    (privacy mode, camera light) are NOT affected by this issue.
    See: GET /v11/video_inputs/{id}/rules (returns [] — rules stored on-device).
    """

    _attr_entity_registry_enabled_default = False
    _attr_translation_key = "motion_detection"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self, coordinator: BoschCameraCoordinator, cam_id: str, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, cam_id, entry)
        self._attr_unique_id = f"bosch_shc_camera_{cam_id}_motion_enabled"

    @property
    def is_on(self) -> bool | None:
        settings = self.coordinator.motion_settings(self._cam_id)
        if not settings:
            return None
        return settings.get("enabled", False)  # type: ignore[no-any-return]

    async def async_turn_on(self, **kwargs: Any) -> None:
        if _is_gen2_indoor(self) and await _warn_if_privacy_on(
            self, "Motion Detection"
        ):
            return
        settings = self.coordinator.motion_settings(self._cam_id)
        sensitivity = (
            settings.get("motionAlarmConfiguration", "HIGH") if settings else "HIGH"
        )
        if not await self.coordinator.async_put_camera(
            self._cam_id,
            "motion",
            {"enabled": True, "motionAlarmConfiguration": sensitivity},
        ):
            raise_write_failed("Motion detection", self._cam_title)
        self.hass.async_create_task(self.coordinator.async_request_refresh())

    async def async_turn_off(self, **kwargs: Any) -> None:
        if _is_gen2_indoor(self) and await _warn_if_privacy_on(
            self, "Motion Detection"
        ):
            return
        settings = self.coordinator.motion_settings(self._cam_id)
        sensitivity = (
            settings.get("motionAlarmConfiguration", "HIGH") if settings else "HIGH"
        )
        if not await self.coordinator.async_put_camera(
            self._cam_id,
            "motion",
            {"enabled": False, "motionAlarmConfiguration": sensitivity},
        ):
            raise_write_failed("Motion detection", self._cam_title)
        self.hass.async_create_task(self.coordinator.async_request_refresh())


# ─────────────────────────────────────────────────────────────────────────────
class BoschRecordSoundSwitch(_BoschSwitchBase):
    """Toggle audio in cloud event recordings."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_entity_registry_enabled_default = False
    _attr_translation_key = "record_sound"

    def __init__(
        self, coordinator: BoschCameraCoordinator, cam_id: str, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, cam_id, entry)
        self._attr_unique_id = f"bosch_shc_camera_{cam_id}_record_sound"

    @property
    def is_on(self) -> bool | None:
        local = self._local_bool(ldi_rest.SETTING_RECORD_SOUND)
        if local is not None:
            return local
        opts = self.coordinator.recording_options(self._cam_id)
        if not opts:
            return None
        return opts.get("recordSound", False)  # type: ignore[no-any-return]

    async def async_turn_on(self, **kwargs: Any) -> None:
        if not await self.coordinator.async_put_camera(
            self._cam_id, "recording_options", {"recordSound": True}
        ):
            raise_write_failed("Record sound", self._cam_title)
        self.hass.async_create_task(self.coordinator.async_request_refresh())

    async def async_turn_off(self, **kwargs: Any) -> None:
        if not await self.coordinator.async_put_camera(
            self._cam_id, "recording_options", {"recordSound": False}
        ):
            raise_write_failed("Record sound", self._cam_title)
        self.hass.async_create_task(self.coordinator.async_request_refresh())


# ─────────────────────────────────────────────────────────────────────────────
class BoschAutoFollowSwitch(_BoschSwitchBase):
    """Toggle auto-follow (camera automatically pans to track motion).

    Only available on CAMERA_360 (indoor) — cameras with panLimit > 0.
    Uses cloud API: GET/PUT /v11/video_inputs/{id}/autofollow
    Body: {"result": true/false}
    Response: HTTP 204 on success.
    """

    _attr_entity_registry_enabled_default = False
    _attr_translation_key = "auto_follow"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self, coordinator: BoschCameraCoordinator, cam_id: str, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, cam_id, entry)
        self._attr_unique_id = f"bosch_shc_camera_{cam_id}_autofollow"

    @property
    def is_on(self) -> bool | None:
        data = self.coordinator.data.get(self._cam_id, {}).get("autofollow")
        if data is None:
            return None
        return data.get("result", False)  # type: ignore[no-any-return]

    async def async_turn_on(self, **kwargs: Any) -> None:
        if not await self.coordinator.async_put_camera(
            self._cam_id, "autofollow", {"result": True}
        ):
            raise_write_failed("Auto-follow", self._cam_title)
        self.hass.async_create_task(self.coordinator.async_request_refresh())

    async def async_turn_off(self, **kwargs: Any) -> None:
        if not await self.coordinator.async_put_camera(
            self._cam_id, "autofollow", {"result": False}
        ):
            raise_write_failed("Auto-follow", self._cam_title)
        self.hass.async_create_task(self.coordinator.async_request_refresh())


# ─────────────────────────────────────────────────────────────────────────────
class BoschIntercomSwitch(_BoschSwitchBase, RestoreEntity):  # type: ignore[misc]
    """Switch: ON = intercom (two-way audio) active, OFF = intercom off.

    When turned ON: enables speaker via PUT /v11/video_inputs/{id}/audio
    with {"audioEnabled": True, "speakerLevel": 50} merged onto the current
    cached body (preserves microphoneLevel — real body shape is
    {"audioEnabled":true,"microphoneLevel":60,"speakerLevel":80}).
    When turned OFF: disables speaker with {"audioEnabled": False}, same
    merge. Shares coordinator.audio_cache and a per-camera lock with
    BoschSpeakerLevelNumber/BoschMicrophoneLevelNumber (same endpoint) so a
    concurrent write to a sibling field can't be clobbered by a stale
    snapshot.

    Disabled by default — enable in Settings -> Entities.
    """

    _attr_translation_key = "intercom"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self, coordinator: BoschCameraCoordinator, cam_id: str, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, cam_id, entry)
        self._attr_unique_id = f"bosch_shc_camera_{cam_id}_intercom"
        self._is_on: bool = False

    async def async_added_to_hass(self) -> None:
        """Restore the intercom ON/OFF state from the last HA session."""
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None and last.state in ("on", "off"):
            self._is_on = last.state == "on"
            _LOGGER.debug(
                "intercom: restored %s for %s from previous state",
                last.state,
                self._cam_id[:8],
            )

    @property
    def is_on(self) -> bool:
        return self._is_on

    async def _async_set_intercom(self, *, enabled: bool) -> None:
        """Read-modify-write the shared /audio body under the shared lock."""
        lock = _get_cam_lock(self.coordinator, "_audio_config_locks", self._cam_id)
        async with lock:
            audio = merge_local_into_cfg(
                self.coordinator,
                self._cam_id,
                dict(self.coordinator.audio_cache.get(self._cam_id, {})),
                "audio",
            )
            audio["audioEnabled"] = enabled
            if enabled:
                audio["speakerLevel"] = 50
            success = await self.coordinator.async_put_camera(
                self._cam_id, "audio", audio
            )
            if success:
                self._is_on = enabled
                self.coordinator.audio_cache.setdefault(self._cam_id, {}).update(audio)
                _LOGGER.info(
                    "Intercom %s for %s", "ON" if enabled else "OFF", self._cam_title
                )
            else:
                _LOGGER.warning(
                    "Intercom %s failed for %s: HTTP error",
                    "ON" if enabled else "OFF",
                    self._cam_title,
                )
        self.async_write_ha_state()
        if not success:
            raise_write_failed("Intercom", self._cam_title)

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable intercom (two-way audio) with speaker level 50."""
        await self._async_set_intercom(enabled=True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disable intercom (two-way audio)."""
        await self._async_set_intercom(enabled=False)


# ─────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True, kw_only=True)
class BoschSwitchEntityDescription(SwitchEntityDescription):  # type: ignore[misc]
    """Describes a Bosch camera switch driven by `_async_apply_toggle`.

    Mirrors the `EntityDescription`-driven pattern from the `binary_sensor.py`
    pilot / Platinum-tier core integrations (e.g. `reolink`): the switches
    that all previously copy-pasted the exact same
    read-cache/available/write→`_async_apply_toggle` sequence (differing only
    in endpoint, request body, and which coordinator cache/set_at pair they
    read/write) collapse into one generic `BoschSwitchEntity`. Switches with
    genuinely different logic (debounce/cooldown, read-modify-write merges,
    multi-path fallback cascades, local-only state, …) keep their own
    hand-written class, same as the pilot's `LanReachable`/`AiRecentAlert`.

    `require_cache_for_available=False` preserves `BoschAlarmSystemArmSwitch`'s
    one genuine behavioral difference from its 3 siblings: it does not gate
    `available` on the cache already holding a value (the other 3 do).
    `extra_attributes_fn`, when set, is `BoschAlarmSystemArmSwitch`'s
    `alarm_type`/`intrusion_system` attribute pair — the other 3 have none.
    """

    unique_id_prefix: str = "bosch_shc_camera"
    unique_id_suffix: str = ""
    endpoint: str = ""
    on_body: tuple[tuple[str, Any], ...] = ()
    off_body: tuple[tuple[str, Any], ...] = ()
    cache_fn: Callable[[BoschCameraCoordinator], dict[str, Any]] | None = None
    set_at_fn: (
        Callable[[BoschCameraCoordinator], dict[str, float] | FloatFieldView] | None
    ) = None
    require_cache_for_available: bool = True
    extra_attributes_fn: Callable[[BoschSwitchEntity], dict[str, Any]] | None = None
    requires_admin: bool = False
    ldi_key: str | None = None
    label: str = ""


class BoschSwitchEntity(_BoschSwitchBase):
    """Generic Bosch camera switch driven by a `BoschSwitchEntityDescription`.

    Implements the shared cache-read `is_on`, cache-gated `available`, and
    `_async_apply_toggle`-based write sequence. Subclasses just supply the
    description; behavior is otherwise identical to the original hand-written
    classes (see `BoschSwitchEntityDescription`'s docstring for the one
    genuine divergence, `require_cache_for_available`/`extra_attributes_fn`).
    """

    entity_description: BoschSwitchEntityDescription

    def __init__(
        self,
        coordinator: BoschCameraCoordinator,
        cam_id: str,
        entry: ConfigEntry,
        description: BoschSwitchEntityDescription,
    ) -> None:
        super().__init__(coordinator, cam_id, entry)
        self.entity_description = description
        self._attr_unique_id = (
            f"{description.unique_id_prefix}_{cam_id}_{description.unique_id_suffix}"
        )
        self._attr_translation_key = description.translation_key
        if description.device_class is not None:
            self._attr_device_class = description.device_class
        if description.entity_category is not None:
            self._attr_entity_category = description.entity_category
        self._attr_entity_registry_enabled_default = (
            description.entity_registry_enabled_default
        )

    @property
    def is_on(self) -> bool | None:
        if self.entity_description.cache_fn is None:
            raise NotImplementedError
        local = self._local_bool(self.entity_description.ldi_key)
        if local is not None:
            return local
        return self.entity_description.cache_fn(self.coordinator).get(self._cam_id)

    @property
    def available(self) -> bool:
        if not (
            self.coordinator.last_update_success
            and self.coordinator.is_camera_online(self._cam_id)
        ):
            return False
        if not self.entity_description.require_cache_for_available:
            return True
        if self.entity_description.cache_fn is None:
            return True
        if self._local_bool(self.entity_description.ldi_key) is not None:
            return True
        return (
            self.entity_description.cache_fn(self.coordinator).get(self._cam_id)
            is not None
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if self.entity_description.extra_attributes_fn is None:
            return {}
        return self.entity_description.extra_attributes_fn(self)

    async def _apply(self, desired: bool) -> None:
        description = self.entity_description
        if description.requires_admin:
            await self._require_admin()
        if description.cache_fn is None or description.set_at_fn is None:
            raise NotImplementedError
        body = dict(description.on_body if desired else description.off_body)
        await self._async_apply_toggle(
            description.endpoint,
            body,
            description.cache_fn(self.coordinator),
            description.set_at_fn(self.coordinator),
            desired,
            description.label,
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._apply(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._apply(False)


PRIVACY_SOUND_DESCRIPTION = BoschSwitchEntityDescription(
    key="privacy_sound",
    translation_key="privacy_sound",
    entity_category=EntityCategory.CONFIG,
    unique_id_suffix="privacy_sound",
    endpoint="privacy_sound_override",
    label="Privacy sound",
    on_body=(("result", True),),
    off_body=(("result", False),),
    cache_fn=lambda c: c.privacy_sound_cache,
    set_at_fn=lambda c: c.privacy_sound_set_at,
    ldi_key=ldi_rest.SETTING_PRIVACY_SOUND,
)

TIMESTAMP_DESCRIPTION = BoschSwitchEntityDescription(
    key="timestamp",
    translation_key="timestamp_overlay",
    entity_category=EntityCategory.CONFIG,
    entity_registry_enabled_default=False,
    unique_id_suffix="timestamp",
    endpoint="timestamp",
    label="Timestamp overlay",
    on_body=(("result", True),),
    off_body=(("result", False),),
    cache_fn=lambda c: c.timestamp_cache,
    set_at_fn=lambda c: c.timestamp_set_at,
)

STATUS_LED_DESCRIPTION = BoschSwitchEntityDescription(
    key="ledlights",
    translation_key="status_led",
    entity_category=EntityCategory.CONFIG,
    unique_id_suffix="ledlights",
    endpoint="ledlights",
    label="Status LED",
    on_body=(("state", "ON"),),
    off_body=(("state", "OFF"),),
    cache_fn=lambda c: c.ledlights_cache,
    set_at_fn=lambda c: c.ledlights_set_at,
    ldi_key=ldi_rest.SETTING_STATUS_LED,
)

ALARM_SYSTEM_ARM_DESCRIPTION = BoschSwitchEntityDescription(
    key="alarm_arm",
    translation_key="alarm_system_arm",
    unique_id_suffix="alarm_arm",
    endpoint="intrusionSystem/arming",
    label="Alarm system arming",
    on_body=(("arm", True),),
    off_body=(("arm", False),),
    cache_fn=lambda c: c.arming_cache,
    set_at_fn=lambda c: c.arming_set_at,
    require_cache_for_available=False,
    requires_admin=True,
    extra_attributes_fn=lambda entity: {
        "alarm_type": entity.coordinator.alarm_status_cache.get(entity._cam_id, {}).get(
            "alarmType"
        ),
        "intrusion_system": entity.coordinator.alarm_status_cache.get(
            entity._cam_id, {}
        ).get("intrusionSystem"),
    },
)


# ─────────────────────────────────────────────────────────────────────────────
class BoschPrivacySoundSwitch(BoschSwitchEntity):
    """Switch: ON = privacy sound override active, OFF = privacy sound off.

    Maps to the iOS app "Ton" toggle under Kamera-Funktionen — when enabled,
    the camera plays an audible tone when privacy mode changes.
    Uses cloud API: GET/PUT /v11/video_inputs/{id}/privacy_sound_override
    Body: {"result": true/false}
    Supported: CAMERA_360 (Gen1 Indoor), HOME_Eyes_Indoor (Gen2 Indoor II).
    Outdoor cameras return 442.
    """

    def __init__(
        self, coordinator: BoschCameraCoordinator, cam_id: str, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, cam_id, entry, PRIVACY_SOUND_DESCRIPTION)


# ─────────────────────────────────────────────────────────────────────────────
class BoschTimestampSwitch(BoschSwitchEntity):
    """Switch: ON = time/date overlay visible on video, OFF = hidden.

    Uses cloud API: GET/PUT /v11/video_inputs/{id}/timestamp
    Body: {"result": true/false}
    """

    def __init__(
        self, coordinator: BoschCameraCoordinator, cam_id: str, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, cam_id, entry, TIMESTAMP_DESCRIPTION)


# ─────────────────────────────────────────────────────────────────────────────
class BoschStatusLedSwitch(BoschSwitchEntity):
    """Switch: status LED on/off (Gen2 cameras only).

    Uses cloud API: GET/PUT /v11/video_inputs/{id}/ledlights
    Body: {"state": "ON"/"OFF"}
    """

    def __init__(
        self, coordinator: BoschCameraCoordinator, cam_id: str, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, cam_id, entry, STATUS_LED_DESCRIPTION)


# ─────────────────────────────────────────────────────────────────────────────
class BoschMotionLightSwitch(_BoschSwitchBase):
    """Switch: motion-triggered lighting on/off (Gen2 only).

    When ON, camera lights turn on automatically when motion is detected.
    Uses cloud API: GET/PUT /v11/video_inputs/{id}/lighting/motion
    Toggles lightOnMotionEnabled field, preserves all other settings.
    """

    def __init__(
        self, coordinator: BoschCameraCoordinator, cam_id: str, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, cam_id, entry)
        self._attr_unique_id = f"bosch_shc_camera_{cam_id}_motion_light"
        self._attr_translation_key = "motion_light"
        self._attr_entity_category = EntityCategory.CONFIG
        self._is_on: bool | None = None

    @property
    def is_on(self) -> bool | None:
        # The coordinator re-polls lighting/motion on the slow tier, so the cache
        # is the source of truth and reflects changes made in the Bosch app. Read
        # it fresh each time; _is_on is only the optimistic value before the cache
        # has ever been filled (else a frozen _is_on hid external changes forever).
        local = self._local_bool(ldi_rest.SETTING_MOTION_LIGHT_ENABLED)
        if local is not None:
            return local
        cache = self.coordinator.motion_light_cache.get(self._cam_id, {})
        if cache:
            return bool(cache.get("lightOnMotionEnabled", False))
        return self._is_on

    @property
    def available(self) -> bool:
        if self._local_available(ldi_rest.SETTING_MOTION_LIGHT_ENABLED):
            return True
        return (  # type: ignore[no-any-return]
            self.coordinator.last_update_success
            and self.coordinator.is_camera_online(self._cam_id)
        )

    async def _set_motion_light(self, enabled: bool) -> None:
        """Read current motion light config, toggle enabled, write back."""
        lock = _get_cam_lock(self.coordinator, "_lighting_motion_locks", self._cam_id)
        async with lock:
            await self._set_motion_light_locked(enabled)
        self.async_write_ha_state()

    async def _set_motion_light_locked(self, enabled: bool) -> None:
        # Read current config from cache or API
        cache = self.coordinator.motion_light_cache.get(self._cam_id, {})
        if not cache:
            # Fetch fresh if cache empty
            token = self.coordinator.token
            if not token:
                return
            session = await async_get_bosch_cloud_session(self.hass)
            try:
                cache = await fetch_json(
                    session,
                    token,
                    f"{CLOUD_API}/v11/video_inputs/{self._cam_id}/lighting/motion",
                    "Motion light",
                    10,
                )
            except BoschCameraError as err:
                if err.status is None:
                    _LOGGER.exception("Motion light GET error for %s", self._cam_id[:8])
                else:
                    _LOGGER.warning(
                        "Motion light GET HTTP %d for %s",
                        err.status,
                        self._cam_id[:8],
                    )
                raise_write_failed("Motion light", self._cam_title)
            except Exception:
                _LOGGER.exception("Motion light GET error for %s", self._cam_id[:8])
                raise_write_failed("Motion light", self._cam_title)
        if not cache:
            # 200 with an empty body: no block to write back into.
            await skip_write_without_cloud_block(self, "Motion light")
            return
        # Update the enabled flag and write back
        data = merge_local_into_cfg(
            self.coordinator, self._cam_id, dict(cache), "lighting/motion"
        )
        data["lightOnMotionEnabled"] = enabled
        success = await self.coordinator.async_put_camera(
            self._cam_id, "lighting/motion", data
        )
        if success:
            self._is_on = enabled
            self.coordinator.motion_light_cache[self._cam_id] = data
            _LOGGER.info(
                "Motion light %s for %s", "ON" if enabled else "OFF", self._cam_id[:8]
            )
        else:
            _LOGGER.warning("Motion light PUT failed for %s", self._cam_id[:8])
            raise_write_failed("Motion light", self._cam_title)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set_motion_light(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set_motion_light(False)


# ─────────────────────────────────────────────────────────────────────────────
class BoschAmbientLightSwitch(_BoschSwitchBase):
    """Switch: ambient/permanent lighting on/off (Gen2 only).

    When ON, camera lights stay on according to schedule (dusk-to-dawn or manual times).
    Uses cloud API: GET/PUT /v11/video_inputs/{id}/lighting/ambient
    Toggles ambientLightEnabled field, preserves schedule and brightness settings.
    """

    def __init__(
        self, coordinator: BoschCameraCoordinator, cam_id: str, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, cam_id, entry)
        self._attr_unique_id = f"bosch_shc_camera_{cam_id}_ambient_light"
        self._attr_translation_key = "ambient_light"
        self._attr_entity_category = EntityCategory.CONFIG
        self._is_on: bool | None = None

    @property
    def is_on(self) -> bool | None:
        # Cache is the source of truth (slow-tier re-poll reflects Bosch-app
        # changes); _is_on is only the optimistic pre-cache fallback.
        local = self._local_bool(ldi_rest.SETTING_AMBIENT_LIGHT_ENABLED)
        if local is not None:
            return local
        cache = self.coordinator.ambient_lighting_cache.get(self._cam_id, {})
        if cache:
            return bool(cache.get("ambientLightEnabled", False))
        return self._is_on

    @property
    def available(self) -> bool:
        if self._local_available(ldi_rest.SETTING_AMBIENT_LIGHT_ENABLED):
            return True
        return (  # type: ignore[no-any-return]
            self.coordinator.last_update_success
            and self.coordinator.is_camera_online(self._cam_id)
        )

    async def _set_ambient_light(self, enabled: bool) -> None:
        lock = _get_cam_lock(self.coordinator, "_lighting_ambient_locks", self._cam_id)
        async with lock:
            await self._set_ambient_light_locked(enabled)
        self.async_write_ha_state()

    async def _set_ambient_light_locked(self, enabled: bool) -> None:
        token = self.coordinator.token
        if not token:
            return
        session = await async_get_bosch_cloud_session(self.hass)
        desired_label = "ON" if enabled else "OFF"
        try:
            try:
                data = await fetch_json(
                    session,
                    token,
                    f"{CLOUD_API}/v11/video_inputs/{self._cam_id}/lighting/ambient",
                    "Ambient light",
                    10,
                )
            except BoschCameraError as err:
                if err.status is None:
                    raise
                # A camera that doesn't support ambient lighting (or
                # any other GET failure) would otherwise leave
                # `is_on` stuck at "unknown" forever with zero
                # indication why. Sibling switches (motion light,
                # _warn_write_failed users) all log on failure — log
                # here too for consistency.
                _LOGGER.warning(
                    "Ambient light GET HTTP %d for %s",
                    err.status,
                    self._cam_id[:8],
                )
                raise_write_failed("Ambient light", self._cam_title)
            if not data:
                # 200 with an empty body: no block to write back into.
                await skip_write_without_cloud_block(self, "Ambient light")
                return
            data["ambientLightEnabled"] = enabled
            try:
                await put_setting(
                    session,
                    token,
                    self._cam_id,
                    "lighting/ambient",
                    data,
                    api_url=CLOUD_API,
                )
            except BoschCameraError as err:
                if err.status is None:
                    raise
                self._warn_write_failed("Ambient light", desired_label)
            else:
                self._is_on = enabled
                self.coordinator.ambient_lighting_cache[self._cam_id] = data
                note_cloud_write(self.coordinator, self._cam_id, "lighting/ambient")
        except HomeAssistantError:
            raise
        except Exception:
            _LOGGER.exception("Ambient light error for %s", self._cam_id[:8])
            raise_write_failed("Ambient light", self._cam_title)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set_ambient_light(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set_ambient_light(False)


# ─────────────────────────────────────────────────────────────────────────────
class BoschSoftLightFadingSwitch(_BoschSwitchBase):
    """Switch: soft light fading (Gen2 only).

    When ON, lights fade smoothly instead of snapping on/off.
    Uses cloud API: GET/PUT /v11/video_inputs/{id}/lighting
    Body: {"darknessThreshold": float, "softLightFading": bool}
    """

    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "soft_light_fading"

    def __init__(
        self, coordinator: BoschCameraCoordinator, cam_id: str, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, cam_id, entry)
        self._attr_unique_id = f"bosch_shc_camera_{cam_id}_soft_light_fading"

    @property
    def is_on(self) -> bool | None:
        local = self._local_bool(ldi_rest.SETTING_LIGHT_FADING)
        if local is not None:
            return local
        cache = self.coordinator.global_lighting_cache.get(self._cam_id, {})
        return cache.get("softLightFading") if cache else None

    @property
    def available(self) -> bool:
        if self._local_available(ldi_rest.SETTING_LIGHT_FADING):
            return True
        return (
            self.coordinator.last_update_success
            and self.coordinator.is_camera_online(self._cam_id)
            and bool(self.coordinator.global_lighting_cache.get(self._cam_id))
        )

    async def _put_global_lighting(self, enabled: bool) -> None:
        lock = _get_cam_lock(self.coordinator, "_lighting_config_locks", self._cam_id)
        async with lock:
            await self._put_global_lighting_locked(enabled)
        self.async_write_ha_state()

    async def _put_global_lighting_locked(self, enabled: bool) -> None:
        token = self.coordinator.token
        if not token:
            return
        cache = self.coordinator.global_lighting_cache.get(self._cam_id, {})
        if not cache:
            await skip_write_without_cloud_block(self, "Soft light fading")
            return
        body = merge_local_into_cfg(
            self.coordinator,
            self._cam_id,
            {"darknessThreshold": cache.get("darknessThreshold", 0.5)},
            "lighting",
        )
        body["softLightFading"] = enabled
        session = await async_get_bosch_cloud_session(self.hass)
        try:
            result = await put_setting(
                session,
                token,
                self._cam_id,
                "lighting",
                body,
                api_url=CLOUD_API,
            )
        except BoschCameraError as err:
            if err.status is None:
                _LOGGER.exception("Soft fading error for %s", self._cam_id[:8])
            else:
                _LOGGER.warning(
                    "Soft fading HTTP %d for %s", err.status, self._cam_id[:8]
                )
            raise_write_failed("Soft light fading", self._cam_title)
        except Exception:
            _LOGGER.exception("Soft fading error for %s", self._cam_id[:8])
            raise_write_failed("Soft light fading", self._cam_title)
        else:
            self.coordinator.global_lighting_cache[self._cam_id] = (
                body if result.response is None else result.response
            )
            note_cloud_write(self.coordinator, self._cam_id, "lighting")

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._put_global_lighting(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._put_global_lighting(False)


# ─────────────────────────────────────────────────────────────────────────────
class BoschIntrusionDetectionSwitch(_BoschSwitchBase):
    """Switch: intrusion detection on/off (Gen2 only).

    DualRadar 180° 3D motion detection with person recognition.
    Uses cloud API: GET/PUT /v11/video_inputs/{id}/intrusionDetectionConfig
    Toggles enabled field, preserves sensitivity/detectionMode/distance.
    Extra attributes: sensitivity (1-5), detectionMode, distance (meters).
    """

    def __init__(
        self, coordinator: BoschCameraCoordinator, cam_id: str, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, cam_id, entry)
        self._attr_unique_id = f"bosch_shc_camera_{cam_id}_intrusion_detection"
        self._attr_translation_key = "intrusion_detection"
        self._attr_entity_category = EntityCategory.CONFIG

    @property
    def _config(self) -> dict[str, Any]:
        return self.coordinator.intrusion_config_cache.get(self._cam_id, {})  # type: ignore[no-any-return]

    @property
    def is_on(self) -> bool | None:
        local = self._local_bool(ldi_rest.SETTING_INTRUSION_ENABLED)
        if local is not None:
            return local
        return self._config.get("enabled")

    @property
    def available(self) -> bool:
        if self._local_available(ldi_rest.SETTING_INTRUSION_ENABLED):
            return True
        return (
            self.coordinator.last_update_success
            and self.coordinator.is_camera_online(self._cam_id)
            and bool(self._config)
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "sensitivity": self._config.get("sensitivity"),
            "detection_mode": self._config.get("detectionMode"),
            "distance_meters": self._config.get("distance"),
        }

    async def _set_intrusion(self, enabled: bool) -> None:
        # Write-guard: /intrusionDetectionConfig returns HTTP 443
        # "sh:camera.in.privacy.mode" while privacy is ON. Warn the user
        # visibly instead of failing silently in the logs.
        if await _warn_if_privacy_on(self, "Intrusion Detection"):
            return
        cfg = merge_local_into_cfg(
            self.coordinator,
            self._cam_id,
            dict(self._config),
            "intrusionDetectionConfig",
        )
        if not cfg:
            await skip_write_without_cloud_block(self, "Intrusion Detection")
            return
        cfg["enabled"] = enabled
        success = await self.coordinator.async_put_camera(
            self._cam_id, "intrusionDetectionConfig", cfg
        )
        if success:
            self.coordinator.intrusion_config_cache[self._cam_id] = cfg
            # Guard the next slow-tier poll (300 s) from overwriting the cache
            # with the stale cloud value while propagation is still in flight.
            self.coordinator.intrusion_config_set_at[self._cam_id] = time.monotonic()
        self.async_write_ha_state()
        if not success:
            raise_write_failed("Intrusion detection", self._cam_title)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set_intrusion(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set_intrusion(False)


# ─────────────────────────────────────────────────────────────────────────────
# Audio-Plus sound analytics (Gen2): glass-break + fire/smoke alarm detection
# Cloud API: GET/PUT /v11/video_inputs/{id}/audioDetectionConfig
# Payload model: {"detectGlassBreak": bool, "detectFireAlarm": bool} — BOTH fields
# are always sent, so toggling one preserves the other.
# ─────────────────────────────────────────────────────────────────────────────
class _BoschAudioDetectionSwitchBase(_BoschSwitchBase):
    """Base for the two audioDetectionConfig toggles (glass-break / fire alarm)."""

    _attr_entity_category = EntityCategory.CONFIG
    _field: str = ""  # "detectGlassBreak" | "detectFireAlarm" (set by subclass)
    _ldi_key: str | None = None

    @property
    def _config(self) -> dict[str, Any]:
        return self.coordinator.audio_detection_cache.get(self._cam_id, {})  # type: ignore[no-any-return]

    @property
    def is_on(self) -> bool | None:
        local = self._local_bool(self._ldi_key)
        if local is not None:
            return local
        val = self._config.get(self._field)
        return bool(val) if val is not None else None

    @property
    def available(self) -> bool:
        if self._local_available(self._ldi_key):
            return True
        return (
            self.coordinator.last_update_success
            and self.coordinator.is_camera_online(self._cam_id)
            and bool(self._config)
        )

    async def _set_detection(self, value: bool) -> None:
        # /audioDetectionConfig rejects writes while privacy is ON (same as the
        # other camera-config endpoints) — warn the user visibly.
        if await _warn_if_privacy_on(self, "Audio detection"):
            return
        # Serialize the read-modify-write per camera. audioDetectionConfig
        # REQUIRES both fields in every PUT, so toggling glass-break and
        # fire-alarm concurrently (a single scene targeting both switches) would
        # each build their body from a pre-toggle snapshot and re-send the OTHER
        # field's stale value — reverting it in cache AND on the camera. The lock
        # makes each write read a cache that already holds the sibling's result,
        # and we merge only our own field back (never the whole entry).
        locks = getattr(self.coordinator, "audio_detection_locks", None)
        if locks is None:
            locks = {}
            self.coordinator.audio_detection_locks = locks
        lock = locks.get(self._cam_id)
        if lock is None:
            lock = asyncio.Lock()
            locks[self._cam_id] = lock
        async with lock:
            # Snapshot INSIDE the lock so it reflects a sibling write that just
            # completed.
            cfg = merge_local_into_cfg(
                self.coordinator,
                self._cam_id,
                dict(self._config),
                "audioDetectionConfig",
            )
            if not cfg:
                await skip_write_without_cloud_block(self, "Audio detection")
                return
            cfg[self._field] = value
            success = await self.coordinator.async_put_camera(
                self._cam_id, "audioDetectionConfig", cfg
            )
            if success:
                # The snapshot was taken inside the lock, so the sibling field
                # in `cfg` is what was just sent; keep the cache in step.
                cur = self.coordinator.audio_detection_cache.setdefault(
                    self._cam_id, {}
                )
                cur.update(cfg)
                # Guard the next slow-tier poll from reverting the optimistic
                # value while the cloud write is still propagating.
                self.coordinator.audio_detection_set_at[self._cam_id] = time.monotonic()
        self.async_write_ha_state()
        if not success:
            raise_write_failed("Audio detection", self._cam_title)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set_detection(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set_detection(False)


class BoschGlassBreakDetectionSwitch(_BoschAudioDetectionSwitchBase):
    """Switch: glass-break sound detection (Gen2 Audio-Plus)."""

    _field = "detectGlassBreak"
    _ldi_key = ldi_rest.SETTING_GLASS_BREAK

    def __init__(
        self, coordinator: BoschCameraCoordinator, cam_id: str, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, cam_id, entry)
        self._attr_unique_id = f"bosch_shc_camera_{cam_id}_glass_break_detection"
        self._attr_translation_key = "glass_break_detection"


class BoschFireAlarmDetectionSwitch(_BoschAudioDetectionSwitchBase):
    """Switch: smoke/fire-alarm sound detection (Gen2 Audio-Plus)."""

    _field = "detectFireAlarm"
    _ldi_key = ldi_rest.SETTING_FIRE_ALARM

    def __init__(
        self, coordinator: BoschCameraCoordinator, cam_id: str, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, cam_id, entry)
        self._attr_unique_id = f"bosch_shc_camera_{cam_id}_fire_alarm_detection"
        self._attr_translation_key = "fire_alarm_detection"


# ─────────────────────────────────────────────────────────────────────────────
_NOTIF_TYPE_ICONS = {
    "movement": "mdi:motion-sensor",
    "person": "mdi:account-eye",
    "audio": "mdi:volume-high",
    "trouble": "mdi:alert-circle",
    "cameraAlarm": "mdi:alarm-light",
    "troubleEmail": "mdi:email-alert",
}


class BoschNotificationTypeSwitch(_BoschSwitchBase):
    """Per-type notification toggle (movement, person, audio, trouble, cameraAlarm).

    Reads from GET /v11/video_inputs/{id}/notifications.
    Writes via PUT /v11/video_inputs/{id}/notifications with all toggles.
    """

    _attr_entity_category = EntityCategory.CONFIG
    _attr_entity_registry_enabled_default = False

    def __init__(
        self,
        coordinator: BoschCameraCoordinator,
        cam_id: str,
        entry: ConfigEntry,
        ntype: str,
    ) -> None:
        super().__init__(coordinator, cam_id, entry)
        self._ntype = ntype
        self._attr_unique_id = f"bosch_shc_camera_{cam_id}_notif_{ntype}"
        # Translation keys must match [a-z0-9_-]+; convert API CamelCase → snake_case
        _tkey = ntype.replace("cameraAlarm", "camera_alarm").replace(
            "troubleEmail", "trouble_email"
        )
        self._attr_translation_key = f"notification_type_{_tkey}"

    @property
    def is_on(self) -> bool | None:
        data = self.coordinator.notifications_cache.get(self._cam_id, {})
        if not data:
            return None
        return data.get(self._ntype, False)  # type: ignore[no-any-return]

    @property
    def available(self) -> bool:
        """Cloud-only: available without camera being ONLINE.

        Notification type toggles go through the Bosch cloud API — overrides
        base class is_camera_online() guard intentionally.
        """
        return self.coordinator.last_update_success and bool(
            self.coordinator.notifications_cache.get(self._cam_id)
        )

    async def _set_type(self, value: bool) -> None:
        """Write updated notification toggles (preserving other types)."""
        current = dict(self.coordinator.notifications_cache.get(self._cam_id, {}))
        current[self._ntype] = value
        success = await self.coordinator.async_put_camera(
            self._cam_id, "notifications", current
        )
        if success:
            self.coordinator.notifications_cache[self._cam_id] = current
        self.async_write_ha_state()
        if not success:
            raise_write_failed("Notification type", self._cam_title)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set_type(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set_type(False)


# ─────────────────────────────────────────────────────────────────────────────
# Gen2 Indoor II — Alarm System (integrated 75 dB siren)
# ─────────────────────────────────────────────────────────────────────────────
class BoschAlarmSystemArmSwitch(BoschSwitchEntity):
    """Switch: scharf/unscharf (armed / disarmed) for the integrated alarm system.

    PUT /v11/video_inputs/{id}/intrusionSystem/arming  body: {"arm": true/false}
    State is derived from GET /v11/video_inputs/{id}/alarmStatus polling +
    optimistic update on successful PUT.
    """

    def __init__(
        self, coordinator: BoschCameraCoordinator, cam_id: str, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, cam_id, entry, ALARM_SYSTEM_ARM_DESCRIPTION)


class _BoschAlarmSettingsSwitchBase(_BoschSwitchBase):
    """Shared base for alarm_settings boolean toggles (alarmMode / preAlarmMode)."""

    _field: str = ""  # field to toggle (alarmMode / preAlarmMode)
    _ldi_key: str | None = None

    @property
    def _settings(self) -> dict[str, Any]:
        return self.coordinator.alarm_settings_cache.get(self._cam_id, {})  # type: ignore[no-any-return]

    @property
    def is_on(self) -> bool | None:
        local = self._local_bool(self._ldi_key)
        if local is not None:
            return local
        val = self._settings.get(self._field)
        if val is None:
            return None
        return str(val).upper() == "ON"

    @property
    def available(self) -> bool:
        if self._local_available(self._ldi_key):
            return True
        return (
            self.coordinator.last_update_success
            and self.coordinator.is_camera_online(self._cam_id)
            and bool(self._settings)
        )

    async def _set(self, enabled: bool) -> None:
        # Same guard as the alarm delay numbers: the cloud answers 443 here
        # while privacy is on.
        if _is_gen2_indoor(self) and await _warn_if_privacy_on(self, "Alarm Settings"):
            return
        cfg = merge_local_into_cfg(
            self.coordinator, self._cam_id, dict(self._settings), "alarm_settings"
        )
        if not cfg:
            await skip_write_without_cloud_block(self, "Alarm Settings")
            return
        cfg[self._field] = "ON" if enabled else "OFF"
        success = await self.coordinator.async_put_camera(
            self._cam_id, "alarm_settings", cfg
        )
        if success:
            self.coordinator.alarm_settings_cache[self._cam_id] = cfg
        self.async_write_ha_state()
        if not success:
            raise_write_failed("Alarm settings", self._cam_title)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set(False)


class BoschAlarmModeSwitch(_BoschAlarmSettingsSwitchBase):
    """Switch: main alarm (75 dB siren) ON/OFF — alarm_settings.alarmMode."""

    _field = "alarmMode"
    _ldi_key = ldi_rest.SETTING_ALARM_ENABLE

    def __init__(
        self, coordinator: BoschCameraCoordinator, cam_id: str, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, cam_id, entry)
        self._attr_unique_id = f"bosch_shc_camera_{cam_id}_alarm_mode"
        self._attr_translation_key = "alarm_mode"
        self._attr_entity_category = EntityCategory.CONFIG


class BoschPreAlarmSwitch(_BoschAlarmSettingsSwitchBase):
    """Switch: Pre-Alarm (LED warning before siren) ON/OFF — alarm_settings.preAlarmMode."""

    _field = "preAlarmMode"
    _ldi_key = ldi_rest.SETTING_PRE_ALARM_ENABLE

    def __init__(
        self, coordinator: BoschCameraCoordinator, cam_id: str, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, cam_id, entry)
        self._attr_unique_id = f"bosch_shc_camera_{cam_id}_prealarm"
        self._attr_translation_key = "pre_alarm"
        self._attr_entity_category = EntityCategory.CONFIG


# ─────────────────────────────────────────────────────────────────────────────
class BoschImageRotation180Switch(_BoschSwitchBase, RestoreEntity):  # type: ignore[misc]
    """Switch: ON = display the camera image rotated 180° (ceiling mount).

    Indoor-only — outdoor cameras have a fixed mounting orientation. Bosch's
    Cloud API does not expose any image-rotation field; this switch is a
    pure client-side display flag with three effects:

      1. `camera.async_camera_image()` rotates the snapshot JPEG via PIL
         before serving it (so push notifications, NAS clips, the dashboard
         snapshot, and any other consumer of /api/camera_proxy/ see the
         right-way-up image).
      2. The Lovelace card applies `transform: rotate(180deg)` to its
         <video> element only — the <img> already comes pre-rotated from
         (1), so rotating it again in CSS would cancel out and leave the
         dashboard snapshot looking upside-down.
      3. For PTZ cameras (Gen1 360), `BoschPanNumber` inverts the sign of
         the pan value so "right" on the slider stays "right" on screen
         even when the camera is upside-down.

    State persists across restarts via RestoreEntity. Default: OFF.
    """

    def __init__(
        self, coordinator: BoschCameraCoordinator, cam_id: str, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, cam_id, entry)
        self._attr_unique_id = f"bosch_shc_camera_{cam_id}image_rotation_180"
        self._attr_translation_key = "image_rotation_180"
        self._attr_entity_category = EntityCategory.CONFIG

    @property
    def is_on(self) -> bool:
        return bool(self.coordinator.image_rotation_180.get(self._cam_id, False))

    @property
    def available(self) -> bool:
        # Always available — pure client-side flag, no API dependency
        return self.coordinator.last_update_success  # type: ignore[no-any-return]

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None and last.state == "on":
            self.coordinator.image_rotation_180[self._cam_id] = True
            _LOGGER.debug(
                "image_rotation_180: restored ON for %s from previous state",
                self._cam_id[:8],
            )

    async def async_turn_on(self, **kwargs: Any) -> None:
        self.coordinator.image_rotation_180[self._cam_id] = True
        self.async_write_ha_state()
        # Notify pan number entity to refresh display value (sign flips).
        self.coordinator.async_update_listeners()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self.coordinator.image_rotation_180[self._cam_id] = False
        self.async_write_ha_state()
        self.coordinator.async_update_listeners()


# ─────────────────────────────────────────────────────────────────────────────
class BoschPanicAlarmSwitch(_BoschSwitchBase):
    """Switch: trigger the integrated 75 dB siren (Gen2 only).

    PUT /v11/video_inputs/{id}/panic_alarm  body {"status": "ON" | "OFF"} → 204.
    Confirmed via mitmproxy capture of the iOS app.

    Unlike the Gen1 acoustic_alarm endpoint (auto-stops after a hardware-defined
    duration), panic_alarm is a stateful ON/OFF switch — the siren keeps blaring
    until {"status":"OFF"} is sent or the user disarms via the app.

    State is local-only: the cloud does not expose a "panic active" GET endpoint,
    so we track the last-sent state in `coordinator.panic_alarm_cache`. After a
    restart the switch defaults to OFF (siren has timed out / been silenced).

    Disabled by default — too loud to be in a casual dashboard. User enables via
    Settings → Entities when wiring an "alarm" automation.
    """

    _attr_entity_registry_enabled_default = False

    def __init__(
        self, coordinator: BoschCameraCoordinator, cam_id: str, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, cam_id, entry)
        self._attr_unique_id = f"bosch_shc_camera_{cam_id}_panic_alarm"
        self._attr_translation_key = "panic_alarm"
        self._attr_entity_category = EntityCategory.CONFIG

    @property
    def is_on(self) -> bool:
        cache = getattr(self.coordinator, "panic_alarm_cache", {})
        return bool(cache.get(self._cam_id, False))

    @property
    def available(self) -> bool:
        return (  # type: ignore[no-any-return]  # value is correct at runtime; HA/external source is Any-typed
            self.coordinator.last_update_success
            and self.coordinator.is_camera_online(self._cam_id)
        )

    async def _set(self, enabled: bool) -> None:
        await self._require_admin()
        if not hasattr(self.coordinator, "panic_alarm_cache"):
            self.coordinator.panic_alarm_cache = {}  # lazy init for older coordinators
        # Privacy mode blocks /panic_alarm with HTTP 443 — warn the user explicitly
        # rather than letting the PUT fail silently and HA's verify-timeout fire.
        if enabled and await _warn_if_privacy_on(self, "Trigger Siren"):
            return
        success = await self.coordinator.async_put_camera(
            self._cam_id, "panic_alarm", {"status": "ON" if enabled else "OFF"}
        )
        if success:
            self.coordinator.panic_alarm_cache[self._cam_id] = enabled
            _LOGGER.info(
                "Panic alarm %s for %s",
                "TRIGGERED" if enabled else "stopped",
                self._cam_title,
            )
        else:
            _LOGGER.warning(
                "Panic alarm %s for %s — PUT /panic_alarm returned non-success",
                "trigger" if enabled else "stop",
                self._cam_title,
            )
        self.async_write_ha_state()
        if not success:
            raise_write_failed("Panic alarm", self._cam_title)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set(False)


# ─────────────────────────────────────────────────────────────────────────────
class BoschNvrRecordingSwitch(_BoschSwitchBase, RestoreEntity):  # type: ignore[misc]
    """Switch: ON = continuously record this camera's LOCAL stream to disk.

    Phase 1 MVP of the Mini-NVR feature (see `docs/mini-nvr-concept.md`).

    The switch reflects USER INTENT (the persisted state). Whether ffmpeg is
    actually writing files at any given moment also depends on the LAN-only
    gate — when the camera is on the cloud relay or OFFLINE, the switch is
    `available=False` (yellow/grey in the UI) so the user knows recording is
    paused. This is preferred over silently no-op'ing per concept §2.

    LAN-only is a hard line: if the live session falls back to REMOTE the
    recorder stops cleanly. It restarts automatically when the camera is back
    on LOCAL — user does not have to toggle the switch.

    State persists across HA restarts via `RestoreEntity` (mirror of
    `BoschImageRotation180Switch`).
    """

    def __init__(
        self, coordinator: BoschCameraCoordinator, cam_id: str, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, cam_id, entry)
        self._attr_unique_id = f"bosch_shc_nvr_recording_{cam_id.lower()}"
        self._attr_translation_key = "nvr_recording"
        self._attr_entity_category = EntityCategory.CONFIG
        # Opt-in feature — hide from "default-enabled" entity list. User adds
        # the entity manually from the device page if they want it on a card.
        self._attr_entity_registry_enabled_default = False

    @property
    def is_on(self) -> bool:
        """User intent — True after `async_turn_on`, False after `async_turn_off`.

        Survives HA restarts via RestoreEntity (see `async_added_to_hass`).
        """
        return bool(self.coordinator.nvr_user_intent.get(self._cam_id, False))

    @property
    def available(self) -> bool:
        """Available only when LAN recording is actually possible.

        Guard rail: surfaces "yellow/grey" in the UI when the camera is on the
        cloud relay or OFFLINE so the user can see at a glance that recording
        is paused (concept §2 — visible state beats silent no-op).
        """
        if not ldi_serviceable(self.coordinator, self._cam_id) and not (
            self.coordinator.last_update_success
            and self.coordinator.is_camera_online(self._cam_id)
        ):
            return False
        live = self.coordinator.live_connections.get(self._cam_id, {})
        return live.get("_connection_type") == "LOCAL"  # type: ignore[no-any-return]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Diagnostic visibility: surface ffmpeg state + last error."""
        proc = self.coordinator.nvr_processes.get(self._cam_id)
        live = self.coordinator.live_connections.get(self._cam_id, {})
        return {
            "ffmpeg_running": proc is not None and proc.returncode is None,
            "connection_type": live.get("_connection_type", "(none)"),
            "last_error": self.coordinator.nvr_error_state.get(self._cam_id, ""),
            "base_path": (
                self.coordinator.options.get("nvr_base_path") or "/config/bosch_nvr"
            ),
            "retention_days": int(
                self.coordinator.options.get("nvr_retention_days", 3)
            ),
        }

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        # The persisted Store (loaded in __init__.py before platforms are
        # set up) is the source of truth — it survives a restart even when
        # this switch itself was `unavailable` at shutdown, unlike
        # RestoreEntity's own last-rendered-state snapshot (GitHub #71).
        # RestoreEntity is only consulted as a fallback for installs
        # upgrading from before this fix, where the Store has nothing yet.
        if self.coordinator.nvr_user_intent.get(self._cam_id, False) or (
            last is not None and last.state == "on"
        ):
            self.coordinator.nvr_user_intent[self._cam_id] = True
            _LOGGER.debug(
                "NVR: restored ON for %s (persisted intent or previous state)",
                self._cam_id[:8],
            )
            # Persist immediately — bug-hunt finding on the #71 fix itself:
            # without this, an install upgrading from before this fix (Store
            # empty, RestoreEntity says "on") only ever reaches the Store via
            # `start_recorder` below, which only runs when a LOCAL session is
            # ALREADY up at platform-setup time — essentially never. Left
            # unpersisted, a second restart while the switch is `unavailable`
            # (no LOCAL session yet) would lose the intent again, unchanged
            # from the original bug. The later LOCAL-stream-up hook in
            # `try_live_connection` starts the recorder via the module-level
            # `nvr_recorder.start_recorder`, not this coordinator wrapper, so
            # it would not have persisted it either.
            self.hass.async_create_task(
                self.coordinator._save_nvr_user_intent(),
                name=f"bosch_nvr_persist_restored_intent_{self._cam_id[:8]}",
            )
            # If the LAN session is already up at this point, kick off the
            # recorder immediately. Otherwise the LOCAL-stream-up hook in
            # try_live_connection will start it as soon as a session opens.
            if (
                self.coordinator.last_update_success
                and self.coordinator.is_camera_online(self._cam_id)
                and self.coordinator.live_connections.get(self._cam_id, {}).get(
                    "_connection_type"
                )
                == "LOCAL"
            ):
                self.hass.async_create_task(
                    self.coordinator.start_recorder(
                        self._cam_id, reason="switch restored ON (async_added_to_hass)"
                    ),
                    name=f"bosch_nvr_resume_{self._cam_id[:8]}",
                )

    async def async_turn_on(self, **kwargs: Any) -> None:
        _LOGGER.info("NVR ON for %s", self._cam_title)
        self.coordinator.nvr_user_intent[self._cam_id] = True
        await self.coordinator.start_recorder(self._cam_id, reason="switch turned on")
        self.async_write_ha_state()
        # Clear the "NVR enabled but not recording" Repairs issue promptly
        # instead of waiting up to one scan_interval (GitHub #70 bug-hunt).
        self.hass.async_create_task(self.coordinator.async_request_refresh())

    async def async_turn_off(self, **kwargs: Any) -> None:
        _LOGGER.info("NVR OFF for %s", self._cam_title)
        self.coordinator.nvr_user_intent[self._cam_id] = False
        await self.coordinator.stop_recorder(self._cam_id, reason="switch turned off")
        self.async_write_ha_state()


# ─────────────────────────────────────────────────────────────────────────────
class BoschNvrEventClipSwitch(_BoschSwitchBase, RestoreEntity):  # type: ignore[misc]
    """Switch: ON (default) = assemble+ship a native clip on FCM motion/person
    events while this camera is in ``event_buffered`` Mini-NVR mode.

    Opt-out for installs that orchestrate their own clip-saving externally
    (e.g. HA automations driving a fork's own service) and don't want a
    second, native clip produced on top of theirs on every event. Turning
    this OFF only skips `recorder.assemble_and_ship_motion_clip` — the underlying
    pre-roll/post-roll ring buffer keeps running unaffected, since other
    consumers (this switch's whole reason to exist) still need it.

    Always available — unlike `BoschNvrRecordingSwitch` this does not gate
    on the LAN-only recorder path; it purely toggles the FCM-event
    dispatch, which is itself LAN-gated further downstream.

    State persists across HA restarts via RestoreEntity, default ON if no
    previous state (backward compatible with every install predating this
    entity).
    """

    def __init__(
        self, coordinator: BoschCameraCoordinator, cam_id: str, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, cam_id, entry)
        self._attr_unique_id = f"bosch_shc_nvr_event_clip_{cam_id.lower()}"
        self._attr_translation_key = "nvr_event_clip"
        self._attr_entity_category = EntityCategory.CONFIG
        # Opt-in visibility — hide from "default-enabled" entity list, same
        # as BoschNvrRecordingSwitch; most installs never need to touch this.
        self._attr_entity_registry_enabled_default = False

    @property
    def is_on(self) -> bool:
        return bool(self.coordinator.get_nvr_event_clip_enabled(self._cam_id))

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        # Only act on an explicit on/off — NOT "unavailable"/"unknown" (HA
        # persists those to the restore cache if the coordinator's last
        # update failed at shutdown). This entity defaults to enabled, so
        # blindly writing `last.state == "on"` for a non-on state would
        # silently disable a feature the user never turned off — the
        # inverse of the gotcha already solved on BoschNvrRecordingSwitch,
        # whose default is off.
        if last is not None and last.state in ("on", "off"):
            self.coordinator.set_nvr_event_clip_enabled(
                self._cam_id, last.state == "on"
            )

    async def async_turn_on(self, **kwargs: Any) -> None:
        _LOGGER.info("NVR event clip ON for %s", self._cam_title)
        self.coordinator.set_nvr_event_clip_enabled(self._cam_id, True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        _LOGGER.info("NVR event clip OFF for %s", self._cam_title)
        self.coordinator.set_nvr_event_clip_enabled(self._cam_id, False)
        self.async_write_ha_state()


# ─────────────────────────────────────────────────────────────────────────────
class BoschExternalStreamSwitch(_BoschSwitchBase, RestoreEntity):  # type: ignore[misc]
    """Switch: ON = publish stream_url + stream_url_sub sensors for this camera.

    Per-camera opt-in for users who want to paste the LOCAL TLS-proxy RTSP URL
    into an external recorder (Frigate, BlueIris, …). Default OFF to avoid
    entity-spam on installs that only use HA's native streaming.

    When ON, the integration publishes two sensor entities for this camera:
      - sensor.bosch_<name>_stream_url     — main quality (inst=1)
      - sensor.bosch_<name>_stream_url_sub — sub-stream (inst=2), same Bosch
        session, no extra cloud-API quota cost (RTSP is pull-based; quota is
        only consumed when an external client actually connects).

    Both URLs carry Digest credentials inline (the HA TLS proxy is a pure
    TCP-TLS tunnel — FFmpeg / Frigate / BlueIris handle Digest auth
    themselves). For credential-free URLs, a follow-up release will port the
    ioBroker v0.5.3 RTSP-aware Digest-injection proxy.

    State persists across HA restarts via RestoreEntity. No API call —
    purely a client-side flag governing sensor population.
    """

    _attr_entity_registry_enabled_default = False

    def __init__(
        self, coordinator: BoschCameraCoordinator, cam_id: str, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, cam_id, entry)
        self._attr_unique_id = f"bosch_shc_camera_{cam_id}_external_stream"
        self._attr_translation_key = "external_stream"
        self._attr_entity_category = EntityCategory.CONFIG

    @property
    def is_on(self) -> bool:
        return bool(self.coordinator.external_stream_enabled.get(self._cam_id, False))

    @property
    def available(self) -> bool:
        return bool(self.coordinator.last_update_success) or ldi_serviceable(
            self.coordinator, self._cam_id
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None and last.state == "on":
            self.coordinator.external_stream_enabled[self._cam_id] = True
            _LOGGER.debug(
                "external_stream: restored ON for %s from previous state",
                self._cam_id[:8],
            )

    async def async_turn_on(self, **kwargs: Any) -> None:
        self.coordinator.external_stream_enabled[self._cam_id] = True
        self.async_write_ha_state()
        # Notify the two URL sensors so they recompute state immediately.
        self.coordinator.async_update_listeners()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self.coordinator.external_stream_enabled[self._cam_id] = False
        self.async_write_ha_state()
        self.coordinator.async_update_listeners()


class _BoschFrigateEndpointSwitch(_BoschSwitchBase, RestoreEntity):  # type: ignore[misc]
    """Base for the per-camera Frigate persistent-endpoint High/Low switches.

    ON = publish the credential-free always-on RTSP URL sensor for this quality
    and (re)start the per-camera front-door. The front-door binds a stable port
    and opens the Bosch LOCAL session lazily when a recorder first connects;
    credentials are injected by the proxy so the URL stays password-free.

    Gated by the global ``frigate_endpoints_enabled`` option — toggling a switch
    while the feature is off records the intent (restored later) but starts
    nothing. State persists across restarts via RestoreEntity.
    """

    _attr_entity_registry_enabled_default = False
    _attr_entity_category = EntityCategory.CONFIG
    # Subclasses set: _quality ("high"/"low"), _state_map attr name, translation key.
    _quality: str = ""

    def _store(self) -> dict[str, bool]:
        store: dict[str, bool] = (
            self.coordinator.frigate_high_enabled
            if self._quality == "high"
            else self.coordinator.frigate_low_enabled
        )
        return store

    @property
    def is_on(self) -> bool:
        return bool(self._store().get(self._cam_id, False))

    @property
    def available(self) -> bool:
        # Always available — this is a CONFIG entity representing user intent
        # (expose this camera to Frigate), not a status that depends on the
        # camera being reachable. Tying available to last_update_success caused
        # the switch to be saved as "unavailable" when the camera went offline;
        # RestoreEntity would then restore with state="unavailable" rather than
        # "on"/"off", and the Frigate URL sensor would stay "Unknown" permanently
        # after a restart (HA#37).
        return True

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None and last.state == "on":
            self._store()[self._cam_id] = True
            # Restore the front-door if the global feature is enabled.
            await self.coordinator.async_sync_frigate_endpoint(self._cam_id)

    async def async_turn_on(self, **kwargs: Any) -> None:
        self._store()[self._cam_id] = True
        await self.coordinator.async_sync_frigate_endpoint(self._cam_id)
        self.async_write_ha_state()
        self.coordinator.async_update_listeners()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._store()[self._cam_id] = False
        await self.coordinator.async_sync_frigate_endpoint(self._cam_id)
        self.async_write_ha_state()
        self.coordinator.async_update_listeners()


class BoschFrigateHighSwitch(_BoschFrigateEndpointSwitch):
    """Frigate persistent endpoint — High quality (inst=1, main encoder)."""

    _quality = "high"

    def __init__(
        self, coordinator: BoschCameraCoordinator, cam_id: str, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, cam_id, entry)
        self._attr_unique_id = f"bosch_shc_camera_{cam_id}_frigate_high"
        self._attr_translation_key = "frigate_high"


class BoschFrigateLowSwitch(_BoschFrigateEndpointSwitch):
    """Frigate persistent endpoint — Low quality (inst=2, sub-stream)."""

    _quality = "low"

    def __init__(
        self, coordinator: BoschCameraCoordinator, cam_id: str, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, cam_id, entry)
        self._attr_unique_id = f"bosch_shc_camera_{cam_id}_frigate_low"
        self._attr_translation_key = "frigate_low"


# ─────────────────────────────────────────────────────────────────────────────
class BoschAiAnalysisSwitch(_BoschSwitchBase, RestoreEntity):  # type: ignore[misc]
    """Switch: ON (default) = this camera participates in AI Camera Analysis
    (motion-triggered structured suspicion scoring, `ai_analysis.py`) while
    the global master toggle (options-flow `ai_analysis_enabled`) is on.

    Per-camera OPT-OUT, not opt-in — matches `BoschNvrEventClipSwitch`'s
    documented default-on convention: the entity is always registered (not
    gated on the global master option) so a camera can be pre-configured
    OFF before the master switch is ever turned on, without a chicken/egg
    "the switch doesn't exist yet" problem.

    Purely local/in-memory state (`coordinator.ai_analysis_camera_enabled`,
    see `ai_analysis.per_camera_analysis_enabled`) — no cloud/camera API
    call, so this switch is always available.
    """

    def __init__(
        self, coordinator: BoschCameraCoordinator, cam_id: str, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, cam_id, entry)
        self._attr_unique_id = f"bosch_shc_camera_{cam_id}_ai_analysis"
        self._attr_translation_key = "ai_analysis"
        self._attr_entity_category = EntityCategory.CONFIG

    @property
    def available(self) -> bool:
        # Purely local state — never gated on camera online/offline, matching
        # the reasoning already used for the cloud-only switches above.
        return bool(self.coordinator.last_update_success)

    @property
    def is_on(self) -> bool:
        return bool(self.coordinator.ai_analysis_camera_enabled.get(self._cam_id, True))

    async def async_added_to_hass(self) -> None:
        """Restore the last on/off state after HA restart.

        Only acts on an explicit "on"/"off" — NOT "unavailable"/"unknown"
        (same gotcha `BoschNvrEventClipSwitch` documents: this entity
        defaults to enabled, so blindly restoring a non-on/off state would
        silently disable analysis for a camera the user never turned off).
        """
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None and last.state in ("on", "off"):
            self.coordinator.ai_analysis_camera_enabled[self._cam_id] = (
                last.state == "on"
            )

    async def async_turn_on(self, **kwargs: Any) -> None:
        self.coordinator.ai_analysis_camera_enabled[self._cam_id] = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self.coordinator.ai_analysis_camera_enabled[self._cam_id] = False
        self.async_write_ha_state()
