"""SHC local API and Cloud API setter functions for Bosch Smart Home cameras.

Extracted from the coordinator class to keep __init__.py focused on
polling / data merging. Every function below receives the coordinator
instance as its first argument instead of using `self`. `SHCCoordinatorMixin`
at the end of this file is the exception — it's mixed into
BoschCameraCoordinator (see __init__.py's class declaration) and its methods
DO use `self`, but each one is just a one-line delegator back to the
free function of the same purpose above (same pattern as FCMCoordinatorMixin
in fcm.py / FrigateCoordinatorMixin in frigate_endpoint.py).

Public API (cloud setters — used by switch / number entities):
  async_cloud_set_privacy_mode(coordinator, cam_id, enabled)
  async_cloud_set_camera_light(coordinator, cam_id, on)
  async_cloud_set_light_component(coordinator, cam_id, component, value)
  async_cloud_set_notifications(coordinator, cam_id, enabled)
  async_cloud_set_pan(coordinator, cam_id, position)

SHC-only setters (used as fallback by the cloud setters above):
  async_shc_set_camera_light(coordinator, cam_id, on)
  async_shc_set_privacy_mode(coordinator, cam_id, enabled)

Low-level helpers:
  shc_configured(coordinator) -> bool
  shc_ready(coordinator) -> bool
  async_shc_request(coordinator, method, path, body) -> dict | list | None
  async_update_shc_states(coordinator, data) -> None
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import ssl
import threading
import time
from typing import TYPE_CHECKING, Any

import aiohttp
from bosch_shc_camera_client.cloud import (
    cloud_put_json,
    cloud_set_camera_light,
    cloud_set_notifications,
    cloud_set_pan,
    cloud_set_privacy_mode,
)
from bosch_shc_camera_client.settings import get_setting_raw
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .cloud_ssl import async_get_bosch_cloud_session

if TYPE_CHECKING:
    from . import BoschCameraCoordinator

_LOGGER = logging.getLogger(__name__)

CLOUD_API = "https://residential.cbs.boschsecurity.com"

# SSLContext is stateless after init — safe to cache and share across requests
_SHC_SSL_CONTEXTS: dict[tuple[str, str, str], ssl.SSLContext] = {}

SHC_PORT = 8444
_SHC_PIN_LOCK = threading.Lock()


def _shc_pin_path(shc_ip: str, cert_path: str) -> str:
    """Pinned SHC server certificate, one file per controller IP (next to the client cert)."""
    safe_ip = re.sub(r"[^0-9A-Za-z.-]", "_", shc_ip)
    return os.path.join(
        os.path.dirname(cert_path) or ".", f"shc_server_cert_{safe_ip}.pem"
    )


def _load_or_pin_shc_server_cert(shc_ip: str, cert_path: str) -> str:
    """Return the pinned SHC server certificate (PEM), pinning it on first use.

    The controller presents a per-device self-signed certificate, so there is no
    CA to validate against. Trust-on-first-use: the certificate seen on the first
    connection is stored and every later connection must present exactly it
    (CWE-295: a LAN attacker can no longer impersonate the controller afterwards).
    Delete the file to re-pin after the controller was reset. Blocking I/O.
    """
    pin_path = _shc_pin_path(shc_ip, cert_path)
    with _SHC_PIN_LOCK:
        try:
            with open(pin_path, encoding="ascii") as fh:
                pem = fh.read()
            if "BEGIN CERTIFICATE" in pem:
                return pem
        except FileNotFoundError:
            pass
        pem = ssl.get_server_certificate((shc_ip, SHC_PORT), timeout=10)
        # Never overwrite an existing pin (O_EXCL); a corrupt file must be deleted by hand.
        fd = os.open(pin_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as fh:
            fh.write(pem)
    _LOGGER.warning(
        "SHC server certificate pinned on first use (%s); delete this file to "
        "re-pin after a controller reset",
        pin_path,
    )
    return pem


def _get_shc_ssl_ctx(shc_ip: str, cert_path: str, key_path: str) -> ssl.SSLContext:
    """Mutual-TLS context that only trusts the pinned SHC server certificate.

    Blocking (file + first-use network I/O): call from an executor.
    """
    key = (shc_ip, cert_path, key_path)
    if key in _SHC_SSL_CONTEXTS and not os.path.exists(
        _shc_pin_path(shc_ip, cert_path)
    ):
        del _SHC_SSL_CONTEXTS[key]  # pin deleted by the user -> re-pin
    if key not in _SHC_SSL_CONTEXTS:
        pem = _load_or_pin_shc_server_cert(shc_ip, cert_path)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        # The pinned self-signed certificate is its own (only) trust anchor;
        # hostname check stays off because the SHC is addressed by LAN IP.
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_REQUIRED
        ctx.load_verify_locations(cadata=pem)
        ctx.load_cert_chain(cert_path, key_path)  # may raise; not cached on failure
        _SHC_SSL_CONTEXTS[key] = ctx
    return _SHC_SSL_CONTEXTS[key]


# ── SHC availability helpers ────────────────────────────────────────────────


def shc_configured(coordinator: BoschCameraCoordinator) -> bool:
    """True if SHC local API is fully configured (IP + certs)."""
    opts = coordinator.options
    return bool(
        opts.get("shc_ip", "").strip()
        and opts.get("shc_cert_path", "").strip()
        and opts.get("shc_key_path", "").strip()
    )


def shc_ready(coordinator: BoschCameraCoordinator) -> bool:
    """True if SHC is configured AND currently considered available.

    When SHC is offline (too many consecutive failures), returns False
    unless the retry interval has elapsed.
    """
    if not shc_configured(coordinator):
        return False
    if coordinator.shc_available:
        return True
    # SHC is offline -- check if retry interval has passed
    now = time.monotonic()
    if now - coordinator.shc_last_check >= coordinator.SHC_RETRY_INTERVAL:
        return True  # allow one retry
    return False


def _shc_mark_success(coordinator: BoschCameraCoordinator) -> None:
    """Mark SHC as healthy after a successful request."""
    if not coordinator.shc_available:
        _LOGGER.info("SHC local API is back online")
    coordinator.shc_available = True
    coordinator.shc_fail_count = 0


def _shc_mark_failure(coordinator: BoschCameraCoordinator) -> None:
    """Track a failed SHC request; mark offline after N consecutive failures."""
    coordinator.shc_fail_count += 1
    if (
        coordinator.shc_fail_count >= coordinator.SHC_MAX_FAILS
        and coordinator.shc_available
    ):
        coordinator.shc_available = False
        coordinator.shc_last_check = time.monotonic()
        _LOGGER.warning(
            "SHC local API marked offline after %d consecutive failures -- "
            "will retry in %ds. Falling back to cloud API.",
            coordinator.shc_fail_count,
            coordinator.SHC_RETRY_INTERVAL,
        )


# ── SHC low-level request ───────────────────────────────────────────────────


async def async_shc_request(
    coordinator: BoschCameraCoordinator,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
) -> dict[Any, Any] | list[Any] | None:
    """Make a request to the SHC local API using mutual TLS.

    Returns parsed JSON on success, None on failure.
    Requires shc_ip, shc_cert_path, shc_key_path in options.
    Tracks SHC health -- marks offline after repeated failures.
    """
    opts = coordinator.options
    shc_ip = opts.get("shc_ip", "").strip()
    cert_path = opts.get("shc_cert_path", "").strip()
    key_path = opts.get("shc_key_path", "").strip()
    if not shc_ip or not cert_path or not key_path:
        return None

    try:
        ctx = await coordinator.hass.async_add_executor_job(
            _get_shc_ssl_ctx, shc_ip, cert_path, key_path
        )
    except Exception as err:
        _LOGGER.warning("SHC TLS setup failed (check cert/key paths): %s", err)
        _SHC_SSL_CONTEXTS.pop((shc_ip, cert_path, key_path), None)
        _shc_mark_failure(coordinator)
        return None

    # Reuse the connector AND the ClientSession across calls — avoids both a
    # new TLS handshake per request and minting a fresh aiohttp.ClientSession
    # object on every single request. Both are rebuilt together whenever the
    # (cert_path, key_path) pair changes or either has been closed —
    # `connector_owner=False` on the session (kept from before this fix)
    # means the session's own close() never touches the connector, but the
    # session itself is now long-lived like the connector, not per-call.
    _connector_key = (shc_ip, cert_path, key_path)
    _cached_conn: aiohttp.TCPConnector | None = getattr(
        coordinator, "shc_connector", None
    )
    _cached_sess: aiohttp.ClientSession | None = getattr(
        coordinator, "shc_session", None
    )
    if (
        _cached_conn is None
        or _cached_conn.closed
        or getattr(coordinator, "shc_connector_key", None) != _connector_key
        or _cached_sess is None
        or _cached_sess.closed
    ):
        _cached_conn = aiohttp.TCPConnector(ssl=ctx)
        _cached_sess = aiohttp.ClientSession(
            connector=_cached_conn, connector_owner=False
        )
        coordinator.shc_connector = _cached_conn
        coordinator.shc_connector_key = _connector_key
        coordinator.shc_session = _cached_sess

    url = f"https://{shc_ip}:{SHC_PORT}/smarthome{path}"
    headers = {"api-version": "3.2", "Content-Type": "application/json"}
    try:
        async with asyncio.timeout(10):
            if method == "GET":
                async with _cached_sess.get(url, headers=headers) as r:
                    if r.status == 200:
                        _shc_mark_success(coordinator)
                        return await r.json()  # type: ignore[no-any-return]
                    _LOGGER.debug("SHC GET %s -> HTTP %d", path, r.status)
                    _shc_mark_failure(coordinator)
            elif method == "PUT":
                async with _cached_sess.put(url, json=body, headers=headers) as r:
                    _LOGGER.debug("SHC PUT %s -> HTTP %d", path, r.status)
                    if r.status in (200, 201, 204):
                        _shc_mark_success(coordinator)
                    else:
                        _shc_mark_failure(coordinator)
                    return {"status": r.status, "ok": r.status in (200, 201, 204)}
    except TimeoutError:
        _LOGGER.debug("SHC request timeout: %s %s", method, path)
        _shc_mark_failure(coordinator)
    except aiohttp.ClientError as err:
        _LOGGER.debug("SHC request error %s %s: %s", method, path, err)
        _shc_mark_failure(coordinator)
    except Exception as err:
        _LOGGER.debug("SHC unexpected error %s %s: %s", method, path, err)
        _shc_mark_failure(coordinator)
    return None


def _default_lighting_group() -> dict[str, Any]:
    """Full-shape default for one lighting/switch LED group.

    Must match every key `_get_current_state()` (light.py) and
    `_put_lighting_switch()`'s full-body PUT expect — a partial dict (e.g.
    brightness-only) would drop `color`/`whiteBalance` from the next PUT the
    light entities send, since the Bosch API requires all 3 groups in full.
    """
    return {"brightness": 0, "color": None, "whiteBalance": -1.0}


_ALL_LIGHTING_GROUPS = (
    "frontLightSettings",
    "topLedLightSettings",
    "bottomLedLightSettings",
)
_FRONT = "frontLightSettings"


def normalize_lighting_switch(body: dict[str, Any]) -> dict[str, Any]:
    """Replace a null/non-dict LED group with the full-shape default.

    The cloud can send ``"topLedLightSettings": null`` for a group the camera
    lacks; ``.get(key, {})`` then yields None and every reader that chains
    ``.get("brightness")`` (or ``**``-spreads it into a PUT body) crashes.
    """
    for key in _ALL_LIGHTING_GROUPS:
        if key in body and not isinstance(body[key], dict):
            body[key] = _default_lighting_group()
    return body


def get_lighting_lock(coordinator: Any, cam_id: str) -> asyncio.Lock:
    """Per-camera lock shared by every /lighting/switch read-modify-write.

    Same dict light.py's `_put_lighting_switch` uses, so the light entities,
    the switches and the number entities never interleave full-body PUTs.
    """
    locks = getattr(coordinator, "lighting_switch_locks", None)
    if locks is None:
        locks = {}
        coordinator.lighting_switch_locks = locks
    lock = locks.get(cam_id)
    if lock is None:
        lock = asyncio.Lock()
        locks[cam_id] = lock
    return lock


def remember_front_brightness(coordinator: Any, cam_id: str, brightness: Any) -> None:
    """Remember the last non-zero front-light brightness (0-100)."""
    if (
        isinstance(brightness, (int, float))
        and math.isfinite(brightness)
        and brightness > 0
    ):
        store = getattr(coordinator, "last_front_brightness", None)
        if store is None:
            store = {}
            coordinator.last_front_brightness = store
        store[cam_id] = int(brightness)


def front_restore_brightness(coordinator: Any, cam_id: str) -> int:
    """Brightness to use when the front light comes on without one (0-100).

    Last remembered value, else the SHC-cache intensity, else 100.
    """
    saved = getattr(coordinator, "last_front_brightness", {}).get(cam_id)
    if isinstance(saved, (int, float)) and saved > 0:
        return int(saved)
    intensity = coordinator.shc_state_cache.get(cam_id, {}).get("front_light_intensity")
    if (
        isinstance(intensity, (int, float))
        and math.isfinite(intensity)
        and intensity > 0
    ):
        return round(intensity * 100) if intensity <= 1.0 else int(intensity)
    return 100


def set_pending_front_white_balance(coordinator: Any, cam_id: str, wb: float) -> None:
    """Hold a front-light whiteBalance picked while the light is off.

    The camera ignores whiteBalance in a /lighting/switch PUT whose front
    brightness is 0 (verified live on an Eyes Outdoor II: the value snaps
    back on the next poll), so it is applied by the next front-ON write.
    """
    store = getattr(coordinator, "pending_front_white_balance", None)
    if store is None:
        store = {}
        coordinator.pending_front_white_balance = store
    store[cam_id] = wb


def get_pending_front_white_balance(coordinator: Any, cam_id: str) -> float | None:
    """Pending whiteBalance, or None.

    Dropped as soon as the camera reports the front light on (e.g. switched
    on from the Bosch app or a schedule): it would otherwise shadow the real
    value and overwrite the app's choice on the next HA write.
    """
    value = getattr(coordinator, "pending_front_white_balance", {}).get(cam_id)
    if not isinstance(value, (int, float)):
        return None
    front = coordinator.lighting_switch_cache.get(cam_id, {}).get(_FRONT) or {}
    if (front.get("brightness") or 0) > 0:
        clear_pending_front_white_balance(coordinator, cam_id)
        return None
    return float(value)


def clear_pending_front_white_balance(coordinator: Any, cam_id: str) -> None:
    store = getattr(coordinator, "pending_front_white_balance", None)
    if store:
        store.pop(cam_id, None)


async def _zero_lighting_switch_cache_gen2(
    coordinator: BoschCameraCoordinator,
    cam_id: str,
    groups: tuple[str, ...] = _ALL_LIGHTING_GROUPS,
) -> None:
    """Zero the given LED-group brightnesses in lighting_switch_cache on a
    Gen2 light-off (all 3 groups by default; pass a narrower tuple for a
    single-component setter like the front-light-only switch).

    The `camera_light`/`front_light`/`wallwasher` switches' OFF writes only
    hit the simple `/lighting/switch/{front,topdown}` enable toggles — they
    never touch `lighting_switch_cache`, which is the SEPARATE cache
    light.py's Front/Top/Bottom Light entities read via
    `_load_state_from_cache()`. Without this, those entities keep showing
    their last-known ON brightness until the next coordinator poll refreshes
    `lighting_switch_cache`, appearing "frozen" (GitHub #66). Only safe to
    zero on OFF: on ON we don't know the camera's restored per-group
    brightness split, so that direction is left to the next poll rather than
    guessed.

    Runs under the same per-camera `lighting_switch_locks` lock light.py's
    `_put_lighting_switch` uses — without it, a light entity's own in-flight
    read-modify-write PUT (built from a pre-zero cache snapshot) could merge
    stale non-zero brightness back in right after this zeroes it.
    """
    if not _is_gen2(coordinator, cam_id):
        return
    async with get_lighting_lock(coordinator, cam_id):
        _zero_lighting_cache_unlocked(coordinator, cam_id, groups)


def _zero_lighting_cache_unlocked(
    coordinator: BoschCameraCoordinator, cam_id: str, groups: tuple[str, ...]
) -> None:
    """Zero the given group brightnesses; caller holds the lighting lock."""
    lsc_entry = coordinator.lighting_switch_cache.setdefault(cam_id, {})
    for key in groups:
        group = lsc_entry.get(key)
        if not isinstance(group, dict):
            group = _default_lighting_group()
            lsc_entry[key] = group
        if key == _FRONT:
            # Keep it so a later front-ON can restore it (see
            # _restore_front_brightness_unlocked).
            remember_front_brightness(coordinator, cam_id, group.get("brightness"))
        group["brightness"] = 0


def _full_lighting_body(lsc_entry: dict[str, Any]) -> dict[str, Any]:
    """Full 3-group /lighting/switch body from a cache entry (API requirement)."""
    body: dict[str, Any] = {}
    for key in _ALL_LIGHTING_GROUPS:
        group = lsc_entry.get(key)
        body[key] = (
            {**_default_lighting_group(), **group}
            if isinstance(group, dict)
            else _default_lighting_group()
        )
    return body


async def _restore_front_brightness_unlocked(
    coordinator: BoschCameraCoordinator,
    session: Any,
    token: str,
    cam_id: str,
    base_url: str,
) -> bool:
    """Before enabling the front light, make sure its brightness isn't 0.

    Caller holds the lighting lock.

    Returns False if the restore PUT failed (the caller then skips the
    enable, which would otherwise re-create the "switch on, brightness 0"
    state).

    `/lighting/switch/front {enabled: true}` only toggles the group; it never
    writes a brightness. If the cached front brightness is 0 (the light was
    turned off via a switch, which zeroes it), the front light entity shows
    OFF while the switch shows ON, and the next full-body /lighting/switch
    PUT from the white-balance number re-sends brightness 0 and turns the
    lamp off again (verified live). Mirrors the wallwasher branch, which
    already restores top/bottom brightness the same way.
    """
    lsc_entry = coordinator.lighting_switch_cache.setdefault(cam_id, {})
    body = _full_lighting_body(lsc_entry)
    front = body[_FRONT]
    pending_wb = get_pending_front_white_balance(coordinator, cam_id)
    if (front.get("brightness") or 0) > 0 and pending_wb is None:
        return True
    if not (front.get("brightness") or 0) > 0:
        front["brightness"] = front_restore_brightness(coordinator, cam_id)
    if pending_wb is not None:
        front["whiteBalance"] = pending_wb
        front["color"] = None
    elif front.get("whiteBalance") is None and not front.get("color"):
        front["whiteBalance"] = -1.0
    result = await cloud_put_json(session, token, base_url, body)
    if result.ok:
        lsc_entry[_FRONT] = front
        clear_pending_front_white_balance(coordinator, cam_id)
        return True
    _LOGGER.warning(
        "front-light brightness restore: lighting/switch HTTP %s for %s",
        result.status,
        cam_id[:8],
    )
    return False


# ── SHC state polling ────────────────────────────────────────────────────────


async def _update_one_camera_shc_state(
    coordinator: BoschCameraCoordinator,
    cam_id: str,
    cam: dict[str, Any],
    shc_devices: list[dict[str, Any]],
) -> None:
    """Fetch and cache SHC CameraLight + PrivacyMode state for a single camera."""
    title = str((cam.get("info") or {}).get("title") or "").lower().strip()

    if not title:
        return

    device_id = None
    for dev in shc_devices:
        if not isinstance(dev, dict):
            continue
        if str(dev.get("name") or "").lower().strip() == title:
            device_id = dev.get("id")
            break
    if not device_id:
        _LOGGER.debug("SHC: no device found matching camera title '%s'", title)
        return

    entry = coordinator.shc_state_cache.setdefault(
        cam_id,
        {
            "device_id": device_id,
            "camera_light": None,
            "privacy_mode": None,
        },
    )
    entry["device_id"] = device_id

    # Fetch CameraLight service state (SHC is authoritative)
    svc = await async_shc_request(
        coordinator, "GET", f"/devices/{device_id}/services/CameraLight"
    )
    # Gen2: the SHC CameraLight service is not the light-group state (cloud
    # lighting/switch brightness is, see slow_tier). Letting it write here
    # made the switch disagree with the Front/Top/Bottom lights (GitHub #80).
    if isinstance(svc, dict) and not _is_gen2(coordinator, cam_id):
        val = svc.get("state", {}).get("value", "")
        new_light = val.upper() == "ON"
        # Honor light_set_at write-lock — same race as privacy_mode.
        # Without this, a fresh user-toggle can be overwritten by a
        # stale SHC reading within the cloud's eventual-consistency
        # window.
        light_lock = coordinator.light_set_at.get(cam_id)
        ttl = getattr(coordinator, "WRITE_LOCK_SECS", 0)
        light_locked = light_lock is not None and (time.monotonic() - light_lock) < ttl
        old_light = entry.get("camera_light")
        if light_locked and old_light is not None and old_light != new_light:
            _LOGGER.debug(
                "camera_light write-lock active for %s — keeping cached "
                "%s, ignoring SHC value %s",
                cam_id[:8],
                old_light,
                new_light,
            )
        else:
            entry["camera_light"] = new_light

    # Fetch PrivacyMode service state (SHC is authoritative)
    svc = await async_shc_request(
        coordinator, "GET", f"/devices/{device_id}/services/PrivacyMode"
    )
    if isinstance(svc, dict):
        val = svc.get("state", {}).get("value", "")
        new_priv = val.upper() == "ENABLED"
        # Honor the privacy_set_at write-lock (same pattern that
        # __init__.py's cloud fetcher already respects). Without this
        # guard the SHC fetcher overwrites a fresh user-toggle within
        # the cloud's eventual-consistency window → first OFF-toggle
        # visibly reverts to ON until the next user click forces the
        # issue.
        lock_ts = coordinator.privacy_set_at.get(cam_id)
        ttl = getattr(coordinator, "WRITE_LOCK_SECS", 0)
        locked = lock_ts is not None and (time.monotonic() - lock_ts) < ttl
        old_priv = entry.get("privacy_mode")
        if locked and old_priv is not None and old_priv != new_priv:
            _LOGGER.debug(
                "privacy_mode write-lock active for %s — keeping cached "
                "value %s, ignoring SHC value %s (lock_age=%.1fs ttl=%.1fs)",
                cam_id[:8],
                old_priv,
                new_priv,
                time.monotonic() - lock_ts if lock_ts is not None else 0.0,
                ttl,
            )
        else:
            entry["privacy_mode"] = new_priv


async def async_update_shc_states(
    coordinator: BoschCameraCoordinator, data: dict[str, Any]
) -> None:
    """Fetch CameraLight and PrivacyMode states from SHC for each camera.

    SHC is the PRIMARY source for privacy + light state when configured.
    Values from SHC overwrite any cloud-sourced values from step 4.
    Matches SHC devices to cloud cameras by device name (title).
    Refreshes the SHC device list at most once per 60 seconds.
    """
    if not shc_configured(coordinator):
        return

    # Re-fetch device list at most once per 60 s
    now = time.monotonic()
    if now - coordinator.last_shc_fetch >= 60 or not coordinator.shc_devices_raw:
        devices = await async_shc_request(coordinator, "GET", "/devices")
        if isinstance(devices, list):
            coordinator.shc_devices_raw = devices
            coordinator.last_shc_fetch = now

    shc_devices = coordinator.shc_devices_raw
    if not shc_devices:
        return

    await asyncio.gather(
        *[
            _update_one_camera_shc_state(coordinator, cam_id, cam, shc_devices)
            for cam_id, cam in data.items()
        ]
    )


# ── SHC setters ──────────────────────────────────────────────────────────────


async def async_shc_set_camera_light(
    coordinator: BoschCameraCoordinator, cam_id: str, on: bool
) -> bool:
    """Turn the camera indicator LED on (True) or off (False) via SHC API."""
    device_id = coordinator.shc_state_cache.get(cam_id, {}).get("device_id")
    if not device_id:
        # Expected on cold start before the first SHC poll populates the cache;
        # the next coordinator tick fixes it → DEBUG, not WARNING.
        _LOGGER.debug("SHC: no device_id cached for %s -- cannot control light", cam_id)
        return False
    result = await async_shc_request(
        coordinator,
        "PUT",
        f"/devices/{device_id}/services/CameraLight/state",
        {"@type": "cameraLightState", "value": "ON" if on else "OFF"},
    )
    if (
        result
        and isinstance(result, dict)
        and result.get("ok", result.get("status", 0) in (200, 201, 204))
    ):
        # Mirror async_cloud_set_camera_light's 3-field write (GitHub #66).
        coordinator.shc_state_cache[cam_id]["camera_light"] = on
        coordinator.shc_state_cache[cam_id]["front_light"] = on
        coordinator.shc_state_cache[cam_id]["wallwasher"] = on
        coordinator.light_set_at[cam_id] = time.monotonic()
        if not on:
            await _zero_lighting_switch_cache_gen2(coordinator, cam_id)
        coordinator.async_update_listeners()
        # No forced refresh — optimistic cache + listeners above suffice; regular tick confirms. Avoids re-registering go2rtc / disrupting unrelated live streams.
        return True
    return False


async def async_shc_set_privacy_mode(
    coordinator: BoschCameraCoordinator, cam_id: str, enabled: bool
) -> bool:
    """Enable (True) or disable (False) privacy mode via SHC API (legacy fallback)."""
    device_id = coordinator.shc_state_cache.get(cam_id, {}).get("device_id")
    if not device_id:
        # Expected on cold start before the first SHC poll populates the cache;
        # the next coordinator tick fixes it → DEBUG, not WARNING.
        _LOGGER.debug(
            "SHC: no device_id cached for %s -- cannot set privacy mode", cam_id
        )
        return False
    result = await async_shc_request(
        coordinator,
        "PUT",
        f"/devices/{device_id}/services/PrivacyMode/state",
        {"@type": "privacyModeState", "value": "ENABLED" if enabled else "DISABLED"},
    )
    if (
        result
        and isinstance(result, dict)
        and result.get("ok", result.get("status", 0) in (200, 201, 204))
    ):
        coordinator.shc_state_cache[cam_id]["privacy_mode"] = enabled
        coordinator.privacy_set_at[cam_id] = time.monotonic()
        coordinator.async_update_listeners()
        # No forced refresh — see async_cloud_set_privacy_mode: a privacy
        # toggle must not re-register go2rtc streams and tear down
        # unrelated cameras' live sessions. Optimistic push above +
        # the regular tick are sufficient; privacy-OFF still snapshots below.
        if not enabled:
            _schedule_privacy_off_snapshot(coordinator, cam_id)
        return True
    return False


def _schedule_privacy_off_snapshot(
    coordinator: BoschCameraCoordinator, cam_id: str
) -> None:
    """Trigger a fresh snapshot after privacy mode was disabled.

    Delay depends on the camera's hardware:
    - **Outdoor cameras** (no physical shutter, instant-on): 0.5s — just enough
      for the cloud API to propagate the privacy-off state so /snap.jpg returns
      a fresh frame instead of the privacy placeholder.
    - **Indoor cameras** (physical motor-driven shutter + lens cover): 5.0s —
      Gen1 360 motor-drives the lens upward, Gen2 Indoor II tilts the head.
      Snap.jpg returns the privacy placeholder until the shutter fully opens
      AND the encoder produces a valid frame. User-observed: 4s occasionally
      returned a placeholder frame for Gen2 Indoor II that bytes-matched the
      next poll, stalling the card spinner on the old image; 5s covers the
      slowest observed shutter-open + encoder-ready cycle.
    """
    cam = coordinator.camera_entities.get(cam_id)
    if not cam:
        return
    hw = coordinator.hw_version.get(cam_id, "")
    hw_lower = hw.lower()
    is_indoor = (
        hw in ("INDOOR", "CAMERA_360", "HOME_Eyes_Indoor", "CAMERA_INDOOR_GEN2")
        or "indoor" in hw_lower
        or "360" in hw_lower
    )
    delay = 5.0 if is_indoor else 0.5
    _LOGGER.debug(
        "Privacy-OFF snapshot trigger for %s (hw=%s, delay=%.1fs)",
        cam_id[:8],
        hw,
        delay,
    )
    coordinator.hass.async_create_task(cam.async_trigger_image_refresh(delay=delay))


# ── Cloud API setters ────────────────────────────────────────────────────────


async def _notify_write_failed(
    coordinator: BoschCameraCoordinator,
    cam_id: str,
    feature_key: str,
    feature_label: str,
    desired_label: str,
) -> None:
    """Best-effort persistent_notification when every write path is exhausted.

    Fires unconditionally — not gated on `auth_outage_count` (that counter
    only tracks consecutive 5xx from the coordinator's own *polling* loop, so
    a one-off write-time failure while a user is toggling a switch never
    touches it). Without this, a total failure left zero user-visible
    feedback: the entity just silently reverted, looking like "the button
    does nothing".

    `notification_id` is deterministic per camera+feature, so repeated
    failures during a real outage overwrite the same entry instead of
    spamming.
    """
    try:
        await coordinator.hass.services.async_call(
            "persistent_notification",
            "create",
            {
                "title": f"Bosch Kamera — {feature_label}-Befehl nicht zugestellt",
                "message": (
                    f"{feature_label} {desired_label} für `{cam_id[:8]}…` konnte "
                    "nicht gesetzt werden: Bosch-Cloud nicht erreichbar und "
                    "lokaler Fallback fehlgeschlagen.\n\n"
                    "Sobald die Cloud wieder online ist, bitte erneut schalten."
                ),
                "notification_id": f"bosch_{feature_key}_queued_{cam_id[:8]}",
            },
        )
    except Exception:  # noqa: S110 # best-effort persistent_notification; HA service call non-critical after all write paths exhausted
        pass


async def async_cloud_set_privacy_mode(
    coordinator: BoschCameraCoordinator, cam_id: str, enabled: bool
) -> bool:
    """Enable (True) or disable (False) privacy mode.

    Strategy: Cloud API first (~150ms), SHC local API fallback (~1100ms).
    Cloud is 10x faster due to connection pooling; SHC requires fresh mTLS
    handshake per request on an embedded controller.
    SHC fallback ensures control when cloud is unreachable (offline mode).
    """
    # Skip cloud for known-offline cams: Bosch closes with HTTP 444 → log spam.
    # Also skip for a short window after a recent 444 (cloud session quota / a
    # freshly re-paired camera that is "online" for status but rejects writes) so
    # we go straight to the LAN/SHC fallback instead of re-hitting the cloud for
    # another 444. -inf = never (SENTINEL_RULE).
    _CLOUD_444_COOLDOWN = 120
    cloud_444_at = getattr(coordinator, "cloud_444_at", {})
    _recent_444 = (
        cloud_444_at.get(cam_id, float("-inf")) > time.monotonic() - _CLOUD_444_COOLDOWN
    )
    cam_offline = coordinator.cached_status.get(cam_id) == "OFFLINE" or _recent_444
    if cam_offline:
        _LOGGER.debug(
            "cloud_set_privacy_mode: cam %s offline/cloud-degraded — skipping "
            "cloud, trying fallbacks",
            cam_id,
        )

    # -- Cloud API (primary -- fast) -------------------------------------------
    token = coordinator.token
    if token and not cam_offline:
        session = await async_get_bosch_cloud_session(coordinator.hass)

        result = await cloud_set_privacy_mode(session, token, cam_id, enabled)
        if result.ok:
            # Stamp the write-lock BEFORE updating the cache so the
            # SHC background tick can never see a window where the
            # cache was changed but privacy_set_at is still unset
            # (the race that caused the first OFF-toggle to revert).
            coordinator.privacy_set_at[cam_id] = time.monotonic()
            coordinator.shc_state_cache.setdefault(cam_id, {})["privacy_mode"] = enabled
            coordinator.async_update_listeners()
            _LOGGER.debug(
                "cloud_set_privacy_mode: %s -> %s (HTTP %d)",
                cam_id,
                "ON" if enabled else "OFF",
                result.status,
            )
            # NO async_request_refresh() here. The cache + listeners
            # above already push the new privacy state to the UI
            # optimistically. A forced (un-throttled) coordinator
            # refresh re-touches go2rtc stream registration for ALL
            # active cameras, which makes go2rtc TEARDOWN + reconnect
            # an UNRELATED camera's live session (~1 s blip → "HLS
            # reload" overlay). The regular 60 s tick confirms the
            # state; privacy-OFF still triggers a lightweight snapshot
            # refresh below.
            if not enabled:
                _schedule_privacy_off_snapshot(coordinator, cam_id)
            return True

        if result.status == 401:
            # Token expired -- refresh and retry once
            _LOGGER.info("cloud_set_privacy_mode: 401 -- refreshing token and retrying")
            try:
                token = await coordinator.ensure_valid_token(token)
            except Exception:  # noqa: S110 # token refresh failed; fall through to local SHC path
                pass  # fall through to SHC
            else:
                retry_result = await cloud_set_privacy_mode(
                    session, token, cam_id, enabled
                )
                if retry_result.ok:
                    coordinator.privacy_set_at[cam_id] = time.monotonic()
                    coordinator.shc_state_cache.setdefault(cam_id, {})[
                        "privacy_mode"
                    ] = enabled
                    coordinator.async_update_listeners()
                    # See primary path above: no forced refresh —
                    # avoids tearing down unrelated cameras' live
                    # sessions.
                    if not enabled:
                        _schedule_privacy_off_snapshot(coordinator, cam_id)
                    return True

        if result.status == 444 and hasattr(coordinator, "cloud_444_at"):
            # Session quota / not-ready — remember so the next write
            # skips the cloud and uses the LAN/SHC fallback directly.
            coordinator.cloud_444_at[cam_id] = time.monotonic()
        if result.status is not None:
            _LOGGER.warning(
                "cloud_set_privacy_mode: HTTP %d for %s", result.status, cam_id
            )

    # -- Gen2 LOCAL RCP fallback (cloud outage) --------------------------------
    # When the Bosch cloud (auth server or API) is unreachable, Gen2 cameras
    # still answer authenticated RCP commands on their LAN IP via HTTPS+Digest.
    # Try this before SHC — LOCAL RCP works directly against the camera
    # without any Bosch infrastructure involved.
    #
    # Gate: confirmed Gen2 OR unknown (cold-start cloud-outage). Gen1 known →
    # skip (no rcp.xml endpoint). For unknown, the write either succeeds
    # (Gen2) or fails cleanly (Gen1) — same shape as if we'd known.
    _hw = coordinator.hw_version.get(cam_id)
    _gen2_or_unknown = _is_gen2(coordinator, cam_id) or _hw in (None, "", "CAMERA")
    if _gen2_or_unknown:
        creds = coordinator.local_creds_cache.get(cam_id)
        cam_host = (
            creds.get("host") if creds else coordinator.rcp_lan_ip_cache.get(cam_id)
        )
        # Pass cycling LOCAL Digest creds — `rcp.xml` runs HTTPS-only and
        # requires Digest auth on Gen2. Falls through to anonymous mode if
        # no creds are cached (will fail with HTTP 401, surfaced as False).
        local_user = creds.get("user") if creds else None
        local_pass = creds.get("password") if creds else None
        if cam_host:
            from bosch_shc_camera_client.rcp import rcp_local_write_privacy

            local_session = async_get_clientsession(coordinator.hass, verify_ssl=False)
            ok = await rcp_local_write_privacy(
                local_session,
                cam_host,
                enabled,
                user=local_user,
                password=local_pass,
            )
            if ok:
                _LOGGER.info(
                    "cloud_set_privacy_mode: cloud failed, Gen2 LOCAL RCP succeeded for %s",
                    cam_id,
                )
                _now = time.monotonic()
                coordinator.privacy_set_at[cam_id] = _now
                # Local RCP writes briefly tear down the camera's cloud TLS
                # session as Digest creds rotate. Record the timestamp so
                # `is_lan_reachable()` masks transient ping failures in the
                # ~30 s window after the write.
                if hasattr(coordinator, "local_write_at"):
                    coordinator.local_write_at[cam_id] = _now
                coordinator.shc_state_cache.setdefault(cam_id, {})["privacy_mode"] = (
                    enabled
                )
                coordinator.async_update_listeners()
                return True
            _LOGGER.debug(
                "cloud_set_privacy_mode: Gen2 LOCAL RCP fallback failed for %s — "
                "camera may not accept unauthenticated writes",
                cam_id,
            )

    # -- SHC local API fallback (offline mode) ---------------------------------
    if shc_ready(coordinator):
        _LOGGER.info(
            "cloud_set_privacy_mode: cloud failed, falling back to SHC for %s", cam_id
        )
        if await async_shc_set_privacy_mode(coordinator, cam_id, enabled):
            return True
        # SHC was reachable but its own write also failed (e.g. no cached
        # device_id yet, or a non-2xx from the local PUT) — fall through to
        # the notification tail instead of returning this False directly.
        # Returning early here would reproduce the exact "swallowed
        # failure" bug this function guards against, just for this one
        # sub-case.

    # -- All fallbacks exhausted — surface a persistent notification ----------
    await _notify_write_failed(
        coordinator, cam_id, "privacy", "Privacy-Mode", "ON" if enabled else "OFF"
    )
    return False


def _is_gen2(coordinator: BoschCameraCoordinator, cam_id: str) -> bool:
    """Check if a camera is Gen2 (uses different lighting endpoints)."""
    from .models import get_model_config

    hw = coordinator.hw_version.get(cam_id, "CAMERA")
    return get_model_config(hw).generation >= 2


# Seconds after a Gen2 light-ON write at which lighting/switch is re-read; the
# cloud needs a few seconds to reflect the write (see WRITE_LOCK_SECS).
_LIGHT_ON_CONFIRM_DELAYS = (4.0, 12.0)


async def _refresh_lighting_switch_after_on(
    coordinator: BoschCameraCoordinator, cam_id: str, write_stamp: float | None
) -> None:
    """Re-read lighting/switch after a Gen2 light-ON write (no full refresh).

    `write_stamp` is the `light_set_at` of that write. Any later light write
    (OFF, a light entity's PUT) moves it, which makes this confirmation stale:
    a still-positive cloud answer must not overwrite the newer optimistic cache.
    """
    started = time.monotonic()
    for delay in _LIGHT_ON_CONFIRM_DELAYS:
        # Absolute offsets from the write, not cumulative sleeps.
        await asyncio.sleep(max(0.0, delay - (time.monotonic() - started)))
        if coordinator.light_set_at.get(cam_id) != write_stamp:
            return
        try:
            session = await async_get_bosch_cloud_session(coordinator.hass)
            raw = await get_setting_raw(
                session,
                coordinator.token,
                cam_id,
                "lighting/switch",
                timeout=5,
                api_url=CLOUD_API,
            )
            data = raw.body if raw.status == 200 else None
        except (TimeoutError, aiohttp.ClientError, ValueError) as err:
            _LOGGER.debug("lighting/switch confirm for %s failed: %s", cam_id[:8], err)
            continue
        if not isinstance(data, dict):
            continue
        async with get_lighting_lock(coordinator, cam_id):
            # A light PUT that ran while we were fetching has moved the stamp.
            if coordinator.light_set_at.get(cam_id) != write_stamp:
                return
            coordinator.lighting_switch_cache[cam_id] = normalize_lighting_switch(data)
        coordinator.async_update_listeners()
        if any(
            (data.get(key) or {}).get("brightness", 0) > 0
            for key in _ALL_LIGHTING_GROUPS
        ):
            return


async def async_cloud_set_camera_light(
    coordinator: BoschCameraCoordinator, cam_id: str, on: bool
) -> bool:
    """Turn the camera light on (True) or off (False).

    Strategy: Cloud API first (~150ms), SHC local API fallback (~1100ms).
    Gen1: PUT /lighting_override with frontLightOn + wallwasherOn
    Gen2: PUT /lighting/switch/front + /lighting/switch/topdown with enabled
    """
    # -- Cloud API (primary -- fast) -------------------------------------------
    token = coordinator.token
    if token:
        session = await async_get_bosch_cloud_session(coordinator.hass)
        gen2 = _is_gen2(coordinator, cam_id)
        cache = coordinator.shc_state_cache.get(cam_id, {})
        last_intensity = cache.get("front_light_intensity") or 1.0

        light_result = await cloud_set_camera_light(
            session,
            token,
            cam_id,
            on,
            gen2=gen2,
            last_front_intensity=last_intensity,
        )
        if 401 in (light_result.status, getattr(light_result, "topdown_status", None)):
            new_token = await _renew_token_after_401(coordinator, token)
            if new_token:
                light_result = await cloud_set_camera_light(
                    session,
                    new_token,
                    cam_id,
                    on,
                    gen2=gen2,
                    last_front_intensity=last_intensity,
                )
        ok = light_result.ok
        if not ok:
            if gen2:
                _LOGGER.warning(
                    "cloud_set_camera_light (gen2): front=%s topdown=%s for %s",
                    light_result.status,
                    light_result.topdown_status,
                    cam_id,
                )
            else:
                _LOGGER.warning(
                    "cloud_set_camera_light: HTTP %s for %s",
                    light_result.status,
                    cam_id,
                )

        if ok:
            cache_entry = coordinator.shc_state_cache.setdefault(cam_id, {})
            cache_entry["camera_light"] = on
            cache_entry["front_light"] = on
            cache_entry["wallwasher"] = on
            coordinator.light_set_at[cam_id] = time.monotonic()
            if not on:
                await _zero_lighting_switch_cache_gen2(coordinator, cam_id)
            coordinator.async_update_listeners()
            _LOGGER.debug(
                "cloud_set_camera_light: %s -> %s (gen%d)",
                cam_id[:8],
                "ON" if on else "OFF",
                2 if gen2 else 1,
            )
            # No forced refresh — optimistic cache + listeners above suffice; regular tick confirms. Avoids re-registering go2rtc / disrupting unrelated live streams.
            if on and gen2:
                # The ON write never touches lighting_switch_cache, so the
                # Front/Upper/Lower light entities would stay off until the
                # next 60 s tick; one light-only fetch confirms them sooner.
                coordinator.spawn_tracked(
                    _refresh_lighting_switch_after_on(
                        coordinator, cam_id, coordinator.light_set_at.get(cam_id)
                    ),
                    name=f"lighting_switch_confirm_{cam_id[:8]}",
                )
            return True

    # -- SHC local API fallback (offline mode) ---------------------------------
    if shc_ready(coordinator):
        _LOGGER.info(
            "cloud_set_camera_light: cloud failed, falling back to SHC for %s", cam_id
        )
        if await async_shc_set_camera_light(coordinator, cam_id, on):
            return True
        # SHC was reachable but its own write also failed — fall through to
        # the notification tail (same pattern as async_cloud_set_privacy_mode).
    await _notify_write_failed(
        coordinator, cam_id, "light", "Kameralicht", "ON" if on else "OFF"
    )
    return False


async def async_cloud_set_light_component(
    coordinator: BoschCameraCoordinator, cam_id: str, component: str, value: Any
) -> bool:
    """Set individual light component.

    Gen2 cloud writes hold the per-camera lighting lock across every step
    (brightness PUT, enable PUT, cache update) so concurrent light writes
    cannot interleave and leave group state and cache contradicting.

    Gen1: PUT /v11/video_inputs/{id}/lighting_override
      component: "front" (bool), "wallwasher" (bool), or "intensity" (float 0.0-1.0).
    Gen2: PUT /v11/video_inputs/{id}/lighting/switch/front or /topdown
      component: "front" (bool), "wallwasher" (bool), or "intensity" (int 0-100).
    """
    if coordinator.token and _is_gen2(coordinator, cam_id):
        async with get_lighting_lock(coordinator, cam_id):
            return await _set_light_component_locked(
                coordinator, cam_id, component, value
            )
    return await _set_light_component_locked(coordinator, cam_id, component, value)


async def _set_light_component_locked(
    coordinator: BoschCameraCoordinator, cam_id: str, component: str, value: Any
) -> bool:
    """Body of `async_cloud_set_light_component`; Gen2 callers hold the lock."""
    token = coordinator.token
    # Session is only created when we have a token to use it with. The Gen2
    # LAN-RCP fallback at the end of this function works without a cloud
    # session, so we skip the (sometimes expensive) session+resolver setup
    # entirely when token is missing. Type guard before each cloud_put_json call.
    session = await async_get_bosch_cloud_session(coordinator.hass) if token else None
    cache = coordinator.shc_state_cache.get(cam_id, {})
    gen2 = _is_gen2(coordinator, cam_id)
    ok = False

    if gen2 and token:
        # Gen2: separate endpoints per light group
        base = f"{CLOUD_API}/v11/video_inputs/{cam_id}/lighting/switch"
        url: str | None
        if component == "front":
            url = f"{base}/front"
            body = {"enabled": value}
            if value:
                assert session is not None  # narrowed by `if gen2 and token`
                if not await _restore_front_brightness_unlocked(
                    coordinator, session, token, cam_id, base
                ):
                    url = None  # falls through to the LAN RCP fallback
        elif component == "wallwasher":
            # Wallwasher controls BOTH top + bottom LEDs.
            # Must sync brightness via /lighting/switch AND toggle via /topdown
            # to keep light entities and wallwasher switch in sync.
            assert session is not None  # narrowed by `if gen2 and token` above
            lsc = coordinator.lighting_switch_cache.get(cam_id, {})
            front_settings = lsc.get(
                "frontLightSettings",
                {"brightness": 0, "color": None, "whiteBalance": -1.0},
            )
            # Lazily-created attribute (annotation-only on the coordinator).
            if not hasattr(coordinator, "last_topdown_brightness"):
                coordinator.last_topdown_brightness = {}
            topdown_store = coordinator.last_topdown_brightness
            if value:
                # Turn ON: restore last brightness, then enable topdown
                saved = topdown_store.get(cam_id, {})
                top_bri = saved.get("top", 100)
                bot_bri = saved.get("bottom", 100)
                top_settings = {
                    **lsc.get(
                        "topLedLightSettings", {"color": None, "whiteBalance": -1.0}
                    ),
                    "brightness": top_bri,
                }
                bot_settings = {
                    **lsc.get(
                        "bottomLedLightSettings",
                        {"color": None, "whiteBalance": -1.0},
                    ),
                    "brightness": bot_bri,
                }
            else:
                # Turn OFF: save current brightness, then zero it
                cur_top = lsc.get("topLedLightSettings", {}).get("brightness", 0)
                cur_bot = lsc.get("bottomLedLightSettings", {}).get("brightness", 0)
                if cur_top > 0 or cur_bot > 0:
                    topdown_store[cam_id] = {
                        "top": cur_top or 100,
                        "bottom": cur_bot or 100,
                    }
                top_settings = {
                    **lsc.get(
                        "topLedLightSettings", {"color": None, "whiteBalance": -1.0}
                    ),
                    "brightness": 0,
                }
                bot_settings = {
                    **lsc.get(
                        "bottomLedLightSettings",
                        {"color": None, "whiteBalance": -1.0},
                    ),
                    "brightness": 0,
                }
            full_body = {
                "frontLightSettings": front_settings,
                "topLedLightSettings": top_settings,
                "bottomLedLightSettings": bot_settings,
            }
            # Step 1: Set brightness via /lighting/switch
            step1 = await cloud_put_json(session, token, base, full_body)
            if step1.ok:
                # Merge ONLY top/bottom so a front-light write that
                # landed meanwhile is not clobbered by this snapshot.
                src = step1.body if isinstance(step1.body, dict) else full_body
                cur = coordinator.lighting_switch_cache.setdefault(cam_id, {})
                for grp in ("topLedLightSettings", "bottomLedLightSettings"):
                    cur[grp] = src.get(grp, full_body[grp])
            else:
                _LOGGER.warning(
                    "cloud_set_light_component (gen2): lighting/switch HTTP %s for %s",
                    step1.status,
                    cam_id[:8],
                )
            if step1.ok:
                # Step 2: Toggle topdown switch
                url = f"{base}/topdown"
                body = {"enabled": value}
            else:
                # Brightness not written: toggling topdown alone would
                # report success with an unchanged camera.
                url = None
        elif component == "intensity":
            # Gen2 brightness is 0-100 (Gen1 is 0.0-1.0)
            brightness = (
                int(value * 100)
                if isinstance(value, float) and value <= 1.0
                else int(value)
            )
            # Front light ONLY. This used to write all three groups with the
            # same brightness and whiteBalance=-1.0, which switched the
            # top/bottom LEDs on and reset every group's color/white. The
            # API still needs the full 3-group body, so the other groups are
            # re-sent unchanged from the cache.
            assert session is not None  # narrowed by `if gen2 and token`
            lsc_entry = coordinator.lighting_switch_cache.setdefault(cam_id, {})
            full_body = _full_lighting_body(lsc_entry)
            front = full_body[_FRONT]
            pending_wb = get_pending_front_white_balance(coordinator, cam_id)
            front["brightness"] = brightness
            if pending_wb is not None and brightness > 0:
                front["whiteBalance"] = pending_wb
                front["color"] = None
            elif front.get("whiteBalance") is None and not front.get("color"):
                front["whiteBalance"] = -1.0
            step1 = await cloud_put_json(session, token, base, full_body)
            if step1.ok:
                lsc_entry[_FRONT] = front
                remember_front_brightness(coordinator, cam_id, brightness)
                if pending_wb is not None and brightness > 0:
                    clear_pending_front_white_balance(coordinator, cam_id)
            if step1.ok:
                # Step 2: enable/disable the front group to match, like the
                # light entity does after its own /lighting/switch PUT.
                url = f"{base}/front"
                body = {"enabled": brightness > 0}
            else:
                _LOGGER.warning(
                    "cloud_set_light_component (gen2): lighting/switch HTTP %s "
                    "for %s intensity",
                    step1.status,
                    cam_id[:8],
                )
                url = None
        else:
            return False
        if url is not None:
            assert session is not None  # narrowed by `if gen2 and token` above
            result = await cloud_put_json(session, token, url, body)
            ok = result.ok
            if not ok:
                _LOGGER.warning(
                    "cloud_set_light_component (gen2): HTTP %s for %s %s",
                    result.status,
                    cam_id[:8],
                    component,
                )
                if component == "intensity":
                    # The intensity itself was already written by step 1
                    # (url is only set when it succeeded); the /front enable
                    # is a follow-up. Keep the written state, log only.
                    ok = True
    elif not gen2 and token:
        # Gen1: single endpoint with combined body
        front = cache.get("front_light") or False
        wall = cache.get("wallwasher") or False
        intensity = cache.get("front_light_intensity") or 1.0

        if component == "front":
            front = value
        elif component == "wallwasher":
            wall = value
        elif component == "intensity":
            intensity = value

        # Bosch API constraint: the lighting_override
        # endpoint rejects frontLightIntensity if frontLightOn is False with HTTP 400
        # `frontIlluminatorIntensity must not be set if frontLightOn is false`. Omit
        # the intensity field when the front light is being turned off.
        body = {"frontLightOn": front, "wallwasherOn": wall}
        if front:
            body["frontLightIntensity"] = intensity
        url = f"{CLOUD_API}/v11/video_inputs/{cam_id}/lighting_override"
        assert session is not None  # narrowed by `elif not gen2 and token` above
        result = await cloud_put_json(session, token, url, body)
        ok = result.ok
        if ok:
            # Lets users line up what was sent with what the lights
            # physically did (GitHub #78); Gen1 does not pass through
            # async_put_camera, which logs the Gen2 writes.
            _LOGGER.debug(
                "cloud_set_light_component %s/lighting_override: HTTP %s, sent %s",
                cam_id,
                result.status,
                body,
            )
        if not ok:
            _LOGGER.warning(
                "cloud_set_light_component: HTTP %s for %s — body sent=%s, response=%s",
                result.status,
                cam_id,
                body,
                (result.text or "")[:200],
            )

    if ok:
        cache_entry = coordinator.shc_state_cache.setdefault(cam_id, {})
        if component == "front":
            cache_entry["front_light"] = value
        elif component == "wallwasher":
            cache_entry["wallwasher"] = value
        elif component == "intensity":
            cache_entry["front_light_intensity"] = value
            if gen2:
                cache_entry["front_light"] = bool(value)
        cache_entry["camera_light"] = cache_entry.get("front_light") or cache_entry.get(
            "wallwasher"
        )
        coordinator.light_set_at[cam_id] = time.monotonic()
        if component == "front" and not value:
            # The "front" toggle above only hit the plain enable/disable
            # endpoint — unlike the "wallwasher" branch, it never updates
            # lighting_switch_cache's brightness, so light.*_front_light
            # would show stale ON brightness until the next poll (GitHub
            # #66, same class as the camera_light switch's own gap).
            if gen2:
                _zero_lighting_cache_unlocked(coordinator, cam_id, (_FRONT,))
        coordinator.async_update_listeners()
        _LOGGER.debug(
            "cloud_set_light_component: %s %s=%s (gen%d)",
            cam_id[:8],
            component,
            value,
            2 if gen2 else 1,
        )
        # No forced refresh — optimistic cache + listeners above suffice; regular tick confirms. Avoids re-registering go2rtc / disrupting unrelated live streams.
        return True

    # -- Gen2 LOCAL RCP fallback for front-light (cloud outage) ---------------
    # Mirror of the privacy fallback. Only supports "front" + "intensity" —
    # wallwasher RGB needs per-LED colour + whiteBalance which is blocked by
    # the LAN RCP service-auth gate. Treat "Gen2 confirmed OR unknown" as
    # eligible so cold-start during a cloud outage isn't artificially blocked.
    _hw_light = coordinator.hw_version.get(cam_id)
    if (gen2 or _hw_light in (None, "", "CAMERA")) and component in (
        "front",
        "intensity",
    ):
        creds = coordinator.local_creds_cache.get(cam_id)
        cam_host = (
            creds.get("host") if creds else coordinator.rcp_lan_ip_cache.get(cam_id)
        )
        local_user = creds.get("user") if creds else None
        local_pass = creds.get("password") if creds else None
        if cam_host:
            from bosch_shc_camera_client.rcp import rcp_local_write_front_light

            if component == "front":
                # Boolean toggle: 0 = off, 100 = on (full brightness on restore)
                brightness = 100 if value else 0
            else:
                # intensity: int 0-100 or float 0.0-1.0
                brightness = (
                    int(value * 100)
                    if isinstance(value, float) and value <= 1.0
                    else int(value)
                )
            local_session = async_get_clientsession(coordinator.hass, verify_ssl=False)
            local_ok = await rcp_local_write_front_light(
                local_session,
                cam_host,
                brightness,
                user=local_user,
                password=local_pass,
            )
            if local_ok:
                _LOGGER.info(
                    "cloud_set_light_component: cloud failed, Gen2 LOCAL RCP succeeded for %s %s=%s",
                    cam_id[:8],
                    component,
                    value,
                )
                _now = time.monotonic()
                cache_entry = coordinator.shc_state_cache.setdefault(cam_id, {})
                if component == "front":
                    cache_entry["front_light"] = value
                else:
                    cache_entry["front_light_intensity"] = value
                cache_entry["camera_light"] = cache_entry.get(
                    "front_light"
                ) or cache_entry.get("wallwasher")
                coordinator.light_set_at[cam_id] = _now
                if hasattr(coordinator, "local_write_at"):
                    coordinator.local_write_at[cam_id] = _now
                coordinator.async_update_listeners()
                return True
            _LOGGER.debug(
                "cloud_set_light_component: Gen2 LOCAL RCP fallback failed for %s %s — "
                "camera may not accept unauthenticated writes",
                cam_id[:8],
                component,
            )
    _component_labels = {
        "front": "Frontlicht",
        "wallwasher": "Wallwasher",
        "intensity": "Licht-Helligkeit",
    }
    await _notify_write_failed(
        coordinator,
        cam_id,
        f"light_{component}",
        _component_labels.get(component, "Licht"),
        str(value),
    )
    return False


async def _renew_token_after_401(
    coordinator: BoschCameraCoordinator, observed_token: str
) -> str | None:
    """Refresh the bearer after a write answered HTTP 401 (None if that fails).

    ensure_valid_token drives the refresh-failure escalation that ends in the
    reauth flow, so a rejected token no longer stays a generic write failure.
    """
    try:
        return await coordinator.ensure_valid_token(observed_token)
    except Exception as err:
        _LOGGER.debug("token refresh after 401 failed: %s", type(err).__name__)
        return None


async def async_cloud_set_notifications(
    coordinator: BoschCameraCoordinator, cam_id: str, enabled: bool
) -> bool:
    """Enable (FOLLOW_CAMERA_SCHEDULE) or disable (ALWAYS_OFF) notifications via cloud API.

    Uses PUT /v11/video_inputs/{id}/enable_notifications.
    """
    token = coordinator.token
    status = "FOLLOW_CAMERA_SCHEDULE" if enabled else "ALWAYS_OFF"
    if not token:
        _LOGGER.warning("cloud_set_notifications: no token for %s", cam_id)
    else:
        session = await async_get_bosch_cloud_session(coordinator.hass)

        result = await cloud_set_notifications(session, token, cam_id, enabled)
        if result.status == 401:
            new_token = await _renew_token_after_401(coordinator, token)
            if new_token:
                result = await cloud_set_notifications(
                    session, new_token, cam_id, enabled
                )
        if result.ok:
            coordinator.shc_state_cache.setdefault(cam_id, {})[
                "notifications_status"
            ] = status
            coordinator.notif_set_at[cam_id] = time.monotonic()
            coordinator.async_update_listeners()
            _LOGGER.debug(
                "cloud_set_notifications: %s -> %s (HTTP %s)",
                cam_id,
                status,
                result.status,
            )
            # No forced refresh — optimistic cache + listeners above suffice; regular tick confirms. Avoids re-registering go2rtc / disrupting unrelated live streams.
            return True
        _LOGGER.warning(
            "cloud_set_notifications: HTTP %s for %s", result.status, cam_id
        )

    # No local/SHC fallback exists for this endpoint — cloud is the only path.
    await _notify_write_failed(
        coordinator, cam_id, "notifications", "Benachrichtigungen", status
    )
    return False


async def async_cloud_set_pan(
    coordinator: BoschCameraCoordinator, cam_id: str, position: int
) -> bool:
    """Pan the 360 camera to an absolute position (-120 to +120 degrees).

    Uses PUT /v11/video_inputs/{id}/pan -- no SHC local API needed.
    """
    # Block pan while privacy mode is active (camera shutter closed, motor disabled)
    privacy = coordinator.shc_state_cache.get(cam_id, {}).get("privacy_mode")
    if privacy:
        _LOGGER.debug("cloud_set_pan: blocked — Privacy Mode is ON for %s", cam_id)
        return False

    token = coordinator.token
    if not token:
        _LOGGER.warning("cloud_set_pan: no token for %s", cam_id)
        return False

    session = await async_get_bosch_cloud_session(coordinator.hass)

    result = await cloud_set_pan(session, token, cam_id, position)
    if result.status == 401:
        new_token = await _renew_token_after_401(coordinator, token)
        if new_token:
            result = await cloud_set_pan(session, new_token, cam_id, position)
    if result.ok:
        coordinator.pan_cache[cam_id] = result.position
        coordinator.async_update_listeners()
        _LOGGER.debug(
            "cloud_set_pan: %s -> %d deg (HTTP %s, ETA %dms)",
            cam_id,
            result.position,
            result.status,
            result.eta_ms,
        )
        _schedule_pan_snapshot(coordinator, cam_id, result.eta_ms)
        return True
    _LOGGER.warning("cloud_set_pan: HTTP %s for %s", result.status, cam_id)
    return False


def _schedule_pan_snapshot(
    coordinator: BoschCameraCoordinator, cam_id: str, eta_ms: int
) -> None:
    """Trigger a fresh snapshot once the pan motor has settled.

    Mirrors `_schedule_privacy_off_snapshot`: a pan write alone only updates
    `pan_cache` + fires listeners (entity *state*), it never touches the
    cached snapshot bytes, so the old pre-pan frame sat until the next
    unrelated 30s-TTL poll (user-observed: had to manually refresh).

    Bosch returns `estimatedTimeToCompletion` (`eta_ms`) for the pan motor
    itself, which is more accurate than a hardcoded guess — used as the base
    delay, floored at 1.0s (a 204 response has no body, so `eta_ms` is 0/
    unknown, and even a small pan can undershoot a too-short fixed delay)
    and capped at 30.0s (an implausibly large/bogus value should not park a
    background task for minutes), plus a 0.5s buffer for the encoder to
    produce a frame from the new position (same buffer reasoning as the
    indoor privacy-off delay).
    """
    cam = coordinator.camera_entities.get(cam_id)
    if not cam:
        return
    # Bosch's JSON is untrusted external input: an explicit `null` (not just
    # a missing key) survives the client library's `.get(..., 0)` fallback
    # as `eta_ms=None`, which would raise TypeError out of an already-
    # successful pan write (bug-hunt finding, 2026-08-08). Coerce first, and
    # clamp the upper bound too — nothing in a realistic pan sweep should
    # need a multi-minute settle delay.
    eta_sec = eta_ms / 1000 if isinstance(eta_ms, (int, float)) else 0.0
    delay = max(1.0, min(eta_sec, 30.0)) + 0.5
    _LOGGER.debug(
        "Pan snapshot trigger for %s (eta_ms=%s, delay=%.1fs)",
        cam_id[:8],
        eta_ms,
        delay,
    )
    coordinator.spawn_tracked(
        cam.async_trigger_image_refresh(delay=delay),
        name=f"pan_snapshot_{cam_id[:8]}",
    )


class SHCCoordinatorMixin:
    """Thin coordinator-facing methods delegating to this module's functions.

    Mixed into BoschCameraCoordinator (see __init__.py's class declaration)
    so `coordinator.shc_configured`/`coordinator.async_cloud_set_pan(...)`
    etc. keep working as properties/methods — every one of them just
    forwards `self` to the corresponding free function above, which is
    where the actual SHC/cloud-setter logic lives. `self: Any` (not a
    concrete `self: BoschCameraCoordinator` annotation) for the same reason
    documented on FrigateCoordinatorMixin (frigate_endpoint.py): mypy
    --strict rejects a concrete self-type here because proving it requires
    knowing BoschCameraCoordinator's bases at this class's own definition
    site, which is circular.
    """

    @property
    def shc_configured(self: Any) -> bool:
        """True if SHC local API is fully configured (IP + certs)."""
        return shc_configured(self)

    @property
    def shc_ready(self: Any) -> bool:
        """True if SHC is configured AND currently considered available."""
        return shc_ready(self)

    def _shc_mark_success(self: Any) -> None:
        _shc_mark_success(self)

    def _shc_mark_failure(self: Any) -> None:
        _shc_mark_failure(self)

    async def _async_shc_request(
        self: Any, method: str, path: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any] | list[Any] | None:
        return await async_shc_request(self, method, path, body)

    async def _async_update_shc_states(self: Any, data: dict[str, Any]) -> None:
        return await async_update_shc_states(self, data)

    async def async_shc_set_camera_light(self: Any, cam_id: str, on: bool) -> bool:
        return await async_shc_set_camera_light(self, cam_id, on)

    async def async_cloud_set_light_component(
        self: Any, cam_id: str, component: str, value: Any
    ) -> bool:
        return await async_cloud_set_light_component(self, cam_id, component, value)

    async def async_shc_set_privacy_mode(self: Any, cam_id: str, enabled: bool) -> bool:
        return await async_shc_set_privacy_mode(self, cam_id, enabled)

    async def async_cloud_set_privacy_mode(
        self: Any, cam_id: str, enabled: bool
    ) -> bool:
        return await async_cloud_set_privacy_mode(self, cam_id, enabled)

    async def async_cloud_set_camera_light(self: Any, cam_id: str, on: bool) -> bool:
        return await async_cloud_set_camera_light(self, cam_id, on)

    async def async_cloud_set_notifications(
        self: Any, cam_id: str, enabled: bool
    ) -> bool:
        return await async_cloud_set_notifications(self, cam_id, enabled)

    async def async_cloud_set_pan(self: Any, cam_id: str, position: int) -> bool:
        return await async_cloud_set_pan(self, cam_id, position)
