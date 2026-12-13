"""Audio back channel (GitHub #93): play a file / TTS through the camera speaker.

Pins the wire format reconstructed from the Bosch app (TPKT+RTP framing,
640-byte mu-law payloads), the RCP session open/release/keepalive requests,
the playback lifecycle (cleanup on every exit path), media resolution limits
(no arbitrary URLs), and the play_audio service guards. The camera-side
behaviour is not covered here: it needs a live camera.
"""

from __future__ import annotations

import asyncio
import shutil
import struct
import wave
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.bosch_smart_camera import audio_back
from custom_components.bosch_smart_camera.audio_back import (
    AudioBackError,
    build_packet,
    chunk_pcmu,
)

MOD = "custom_components.bosch_smart_camera.audio_back"
IP = "10.0.0.50"
USER = "localuser"
PW = "test-pw"  # fake


class TestBuildPacket:
    def test_header_layout_for_640_bytes(self) -> None:
        """App example: `03 00 02 90 80 00 ...` (0x290 = 16 + 640)."""
        pkt = build_packet(1, 640, 0xAABBCCDD, bytes(640))
        assert pkt[:6] == bytes([0x03, 0x00, 0x02, 0x90, 0x80, 0x00])
        assert struct.unpack(">BBHBBHII", pkt[:16]) == (
            3,
            0,
            656,
            0x80,
            0,
            1,
            640,
            0xAABBCCDD,
        )
        assert len(pkt) == 16 + 640

    def test_sequence_and_timestamp_wrap(self) -> None:
        pkt = build_packet(0x10001, 0x1_0000_0005, 1, b"\xff")
        _, _, _, _, _, seq, ts, _ = struct.unpack(">BBHBBHII", pkt[:16])
        assert (seq, ts) == (1, 5)

    @pytest.mark.parametrize("payload", [b"", bytes(70000)])
    def test_rejects_bad_payload_size(self, payload: bytes) -> None:
        with pytest.raises(ValueError):
            build_packet(0, 0, 0, payload)


class TestChunking:
    def test_exact_multiple(self) -> None:
        chunks = list(chunk_pcmu(bytes(1280)))
        assert [len(c) for c in chunks] == [640, 640]

    def test_last_chunk_padded_with_mulaw_silence(self) -> None:
        chunks = list(chunk_pcmu(b"\x01" * 700))
        assert len(chunks) == 2
        assert chunks[1][:60] == b"\x01" * 60
        assert chunks[1][60:] == b"\xff" * 580

    def test_empty(self) -> None:
        assert list(chunk_pcmu(b"")) == []


class TestConvert:
    """Process handling is mocked (CI has no ffmpeg); real runs are skipif-guarded."""

    async def _convert_with(self, out: bytes, rc: int) -> bytes:
        proc = MagicMock()
        proc.communicate = AsyncMock(return_value=(out, b""))
        proc.returncode = rc
        with patch(
            f"{MOD}.asyncio.create_subprocess_exec", AsyncMock(return_value=proc)
        ) as spawn:
            result = await audio_back.convert_to_pcmu("/x.wav")
        args = spawn.await_args.args
        assert args[0] == "ffmpeg"
        assert ("-protocol_whitelist", "file,http,https,tcp,tls,crypto") == (
            args[4],
            args[5],
        )
        assert args[args.index("-ar") + 1] == "8000"
        assert args[args.index("-f") + 1] == "mulaw"
        return result

    async def test_success_returns_output(self) -> None:
        assert await self._convert_with(b"\x01" * 100, 0) == b"\x01" * 100

    async def test_output_is_capped(self) -> None:
        big = bytes(audio_back.MAX_PCMU_BYTES + 500)
        assert len(await self._convert_with(big, 0)) == audio_back.MAX_PCMU_BYTES

    @pytest.mark.parametrize(("out", "rc"), [(b"x", 1), (b"", 0)])
    async def test_failure_or_empty_output(self, out: bytes, rc: int) -> None:
        with pytest.raises(AudioBackError) as err:
            await self._convert_with(out, rc)
        assert err.value.key == "audio_convert_failed"

    @pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
    async def test_wav_to_8k_mono_mulaw(self, tmp_path: Path) -> None:
        wav = tmp_path / "a.wav"
        with wave.open(str(wav), "wb") as w:
            w.setnchannels(2)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(bytes(16000 * 4))  # 1 s stereo 16 kHz silence
        out = await audio_back.convert_to_pcmu(str(wav))
        assert abs(len(out) - 8000) < 200  # ~1 s at 8 kHz, 1 byte/sample

    @pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
    async def test_garbage_raises(self, tmp_path: Path) -> None:
        bad = tmp_path / "b.wav"
        bad.write_bytes(b"not audio at all")
        with pytest.raises(AudioBackError) as err:
            await audio_back.convert_to_pcmu(str(bad))
        assert err.value.key == "audio_convert_failed"

    async def test_missing_ffmpeg_binary(self) -> None:
        with patch(
            f"{MOD}.asyncio.create_subprocess_exec", side_effect=FileNotFoundError
        ):
            with pytest.raises(AudioBackError) as err:
                await audio_back.convert_to_pcmu("/x.wav")
        assert err.value.key == "audio_convert_failed"

    @pytest.mark.parametrize(
        ("exc", "expected"),
        [
            (OSError("pipe"), AudioBackError),
            (asyncio.CancelledError(), asyncio.CancelledError),
        ],
    )
    async def test_communicate_errors(self, exc: BaseException, expected: type) -> None:
        proc = MagicMock()
        proc.communicate = AsyncMock(side_effect=exc)
        proc.wait = AsyncMock()
        with (
            patch(
                f"{MOD}.asyncio.create_subprocess_exec",
                AsyncMock(return_value=proc),
            ),
            pytest.raises(expected),
        ):
            await audio_back.convert_to_pcmu("/x.wav")
        if isinstance(exc, asyncio.CancelledError):
            proc.kill.assert_called_once()  # child reaped on cancel

    async def test_timeout_kills_child(self) -> None:
        proc = MagicMock()
        proc.communicate = AsyncMock(side_effect=TimeoutError)
        proc.wait = AsyncMock()
        with (
            patch(
                f"{MOD}.asyncio.create_subprocess_exec",
                AsyncMock(return_value=proc),
            ),
            pytest.raises(AudioBackError),
        ):
            await audio_back.convert_to_pcmu("/x.wav")
        proc.kill.assert_called_once()
        proc.wait.assert_awaited()


def _resp(status: int, text: str = "") -> MagicMock:
    resp = MagicMock()
    resp.status = status
    resp.content.read = AsyncMock(return_value=text.encode())
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=resp)
    cm.__aexit__ = AsyncMock(return_value=None)
    return cm


class TestRcp:
    async def test_open_session_parses_id_and_sends_basic_auth(self) -> None:
        session = MagicMock()
        session.get = MagicMock(
            return_value=_resp(200, "<rcp><sessionid>0x1a2b3c4d</sessionid></rcp>")
        )
        with (
            patch(f"{MOD}.async_get_clientsession", return_value=session),
            patch(f"{MOD}.async_get_camera_ssl_context", AsyncMock()),
        ):
            sid = await audio_back._open_session(MagicMock(), IP, USER, PW)
        assert sid == "0x1a2b3c4d"
        url = session.get.call_args.args[0]
        assert url.startswith(f"https://{IP}/rcp.xml?command=0xff0c&direction=WRITE")
        assert session.get.call_args.kwargs["headers"]["Authorization"].startswith(
            "Basic "
        )
        assert session.get.call_args.kwargs["allow_redirects"] is False

    @pytest.mark.parametrize(
        ("status", "body", "key"),
        [
            (401, "", "audio_auth_rejected"),
            (200, "<sessionid>0x00000000</sessionid>", "audio_session_rejected"),
            (200, "no id here", "audio_session_rejected"),
            (500, "", "audio_session_rejected"),
        ],
    )
    async def test_open_session_failures(
        self, status: int, body: str, key: str
    ) -> None:
        session = MagicMock()
        session.get = MagicMock(return_value=_resp(status, body))
        with (
            patch(f"{MOD}.async_get_clientsession", return_value=session),
            patch(f"{MOD}.async_get_camera_ssl_context", AsyncMock()),
            pytest.raises(AudioBackError) as err,
        ):
            await audio_back._open_session(MagicMock(), IP, USER, PW)
        assert err.value.key == key

    async def test_network_error_is_unreachable(self) -> None:
        session = MagicMock()
        session.get = MagicMock(side_effect=OSError("down"))
        with (
            patch(f"{MOD}.async_get_clientsession", return_value=session),
            patch(f"{MOD}.async_get_camera_ssl_context", AsyncMock()),
            pytest.raises(AudioBackError) as err,
        ):
            await audio_back._rcp_get(MagicMock(), IP, USER, PW, "command=0x1")
        assert err.value.key == "audio_camera_unreachable"

    async def test_release_swallows_errors(self) -> None:
        with patch(
            f"{MOD}._rcp_get", AsyncMock(side_effect=AudioBackError("x"))
        ) as get:
            await audio_back._release_session(MagicMock(), IP, USER, PW, "0xab")
        assert "command=0xff0d" in get.call_args.args[4]
        assert "sessionid=0xab" in get.call_args.args[4]

    async def test_keepalive_failure_raises(self) -> None:
        with (
            patch(f"{MOD}.KEEPALIVE_INTERVAL", 0),
            patch(f"{MOD}._rcp_get", AsyncMock(return_value=(500, ""))),
            pytest.raises(AudioBackError) as err,
        ):
            await audio_back._keepalive(MagicMock(), IP, USER, PW, "0xab")
        assert err.value.key == "audio_session_lost"


def _silent_reader(answer: bytes | None = None) -> MagicMock:
    """Reader whose read() hangs (camera silent, the normal case) or answers."""
    reader = MagicMock()

    async def read(_n: int) -> bytes:
        if answer is None:
            await asyncio.sleep(3600)
        return answer or b""

    reader.read = read
    return reader


class _Writer:
    def __init__(self, fail_after: int | None = None) -> None:
        self.data: list[bytes] = []
        self.closed = False
        self._fail_after = fail_after

    def write(self, b: bytes) -> None:
        self.data.append(b)

    async def drain(self) -> None:
        if self._fail_after is not None and len(self.data) > self._fail_after:
            raise ConnectionResetError

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        return None


class TestPlay:
    def _patches(self, writer: _Writer, release: AsyncMock) -> list[Any]:
        async def forever(*_a: object) -> None:
            await asyncio.sleep(3600)

        return [
            patch(f"{MOD}.PACKET_INTERVAL", 0),
            patch(f"{MOD}.TAIL_GRACE", 0),
            patch(f"{MOD}.TUNNEL_ANSWER_WAIT", 0.01),
            patch(f"{MOD}.async_get_camera_ssl_context", AsyncMock()),
            patch(f"{MOD}._open_session", AsyncMock(return_value="0xcafe0001")),
            patch(f"{MOD}._release_session", release),
            patch(f"{MOD}._keepalive", forever),
            patch(
                f"{MOD}.asyncio.open_connection",
                AsyncMock(return_value=(_silent_reader(), writer)),
            ),
        ]

    async def test_sends_request_then_framed_chunks_and_cleans_up(self) -> None:
        writer = _Writer()
        release = AsyncMock()
        ps = self._patches(writer, release)
        for p in ps:
            p.start()
        try:
            await audio_back.play_pcmu(MagicMock(), IP, USER, PW, bytes(1300))
        finally:
            for p in ps:
                p.stop()
        request = writer.data[0].decode()
        assert request.startswith("GET /media_tunnel/cafe0001/02/00/01/01 HTTP/1.0")
        assert "Authorization: Basic " in request
        packets = writer.data[1:]
        assert len(packets) == 3  # 1300 bytes -> 640 + 640 + 20 (padded)
        seqs = [struct.unpack(">BBHBBHII", p[:16])[5] for p in packets]
        stamps = [struct.unpack(">BBHBBHII", p[:16])[6] for p in packets]
        ssrcs = {struct.unpack(">BBHBBHII", p[:16])[7] for p in packets}
        assert seqs == [0, 1, 2]
        assert stamps == [0, 640, 1280]
        assert len(ssrcs) == 1
        assert all(len(p) == 656 for p in packets)
        assert writer.closed
        release.assert_awaited_once()

    async def test_socket_error_mid_stream_still_releases(self) -> None:
        writer = _Writer(fail_after=1)
        release = AsyncMock()
        ps = self._patches(writer, release)
        for p in ps:
            p.start()
        try:
            with pytest.raises(AudioBackError) as err:
                await audio_back.play_pcmu(MagicMock(), IP, USER, PW, bytes(4000))
        finally:
            for p in ps:
                p.stop()
        assert err.value.key == "audio_session_lost"
        assert writer.closed
        release.assert_awaited_once()

    async def test_connect_failure_releases_session(self) -> None:
        release = AsyncMock()
        with (
            patch(f"{MOD}.async_get_camera_ssl_context", AsyncMock()),
            patch(f"{MOD}._open_session", AsyncMock(return_value="0xcafe0001")),
            patch(f"{MOD}._release_session", release),
            patch(f"{MOD}.asyncio.open_connection", AsyncMock(side_effect=OSError)),
            pytest.raises(AudioBackError) as err,
        ):
            await audio_back.play_pcmu(MagicMock(), IP, USER, PW, bytes(640))
        assert err.value.key == "audio_camera_unreachable"
        release.assert_awaited_once()

    async def test_empty_audio_rejected_before_any_request(self) -> None:
        with patch(f"{MOD}._open_session", AsyncMock()) as op:
            with pytest.raises(AudioBackError):
                await audio_back.play_pcmu(MagicMock(), IP, USER, PW, b"")
        op.assert_not_called()

    async def test_keepalive_death_aborts_playback(self) -> None:
        writer = _Writer()
        release = AsyncMock()

        async def dies(*_a: object) -> None:
            raise AudioBackError("audio_session_lost", "keepalive http=500")

        ps = self._patches(writer, release)
        ps[0] = patch(f"{MOD}.PACKET_INTERVAL", 0.001)  # let the keepalive task run
        ps[6] = patch(f"{MOD}._keepalive", dies)
        for p in ps:
            p.start()
        try:
            with pytest.raises(AudioBackError) as err:
                await audio_back.play_pcmu(MagicMock(), IP, USER, PW, bytes(640 * 50))
        finally:
            for p in ps:
                p.stop()
        assert err.value.key == "audio_session_lost"
        release.assert_awaited_once()


class TestResolveSource:
    async def test_arbitrary_url_rejected(self) -> None:
        for bad in ("http://169.254.169.254/x", "https://example.org/a.mp3", "a.mp3"):
            with pytest.raises(AudioBackError) as err:
                await audio_back._resolve_source(MagicMock(), bad)
            assert err.value.key == "audio_media_unsupported"

    async def test_path_outside_allowlist_rejected(self) -> None:
        hass = MagicMock()
        hass.async_add_executor_job = AsyncMock(return_value=False)
        with pytest.raises(AudioBackError) as err:
            await audio_back._resolve_source(hass, "/etc/passwd")
        assert err.value.key == "audio_path_not_allowed"

    async def test_allowed_missing_file(self) -> None:
        hass = MagicMock()
        hass.async_add_executor_job = AsyncMock(side_effect=[True, False])
        with pytest.raises(AudioBackError) as err:
            await audio_back._resolve_source(hass, "/media/none.mp3")
        assert err.value.key == "audio_media_unresolvable"

    async def test_allowed_file_returned(self) -> None:
        hass = MagicMock()
        hass.async_add_executor_job = AsyncMock(return_value=True)
        assert await audio_back._resolve_source(hass, "/media/a.mp3") == "/media/a.mp3"

    async def test_media_source_unresolvable_wrapped(self) -> None:
        from homeassistant.components import media_source

        with patch.object(
            media_source,
            "async_resolve_media",
            AsyncMock(side_effect=media_source.Unresolvable("nope")),
        ):
            with pytest.raises(AudioBackError) as err:
                await audio_back._resolve_source(
                    MagicMock(), "media-source://tts/x?message=hi"
                )
        assert err.value.key == "audio_media_unresolvable"

    async def test_media_source_resolved_to_processed_url(self) -> None:
        from homeassistant.components import media_source

        play = SimpleNamespace(url="/api/tts_proxy/x.mp3")
        with (
            patch.object(
                media_source, "async_resolve_media", AsyncMock(return_value=play)
            ),
            patch(
                "homeassistant.components.media_player.browse_media."
                "async_process_play_media_url",
                return_value="http://ha.local:8123/api/tts_proxy/x.mp3?authSig=s",
            ) as proc,
        ):
            out = await audio_back._resolve_source(
                MagicMock(), "media-source://tts/x?message=hi"
            )
        assert out.startswith("http://ha.local:8123/api/tts_proxy/")
        assert proc.call_args.kwargs["allow_relative_url"] is False


def _coord(source: Any = (IP, USER, PW), privacy: bool | None = False) -> Any:
    return SimpleNamespace(), source, privacy


class TestPlayOnCamera:
    async def _run(
        self,
        *,
        source: Any = (IP, USER, PW),
        privacy: bool | None = False,
        coord: Any = None,
    ) -> tuple[AsyncMock, AsyncMock, AsyncMock]:
        coord = coord or SimpleNamespace()
        resolve = AsyncMock(return_value="/media/a.mp3")
        convert = AsyncMock(return_value=bytes(640))
        play = AsyncMock()
        with (
            patch(f"{MOD}.ldi_source", return_value=source),
            patch(f"{MOD}.ldi_privacy_on", return_value=privacy),
            patch(f"{MOD}._resolve_source", resolve),
            patch(f"{MOD}.convert_to_pcmu", convert),
            patch(f"{MOD}.play_pcmu", play),
        ):
            await audio_back.async_play_on_camera(MagicMock(), coord, "cam1", "/x")
        return resolve, convert, play

    async def test_happy_path(self) -> None:
        resolve, convert, play = await self._run()
        resolve.assert_awaited_once()
        convert.assert_awaited_once_with("/media/a.mp3")
        assert play.await_args.args[1:4] == (IP, USER, PW)

    async def test_requires_local_interface(self) -> None:
        with pytest.raises(AudioBackError) as err:
            await self._run(source=None)
        assert err.value.key == "audio_needs_local_interface"

    async def test_privacy_blocks(self) -> None:
        with pytest.raises(AudioBackError) as err:
            await self._run(privacy=True)
        assert err.value.key == "audio_privacy_on"

    async def test_unknown_privacy_is_allowed(self) -> None:
        await self._run(privacy=None)

    async def test_second_call_while_playing_is_busy(self) -> None:
        coord = SimpleNamespace()
        gate = asyncio.Event()

        async def slow_play(*_a: object) -> None:
            await gate.wait()

        with (
            patch(f"{MOD}.ldi_source", return_value=(IP, USER, PW)),
            patch(f"{MOD}.ldi_privacy_on", return_value=False),
            patch(f"{MOD}._resolve_source", AsyncMock(return_value="/m.mp3")),
            patch(f"{MOD}.convert_to_pcmu", AsyncMock(return_value=bytes(640))),
            patch(f"{MOD}.play_pcmu", slow_play),
        ):
            first = asyncio.create_task(
                audio_back.async_play_on_camera(MagicMock(), coord, "cam1", "/x")
            )
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            with pytest.raises(AudioBackError) as err:
                await audio_back.async_play_on_camera(MagicMock(), coord, "cam1", "/x")
            assert err.value.key == "audio_busy"
            gate.set()
            await first
            # lock is released afterwards
            await audio_back.async_play_on_camera(MagicMock(), coord, "cam1", "/x")


class TestVolume:
    """`volume`: set the speaker level for the playback, restore it after."""

    def _hass(self, state: str | None = "50", entity: str | None = "number.spk") -> Any:
        hass = MagicMock()
        hass.services.async_call = AsyncMock()
        hass.states.get = MagicMock(
            return_value=None if state is None else SimpleNamespace(state=state)
        )
        reg = MagicMock()
        reg.async_get_entity_id = MagicMock(return_value=entity)
        self._reg = reg
        return hass

    async def _play(self, hass: Any, play: AsyncMock, volume: float | None) -> None:
        with (
            patch(f"{MOD}.er.async_get", return_value=self._reg),
            patch(f"{MOD}.ldi_source", return_value=(IP, USER, PW)),
            patch(f"{MOD}.ldi_privacy_on", return_value=False),
            patch(f"{MOD}._resolve_source", AsyncMock(return_value="/a")),
            patch(f"{MOD}.convert_to_pcmu", AsyncMock(return_value=bytes(640))),
            patch(f"{MOD}.play_pcmu", play),
        ):
            await audio_back.async_play_on_camera(
                hass, SimpleNamespace(), "cam1", "/x", volume=volume
            )

    def _levels(self, hass: Any) -> list[float]:
        return [c.args[2]["value"] for c in hass.services.async_call.await_args_list]

    async def test_sets_then_restores(self) -> None:
        hass = self._hass("50")
        await self._play(hass, AsyncMock(), 15)
        assert self._levels(hass) == [15, 50.0]
        assert self._reg.async_get_entity_id.call_args.args[2] == (
            "bosch_shc_camera_cam1_speaker_level"
        )

    async def test_restores_when_playback_fails(self) -> None:
        hass = self._hass("50")
        play = AsyncMock(side_effect=AudioBackError("audio_session_lost"))
        with pytest.raises(AudioBackError):
            await self._play(hass, play, 15)
        assert self._levels(hass) == [15, 50.0]

    async def test_restore_failure_is_only_logged(self) -> None:
        hass = self._hass("50")
        hass.services.async_call = AsyncMock(
            side_effect=[None, HomeAssistantError("x")]
        )
        await self._play(hass, AsyncMock(), 15)

    async def test_set_failure_prevents_playback(self) -> None:
        hass = self._hass("50")
        hass.services.async_call = AsyncMock(
            side_effect=[HomeAssistantError("x"), None]
        )
        play = AsyncMock()
        with pytest.raises(HomeAssistantError):
            await self._play(hass, play, 15)
        play.assert_not_awaited()
        assert self._levels(hass) == [15, 50.0]  # restore attempted anyway

    @pytest.mark.parametrize(
        ("state", "entity"),
        [
            ("50", None),
            (None, "number.spk"),
            ("unavailable", "number.spk"),
            ("nan", "number.spk"),
            ("250", "number.spk"),
        ],
    )
    async def test_needs_enabled_entity(
        self, state: str | None, entity: str | None
    ) -> None:
        hass = self._hass(state, entity)
        play = AsyncMock()
        with pytest.raises(AudioBackError) as err:
            await self._play(hass, play, 15)
        assert err.value.key == "audio_volume_unavailable"
        play.assert_not_awaited()
        hass.services.async_call.assert_not_awaited()

    async def test_no_volume_leaves_level_alone(self) -> None:
        hass = self._hass("50")
        await self._play(hass, AsyncMock(), None)
        hass.services.async_call.assert_not_awaited()


class TestService:
    """Service handler: argument validation, admin gate, error translation."""

    def _handler(self, coord: Any) -> Any:
        from custom_components.bosch_smart_camera import services

        hass = MagicMock()
        entry = SimpleNamespace(runtime_data=coord)
        hass.config_entries.async_loaded_entries = MagicMock(return_value=[entry])
        hass.services.has_service = MagicMock(return_value=False)
        registered: dict[str, Any] = {}
        hass.services.async_register = MagicMock(
            side_effect=lambda _d, name, fn, *a, **k: registered.__setitem__(name, fn)
        )
        services._register_services(hass)
        return hass, registered["play_audio"]

    def _call(self, **data: Any) -> Any:
        return SimpleNamespace(data=data, context=SimpleNamespace(user_id=None))

    async def test_registered_and_not_admin_wrapped(self) -> None:
        _, handler = self._handler(SimpleNamespace(camera_entities={}))
        assert handler.__name__ == "handle_play_audio"

    async def test_unknown_camera(self) -> None:
        from homeassistant.exceptions import ServiceValidationError

        _, handler = self._handler(SimpleNamespace(camera_entities={}))
        with pytest.raises(ServiceValidationError):
            await handler(self._call(entity_id="camera.x", media_content_id="/a"))

    @pytest.mark.parametrize(
        "data", [{"media_content_id": "/a"}, {"entity_id": "camera.x"}]
    )
    async def test_missing_arguments(self, data: dict[str, str]) -> None:
        from homeassistant.exceptions import ServiceValidationError

        _, handler = self._handler(SimpleNamespace(camera_entities={}))
        with pytest.raises(ServiceValidationError):
            await handler(self._call(**data))

    async def test_non_admin_user_rejected(self) -> None:
        from homeassistant.exceptions import Unauthorized

        hass, handler = self._handler(SimpleNamespace(camera_entities={}))
        user = SimpleNamespace(is_admin=False)
        hass.auth.async_get_user = AsyncMock(return_value=user)
        call = SimpleNamespace(
            data={"entity_id": "camera.x", "media_content_id": "/a"},
            context=SimpleNamespace(user_id="abc"),
        )
        with pytest.raises(Unauthorized):
            await handler(call)

    async def test_error_is_translated(self) -> None:
        cam = SimpleNamespace(entity_id="camera.front")
        coord = SimpleNamespace(camera_entities={"cam1": cam})
        _, handler = self._handler(coord)
        with patch(
            "custom_components.bosch_smart_camera.audio_back.async_play_on_camera",
            AsyncMock(side_effect=AudioBackError("audio_privacy_on")),
        ):
            with pytest.raises(HomeAssistantError) as err:
                await handler(
                    self._call(entity_id=["camera.front"], media_content_id="/a")
                )
        assert err.value.translation_key == "audio_privacy_on"

    async def test_success_calls_player_with_cam_id(self) -> None:
        cam = SimpleNamespace(entity_id="camera.front")
        coord = SimpleNamespace(camera_entities={"cam1": cam})
        _hass, handler = self._handler(coord)
        with patch(
            "custom_components.bosch_smart_camera.audio_back.async_play_on_camera",
            AsyncMock(),
        ) as play:
            await handler(self._call(entity_id="camera.front", media_content_id="/a"))
        assert play.await_args.args[1:] == (coord, "cam1", "/a")

    @pytest.mark.parametrize("volume", [-1, 101, True, "loud"])
    async def test_invalid_volume_rejected(self, volume: Any) -> None:
        from homeassistant.exceptions import ServiceValidationError

        cam = SimpleNamespace(entity_id="camera.front")
        _hass, handler = self._handler(SimpleNamespace(camera_entities={"c": cam}))
        with pytest.raises(ServiceValidationError) as err:
            await handler(
                self._call(
                    entity_id="camera.front", media_content_id="/a", volume=volume
                )
            )
        assert err.value.translation_key == "audio_volume_invalid"

    async def test_volume_is_passed_on(self) -> None:
        cam = SimpleNamespace(entity_id="camera.front")
        coord = SimpleNamespace(camera_entities={"cam1": cam})
        _hass, handler = self._handler(coord)
        with patch(
            "custom_components.bosch_smart_camera.audio_back.async_play_on_camera",
            AsyncMock(),
        ) as play:
            await handler(
                self._call(entity_id="camera.front", media_content_id="/a", volume=40)
            )
        assert play.await_args.kwargs == {"volume": 40}

    async def test_skips_unloaded_entry_and_other_cameras(self) -> None:
        other = SimpleNamespace(entity_id="camera.other")
        front = SimpleNamespace(entity_id="camera.front")
        coord = SimpleNamespace(camera_entities={"cam0": other, "cam1": front})
        hass, handler = self._handler(coord)
        hass.config_entries.async_loaded_entries = MagicMock(
            return_value=[
                SimpleNamespace(runtime_data=None),
                SimpleNamespace(runtime_data=coord),
            ]
        )
        with patch(
            "custom_components.bosch_smart_camera.audio_back.async_play_on_camera",
            AsyncMock(),
        ) as play:
            await handler(self._call(entity_id="camera.front", media_content_id="/a"))
        assert play.await_args.args[2] == "cam1"


class TestTunnelAnswer:
    async def test_silence_is_fine(self) -> None:
        with patch(f"{MOD}.TUNNEL_ANSWER_WAIT", 0.01):
            await audio_back._check_tunnel_answer(_silent_reader())

    async def test_http_ok_is_fine(self) -> None:
        await audio_back._check_tunnel_answer(_silent_reader(b"HTTP/1.0 200 OK\r\n"))

    @pytest.mark.parametrize(
        "answer", [b"HTTP/1.0 403 Forbidden\r\n", b"HTTP/1.1 500 x", b""]
    )
    async def test_refusal_or_close_raises(self, answer: bytes) -> None:
        with pytest.raises(AudioBackError) as err:
            await audio_back._check_tunnel_answer(_silent_reader(answer))
        assert err.value.key == "audio_session_rejected"

    async def test_read_error_is_ignored(self) -> None:
        reader = MagicMock()
        reader.read = AsyncMock(side_effect=ConnectionResetError)
        await audio_back._check_tunnel_answer(reader)

    async def test_refusal_during_play_releases_session(self) -> None:
        writer = _Writer()
        release = AsyncMock()
        with (
            patch(f"{MOD}.async_get_camera_ssl_context", AsyncMock()),
            patch(f"{MOD}._open_session", AsyncMock(return_value="0xcafe0001")),
            patch(f"{MOD}._release_session", release),
            patch(
                f"{MOD}.asyncio.open_connection",
                AsyncMock(
                    return_value=(_silent_reader(b"HTTP/1.0 403 no\r\n"), writer)
                ),
            ),
            pytest.raises(AudioBackError),
        ):
            await audio_back.play_pcmu(MagicMock(), IP, USER, PW, bytes(640))
        assert writer.closed
        release.assert_awaited_once()


class TestPrivacyRecheck:
    async def test_privacy_switched_on_during_conversion(self) -> None:
        states = iter([False, True])
        with (
            patch(f"{MOD}.ldi_source", return_value=(IP, USER, PW)),
            patch(f"{MOD}.ldi_privacy_on", side_effect=lambda *_a: next(states)),
            patch(f"{MOD}._resolve_source", AsyncMock(return_value="/m.mp3")),
            patch(f"{MOD}.convert_to_pcmu", AsyncMock(return_value=bytes(640))),
            patch(f"{MOD}.play_pcmu", AsyncMock()) as play,
            pytest.raises(AudioBackError) as err,
        ):
            await audio_back.async_play_on_camera(
                MagicMock(), SimpleNamespace(), "cam1", "/x"
            )
        assert err.value.key == "audio_privacy_on"
        play.assert_not_called()


class TestResolvedUrlScheme:
    async def test_non_http_resolved_url_rejected(self) -> None:
        from homeassistant.components import media_source

        play = SimpleNamespace(url="file:///etc/passwd")
        with (
            patch.object(
                media_source, "async_resolve_media", AsyncMock(return_value=play)
            ),
            patch(
                "homeassistant.components.media_player.browse_media."
                "async_process_play_media_url",
                return_value="file:///etc/passwd",
            ),
            pytest.raises(AudioBackError) as err,
        ):
            await audio_back._resolve_source(MagicMock(), "media-source://x/y")
        assert err.value.key == "audio_media_unsupported"
