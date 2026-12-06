"""#92: go2rtc is the single reader of a LOCAL (TLS-proxy) session.

A Gen1 Eyes Outdoor serves one RTSP session; HA's HLS worker next to go2rtc
broke both ("Invalid data found when processing input") and the integration
fell back to REMOTE. `lan_restream_url` registers the front-door in go2rtc
(`ldi_<id8>_lan`) so `stream_source()` can return go2rtc's restream.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from custom_components.bosch_smart_camera import ldi_go2rtc
from tests.test_camera import CAM_ID, _make_camera, _make_coord
from tests.test_ldi_go2rtc import CAM, FakeGo2rtc, _coord

FRONT_DOOR = "rtsp://127.0.0.1:5000/rtsp_tunnel?inst=1"
RESTREAM = "rtsp://127.0.0.1:18554/ldi_11111111_lan"
PATCH_TARGET = "custom_components.bosch_smart_camera.camera.lan_restream_url"


class TestLanRestreamUrl:
    @pytest.mark.asyncio
    async def test_registers_variant_with_timeout_and_no_backchannel(self) -> None:
        fake = FakeGo2rtc()
        url = await ldi_go2rtc.lan_restream_url(_coord(fake), CAM, FRONT_DOOR)  # type: ignore[arg-type]
        assert url == RESTREAM
        # Own stream: the main `ldi_` stream (LDI cameras) is untouched.
        assert fake.streams == {
            "ldi_11111111_lan": [f"{FRONT_DOOR}#backchannel=0#timeout=20"]
        }

    @pytest.mark.asyncio
    async def test_go2rtc_missing_returns_none(self) -> None:
        assert await ldi_go2rtc.lan_restream_url(_coord(None), CAM, FRONT_DOOR) is None  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_force_ignores_failure_backoff(self) -> None:
        fake = FakeGo2rtc()
        coord = _coord(fake)
        fake.down = True
        assert await ldi_go2rtc.lan_restream_url(coord, CAM, FRONT_DOOR) is None  # type: ignore[arg-type]
        fake.down = False
        # Inside the backoff window: a plain call still returns None ...
        assert await ldi_go2rtc.lan_restream_url(coord, CAM, FRONT_DOOR) is None  # type: ignore[arg-type]
        # ... but the session-bound call from stream_source() retries.
        url = await ldi_go2rtc.lan_restream_url(coord, CAM, FRONT_DOOR, force=True)  # type: ignore[arg-type]
        assert url == RESTREAM

    @pytest.mark.asyncio
    async def test_unregister_removes_the_lan_variant(self) -> None:
        fake = FakeGo2rtc()
        coord = _coord(fake)
        await ldi_go2rtc.lan_restream_url(coord, CAM, FRONT_DOOR)  # type: ignore[arg-type]
        await ldi_go2rtc.unregister_stream(coord, CAM)  # type: ignore[arg-type]
        assert fake.streams == {}


class TestStreamSourceLocal:
    @pytest.mark.asyncio
    async def test_local_returns_go2rtc_restream(self) -> None:
        from custom_components.bosch_smart_camera.camera import BoschCamera

        coord = _make_coord(
            live_connections={
                CAM_ID: {"_connection_type": "LOCAL", "rtspsUrl": FRONT_DOOR}
            }
        )
        cam = _make_camera(coord=coord)
        with patch(PATCH_TARGET, new=AsyncMock(return_value=RESTREAM)) as lan:
            assert await BoschCamera.stream_source(cam) == RESTREAM
        lan.assert_awaited_once_with(coord, CAM_ID, FRONT_DOOR, force=True)
        assert cam.stream_options == {"rtsp_transport": "tcp"}

    @pytest.mark.asyncio
    async def test_local_without_go2rtc_reads_front_door(self) -> None:
        from custom_components.bosch_smart_camera.camera import BoschCamera

        coord = _make_coord(
            live_connections={
                CAM_ID: {"_connection_type": "LOCAL", "rtspsUrl": FRONT_DOOR}
            }
        )
        cam = _make_camera(coord=coord)
        with patch(PATCH_TARGET, new=AsyncMock(return_value=None)):
            assert await BoschCamera.stream_source(cam) == FRONT_DOOR

    @pytest.mark.asyncio
    async def test_remote_never_uses_the_lan_restream(self) -> None:
        from custom_components.bosch_smart_camera.camera import BoschCamera

        url = "rtsps://cloud.example/stream"
        coord = _make_coord(
            live_connections={CAM_ID: {"_connection_type": "REMOTE", "rtspsUrl": url}}
        )
        cam = _make_camera(coord=coord)
        with patch(PATCH_TARGET, new=AsyncMock(return_value=RESTREAM)) as lan:
            assert await BoschCamera.stream_source(cam) == url
        lan.assert_not_awaited()
