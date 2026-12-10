"""Account binding on reauth/reconfigure (quality-scale reauthentication-flow).

The entry unique_id is the constant DOMAIN (single_config_entry), so a
re-login with a DIFFERENT Bosch account could not be detected. The flow now
stores an opaque SHA-256 of the Keycloak JWT `sub` claim as
entry.data["account_id"] and aborts with `wrong_account` on mismatch.
Legacy entries without an id adopt it; a token without `sub` never aborts.
All identifiers here are fake.
"""

from __future__ import annotations

import base64
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant import config_entries

from custom_components.bosch_smart_camera.config_flow import (
    BoschCameraConfigFlow,
    BoschCameraOptionsFlow,
    _account_id_from_token,
    _account_mismatch,
)

MODULE = "custom_components.bosch_smart_camera.config_flow"


def _jwt(payload: dict) -> str:
    def enc(d: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()

    return f"{enc({'alg': 'RS256'})}.{enc(payload)}.sig"


def _aid(sub: str) -> str:
    return hashlib.sha256(sub.encode()).hexdigest()


TOKEN_A = _jwt({"sub": "11111111-aaaa-bbbb-cccc-000000000001"})
TOKEN_B = _jwt({"sub": "22222222-aaaa-bbbb-cccc-000000000002"})
TOKEN_NOSUB = _jwt({"azp": "oss_residential_app"})
ID_A = _aid("11111111-aaaa-bbbb-cccc-000000000001")


def _flow(source: str, entry_data: dict) -> BoschCameraConfigFlow:
    flow = BoschCameraConfigFlow.__new__(BoschCameraConfigFlow)
    flow._manual_verifier = "v"
    flow.hass = MagicMock()
    flow.flow_id = "f1"
    flow.context = {"source": source}
    entry = SimpleNamespace(entry_id="E1", data=dict(entry_data))
    flow._entry = entry
    flow._get_reauth_entry = MagicMock(return_value=entry)
    flow._get_reconfigure_entry = MagicMock(return_value=entry)
    flow.async_show_form = MagicMock(return_value={"type": "form"})
    flow.async_create_entry = MagicMock(return_value={"type": "create_entry"})
    flow.async_abort = MagicMock(side_effect=lambda reason: {"reason": reason})
    flow._async_verify_camera_access = AsyncMock(return_value=True)
    return flow


def _written(flow: BoschCameraConfigFlow) -> dict:
    return flow.hass.config_entries.async_update_entry.call_args.kwargs["data"]


class TestAccountIdFromToken:
    def test_hash_of_sub(self) -> None:
        assert _account_id_from_token(TOKEN_A) == ID_A

    @pytest.mark.parametrize(
        "tok",
        [
            "",
            "garbage",
            "a.!!!.c",
            TOKEN_NOSUB,
            _jwt({"sub": ""}),
            _jwt({"sub": 5}),
        ],
    )
    def test_missing_or_bad_claim_is_none(self, tok: str) -> None:
        assert _account_id_from_token(tok) is None


class TestOAuthPath:
    @pytest.mark.asyncio
    async def test_new_setup_stores_account_id(self) -> None:
        flow = _flow("user", {})
        await flow.async_oauth_create_entry(
            {"token": {"access_token": TOKEN_A, "refresh_token": "r"}}
        )
        data = flow.async_create_entry.call_args.kwargs["data"]
        assert data["account_id"] == ID_A

    @pytest.mark.asyncio
    async def test_new_setup_without_claim_has_no_id(self) -> None:
        flow = _flow("user", {})
        await flow.async_oauth_create_entry(
            {"token": {"access_token": TOKEN_NOSUB, "refresh_token": "r"}}
        )
        assert "account_id" not in flow.async_create_entry.call_args.kwargs["data"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "source,reason",
        [
            (config_entries.SOURCE_REAUTH, "reauth_successful"),
            (config_entries.SOURCE_RECONFIGURE, "reconfigure_successful"),
        ],
    )
    async def test_same_account_ok(self, source: str, reason: str) -> None:
        flow = _flow(source, {"bearer_token": "old", "account_id": ID_A})
        res = await flow.async_oauth_create_entry(
            {"token": {"access_token": TOKEN_A, "refresh_token": "r"}}
        )
        assert res == {"reason": reason}
        assert _written(flow)["bearer_token"] == TOKEN_A

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "source",
        [config_entries.SOURCE_REAUTH, config_entries.SOURCE_RECONFIGURE],
    )
    async def test_different_account_aborts_without_touching_tokens(
        self, source: str
    ) -> None:
        flow = _flow(source, {"bearer_token": "old", "account_id": ID_A})
        res = await flow.async_oauth_create_entry(
            {"token": {"access_token": TOKEN_B, "refresh_token": "r"}}
        )
        assert res == {"reason": "wrong_account"}
        flow.hass.config_entries.async_update_entry.assert_not_called()
        flow.hass.config_entries.async_schedule_reload.assert_not_called()
        assert flow._entry.data["bearer_token"] == "old"

    @pytest.mark.asyncio
    async def test_legacy_entry_adopts_id(self) -> None:
        flow = _flow(config_entries.SOURCE_REAUTH, {"bearer_token": "old"})
        res = await flow.async_oauth_create_entry(
            {"token": {"access_token": TOKEN_B, "refresh_token": "r"}}
        )
        assert res == {"reason": "reauth_successful"}
        assert _written(flow)["account_id"] == _aid(
            "22222222-aaaa-bbbb-cccc-000000000002"
        )

    @pytest.mark.asyncio
    async def test_missing_claim_keeps_stored_id_and_does_not_abort(self) -> None:
        flow = _flow(
            config_entries.SOURCE_REAUTH, {"bearer_token": "old", "account_id": ID_A}
        )
        res = await flow.async_oauth_create_entry(
            {"token": {"access_token": TOKEN_NOSUB, "refresh_token": "r"}}
        )
        assert res == {"reason": "reauth_successful"}
        assert _written(flow)["account_id"] == ID_A


class TestManualPaste:
    async def _run(self, source: str, entry_data: dict, token: str) -> tuple:
        flow = _flow(source, entry_data)
        with (
            patch(f"{MODULE}._extract_code", return_value="c"),
            patch(
                f"{MODULE}._exchange_code",
                AsyncMock(return_value={"access_token": token, "refresh_token": "r"}),
            ),
            patch(
                f"{MODULE}.async_get_bosch_cloud_session",
                new=AsyncMock(return_value=MagicMock()),
            ),
        ):
            res = await flow.async_step_manual_paste(
                {"redirect_url": "https://x?code=c"}
            )
        return flow, res

    @pytest.mark.asyncio
    async def test_new_setup_stores_id(self) -> None:
        flow, _ = await self._run("user", {}, TOKEN_A)
        assert flow.async_create_entry.call_args.kwargs["data"]["account_id"] == ID_A

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "source,reason",
        [
            (config_entries.SOURCE_REAUTH, "reauth_successful"),
            (config_entries.SOURCE_RECONFIGURE, "reconfigure_successful"),
        ],
    )
    async def test_same_and_legacy_ok(self, source: str, reason: str) -> None:
        flow, res = await self._run(source, {"account_id": ID_A}, TOKEN_A)
        assert res == {"reason": reason}
        flow, res = await self._run(source, {}, TOKEN_B)
        assert res == {"reason": reason}
        assert "account_id" in _written(flow)
        flow, res = await self._run(source, {"account_id": ID_A}, TOKEN_NOSUB)
        assert res == {"reason": reason}
        assert _written(flow)["account_id"] == ID_A

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "source",
        [config_entries.SOURCE_REAUTH, config_entries.SOURCE_RECONFIGURE],
    )
    async def test_different_account_aborts(self, source: str) -> None:
        flow, res = await self._run(
            source, {"account_id": ID_A, "bearer_token": "o"}, TOKEN_B
        )
        assert res == {"reason": "wrong_account"}
        flow.hass.config_entries.async_update_entry.assert_not_called()


class TestOptionsRelogin:
    async def _run(self, entry_data: dict, token: str) -> tuple:
        flow = BoschCameraOptionsFlow.__new__(BoschCameraOptionsFlow)
        flow._verifier = "v"
        flow._pending_options = {}
        flow.hass = MagicMock()
        flow.async_show_form = MagicMock(return_value={"type": "form"})
        flow.async_create_entry = MagicMock(return_value={"type": "create_entry"})
        flow._config_entry = SimpleNamespace(entry_id="E1", data=entry_data)
        with (
            patch(f"{MODULE}._extract_code", return_value="c"),
            patch(
                f"{MODULE}._exchange_code",
                AsyncMock(return_value={"access_token": token, "refresh_token": "r"}),
            ),
            patch(
                f"{MODULE}.async_get_bosch_cloud_session",
                new=AsyncMock(return_value=MagicMock()),
            ),
        ):
            await flow.async_step_relogin_paste({"redirect_url": "https://x?code=c"})
        return flow

    @pytest.mark.asyncio
    async def test_different_account_shows_error(self) -> None:
        flow = await self._run({"account_id": ID_A}, TOKEN_B)
        flow.hass.config_entries.async_update_entry.assert_not_called()
        flow.async_create_entry.assert_not_called()
        assert flow.async_show_form.call_args.kwargs["errors"] == {
            "base": "wrong_account"
        }

    @pytest.mark.asyncio
    async def test_same_and_legacy_proceed(self) -> None:
        flow = await self._run({"account_id": ID_A}, TOKEN_A)
        flow.async_create_entry.assert_called_once()
        flow = await self._run({}, TOKEN_A)
        written = flow.hass.config_entries.async_update_entry.call_args.kwargs["data"]
        assert written["account_id"] == ID_A


ID_B = _aid("22222222-aaaa-bbbb-cccc-000000000002")


class TestLegacyTokenDerivation:
    """Legacy entries (no stored account_id) are compared via their old token."""

    @pytest.mark.parametrize("stored", [None, "", 123, ["x"]])
    def test_invalid_stored_id_falls_back_to_token(self, stored: object) -> None:
        existing = {"bearer_token": TOKEN_A, "account_id": stored}
        assert _account_mismatch(existing, {"bearer_token": TOKEN_B}) is True
        new: dict = {"bearer_token": TOKEN_A}
        assert _account_mismatch(existing, new) is False
        assert new["account_id"] == ID_A

    def test_non_string_stored_without_token_adopts(self) -> None:
        new: dict = {"bearer_token": TOKEN_B}
        assert _account_mismatch({"account_id": 5}, new) is False
        assert new["account_id"] == ID_B

    def test_unparseable_old_token_adopts(self) -> None:
        new: dict = {"bearer_token": TOKEN_B}
        assert _account_mismatch({"bearer_token": "old"}, new) is False
        assert new["account_id"] == ID_B

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "source",
        [config_entries.SOURCE_REAUTH, config_entries.SOURCE_RECONFIGURE],
    )
    async def test_oauth_legacy_token_mismatch_aborts(self, source: str) -> None:
        flow = _flow(source, {"bearer_token": TOKEN_A})
        res = await flow.async_oauth_create_entry(
            {"token": {"access_token": TOKEN_B, "refresh_token": "r"}}
        )
        assert res == {"reason": "wrong_account"}
        flow.hass.config_entries.async_update_entry.assert_not_called()

    @pytest.mark.asyncio
    async def test_oauth_reconfigure_adopts_id_on_legacy_entry(self) -> None:
        flow = _flow(config_entries.SOURCE_RECONFIGURE, {"bearer_token": TOKEN_A})
        res = await flow.async_oauth_create_entry(
            {"token": {"access_token": TOKEN_A, "refresh_token": "r"}}
        )
        assert res == {"reason": "reconfigure_successful"}
        assert _written(flow)["account_id"] == ID_A

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "source",
        [config_entries.SOURCE_REAUTH, config_entries.SOURCE_RECONFIGURE],
    )
    async def test_manual_paste_legacy_token_mismatch_aborts(self, source: str) -> None:
        flow, res = await TestManualPaste()._run(
            source, {"bearer_token": TOKEN_A}, TOKEN_B
        )
        assert res == {"reason": "wrong_account"}
        flow.hass.config_entries.async_update_entry.assert_not_called()

    @pytest.mark.asyncio
    async def test_manual_paste_legacy_same_sub_adopts(self) -> None:
        flow, res = await TestManualPaste()._run(
            config_entries.SOURCE_REAUTH, {"bearer_token": TOKEN_A}, TOKEN_A
        )
        assert res == {"reason": "reauth_successful"}
        assert _written(flow)["account_id"] == ID_A

    @pytest.mark.asyncio
    async def test_relogin_legacy_token_mismatch_errors(self) -> None:
        flow = await TestOptionsRelogin()._run({"bearer_token": TOKEN_A}, TOKEN_B)
        flow.hass.config_entries.async_update_entry.assert_not_called()
        assert flow.async_show_form.call_args.kwargs["errors"] == {
            "base": "wrong_account"
        }

    @pytest.mark.asyncio
    async def test_relogin_token_without_sub_keeps_stored_id(self) -> None:
        flow = await TestOptionsRelogin()._run({"account_id": ID_A}, TOKEN_NOSUB)
        written = flow.hass.config_entries.async_update_entry.call_args.kwargs["data"]
        assert written["account_id"] == ID_A

    @pytest.mark.asyncio
    async def test_relogin_unparseable_old_token_adopts(self) -> None:
        flow = await TestOptionsRelogin()._run({"bearer_token": "old"}, TOKEN_B)
        written = flow.hass.config_entries.async_update_entry.call_args.kwargs["data"]
        assert written["account_id"] == ID_B


class TestMigratedEntryStamp:
    def _run(self, data: dict) -> dict:
        flow = BoschCameraConfigFlow.__new__(BoschCameraConfigFlow)
        flow.async_create_entry = MagicMock(return_value={})
        legacy = SimpleNamespace(
            title="t", data=data, entry_id="L1", options={}, subentries={}
        )
        with patch(f"{MODULE}.legacy_subentries", return_value=[]):
            flow._create_migrated_entry(legacy)  # type: ignore[arg-type]
        return flow.async_create_entry.call_args.kwargs["data"]

    def test_derives_id_from_legacy_token(self) -> None:
        assert self._run({"bearer_token": TOKEN_A})["account_id"] == ID_A

    def test_keeps_existing_id(self) -> None:
        assert (
            self._run({"bearer_token": TOKEN_A, "account_id": ID_B})["account_id"]
            == ID_B
        )

    def test_unparseable_token_no_id(self) -> None:
        assert "account_id" not in self._run({"bearer_token": "old"})
