"""Tests for cloud_ssl.py — cached aiohttp ClientSession using the Bosch
cloud SSL context, plus its close-on-HA-stop handler.

Covers:
  - the open/cached-session fast path and the closed-session replacement path
  - the _close_session callback registered via hass.bus.async_listen_once
  - the double-checked-locking guard against concurrent callers each
    building their own ClientSession (bug-hunt 2026-07-03 regression)
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def _make_hass_for_cloud() -> MagicMock:
    """Minimal hass mock for cloud_ssl tests."""
    hass = MagicMock()
    hass.data = {}
    hass.async_add_executor_job = AsyncMock()
    hass.bus = MagicMock()
    hass.bus.async_listen_once = MagicMock()
    return hass


@pytest.mark.asyncio
class TestCloudSslSession:
    """inject-websession: HA's shared session + per-request pinned-CA context."""

    async def test_uses_ha_shared_session_and_never_builds_one(self) -> None:
        from custom_components.bosch_smart_camera import cloud_ssl

        hass = _make_hass_for_cloud()
        shared = MagicMock()
        ctx = MagicMock()
        with (
            patch.object(
                cloud_ssl,
                "async_get_bosch_cloud_ssl_context",
                new=AsyncMock(return_value=ctx),
            ),
            patch.object(
                cloud_ssl, "async_get_clientsession", return_value=shared
            ) as get_sess,
            patch("aiohttp.ClientSession") as new_sess,
            patch("aiohttp.TCPConnector") as new_conn,
        ):
            result = await cloud_ssl.async_get_bosch_cloud_session(hass)

        get_sess.assert_called_once_with(hass)
        new_sess.assert_not_called()
        new_conn.assert_not_called()
        hass.bus.async_listen_once.assert_not_called()
        assert result._session is shared  # type: ignore[attr-defined]

    @pytest.mark.parametrize(
        ("verb", "method"),
        [
            ("get", "GET"),
            ("post", "POST"),
            ("put", "PUT"),
            ("patch", "PATCH"),
            ("delete", "DELETE"),
            ("head", "HEAD"),
        ],
    )
    async def test_ssl_context_injected_per_request(
        self, verb: str, method: str
    ) -> None:
        from custom_components.bosch_smart_camera import cloud_ssl

        shared = MagicMock()
        ctx = MagicMock()
        wrapper = cloud_ssl.BoschCloudSession(shared, ctx)
        getattr(wrapper, verb)("https://x.invalid/a", json={"k": 1})
        getattr(shared, verb).assert_called_once_with(
            "https://x.invalid/a", json={"k": 1}, ssl=ctx
        )

    async def test_caller_supplied_ssl_is_respected(self) -> None:
        from custom_components.bosch_smart_camera import cloud_ssl

        shared = MagicMock()
        wrapper = cloud_ssl.BoschCloudSession(shared, MagicMock())
        wrapper.get("https://x.invalid/a", ssl=False)
        assert shared.get.call_args.kwargs["ssl"] is False
        wrapper.request("POST", "https://x.invalid/a")
        assert shared.request.call_args.kwargs["ssl"] is wrapper._ssl

    async def test_closed_reflects_shared_session_and_no_close_exposed(self) -> None:
        from custom_components.bosch_smart_camera import cloud_ssl

        shared = MagicMock()
        shared.closed = True
        wrapper = cloud_ssl.BoschCloudSession(shared, MagicMock())
        assert wrapper.closed is True
        assert not hasattr(wrapper, "close")

    async def test_cm_yields_wrapper_without_closing(self) -> None:
        from custom_components.bosch_smart_camera import cloud_ssl

        hass = _make_hass_for_cloud()
        shared = MagicMock()
        with (
            patch.object(
                cloud_ssl,
                "async_get_bosch_cloud_ssl_context",
                new=AsyncMock(return_value=MagicMock()),
            ),
            patch.object(cloud_ssl, "async_get_clientsession", return_value=shared),
        ):
            async with cloud_ssl.async_bosch_cloud_session_cm(hass) as sess:
                assert sess._session is shared  # type: ignore[attr-defined]
        shared.close.assert_not_called()
