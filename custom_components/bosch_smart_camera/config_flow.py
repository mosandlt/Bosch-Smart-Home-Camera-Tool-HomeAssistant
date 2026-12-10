"""Config flow for Bosch Smart Home Camera integration.

Setup flow — menu step "user" offers a choice of login method:
  "auto_login"   — one-click browser login via Bosch SingleKey ID, using the
                   my.home-assistant.io redirect for automatic callback.
  "manual_login" — copy/paste fallback (steps "manual_login"/"manual_paste")
                   for cases where the automatic redirect strands the user in
                   the wrong browser tab/webview (seen on the HA Companion
                   App and desktop Safari with SingleKey ID's multi-hop
                   redirect chain).

Options flow:
  Step "init"          — feature toggles
  Step "relogin_show"  — shows login URL as read-only field
  Step "relogin_paste" — paste redirect URL

OAuth2 details:
  Issuer:       smarthome.authz.bosch.com/auth/realms/home_auth_provider
  Client ID:    oss_residential_app
  Redirect URI: https://my.home-assistant.io/redirect/oauth
  Scopes:       email offline_access profile openid

application_credentials:
  The (CLIENT_ID, CLIENT_SECRET) pair below is Bosch's public OSS client
  credential — identical in every Android APK, not a per-user secret. It is
  still routed through HA-core's `application_credentials` platform (see
  `application_credentials.py`): the default `ClientCredential` is
  auto-imported via `async_import_client_credential()`, the same pattern
  `overkiz`/`vicare`/`ondilo_ico` use for a built-in public OAuth client.

  The import is called from BOTH `__init__.py`'s `async_setup()` (so it is
  present for already-configured installs, reloads, and anything else that
  touches application_credentials outside a flow) AND
  `BoschCameraConfigFlow.async_step_user` below (so it is present for a
  BRAND NEW install too). The second call site is not redundant belt-and-
  braces — it is load-bearing: HA-core's `_load_integration`
  (`config_entries.py`) only sets up a fresh config flow's *dependency*
  domains (here: `application_credentials` itself, via manifest.json) and
  imports the `config_flow` platform module; it does NOT call this
  integration's own `async_setup()` before the flow starts (that only
  happens once a config ENTRY exists, i.e. after OAuth already succeeded
  once). Relying solely on `__init__.py`'s `async_setup()` would mean a
  first-time install's `auto_login` step reaches `AbstractOAuth2FlowHandler.
  async_step_pick_implementation` with STILL zero client credentials
  registered, which aborts the flow with `missing_credentials`/
  `missing_configuration` instead of proceeding to OAuth.
  `async_import_client_credential` is idempotent (no-ops if the credential ID
  already exists), so calling it from both places is safe.

  This means `BoschCameraConfigFlow.async_step_user` no longer calls
  `async_register_implementation()` (removed) — HA-core's
  application_credentials component supplies the single
  `BoschOAuth2Implementation` implementation via its own provider mechanism
  (`_async_provide_implementation` -> `application_credentials.py::
  async_get_auth_implementation`), constructed from the imported
  `ClientCredential`. The manual copy/paste login fallback (`manual_login`/
  `manual_paste`/options `relogin_show`/`relogin_paste`) and the hand-rolled
  token-refresh logic in `token_auth.py` are UNCHANGED — they never went
  through `OAuth2Session`/`AbstractOAuth2Implementation.async_refresh_token`
  and still call Keycloak directly via `_do_refresh`/`_exchange_code`, using
  the same module-level CLIENT_ID/CLIENT_SECRET constants. Existing config
  entries are unaffected: this integration has never persisted
  `auth_implementation` in entry data (only `bearer_token`/`refresh_token`),
  so there is nothing to migrate.
"""

import asyncio
import base64
import hashlib
import ipaddress
import json
import logging
import secrets
from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qs, urlencode

import aiohttp
import voluptuous as vol
from bosch_shc_camera_client.cameras import (
    BoschCameraAuthError,
    BoschCameraConnectionError,
    BoschCameraInvalidResponseError,
    fetch_json,
)
from homeassistant import config_entries
from homeassistant.components.application_credentials import (
    ClientCredential,
    async_import_client_credential,
)
from homeassistant.core import callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.config_entry_oauth2_flow import (
    AbstractOAuth2FlowHandler,
    AbstractOAuth2Implementation,
    _encode_jwt,
)
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .cloud_ssl import async_get_bosch_cloud_session

# ── Section layout (single source of truth) ───────────────────────────────────
# Sectioned options-flow groups the ~50 fields into collapsible blocks so the
# UI is browseable. The mapping below is consumed both by the section-aware
# schema builder in BoschCameraOptionsFlow.async_step_init AND by
# `_flatten_sections` (round-trip on submit). Adding a field here automatically
# wires it into the right section + flattens correctly on save.
#
# DO NOT add a key to two sections — `_flatten_sections` enforces no-collision.
OPTIONS_SECTIONS: dict[str, list[str]] = {
    "polling": [
        "scan_interval",
        "interval_status",
        "interval_events",
        "snapshot_interval",
    ],
    "features": [
        "enable_snapshots",
        "enable_sensors",
        "enable_binary_sensors",
        "motion_active_window",
        "enable_snapshot_button",
        "enable_intercom",
        "allow_automation_siren",
        "auto_play_default",
    ],
    "stream": [
        "stream_connection_type",
        "live_buffer_mode",
        "enable_go2rtc",
        "enable_green_it",
        "use_mjpeg_snapshot",
        "snapshot_size",
        "defer_diag_during_stream",
        "cloudflare_tunnel_hls_unbuffer",
    ],
    "fcm": [
        "enable_fcm_push",
        "fcm_push_mode",
        "mark_events_read",
        "alert_save_snapshots",
        "alert_delete_after_send",
        "alert_notify_service",
        "alert_notify_information",
        "alert_notify_screenshot",
        "alert_notify_video",
        "alert_notify_system",
        "alert_notify_live_preview",
    ],
    "events_storage": [
        "folder_pattern",
        "file_pattern",
        "enable_local_save",
        "download_path",
        "enable_smb_upload",
        "upload_protocol",
        "smb_server",
        "smb_share",
        "smb_username",
        "smb_password",
        "clear_smb_credentials",
        "smb_base_path",
        "smb_retention_days",
    ],
    "nvr": [
        "enable_nvr",
        "nvr_storage_target",
        "nvr_base_path",
        "nvr_smb_subpath",
        "nvr_retention_days",
        "nvr_quality",
        "nvr_preroll_seconds",
        "nvr_postroll_seconds",
        "nvr_preroll_cache_dir",
        "nvr_finalize_ring_on_event",
    ],
    # NOTE: literal strings here (not the CONF_* constants) — this dict
    # is built before the .const import at module load time.
    "webhook": [
        "enable_webhook_delivery",
        "webhook_url",
    ],
    "ptz": [
        "enable_ptz_controls",
    ],
    "frigate": [
        "frigate_endpoints_enabled",
        "frigate_bind_host",
        "frigate_bind_port",
        "frigate_ip_allowlist",
        "frigate_auth_mode",
        "frigate_token",
        "frigate_basic_user",
        "frigate_idle_timeout",
        "frigate_max_connections",
    ],
    "ai": [
        "enable_ai_description",
        "ai_task_entity",
        "ai_describe_language",
        "ai_describe_prompt",
        "ai_describe_on_motion",
        "ai_notify_include_description",
        "ai_cooldown_seconds",
        "ai_max_per_day",
        "ai_active_time_start",
        "ai_active_time_end",
        "ai_active_condition_entity",
        "ai_active_condition_state",
    ],
    "ai_analysis": [
        "ai_analysis_enabled",
        "ai_analysis_task_entity",
        "ai_analysis_snapshot_count",
        "ai_analysis_snapshot_interval_ms",
        "ai_analysis_cooldown_seconds",
        "ai_analysis_max_per_day",
        "ai_analysis_retention_days",
        "ai_analysis_repeat_context_minutes",
        "ai_analysis_alarm_panel_entity",
        "ai_analysis_alarmo_enabled",
        "ai_analysis_alarm_trigger_service",
        "ai_analysis_alarm_trigger_score",
    ],
    "auth": [
        "force_relogin",
        "migrate_to_oss_client",
        "configure_local_password",
    ],
}


def _flatten_sections(user_input: dict[str, Any]) -> dict[str, Any]:
    """Flatten a section-grouped submit dict back into a single flat dict.

    Home Assistant's ``data_entry_flow.section`` helper returns sectioned input
    in the shape ``{section_key: {field: value, ...}, ...}``. The rest of the
    integration expects the legacy flat shape (one dict, all keys). This helper
    walks ``OPTIONS_SECTIONS`` and lifts every nested field up to the top
    level.

    Behaviour:
        * Non-sectioned keys (typed in directly at the top level — e.g. older
          unit tests) pass through unchanged.
        * If a section key is missing from ``user_input`` (HA may omit empty
          sections), it is treated as an empty dict rather than raising.
        * Duplicate keys across sections are caught and raise ``ValueError`` —
          a defensive guard so future ``OPTIONS_SECTIONS`` edits cannot
          silently overwrite an existing field.
        * ``user_input`` itself is never mutated.

    Pure helper, fully tested in ``tests/test_config_flow.py``.
    """
    flat: dict[str, Any] = {}
    seen_section_keys: set[str] = set()

    for section_key, _fields in OPTIONS_SECTIONS.items():
        seen_section_keys.add(section_key)
        sec_payload = user_input.get(section_key)
        if sec_payload is None:
            continue
        if not isinstance(sec_payload, dict):
            # Defensive — never expected from HA but keeps tests honest.
            continue
        for field, value in sec_payload.items():
            if field in flat:
                raise ValueError(
                    f"_flatten_sections: duplicate key {field!r} from "
                    f"section {section_key!r} — already set by another "
                    "section. Fix OPTIONS_SECTIONS."
                )
            flat[field] = value

    # Anything top-level that is NOT a section key passes through (legacy /
    # tests / programmatic options updates).
    for key, value in user_input.items():
        if key in seen_section_keys:
            continue
        if key in flat:
            raise ValueError(
                f"_flatten_sections: duplicate key {key!r} at top level "
                "and inside a section — fix caller."
            )
        flat[key] = value

    return flat


from . import DEFAULT_OPTIONS, DOMAIN  # type: ignore[attr-defined]
from .const import (
    AI_TARGET_CONDITIONS,
    CONF_AI_ACTIVE_CONDITION_ENTITY,
    CONF_AI_ACTIVE_CONDITION_STATE,
    CONF_AI_ACTIVE_TIME_END,
    CONF_AI_ACTIVE_TIME_START,
    CONF_AI_ANALYSIS_ALARM_PANEL_ENTITY,
    CONF_AI_ANALYSIS_ALARM_TRIGGER_SCORE,
    CONF_AI_ANALYSIS_ALARM_TRIGGER_SERVICE,
    CONF_AI_ANALYSIS_ALARMO_ENABLED,
    CONF_AI_ANALYSIS_COOLDOWN_SECONDS,
    CONF_AI_ANALYSIS_ENABLED,
    CONF_AI_ANALYSIS_MAX_PER_DAY,
    CONF_AI_ANALYSIS_REPEAT_CONTEXT_MINUTES,
    CONF_AI_ANALYSIS_RETENTION_DAYS,
    CONF_AI_ANALYSIS_SNAPSHOT_COUNT,
    CONF_AI_ANALYSIS_SNAPSHOT_INTERVAL_MS,
    CONF_AI_ANALYSIS_TASK_ENTITY,
    CONF_AI_COOLDOWN_SECONDS,
    CONF_AI_DESCRIBE_LANGUAGE,
    CONF_AI_DESCRIBE_ON_MOTION,
    CONF_AI_DESCRIBE_PROMPT,
    CONF_AI_MAX_PER_DAY,
    CONF_AI_NOTIFY_INCLUDE_DESCRIPTION,
    CONF_AI_TARGET_CAMERA_FILTER,
    CONF_AI_TARGET_CONDITION,
    CONF_AI_TARGET_MIN_SCORE,
    CONF_AI_TARGET_NAME,
    CONF_AI_TARGET_NOTIFY_SERVICE,
    CONF_AI_TASK_ENTITY,
    CONF_AI_VISITOR_DESCRIPTION,
    CONF_AI_VISITOR_NAME,
    CONF_CLOUDFLARE_TUNNEL_HLS_UNBUFFER,
    CONF_DEFER_DIAG_DURING_STREAM,
    CONF_ENABLE_AI_DESCRIPTION,
    CONF_ENABLE_PTZ_CONTROLS,
    CONF_ENABLE_WEBHOOK_DELIVERY,
    CONF_WEBHOOK_URL,
    DEFAULT_AI_DESCRIBE_LANGUAGE,
    DEFAULT_AI_DESCRIBE_PROMPT,
    DEFAULT_DEFER_DIAG_DURING_STREAM,
    DEFAULT_MOTION_ACTIVE_WINDOW,
    MOTION_ACTIVE_WINDOW_MAX,
    MOTION_ACTIVE_WINDOW_MIN,
)
from .ldi_local import LDI_PASSWORDS_OPTION
from .legacy_migration import LEGACY_ENTRY_KEY, get_legacy_entry, legacy_subentries

LDI_CLEAR_FIELD = "clear_password_for"
from .smb import smb_available, smb_dependent_features

_LOGGER = logging.getLogger(__name__)

KEYCLOAK_BASE = (
    "https://smarthome.authz.bosch.com"
    "/auth/realms/home_auth_provider/protocol/openid-connect"
)
CLIENT_ID = "oss_residential_app"
CLIENT_SECRET = (
    base64.b64decode("RjFqWnpzRzVOdHc3eDJWVmM4SjZxZ3NuaXNNT2ZhWmc=").decode()
)  # public OSS client credential — identical in every Android APK, not rotatable by us
SCOPES = "email offline_access profile openid"
REDIRECT_URI = "https://my.home-assistant.io/redirect/oauth"
REDIRECT_URI_MANUAL = "https://www.bosch.com/boschcam"
CLOUD_API = "https://residential.cbs.boschsecurity.com"


# ── PKCE helpers ──────────────────────────────────────────────────────────────


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return verifier, challenge


# ── OAuth2 Implementation (automatic flow via my.home-assistant.io) ──────────


class BoschOAuth2Implementation(AbstractOAuth2Implementation):  # type: ignore[misc]
    """Bosch Keycloak OAuth2 implementation with PKCE.

    `client_id`/`client_secret` default to the module-level constants (the
    fixed public OSS client) so pre-existing direct instantiation (tests,
    and any future manual construction) keeps working unchanged. In normal
    operation `application_credentials.py::async_get_auth_implementation`
    constructs this with the values from the imported `ClientCredential`
    instead — same defaults today, but lets an admin override them via
    Settings → Application Credentials without a code change.
    """

    def __init__(
        self,
        hass: Any,
        client_id: str = CLIENT_ID,
        client_secret: str = CLIENT_SECRET,
    ) -> None:
        self.hass = hass
        self._client_id = client_id
        self._client_secret = client_secret
        self._last_verifier: str | None = None

    @property
    def name(self) -> str:
        return "Bosch SingleKey ID"

    @property
    def domain(self) -> str:
        return DOMAIN

    @property
    def redirect_uri(self) -> str:
        return REDIRECT_URI

    async def async_generate_authorize_url(self, flow_id: str) -> str:
        """Generate Keycloak authorization URL with PKCE challenge."""
        self._last_verifier, challenge = _pkce_pair()
        redirect_uri = self.redirect_uri
        state = _encode_jwt(
            self.hass,
            {
                "flow_id": flow_id,
                "redirect_uri": redirect_uri,
            },
        )
        params = {
            "client_id": self._client_id,
            "response_type": "code",
            "scope": SCOPES,
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
        }
        return f"{KEYCLOAK_BASE}/auth?" + urlencode(params)

    async def async_resolve_external_data(self, external_data: Any) -> dict[str, Any]:
        """Exchange authorization code for tokens."""
        code = external_data["code"]
        redirect_uri = external_data["state"]["redirect_uri"]
        session = await async_get_bosch_cloud_session(self.hass)
        # Same 15s budget as _do_refresh's identical Keycloak /token POST —
        # without it this shared session falls back to aiohttp's 300s
        # default, so an unavailable Keycloak endpoint could stall the
        # config flow for five minutes instead of failing fast.
        async with asyncio.timeout(15):
            async with session.post(
                f"{KEYCLOAK_BASE}/token",
                data={
                    "client_id": self._client_id,
                    "client_secret": self._client_secret,
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": redirect_uri,
                    "code_verifier": self._last_verifier,
                },
            ) as resp:
                if resp.status >= 400:
                    # Do not log the response body — Keycloak error responses
                    # can echo token material back in the payload (see
                    # token_auth.py).
                    _LOGGER.error("Token exchange failed: HTTP %d", resp.status)
                resp.raise_for_status()
                return await resp.json()  # type: ignore[no-any-return]

    async def _async_refresh_token(self, token: dict[str, Any]) -> dict[str, Any]:
        """Refresh access token via Keycloak."""
        session = await async_get_bosch_cloud_session(self.hass)
        # See async_resolve_external_data above — same timeout budget.
        async with asyncio.timeout(15):
            async with session.post(
                f"{KEYCLOAK_BASE}/token",
                data={
                    "client_id": self._client_id,
                    "client_secret": self._client_secret,
                    "grant_type": "refresh_token",
                    "refresh_token": token["refresh_token"],
                },
            ) as resp:
                if resp.status >= 400:
                    _LOGGER.error("Token refresh failed: HTTP %d", resp.status)
            resp.raise_for_status()
            new_token = await resp.json()
            return {**token, **new_token}


# ── Manual flow helpers (for options re-login) ───────────────────────────────


def _build_auth_url(code_challenge: str, state: str) -> str:
    """Build auth URL for manual re-login (uses bosch.com redirect)."""
    params = {
        "client_id": CLIENT_ID,
        "response_type": "code",
        "scope": SCOPES,
        "redirect_uri": REDIRECT_URI_MANUAL,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "state": state,
    }
    return f"{KEYCLOAK_BASE}/auth?" + urlencode(params)


def _extract_code(redirect_url: str) -> str | None:
    """Extract the auth code from the pasted redirect URL."""
    url = redirect_url.strip()
    if "?" in url:
        url = url.split("?", 1)[1]
    qs = parse_qs(url)
    if qs.get("error"):
        return None
    codes = qs.get("code")
    return codes[0] if codes else None


async def _exchange_code(
    session: Any, code: str, verifier: str
) -> dict[str, Any] | None:
    """Exchange auth code for tokens (manual flow, bosch.com redirect)."""
    try:
        async with asyncio.timeout(15):
            async with session.post(
                f"{KEYCLOAK_BASE}/token",
                data={
                    "client_id": CLIENT_ID,
                    "client_secret": CLIENT_SECRET,
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": REDIRECT_URI_MANUAL,
                    "code_verifier": verifier,
                },
            ) as resp:
                if resp.status == 200:
                    return await resp.json()  # type: ignore[no-any-return]
                # Do not log the response body — Keycloak error responses can
                # echo token material back in the payload (see token_auth.py).
                _LOGGER.warning("Token exchange failed: HTTP %d", resp.status)
    except (TimeoutError, aiohttp.ClientError) as err:
        _LOGGER.warning("Token exchange error: %s", err)
    return None


def _detect_token_client_id(bearer_token: str) -> str | None:
    """Parse a Bosch Keycloak JWT and return the `azp` (authorized party) claim.

    Returns e.g. "oss_residential_app" (new OSS client) or "residential_app"
    (legacy client), or None if the token can't be parsed. Used by the options
    flow to decide whether to show the "migrate to new OAuth client" button.
    """
    if not bearer_token:
        return None
    try:
        parts = bearer_token.split(".")
        if len(parts) < 2:
            return None
        payload_b64 = parts[1] + "=" * (4 - len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(payload_b64))
        return str(payload.get("azp")) if payload.get("azp") is not None else None
    except Exception:
        return None


def _account_id_from_token(bearer_token: str) -> str | None:
    """Return an opaque, stable account id derived from the JWT `sub` claim.

    The Keycloak `sub` is the stable per-account identifier. It is decoded
    WITHOUT signature verification (the token was just issued to us over TLS)
    and only a SHA-256 digest is returned, so no raw identifier, e-mail or
    other PII is ever stored or logged. Returns None when the token is not
    parseable or carries no `sub` claim.
    """
    if not bearer_token:
        return None
    try:
        parts = bearer_token.split(".")
        if len(parts) < 2:
            return None
        payload_b64 = parts[1] + "=" * (4 - len(parts[1]) % 4)
        sub = json.loads(base64.urlsafe_b64decode(payload_b64)).get("sub")
    except Exception:
        return None
    if not isinstance(sub, str) or not sub:
        return None
    return hashlib.sha256(sub.encode()).hexdigest()


def _account_mismatch(
    existing_data: Mapping[str, Any], new_data: dict[str, Any]
) -> bool:
    """Stamp `account_id` into new_data; True if it belongs to another account.

    Legacy entries without a stored id derive it from their old bearer token
    and are compared like any other entry; only when no id can be derived from
    the old token either is the new account adopted (no abort). A missing
    claim in the new token neither aborts nor overwrites a stored id.
    """
    new_id = _account_id_from_token(str(new_data.get("bearer_token", "")))
    if new_id is None:
        return False
    stored = existing_data.get("account_id")
    if not (isinstance(stored, str) and stored):
        stored = _account_id_from_token(str(existing_data.get("bearer_token", "")))
    if stored is not None and stored != new_id:
        return True
    new_data["account_id"] = new_id
    return False


class RefreshTokenInvalidError(Exception):
    """Keycloak rejected the refresh token (invalid_grant / 400 / 401).

    This is non-recoverable without user interaction — the caller should
    trigger the reauth flow instead of retrying.
    """


class AuthServerOutageError(Exception):
    """Bosch Keycloak auth server returned 429 or 5xx — transient outage.

    The refresh token is probably still valid; retrying later will recover
    once Bosch's infrastructure is back (or the rate limit clears). Caller
    should NOT trigger the reauth flow (nothing for the user to fix) — just
    back off and retry.
    """


async def _do_refresh(session: Any, refresh_token: str) -> dict[str, Any] | None:
    """Silent renewal via saved refresh_token.

    Returns the token dict on success. Returns None when Keycloak responded
    with some other, ambiguous non-2xx/400/401/5xx status (rare/unexpected;
    no basis to call it a confirmed-invalid token).
    Raises TimeoutError/aiohttp.ClientError on a transient network-layer
    failure (timeout, DNS, connection reset) — the caller must retry without
    counting this toward the invalid-grant/reauth escalation, since it
    proves nothing about the refresh token's own validity.
    Raises RefreshTokenInvalidError on 400/401 (invalid_grant) — caller should
    trigger the reauth flow, retrying is pointless.
    Raises AuthServerOutageError on 429 (rate limited) or 5xx — Bosch server
    is down or throttling us, retry later but do NOT trigger reauth.
    """
    async with asyncio.timeout(15):
        async with session.post(
            f"{KEYCLOAK_BASE}/token",
            data={
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
            },
        ) as resp:
            if resp.status == 200:
                return await resp.json()  # type: ignore[no-any-return]
            # Do not log or embed the response body in an exception message —
            # Keycloak error responses can echo token material back in the
            # payload (see token_auth.py).
            _LOGGER.warning("Token refresh failed: HTTP %d", resp.status)
            if resp.status in (400, 401):
                raise RefreshTokenInvalidError(f"Keycloak HTTP {resp.status}")
            # HTTP 429 (rate limited) is routed through the same
            # transient/backoff path as a 5xx outage — it says nothing about
            # the refresh token's validity.
            if resp.status == 429 or 500 <= resp.status < 600:
                raise AuthServerOutageError(f"Bosch Keycloak HTTP {resp.status}")
    return None


# ─────────────────────────────────────────────────────────────────────────────
class BoschCameraConfigFlow(AbstractOAuth2FlowHandler, domain=DOMAIN):  # type: ignore[misc, call-arg]
    """Handle the initial setup flow — automatic OAuth2 PKCE browser login."""

    DOMAIN = DOMAIN
    VERSION = 3

    def __init__(self) -> None:
        super().__init__()
        self._manual_verifier: str | None = None
        self._manual_auth_url: str = ""

    @property
    def logger(self) -> logging.Logger:
        return _LOGGER

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Let the user pick a login method (the OAuth2 implementation itself
        is supplied by HA-core's application_credentials platform).

        Offers a manual copy/paste fallback (mirrors the options-flow relogin
        path) alongside the automatic browser redirect: SingleKey ID's
        multi-hop redirect chain combined with the my.home-assistant.io relay
        (which tracks "last visited instance" client-side rather than being
        tied to this flow's tab) can strand the automatic flow in the wrong
        tab/webview — reported for both the HA Companion App and desktop Safari.

        NOTE: this used to call `async_register_implementation()` here on
        every flow start. That registered a SECOND, differently-keyed
        implementation alongside the one now supplied by
        `application_credentials.py`, which would make
        `AbstractOAuth2FlowHandler.async_step_pick_implementation` see two
        implementations instead of one and break its single-implementation
        auto-pick fast path. Registration itself now happens exclusively via
        the application_credentials provider — but importing the default
        CREDENTIAL still has to happen here too (not just in `async_setup()`)
        — see the module docstring's "application_credentials" section for
        why a fresh (never-configured) install would otherwise reach
        `auto_login` with zero credentials registered.
        """
        # Only enforce unique_id uniqueness on fresh setup. Reauth + reconfigure
        # both reuse the existing entry.
        if self.source not in (
            config_entries.SOURCE_REAUTH,
            config_entries.SOURCE_RECONFIGURE,
        ):
            await self.async_set_unique_id(DOMAIN)
            # reload_on_update=False: combining a reloading config-flow method
            # with our options update-listener is deprecated in HA 2026.6
            # (error from 2026.12). We keep the listener (it guards options-only
            # reloads); this fresh-setup abort never needs to reload anyway.
            self._abort_if_unique_id_configured(reload_on_update=False)

        # Idempotent — see module docstring. Must run here (not only in
        # __init__.py's async_setup()) so a brand-new install has a
        # credential registered before async_step_auto_login's
        # pick_implementation lookup runs.
        await async_import_client_credential(
            self.hass,
            DOMAIN,
            ClientCredential(CLIENT_ID, CLIENT_SECRET, name="Bosch SingleKey ID"),
        )

        menu_options = ["auto_login", "manual_login"]
        if self._usable_legacy_entry() is not None:
            menu_options.insert(0, "migrate_legacy")
        return self.async_show_menu(step_id="user", menu_options=menu_options)

    def _usable_legacy_entry(self) -> config_entries.ConfigEntry | None:
        """Return the pre-v18 entry when its data can be copied as is."""
        legacy = get_legacy_entry(self.hass)
        if legacy is None or legacy.version != self.VERSION:
            return None
        return legacy

    async def async_step_migrate_legacy(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Carry the pre-v18 setup over: same login, options and entity IDs."""
        legacy = self._usable_legacy_entry()
        if legacy is None:
            return self.async_abort(reason="no_legacy_entry")
        if user_input is None:
            return self.async_show_form(step_id="migrate_legacy")
        return self._create_migrated_entry(legacy)

    async def async_step_import(
        self, import_data: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Migrate the pre-v18 setup without a click (started by the old copy)."""
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured(reload_on_update=False)
        legacy = self._usable_legacy_entry()
        if legacy is None:
            return self.async_abort(reason="no_legacy_entry")
        return self._create_migrated_entry(legacy)

    def _create_migrated_entry(
        self, legacy: config_entries.ConfigEntry
    ) -> config_entries.ConfigFlowResult:
        """Create the new entry carrying the legacy entry's data and options."""
        data: dict[str, Any] = {**legacy.data, LEGACY_ENTRY_KEY: legacy.entry_id}
        if not (isinstance(data.get("account_id"), str) and data["account_id"]):
            derived = _account_id_from_token(str(data.get("bearer_token", "")))
            if derived is not None:
                data["account_id"] = derived
        return self.async_create_entry(
            title=legacy.title,
            data=data,
            options=dict(legacy.options),
            subentries=legacy_subentries(legacy),
        )

    async def async_step_auto_login(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Automatic browser login — the pre-existing OAuth2 PKCE flow, unchanged."""
        return await super().async_step_user(user_input)

    async def async_step_manual_login(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Show the SingleKey ID login URL as a copy/paste fallback (step 1 of 2)."""
        if self._manual_verifier is None:
            self._manual_verifier, challenge = _pkce_pair()
            state = _encode_jwt(
                self.hass,
                {"flow_id": self.flow_id, "redirect_uri": REDIRECT_URI_MANUAL},
            )
            self._manual_auth_url = _build_auth_url(challenge, state)

        if user_input is not None:
            return await self.async_step_manual_paste()

        return self.async_show_form(
            step_id="manual_login",
            data_schema=vol.Schema(
                {
                    vol.Optional("login_url", default=self._manual_auth_url): str,
                }
            ),
        )

    async def async_step_manual_paste(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Exchange the pasted redirect URL for tokens (step 2 of 2)."""
        errors: dict[str, str] = {}

        if user_input is not None:
            redirect_url = user_input.get("redirect_url", "").strip()
            code = _extract_code(redirect_url)
            cloud_api_override = user_input.get(
                "diagnostic_cloud_api_override", ""
            ).strip()

            if not code:
                errors["redirect_url"] = "invalid_redirect_url"
            elif cloud_api_override and not cloud_api_override.startswith("https://"):
                errors["diagnostic_cloud_api_override"] = "invalid_cloud_api_override"
            else:
                session = await async_get_bosch_cloud_session(self.hass)
                tokens = await _exchange_code(
                    session, code, self._manual_verifier or ""
                )

                if not tokens or not tokens.get("access_token"):
                    errors["redirect_url"] = "token_exchange_failed"
                else:
                    new_data = {
                        "bearer_token": tokens["access_token"],
                        "refresh_token": tokens.get("refresh_token", ""),
                    }
                    # Advanced diagnostic escape hatch only — NEVER pre-filled with
                    # any specific host. Lets a single account test whether it
                    # authorizes against a different, Bosch-confirmed camera-API
                    # base URL instead of the production default: an
                    # sh:authorization.failed response can mean the account is
                    # registered on a different backend environment than the
                    # one this integration talks to.
                    if cloud_api_override:
                        new_data["cloud_api_override"] = cloud_api_override.rstrip("/")
                    # test-before-configure: same camera-access check as the
                    # OAuth path. Skipped when the diagnostic override is set —
                    # the check talks to the production camera API, which is
                    # exactly what that escape hatch exists to bypass.
                    # A stored override on the entry being reauthed /
                    # reconfigured is merged back in below, so it counts too.
                    stored_override: object = ""
                    if self.source == config_entries.SOURCE_REAUTH:
                        stored_override = self._get_reauth_entry().data.get(
                            "cloud_api_override"
                        )
                    elif self.source == config_entries.SOURCE_RECONFIGURE:
                        stored_override = self._get_reconfigure_entry().data.get(
                            "cloud_api_override"
                        )
                    has_override = bool(cloud_api_override) or (
                        isinstance(stored_override, str) and bool(stored_override)
                    )
                    camera_access: bool | None = True
                    if not has_override:
                        camera_access = await self._async_verify_camera_access(
                            new_data["bearer_token"]
                        )
                    if camera_access is False:
                        errors["base"] = "camera_access_denied"
                    elif camera_access is None:
                        errors["base"] = "cannot_connect"
                    elif self.source == config_entries.SOURCE_REAUTH:
                        existing = self._get_reauth_entry()
                        if _account_mismatch(existing.data, new_data):
                            return self.async_abort(reason="wrong_account")
                        self.hass.config_entries.async_update_entry(
                            existing, data={**existing.data, **new_data}
                        )
                        self.hass.config_entries.async_schedule_reload(
                            existing.entry_id
                        )
                        return self.async_abort(reason="reauth_successful")
                    elif self.source == config_entries.SOURCE_RECONFIGURE:
                        existing = self._get_reconfigure_entry()
                        if _account_mismatch(existing.data, new_data):
                            return self.async_abort(reason="wrong_account")
                        self.hass.config_entries.async_update_entry(
                            existing, data={**existing.data, **new_data}
                        )
                        self.hass.config_entries.async_schedule_reload(
                            existing.entry_id
                        )
                        return self.async_abort(reason="reconfigure_successful")
                    else:
                        _account_mismatch({}, new_data)
                        return self.async_create_entry(
                            title="Bosch Smart Home Camera", data=new_data
                        )

        return self.async_show_form(
            step_id="manual_paste",
            data_schema=vol.Schema(
                {
                    vol.Required("redirect_url"): str,
                    vol.Optional("diagnostic_cloud_api_override", default=""): str,
                }
            ),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: dict[str, Any]
    ) -> config_entries.ConfigFlowResult:
        """Start a reauth flow triggered by invalid_grant/expired refresh token.

        Shows a confirmation dialog, then offers the same auto/manual login
        choice as initial setup. On success, the existing config entry is
        updated in place — options, entities, and automations are preserved.
        """
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Show confirmation, then delegate to the OAuth2 user flow."""
        if user_input is None:
            return self.async_show_form(step_id="reauth_confirm")
        return await self.async_step_user()

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """User-initiated reconfiguration (Quality-Scale Gold rule).

        Triggered by clicking "Reconfigure" on the integration card. Same
        OAuth flow as initial setup, but updates the existing entry in place
        — entities, automations, options, FCM/SMB settings all preserved.
        """
        if user_input is None:
            return self.async_show_form(step_id="reconfigure")
        return await self.async_step_user()

    async def _async_verify_camera_access(self, bearer_token: str) -> bool | None:
        """Verify the freshly-issued token can actually reach the camera API.

        A successful OAuth token exchange only proves SingleKey ID login
        succeeded — Bosch's camera API can still reject a valid token with
        `sh:authorization.failed` for an account whose separate camera
        registration never completed (see the coordinator's identical
        handling of this same response during its regular tick).

        Returns True when verified reachable, False on a definitive
        account-access denial, or None when the check itself was
        inconclusive — a 429 (rate limited), 5xx (Bosch-side outage), or a
        network-layer timeout/connection error says nothing about whether
        this account can reach the camera API, only that this one request
        didn't land, so it must not be accepted as "verified" (an
        unverified entry could immediately fail its first coordinator
        refresh) — the caller aborts with retry semantics instead. Treating
        a timeout/network error as unconditionally successful (forcing the
        user to redo the whole OAuth login only for a one-off local network
        blip) would be inconsistent with the 429/5xx handling — both are
        equally "this one request didn't land" — and would weaken the
        Bronze test-before-configure guarantee this check exists to provide;
        both cases abort with the same retry-later semantics instead.
        """
        try:
            session = await async_get_bosch_cloud_session(self.hass)
            async with asyncio.timeout(10):
                await fetch_json(
                    session,
                    bearer_token,
                    f"{CLOUD_API}/v11/video_inputs",
                    "Camera list",
                )
            return True
        except BoschCameraInvalidResponseError:
            # HTTP 200 with an unparseable body still proves account access.
            return True
        except BoschCameraAuthError:
            return False
        except BoschCameraConnectionError as err:
            if err.status is None:
                _LOGGER.debug(
                    "Camera-access verification inconclusive (%s) — aborting with retry semantics",
                    err,
                )
                return None
            if err.status == 429 or 500 <= err.status < 600:
                _LOGGER.debug(
                    "Camera-access verification got transient HTTP %d — aborting with retry semantics",
                    err.status,
                )
                return None
            return False
        except (TimeoutError, aiohttp.ClientError) as err:
            _LOGGER.debug(
                "Camera-access verification inconclusive (%s) — aborting with retry semantics",
                err,
            )
            return None

    async def async_oauth_create_entry(
        self, data: dict[str, Any]
    ) -> config_entries.ConfigFlowResult:
        """Handle completed OAuth2 flow — create new entry or update existing (reauth/reconfigure)."""
        token_data = data.get("token", {})
        new_data = {
            "bearer_token": token_data.get("access_token", ""),
            "refresh_token": token_data.get("refresh_token", ""),
        }

        camera_access = await self._async_verify_camera_access(new_data["bearer_token"])
        if camera_access is False:
            return self.async_abort(reason="camera_access_denied")
        if camera_access is None:
            return self.async_abort(reason="cannot_connect")

        # Reauth + reconfigure: update the existing entry in place (keeps
        # options, entities, automations, FCM config, SMB settings — everything).
        # HA 2026.6 deprecates async_update_reload_and_abort when the entry also
        # has an options update-listener (double-reload race; error from
        # 2026.12). We keep the listener (it guards options-only reloads) and
        # switch the flow to async_update_and_abort + an explicit schedule_reload
        # so the refreshed credentials are still applied.
        if self.source == config_entries.SOURCE_REAUTH:
            existing = self._get_reauth_entry()
            if _account_mismatch(existing.data, new_data):
                return self.async_abort(reason="wrong_account")
            self.hass.config_entries.async_update_entry(
                existing, data={**existing.data, **new_data}
            )
            self.hass.config_entries.async_schedule_reload(existing.entry_id)
            return self.async_abort(reason="reauth_successful")
        if self.source == config_entries.SOURCE_RECONFIGURE:
            existing = self._get_reconfigure_entry()
            if _account_mismatch(existing.data, new_data):
                return self.async_abort(reason="wrong_account")
            self.hass.config_entries.async_update_entry(
                existing, data={**existing.data, **new_data}
            )
            self.hass.config_entries.async_schedule_reload(existing.entry_id)
            return self.async_abort(reason="reconfigure_successful")
        _account_mismatch({}, new_data)
        return self.async_create_entry(
            title="Bosch Smart Home Camera",
            data=new_data,
        )

    @staticmethod
    @callback  # type: ignore[untyped-decorator]
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        return BoschCameraOptionsFlow(config_entry)

    @classmethod
    @callback  # type: ignore[untyped-decorator]
    def async_get_supported_subentry_types(
        cls, config_entry: config_entries.ConfigEntry
    ) -> dict[str, type[config_entries.ConfigSubentryFlow]]:
        """Return the AI Camera Analysis subentry types this integration supports.

        These string keys ("ai_target", "ai_visitor") are a load-bearing
        contract with the already-built backend pipeline
        (`ai_alert_routing.py`/`ai_analysis.py`), which filters
        `entry.subentries.values()` on exactly these `subentry_type` values.
        Do not rename without updating both sides.

        Per-camera AI-analysis enable/disable deliberately has NO subentry
        type — `switch.<cam>_ai_analysis` (switch.py) is the single,
        idiomatic source of truth for that, matching every other per-camera
        toggle in this integration (see select.py's BoschNvrModeSelect
        docstring: per-camera settings live on entities, not the options
        flow / subentries). An earlier draft added an `ai_camera_scope`
        subentry duplicating the same switch with no backend consumer —
        removed before release rather than shipping a config control with
        no effect.
        """
        return {
            "ai_target": AiTargetSubentryFlowHandler,
            "ai_visitor": AiVisitorSubentryFlowHandler,
        }


# ─────────────────────────────────────────────────────────────────────────────
# AI Camera Analysis subentry flows — one repeatable structure per type,
# native HA config_entries.ConfigSubentryFlow mechanism (available since HA
# 2025.3; this repo pins to a much newer HA, confirmed via .venv). Each
# subentry is a small standalone add/edit form (no OPTIONS_SECTIONS wiring —
# subentries are a parallel top-level structure on the config entry, not
# nested inside the flat options dict `_flatten_sections` round-trips).
# ─────────────────────────────────────────────────────────────────────────────
class AiTargetSubentryFlowHandler(config_entries.ConfigSubentryFlow):  # type: ignore[misc]
    """Add/edit a named AI-alert notify target (score threshold + condition + camera filter)."""

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.SubentryFlowResult:
        """Add a new alert-target subentry."""
        if user_input is not None:
            return self.async_create_entry(
                title=user_input[CONF_AI_TARGET_NAME],
                data=user_input,
            )

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(_ai_target_schema()),
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.SubentryFlowResult:
        """Edit an existing alert-target subentry."""
        subentry = self._get_reconfigure_subentry()
        if user_input is not None:
            return self.async_update_and_abort(
                self._get_entry(),
                subentry,
                title=user_input[CONF_AI_TARGET_NAME],
                data=user_input,
            )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(_ai_target_schema()), subentry.data
            ),
        )


def _ai_target_schema() -> dict[Any, Any]:
    """Shared vol schema dict for the ai_target subentry add + edit forms."""
    return {
        vol.Required(CONF_AI_TARGET_NAME): str,
        # Raw "domain.service" string — same convention as the existing
        # `alert_notify_service` global option (plain str, not a selector).
        vol.Required(CONF_AI_TARGET_NOTIFY_SERVICE): str,
        vol.Optional(CONF_AI_TARGET_MIN_SCORE, default=5): NumberSelector(
            NumberSelectorConfig(min=1, max=10, step=1, mode=NumberSelectorMode.BOX)
        ),
        vol.Optional(CONF_AI_TARGET_CONDITION, default="always"): SelectSelector(
            SelectSelectorConfig(
                options=list(AI_TARGET_CONDITIONS),
                mode=SelectSelectorMode.DROPDOWN,
            )
        ),
        # Empty = all cameras.
        vol.Optional(CONF_AI_TARGET_CAMERA_FILTER, default=[]): EntitySelector(
            EntitySelectorConfig(domain="camera", multiple=True)
        ),
    }


class AiVisitorSubentryFlowHandler(config_entries.ConfigSubentryFlow):  # type: ignore[misc]
    """Add/edit a known-visitor description injected into every camera's AI prompt."""

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.SubentryFlowResult:
        """Add a new known-visitor subentry."""
        if user_input is not None:
            return self.async_create_entry(
                title=user_input[CONF_AI_VISITOR_NAME],
                data=user_input,
            )

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(_ai_visitor_schema()),
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.SubentryFlowResult:
        """Edit an existing known-visitor subentry."""
        subentry = self._get_reconfigure_subentry()
        if user_input is not None:
            return self.async_update_and_abort(
                self._get_entry(),
                subentry,
                title=user_input[CONF_AI_VISITOR_NAME],
                data=user_input,
            )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(_ai_visitor_schema()), subentry.data
            ),
        )


def _ai_visitor_schema() -> dict[Any, Any]:
    """Shared vol schema dict for the ai_visitor subentry add + edit forms."""
    return {
        vol.Required(CONF_AI_VISITOR_NAME): str,
        vol.Required(CONF_AI_VISITOR_DESCRIPTION): TextSelector(
            TextSelectorConfig(multiline=True)
        ),
    }


# ─────────────────────────────────────────────────────────────────────────────
class BoschCameraOptionsFlow(config_entries.OptionsFlow):  # type: ignore[misc]
    """Handle options: feature toggles + optional re-login."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        self._config_entry = config_entry
        self._verifier: str = ""
        self._auth_url: str = ""
        self._pending_options: dict[str, Any] = {}

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        opts: dict[str, Any] = dict(DEFAULT_OPTIONS)
        opts.update(self._config_entry.options)

        current_client = _detect_token_client_id(
            self._config_entry.data.get("bearer_token", "")
        )
        is_legacy_client = current_client == "residential_app"

        errors: dict[str, str] = {}
        invalid_allowlist_token = ""

        if user_input is not None:
            # HA's section() helper nests fields under the section key; flatten
            # back to the legacy single-dict shape before any further handling.
            user_input = _flatten_sections(user_input)

            force_relogin = user_input.pop("force_relogin", False)
            migrate_to_oss = user_input.pop("migrate_to_oss_client", False)
            configure_local_password = bool(
                user_input.pop("configure_local_password", False)
            )
            # #70 round 3: transient action flag, never persisted as an
            # option itself — see the smb_server schema comment above for
            # why a plain cleared text field can't reliably signal "clear"
            # on its own. Forces the 4 SMB credential fields to "" below,
            # overriding whatever the (possibly still-stale, per the
            # upstream frontend limitation) text boxes submitted.
            clear_smb_credentials = bool(user_input.pop("clear_smb_credentials", False))
            if clear_smb_credentials:
                for _smb_field in (
                    "smb_server",
                    "smb_share",
                    "smb_username",
                    "smb_password",
                ):
                    user_input[_smb_field] = ""

            for k in [
                "enable_snapshots",
                "enable_sensors",
                "enable_snapshot_button",
                "enable_binary_sensors",
                "enable_fcm_push",
                "alert_save_snapshots",
                "alert_delete_after_send",
                "alert_notify_live_preview",
                "mark_events_read",
                "enable_intercom",
                "enable_local_save",
                "enable_smb_upload",
                "enable_nvr",
                "enable_go2rtc",
                "enable_green_it",
                CONF_ENABLE_WEBHOOK_DELIVERY,
                CONF_ENABLE_PTZ_CONTROLS,
                "use_mjpeg_snapshot",
                CONF_DEFER_DIAG_DURING_STREAM,
                CONF_CLOUDFLARE_TUNNEL_HLS_UNBUFFER,
                CONF_ENABLE_AI_DESCRIPTION,
                CONF_AI_DESCRIBE_ON_MOTION,
                CONF_AI_NOTIFY_INCLUDE_DESCRIPTION,
                "frigate_endpoints_enabled",
            ]:
                if k in user_input:
                    user_input[k] = bool(user_input[k])

            bind_host = str(user_input.get("frigate_bind_host", "")).strip()
            if bind_host:
                try:
                    ipaddress.ip_address(bind_host)
                except ValueError:
                    errors["frigate_bind_host"] = "invalid_ip_address"
            allowlist_raw = str(user_input.get("frigate_ip_allowlist", "")).strip()
            invalid_allowlist_token = ""
            if allowlist_raw:
                for _token in (
                    t.strip() for t in allowlist_raw.split(",") if t.strip()
                ):
                    try:
                        ipaddress.ip_network(_token, strict=False)
                    except ValueError:
                        errors["frigate_ip_allowlist"] = "invalid_ip_allowlist"
                        invalid_allowlist_token = _token
                        break

            webhook_url_raw = str(user_input.get(CONF_WEBHOOK_URL, "")).strip()
            # Scheme is case-insensitive per RFC 3986 — check lowercased but
            # store/keep webhook_url_raw as typed (matches _flatten_sections'
            # merge below, which uses user_input verbatim).
            if webhook_url_raw and not webhook_url_raw.lower().startswith(
                ("http://", "https://")
            ):
                errors[CONF_WEBHOOK_URL] = "invalid_webhook_url"

            if not errors:
                if migrate_to_oss:
                    # Merge submitted changes on top of existing opts so that
                    # suggested_value fields absent from user_input are preserved.
                    merged = {**opts, **user_input}
                    # Persist any other option changes first so they survive reauth
                    self.hass.config_entries.async_update_entry(
                        self._config_entry,
                        options=merged,
                    )
                    # Use HA's native reauth trigger. async_start_reauth is a
                    # synchronous @callback that schedules its own task
                    # internally (current HA-core config_entries.py) — call
                    # it directly, do not wrap it in async_create_task.
                    self._config_entry.async_start_reauth(self.hass)
                    return self.async_abort(reason="migration_started")

                # Merge submitted changes on top of existing opts so that fields
                # using only suggested_value (no default=) that the user did not
                # edit are absent from user_input but still preserved in the saved
                # options dict.  Bug: without this merge, unedited suggested_value
                # fields revert to DEFAULT_OPTIONS defaults on every save.
                merged = {**opts, **user_input}

                # Give the user an immediate (same-request) signal when they
                # just enabled an SMB-dependent feature (SMB event upload or
                # Mini-NVR SMB storage) but the optional `smbprotocol`
                # package isn't installed — otherwise the only feedback was
                # this same Repairs issue appearing on the *next* coordinator
                # tick, potentially minutes later and on a different UI
                # surface (Settings -> Repairs) the user isn't looking at
                # right after saving. Mirrors __init__.py's
                # _refresh_smb_unavailable_issue (same issue_id, so the two
                # checks can never disagree/duplicate — the periodic tick
                # check keeps it accurate afterward, e.g. once smbprotocol
                # becomes available after a restart). Non-blocking: does NOT
                # add to `errors` / prevent the save, since the config is
                # still valid and will start working on its own once the
                # package is available. `self.hass` is guarded because HA's
                # FlowHandler base class defaults it to None until the flow
                # manager attaches a running instance — always set in
                # production, but this keeps the method safe for any caller
                # that exercises async_step_init before that attachment.
                if self.hass is not None:
                    smb_features = smb_dependent_features(merged)
                    if smb_features and not smb_available():
                        ir.async_create_issue(
                            self.hass,
                            DOMAIN,
                            "smb_unavailable",
                            is_fixable=False,
                            is_persistent=False,
                            severity=ir.IssueSeverity.WARNING,
                            translation_key="smb_unavailable",
                            translation_placeholders={
                                "features": " + ".join(smb_features)
                            },
                        )
                    else:
                        ir.async_delete_issue(self.hass, DOMAIN, "smb_unavailable")

                if force_relogin:
                    self._pending_options = merged
                    self._verifier, challenge = _pkce_pair()
                    self._auth_url = _build_auth_url(
                        challenge, secrets.token_urlsafe(16)
                    )
                    return await self.async_step_relogin_show()

                if configure_local_password:
                    self._pending_options = merged
                    return await self.async_step_local_passwords()

                return self.async_create_entry(title="", data=merged)

        if errors and user_input is not None:
            # The schema below is built entirely from
            # `opts` (the PERSISTED values) — without this, a single
            # invalid field (frigate_bind_host/frigate_ip_allowlist/
            # webhook_url) discarded every other edit in the same
            # submission when the form was redisplayed with the error,
            # across all ~50 fields/9 sections. Merge what the user just
            # typed on top of the persisted values so the redisplayed form
            # shows their edits, not stale saved state — same intent as
            # add_suggested_values_to_schema (used by the AI subentry
            # flows below), just via this method's own opts-driven schema
            # construction instead.
            opts.update(user_input)

        has_refresh = bool(self._config_entry.data.get("refresh_token", ""))

        # Build per-section voluptuous schemas. The schema for each block is
        # picked from `_field_schema_for(opts, key)` so a single source of
        # truth (OPTIONS_SECTIONS + this helper) controls both layout AND
        # field-level types.
        sectioned_schema: dict[Any, Any] = {}

        # Polling intervals — open by default (most-touched group).
        sectioned_schema[vol.Required("polling")] = section(
            vol.Schema(
                {
                    vol.Optional(
                        "scan_interval",
                        default=int(opts.get("scan_interval", 60)),
                    ): vol.All(vol.Coerce(int), vol.Range(min=10, max=3600)),
                    vol.Optional(
                        "interval_status",
                        default=int(opts.get("interval_status", 300)),
                    ): vol.All(vol.Coerce(int), vol.Range(min=10, max=3600)),
                    vol.Optional(
                        "interval_events",
                        default=int(opts.get("interval_events", 300)),
                    ): vol.All(vol.Coerce(int), vol.Range(min=10, max=3600)),
                    vol.Optional(
                        "snapshot_interval",
                        default=int(opts.get("snapshot_interval", 1800)),
                    ): vol.All(vol.Coerce(int), vol.Range(min=300, max=86400)),
                }
            ),
            {"collapsed": False},
        )

        sectioned_schema[vol.Required("features")] = section(
            vol.Schema(
                {
                    vol.Optional(
                        "enable_snapshots",
                        default=bool(opts.get("enable_snapshots", True)),
                    ): bool,
                    vol.Optional(
                        "enable_sensors",
                        default=bool(opts.get("enable_sensors", True)),
                    ): bool,
                    vol.Optional(
                        "enable_binary_sensors",
                        default=bool(opts.get("enable_binary_sensors", True)),
                    ): bool,
                    vol.Optional(
                        "motion_active_window",
                        default=int(
                            opts.get(
                                "motion_active_window", DEFAULT_MOTION_ACTIVE_WINDOW
                            )
                        ),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=MOTION_ACTIVE_WINDOW_MIN,
                            max=MOTION_ACTIVE_WINDOW_MAX,
                            step=5,
                            mode=NumberSelectorMode.SLIDER,
                            unit_of_measurement="s",
                        )
                    ),
                    vol.Optional(
                        "enable_snapshot_button",
                        default=bool(opts.get("enable_snapshot_button", True)),
                    ): bool,
                    vol.Optional(
                        "enable_intercom",
                        default=bool(opts.get("enable_intercom", False)),
                    ): bool,
                    vol.Optional(
                        "allow_automation_siren",
                        default=bool(opts.get("allow_automation_siren", False)),
                    ): bool,
                    vol.Optional(
                        "auto_play_default",
                        default=str(opts.get("auto_play_default", "lan")),
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(
                                    value="lan",
                                    label="LAN auto-play, tap-to-reveal on remote",
                                ),
                                SelectOptionDict(
                                    value="always", label="Always auto-play"
                                ),
                                SelectOptionDict(
                                    value="never",
                                    label="Tap-to-reveal in every session",
                                ),
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                }
            ),
            {"collapsed": False},
        )

        sectioned_schema[vol.Required("stream")] = section(
            vol.Schema(
                {
                    vol.Optional(
                        "stream_connection_type",
                        default=str(opts.get("stream_connection_type", "local")),
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(
                                    value="auto", label="Auto (Lokal → Cloud Fallback)"
                                ),
                                SelectOptionDict(
                                    value="local", label="Nur Lokal (LAN direkt)"
                                ),
                                SelectOptionDict(
                                    value="remote", label="Nur Cloud (Bosch Proxy)"
                                ),
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(
                        "live_buffer_mode",
                        default=str(opts.get("live_buffer_mode", "balanced")),
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(
                                    value="latency",
                                    label="Latenz (geringe Verzögerung, kann ruckeln)",
                                ),
                                SelectOptionDict(
                                    value="balanced", label="Ausgewogen (Standard)"
                                ),
                                SelectOptionDict(
                                    value="stable",
                                    label="Stabil (kein Ruckeln, mehr Verzögerung)",
                                ),
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(
                        "enable_go2rtc",
                        default=bool(opts.get("enable_go2rtc", True)),
                    ): bool,
                    vol.Optional(
                        "enable_green_it",
                        default=bool(opts.get("enable_green_it", False)),
                    ): bool,
                    vol.Optional(
                        "use_mjpeg_snapshot",
                        default=bool(opts.get("use_mjpeg_snapshot", False)),
                    ): bool,
                    vol.Optional(
                        "snapshot_size",
                        default=str(opts.get("snapshot_size", "auto")),
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(
                                    value="auto",
                                    label="Automatisch (Standard)",
                                ),
                                SelectOptionDict(
                                    value="small", label="Klein (max. 320 px)"
                                ),
                                SelectOptionDict(
                                    value="medium", label="Mittel (max. 640 px)"
                                ),
                                SelectOptionDict(
                                    value="full", label="Voll (keine Verkleinerung)"
                                ),
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(
                        CONF_DEFER_DIAG_DURING_STREAM,
                        default=bool(
                            opts.get(
                                CONF_DEFER_DIAG_DURING_STREAM,
                                DEFAULT_DEFER_DIAG_DURING_STREAM,
                            )
                        ),
                    ): bool,
                    vol.Optional(
                        CONF_CLOUDFLARE_TUNNEL_HLS_UNBUFFER,
                        default=bool(
                            opts.get(CONF_CLOUDFLARE_TUNNEL_HLS_UNBUFFER, False)
                        ),
                    ): bool,
                }
            ),
            {"collapsed": True},
        )

        sectioned_schema[vol.Required("fcm")] = section(
            vol.Schema(
                {
                    vol.Optional(
                        "enable_fcm_push",
                        default=bool(opts.get("enable_fcm_push", False)),
                    ): bool,
                    vol.Optional(
                        "fcm_push_mode",
                        default=(
                            opts.get("fcm_push_mode", "auto")
                            if opts.get("fcm_push_mode") in ("auto", "polling")
                            else "auto"
                        ),
                    ): vol.In(["auto", "polling"]),
                    vol.Optional(
                        "mark_events_read",
                        default=bool(opts.get("mark_events_read", False)),
                    ): bool,
                    vol.Optional(
                        "alert_save_snapshots",
                        default=bool(opts.get("alert_save_snapshots", False)),
                    ): bool,
                    vol.Optional(
                        "alert_delete_after_send",
                        default=bool(opts.get("alert_delete_after_send", True)),
                    ): bool,
                    vol.Optional(
                        "alert_notify_service",
                        description={
                            "suggested_value": opts.get("alert_notify_service", "")
                        },
                    ): str,
                    vol.Optional(
                        "alert_notify_information",
                        description={
                            "suggested_value": opts.get("alert_notify_information", "")
                        },
                    ): str,
                    vol.Optional(
                        "alert_notify_screenshot",
                        description={
                            "suggested_value": opts.get("alert_notify_screenshot", "")
                        },
                    ): str,
                    vol.Optional(
                        "alert_notify_video",
                        description={
                            "suggested_value": opts.get("alert_notify_video", "")
                        },
                    ): str,
                    vol.Optional(
                        "alert_notify_system",
                        description={
                            "suggested_value": opts.get("alert_notify_system", "")
                        },
                    ): str,
                    vol.Optional(
                        "alert_notify_live_preview",
                        default=bool(opts.get("alert_notify_live_preview", False)),
                    ): bool,
                }
            ),
            {"collapsed": True},
        )

        sectioned_schema[vol.Required("events_storage")] = section(
            vol.Schema(
                {
                    vol.Optional(
                        "folder_pattern",
                        description={
                            "suggested_value": opts.get(
                                "folder_pattern", "{camera}/{year}/{month}/{day}"
                            )
                        },
                    ): str,
                    vol.Optional(
                        "file_pattern",
                        description={
                            "suggested_value": opts.get(
                                "file_pattern", "{camera}_{date}_{time}_{type}_{id}"
                            )
                        },
                    ): str,
                    vol.Optional(
                        "enable_local_save",
                        default=bool(opts.get("enable_local_save", False)),
                    ): bool,
                    vol.Optional(
                        "download_path",
                        description={
                            "suggested_value": opts.get("download_path")
                            or DEFAULT_OPTIONS.get("download_path", "")
                        },
                    ): str,
                    vol.Optional(
                        "enable_smb_upload",
                        default=bool(opts.get("enable_smb_upload", False)),
                    ): bool,
                    vol.Optional(
                        "upload_protocol",
                        default=str(opts.get("upload_protocol", "smb")),
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(
                                    value="smb", label="SMB / CIFS (Standard)"
                                ),
                                SelectOptionDict(
                                    value="ftp",
                                    label="FTP (z.B. FRITZ.NAS — schneller bei vielen Files)",
                                ),
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    # #70 round 3: rounds 1+2 both attacked the wrong layer.
                    # Researched upstream (TWO_PATCH_RULE) — verified against
                    # HA-frontend's actual `ha-selector-text` source, not just
                    # inferred: on every value-changed event it runs
                    # `if (value === "" && !this.required) value = undefined;`
                    # — the box stays visibly empty, but the field's value in
                    # the form's local state becomes `undefined`, which is
                    # then dropped entirely when the submitted data object is
                    # serialized. So a genuinely-cleared field and a
                    # never-populated field are indistinguishable to the
                    # Python side: both arrive as "key absent". Round 2's
                    # *dynamic* `default=opts.get(...)` (the persisted value)
                    # was exactly the wrong choice for that missing-key case —
                    # it made voluptuous resurrect the OLD value, so a clear
                    # could never actually take. A *populated* field's value
                    # is never converted to `undefined` (only `===""`
                    # triggers it), so it's always still included in the
                    # submission regardless of the schema default — meaning a
                    # STATIC `default=""` is safe for the untouched/populated
                    # case (that path never even reaches the default) and
                    # correct for the missing-key case (a genuine clear now
                    # round-trips as ""). This alone fixes the natural
                    # "clear the box and save" workflow. `clear_smb_credentials`
                    # below is kept as a second, explicit, unambiguous switch
                    # (a boolean selector's `checked` state is always a real
                    # true/false, never `undefined` — it can't hit this class
                    # of bug at all) — useful as a documented, guaranteed
                    # fallback, and because two rounds of live-confirmed
                    # failures warrant not trusting a single mechanism here.
                    vol.Optional(
                        "smb_server",
                        default="",
                        description={"suggested_value": opts.get("smb_server", "")},
                    ): TextSelector(TextSelectorConfig()),
                    vol.Optional(
                        "smb_share",
                        default="",
                        description={"suggested_value": opts.get("smb_share", "")},
                    ): TextSelector(TextSelectorConfig()),
                    vol.Optional(
                        "smb_username",
                        default="",
                        description={"suggested_value": opts.get("smb_username", "")},
                    ): TextSelector(TextSelectorConfig()),
                    vol.Optional(
                        "smb_password",
                        default="",
                        description={"suggested_value": opts.get("smb_password", "")},
                    ): TextSelector(TextSelectorConfig()),
                    vol.Optional(
                        "clear_smb_credentials",
                        default=False,
                    ): bool,
                    vol.Optional(
                        "smb_base_path",
                        description={
                            "suggested_value": opts.get(
                                "smb_base_path", "Bosch-Kameras"
                            )
                        },
                    ): str,
                    vol.Optional(
                        "smb_retention_days",
                        default=int(opts.get("smb_retention_days", 180)),
                    ): vol.All(vol.Coerce(int), vol.Range(min=0, max=3650)),
                }
            ),
            {"collapsed": True},
        )

        sectioned_schema[vol.Required("nvr")] = section(
            vol.Schema(
                {
                    vol.Optional(
                        "enable_nvr",
                        default=bool(opts.get("enable_nvr", False)),
                    ): bool,
                    vol.Optional(
                        "nvr_storage_target",
                        default=str(opts.get("nvr_storage_target", "local")),
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(
                                    value="local", label="Lokal (NVR-Ordner)"
                                ),
                                SelectOptionDict(value="smb", label="SMB / CIFS"),
                                SelectOptionDict(value="ftp", label="FTP"),
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(
                        "nvr_base_path",
                        description={
                            "suggested_value": opts.get(
                                "nvr_base_path", "/config/bosch_nvr"
                            )
                        },
                    ): str,
                    vol.Optional(
                        "nvr_smb_subpath",
                        description={
                            "suggested_value": opts.get("nvr_smb_subpath", "NVR")
                        },
                    ): str,
                    vol.Optional(
                        "nvr_retention_days",
                        default=int(opts.get("nvr_retention_days", 3)),
                    ): vol.All(vol.Coerce(int), vol.Range(min=1, max=365)),
                    vol.Optional(
                        "nvr_quality",
                        default=str(opts.get("nvr_quality", "auto")),
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(
                                    value="auto", label="Auto (max. Qualität, ~30 Mbps)"
                                ),
                                SelectOptionDict(
                                    value="low", label="Niedrig (~1.9 Mbps, LOCAL only)"
                                ),
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(
                        "nvr_preroll_seconds",
                        default=int(opts.get("nvr_preroll_seconds", 0)),
                    ): vol.All(vol.Coerce(int), vol.Range(min=0, max=60)),
                    vol.Optional(
                        "nvr_postroll_seconds",
                        default=int(opts.get("nvr_postroll_seconds", 0)),
                    ): vol.All(vol.Coerce(int), vol.Range(min=0, max=60)),
                    vol.Optional(
                        "nvr_preroll_cache_dir",
                        description={
                            "suggested_value": opts.get(
                                "nvr_preroll_cache_dir",
                                "/dev/shm/bosch_nvr_cache",  # noqa: S108 # suggested default shown in UI, user can override via text field
                            )
                        },
                    ): str,
                    vol.Optional(
                        "nvr_finalize_ring_on_event",
                        default=bool(opts.get("nvr_finalize_ring_on_event", False)),
                    ): bool,
                }
            ),
            {"collapsed": True},
        )

        sectioned_schema[vol.Required("webhook")] = section(
            vol.Schema(
                {
                    vol.Optional(
                        CONF_ENABLE_WEBHOOK_DELIVERY,
                        default=bool(opts.get(CONF_ENABLE_WEBHOOK_DELIVERY, False)),
                    ): bool,
                    vol.Optional(
                        CONF_WEBHOOK_URL,
                        description={"suggested_value": opts.get(CONF_WEBHOOK_URL, "")},
                    ): str,
                }
            ),
            {"collapsed": True},
        )

        sectioned_schema[vol.Required("ptz")] = section(
            vol.Schema(
                {
                    vol.Optional(
                        CONF_ENABLE_PTZ_CONTROLS,
                        default=bool(opts.get(CONF_ENABLE_PTZ_CONTROLS, False)),
                    ): bool,
                }
            ),
            {"collapsed": True},
        )

        sectioned_schema[vol.Required("frigate")] = section(
            vol.Schema(
                {
                    vol.Optional(
                        "frigate_endpoints_enabled",
                        default=bool(opts.get("frigate_endpoints_enabled", False)),
                    ): bool,
                    vol.Optional(
                        "frigate_bind_host",
                        default=str(opts.get("frigate_bind_host", "127.0.0.1")),
                    ): SelectSelector(
                        SelectSelectorConfig(
                            # custom_value=True → the two presets are offered, but
                            # the user may also type a specific interface IP
                            # (e.g. 192.168.1.50) to bind to just that NIC.
                            options=[
                                SelectOptionDict(
                                    value="127.0.0.1",
                                    label="Localhost only (127.0.0.1) — default",
                                ),
                                SelectOptionDict(
                                    value="0.0.0.0",  # noqa: S104 # explicit opt-in LAN-exposure choice
                                    label="All LAN interfaces (0.0.0.0) — credential-free, use allowlist/token",
                                ),
                            ],
                            custom_value=True,
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(
                        "frigate_bind_port",
                        default=int(opts.get("frigate_bind_port", 0)),
                    ): vol.All(vol.Coerce(int), vol.Range(min=0, max=65535)),
                    vol.Optional(
                        "frigate_ip_allowlist",
                        description={
                            "suggested_value": opts.get("frigate_ip_allowlist", "")
                        },
                    ): str,
                    vol.Optional(
                        "frigate_auth_mode",
                        default=str(opts.get("frigate_auth_mode", "none")),
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value="none", label="No gate"),
                                SelectOptionDict(
                                    value="path_token",
                                    label="Path token (rtsp://host/<token>/…)",
                                ),
                                SelectOptionDict(
                                    value="basic",
                                    label="RTSP Basic-Auth (rtsp://user:pass@host/…)",
                                ),
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(
                        "frigate_token",
                        description={"suggested_value": opts.get("frigate_token", "")},
                    ): str,
                    vol.Optional(
                        "frigate_basic_user",
                        default=str(opts.get("frigate_basic_user", "frigate")),
                    ): str,
                    vol.Optional(
                        "frigate_idle_timeout",
                        default=int(opts.get("frigate_idle_timeout", 60)),
                    ): vol.All(vol.Coerce(int), vol.Range(min=0, max=3600)),
                    vol.Optional(
                        "frigate_max_connections",
                        default=int(opts.get("frigate_max_connections", 8)),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=1,
                            max=64,
                            step=1,
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                }
            ),
            {"collapsed": True},
        )

        sectioned_schema[vol.Required("ai")] = section(
            vol.Schema(
                {
                    vol.Optional(
                        CONF_ENABLE_AI_DESCRIPTION,
                        default=bool(opts.get(CONF_ENABLE_AI_DESCRIPTION, False)),
                    ): bool,
                    # Nullable entity picker. The ONLY vol.Any shape HA's
                    # frontend serializer (voluptuous_serialize) accepts is
                    # ``vol.Any(None, <selector>)`` — it emits ``allow_none:
                    # true`` so the frontend submits ``null`` (not ``""``) when
                    # the picker is cleared, and the validator then accepts both
                    # None and a valid entity. A ``vol.Any("", EntitySelector(...))``
                    # shape ("" first, no None) does NOT match that contract →
                    # "Unable to convert schema: Any(...)" → the options
                    # dialog 500s on open. suggested_value
                    # must be the value or None (never "") so an unset field
                    # round-trips through the nullable contract.
                    vol.Optional(
                        CONF_AI_TASK_ENTITY,
                        description={
                            "suggested_value": opts.get(CONF_AI_TASK_ENTITY) or None
                        },
                    ): vol.Any(
                        None, EntitySelector(EntitySelectorConfig(domain="ai_task"))
                    ),
                    vol.Optional(
                        CONF_AI_DESCRIBE_LANGUAGE,
                        description={
                            "suggested_value": opts.get(
                                CONF_AI_DESCRIBE_LANGUAGE, DEFAULT_AI_DESCRIBE_LANGUAGE
                            )
                        },
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                "Deutsch",
                                "English",
                                "Français",
                                "Italiano",
                                "Español",
                                "Nederlands",
                                "Polski",
                            ],
                            custom_value=True,
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(
                        CONF_AI_DESCRIBE_PROMPT,
                        description={
                            "suggested_value": opts.get(
                                CONF_AI_DESCRIBE_PROMPT, DEFAULT_AI_DESCRIBE_PROMPT
                            )
                        },
                    ): TextSelector(TextSelectorConfig(multiline=True)),
                    vol.Optional(
                        CONF_AI_DESCRIBE_ON_MOTION,
                        default=bool(opts.get(CONF_AI_DESCRIBE_ON_MOTION, False)),
                    ): bool,
                    vol.Optional(
                        CONF_AI_NOTIFY_INCLUDE_DESCRIPTION,
                        default=bool(
                            opts.get(CONF_AI_NOTIFY_INCLUDE_DESCRIPTION, False)
                        ),
                    ): bool,
                    vol.Optional(
                        CONF_AI_COOLDOWN_SECONDS,
                        default=int(opts.get(CONF_AI_COOLDOWN_SECONDS, 60)),
                    ): vol.All(vol.Coerce(int), vol.Range(min=0, max=3600)),
                    vol.Optional(
                        CONF_AI_MAX_PER_DAY,
                        default=int(opts.get(CONF_AI_MAX_PER_DAY, 100)),
                    ): vol.All(
                        vol.Coerce(int),
                        vol.Range(min=0),  # 0 = unlimited; no upper cap
                    ),
                    # Plain text input (HH:MM / HH:MM:SS, empty = disabled). The
                    # backend window parser (_ai_window_allowed) tolerates a
                    # malformed value by disabling the time gate, so format
                    # validation lives there rather than in the schema — a
                    # vol.Any/vol.All wrapper here would break frontend schema
                    # serialization and 500 the options dialog.
                    vol.Optional(
                        CONF_AI_ACTIVE_TIME_START,
                        description={
                            "suggested_value": opts.get(CONF_AI_ACTIVE_TIME_START, "")
                        },
                    ): TextSelector(TextSelectorConfig()),
                    # See CONF_AI_ACTIVE_TIME_START above — plain text, validated
                    # by the backend window parser, never wrapped in vol.Any.
                    vol.Optional(
                        CONF_AI_ACTIVE_TIME_END,
                        description={
                            "suggested_value": opts.get(CONF_AI_ACTIVE_TIME_END, "")
                        },
                    ): TextSelector(TextSelectorConfig()),
                    # Nullable entity picker (empty = no condition gate). Same
                    # ``vol.Any(None, <selector>)`` nullable shape as
                    # CONF_AI_TASK_ENTITY above — see that comment for why.
                    vol.Optional(
                        CONF_AI_ACTIVE_CONDITION_ENTITY,
                        description={
                            "suggested_value": opts.get(CONF_AI_ACTIVE_CONDITION_ENTITY)
                            or None
                        },
                    ): vol.Any(None, EntitySelector(EntitySelectorConfig())),
                    vol.Optional(
                        CONF_AI_ACTIVE_CONDITION_STATE,
                        description={
                            "suggested_value": opts.get(
                                CONF_AI_ACTIVE_CONDITION_STATE, "not_home"
                            )
                        },
                    ): TextSelector(TextSelectorConfig()),
                }
            ),
            {"collapsed": True},
        )

        sectioned_schema[vol.Required("ai_analysis")] = section(
            vol.Schema(
                {
                    vol.Optional(
                        CONF_AI_ANALYSIS_ENABLED,
                        default=bool(opts.get(CONF_AI_ANALYSIS_ENABLED, False)),
                    ): bool,
                    # Nullable entity picker — same ``vol.Any(None, <selector>)``
                    # shape as CONF_AI_TASK_ENTITY above: a bare
                    # ``vol.Any("", ...)`` 500s the options dialog because HA's
                    # frontend serializer only accepts ``vol.Any(None, ...)``,
                    # which it renders with ``allow_none: true`` and submits
                    # ``null`` for a cleared picker). suggested_value must be
                    # the value or None (never "").
                    vol.Optional(
                        CONF_AI_ANALYSIS_TASK_ENTITY,
                        description={
                            "suggested_value": opts.get(CONF_AI_ANALYSIS_TASK_ENTITY)
                            or None
                        },
                    ): vol.Any(
                        None, EntitySelector(EntitySelectorConfig(domain="ai_task"))
                    ),
                    vol.Optional(
                        CONF_AI_ANALYSIS_SNAPSHOT_COUNT,
                        default=int(opts.get(CONF_AI_ANALYSIS_SNAPSHOT_COUNT, 3)),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=2,
                            max=10,
                            step=1,
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Optional(
                        CONF_AI_ANALYSIS_SNAPSHOT_INTERVAL_MS,
                        default=int(
                            opts.get(CONF_AI_ANALYSIS_SNAPSHOT_INTERVAL_MS, 800)
                        ),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=100,
                            max=5000,
                            step=100,
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Optional(
                        CONF_AI_ANALYSIS_COOLDOWN_SECONDS,
                        default=int(opts.get(CONF_AI_ANALYSIS_COOLDOWN_SECONDS, 30)),
                    ): vol.All(vol.Coerce(int), vol.Range(min=0, max=3600)),
                    vol.Optional(
                        CONF_AI_ANALYSIS_MAX_PER_DAY,
                        default=int(opts.get(CONF_AI_ANALYSIS_MAX_PER_DAY, 200)),
                    ): vol.All(
                        vol.Coerce(int),
                        vol.Range(min=0),  # 0 = unlimited; no upper cap
                    ),
                    vol.Optional(
                        CONF_AI_ANALYSIS_RETENTION_DAYS,
                        default=int(opts.get(CONF_AI_ANALYSIS_RETENTION_DAYS, 30)),
                    ): vol.All(vol.Coerce(int), vol.Range(min=1, max=90)),
                    vol.Optional(
                        CONF_AI_ANALYSIS_REPEAT_CONTEXT_MINUTES,
                        default=int(
                            opts.get(CONF_AI_ANALYSIS_REPEAT_CONTEXT_MINUTES, 30)
                        ),
                    ): vol.All(vol.Coerce(int), vol.Range(min=0, max=120)),
                    # Nullable entity picker — see CONF_AI_ANALYSIS_TASK_ENTITY
                    # above for why this exact ``vol.Any(None, ...)`` shape.
                    vol.Optional(
                        CONF_AI_ANALYSIS_ALARM_PANEL_ENTITY,
                        description={
                            "suggested_value": opts.get(
                                CONF_AI_ANALYSIS_ALARM_PANEL_ENTITY
                            )
                            or None
                        },
                    ): vol.Any(
                        None,
                        EntitySelector(
                            EntitySelectorConfig(domain="alarm_control_panel")
                        ),
                    ),
                    vol.Optional(
                        CONF_AI_ANALYSIS_ALARMO_ENABLED,
                        default=bool(opts.get(CONF_AI_ANALYSIS_ALARMO_ENABLED, False)),
                    ): bool,
                    # Plain raw "domain.service" string — same convention as
                    # alert_notify_service, since this is a generalized "call
                    # any service" trigger, not Alarmo-specific.
                    vol.Optional(
                        CONF_AI_ANALYSIS_ALARM_TRIGGER_SERVICE,
                        description={
                            "suggested_value": opts.get(
                                CONF_AI_ANALYSIS_ALARM_TRIGGER_SERVICE, ""
                            )
                        },
                    ): str,
                    vol.Optional(
                        CONF_AI_ANALYSIS_ALARM_TRIGGER_SCORE,
                        default=int(opts.get(CONF_AI_ANALYSIS_ALARM_TRIGGER_SCORE, 7)),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=1,
                            max=10,
                            step=1,
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                }
            ),
            {"collapsed": True},
        )

        auth_inner: dict[Any, Any] = {
            vol.Optional("force_relogin", default=False): bool,
            vol.Optional("configure_local_password", default=False): bool,
        }
        if is_legacy_client:
            auth_inner[vol.Optional("migrate_to_oss_client", default=False)] = bool
        sectioned_schema[vol.Required("auth")] = section(
            vol.Schema(auth_inner),
            {"collapsed": True},
        )

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(sectioned_schema),
            errors=errors,
            description_placeholders={
                "token_status": "active (auto-renews)"
                if has_refresh
                else "no refresh token",
                # Pattern-variable literals — without these, formatjs/ICU parses
                # {camera}, {year}, … in the events_storage descriptions as
                # missing variables and renders the whole description blank.
                "camera": "{camera}",
                "year": "{year}",
                "month": "{month}",
                "day": "{day}",
                "type": "{type}",
                "date": "{date}",
                "time": "{time}",
                "id": "{id}",
                # Only populated when frigate_ip_allowlist validation actually
                # fails (Runde2 P3 #8) — empty string is harmless when unused.
                "invalid_allowlist_token": invalid_allowlist_token,
            },
        )

    def _ldi_camera_labels(self) -> dict[str, str]:
        """Map form-field label -> camera id for every camera of the account.

        HA cannot translate dynamic field names, so the camera name itself is
        the field key; a duplicate name gets an id suffix to stay unique.
        """
        coordinator = getattr(self._config_entry, "runtime_data", None)
        labels: dict[str, str] = {}
        for cam_id, cdata in (getattr(coordinator, "data", None) or {}).items():
            title = str((cdata.get("info") or {}).get("title") or cam_id[:8])
            if title in labels:
                title = f"{title} ({str(cam_id)[:8]})"
            labels[title] = str(cam_id)
        return labels

    async def async_step_local_passwords(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Set or clear the local data interface password of every camera.

        Empty field keeps the stored password, non-empty overwrites it, and a
        camera in ``clear_password_for`` is deleted (clear wins over a value
        typed for the same camera). Stored values are never shown.
        """
        labels = self._ldi_camera_labels()
        if not labels:
            return self.async_create_entry(title="", data=self._pending_options)

        if user_input is not None:
            passwords = dict(self._pending_options.get(LDI_PASSWORDS_OPTION) or {})
            known = set(labels.values())
            for label, cam_id in labels.items():
                value = str(user_input.get(label) or "").strip()
                if value:
                    passwords[cam_id] = value
            for cam_id in user_input.get(LDI_CLEAR_FIELD) or []:
                if str(cam_id) in known:
                    passwords.pop(str(cam_id), None)
            self._pending_options = {
                **self._pending_options,
                LDI_PASSWORDS_OPTION: passwords,
            }
            return self.async_create_entry(title="", data=self._pending_options)

        coordinator = getattr(self._config_entry, "runtime_data", None)
        cache = getattr(coordinator, "local_data_interface_cache", None) or {}
        stored = self._pending_options.get(LDI_PASSWORDS_OPTION)
        stored = stored if isinstance(stored, dict) else {}
        lines: list[str] = []
        schema: dict[Any, Any] = {}
        for label, cam_id in labels.items():
            entry = cache.get(cam_id)
            active = isinstance(entry, dict) and entry.get("state") == "active"
            lines.append(
                f"- {label}: interface {'active' if active else 'not active'}, "
                f"password {'set' if stored.get(cam_id) else 'not set'}"
            )
            schema[vol.Optional(label)] = TextSelector(
                TextSelectorConfig(type=TextSelectorType.PASSWORD)
            )
        schema[vol.Optional(LDI_CLEAR_FIELD, default=[])] = cv.multi_select(
            {cam_id: label for label, cam_id in labels.items()}
        )
        return self.async_show_form(
            step_id="local_passwords",
            data_schema=vol.Schema(schema),
            description_placeholders={"cameras": "\n".join(lines)},
        )

    async def async_step_relogin_show(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Show login URL as a pre-filled text field. PKCE already generated in init."""
        if user_input is not None:
            return await self.async_step_relogin_paste()

        return self.async_show_form(
            step_id="relogin_show",
            data_schema=vol.Schema(
                {
                    vol.Optional("login_url", default=self._auth_url): str,
                }
            ),
        )

    async def async_step_relogin_paste(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Paste the redirect URL and exchange for new tokens."""
        errors: dict[str, str] = {}

        if user_input is not None:
            redirect_url = user_input.get("redirect_url", "").strip()
            code = _extract_code(redirect_url)
            cloud_api_override = user_input.get(
                "diagnostic_cloud_api_override", ""
            ).strip()

            if not code:
                errors["redirect_url"] = "invalid_redirect_url"
            elif cloud_api_override and not cloud_api_override.startswith("https://"):
                errors["diagnostic_cloud_api_override"] = "invalid_cloud_api_override"
            else:
                session = await async_get_bosch_cloud_session(self.hass)
                tokens = await _exchange_code(session, code, self._verifier)

                if not tokens or not tokens.get("access_token"):
                    errors["redirect_url"] = "token_exchange_failed"
                else:
                    # Update only the credential data — options are written once
                    # by async_create_entry below.  Writing options here AND via
                    # async_create_entry causes the options-update listener to
                    # fire twice, triggering a double reload.
                    new_data = {
                        **self._config_entry.data,
                        "bearer_token": tokens["access_token"],
                        "refresh_token": tokens.get("refresh_token", ""),
                    }
                    # Advanced diagnostic escape hatch — see manual_paste for
                    # rationale. Only set/overwritten when the user actually
                    # provides a value this time; left untouched otherwise.
                    if cloud_api_override:
                        new_data["cloud_api_override"] = cloud_api_override.rstrip("/")
                    if _account_mismatch(self._config_entry.data, new_data):
                        errors["base"] = "wrong_account"
                    else:
                        self.hass.config_entries.async_update_entry(
                            self._config_entry,
                            data=new_data,
                        )
                        _LOGGER.info(
                            "Token re-authenticated successfully — reloading integration"
                        )
                        self.hass.config_entries.async_schedule_reload(
                            self._config_entry.entry_id
                        )
                        return self.async_create_entry(
                            title="", data=self._pending_options
                        )

        return self.async_show_form(
            step_id="relogin_paste",
            data_schema=vol.Schema(
                {
                    vol.Required("redirect_url"): str,
                    vol.Optional("diagnostic_cloud_api_override", default=""): str,
                }
            ),
            errors=errors,
        )
