"""Play audio through a camera's speaker (the camera's audio back channel).

Reimplements the push-to-talk media tunnel of the official Bosch app, but
feeds it from a file / TTS stream instead of a microphone. Wire format
(reconstructed from the decompiled app, see
``knowledge-base/audio-back-tunnel-protocol.md``):

1. ``GET /rcp.xml?command=0xff0c`` opens an RCP session (``<sessionid>``).
2. A raw TLS socket sends ``GET /media_tunnel/<sid>/02/00/01/01 HTTP/1.0``
   with HTTP Basic auth. The answer is not evaluated (the app ignores it too).
3. The same socket then carries packets: TPKT header (``03 00`` + length),
   RTP header (``80 00`` + seq + timestamp + ssrc) and 640 bytes of G.711
   mu-law, 8 kHz mono (80 ms of audio), paced in real time.
4. A keepalive (``command=0xffc2``) is sent every 5 s on a separate request.
5. ``command=0xff0d`` releases the session, then the socket is closed.

Only cameras reached through the local data interface are supported: that
source has a stable local password, so no cloud ``PUT /connection`` is needed
(which would rotate credentials and could disturb a running Frigate stream).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import os
import re
import struct
import time
from collections.abc import Iterator
from typing import TYPE_CHECKING

import aiohttp
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import DOMAIN
from .guards import _get_cam_lock
from .ldi_local import ldi_privacy_on, ldi_source
from .ldi_rest import async_get_camera_ssl_context

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .coordinator import BoschCameraCoordinator

_LOGGER = logging.getLogger(__name__)

# 640 bytes of 8 kHz mu-law = 80 ms per packet (what the app sends).
PAYLOAD_BYTES = 640
PACKET_INTERVAL = PAYLOAD_BYTES / 8000.0
# mu-law encoding of digital silence.
MULAW_SILENCE = 0xFF
# Hard limits so a bad source can neither run forever nor exhaust memory.
MAX_DURATION_S = 60
MAX_PCMU_BYTES = MAX_DURATION_S * 8000
KEEPALIVE_INTERVAL = 5.0
REQUEST_TIMEOUT = 8.0
CONVERT_TIMEOUT = 30.0
TAIL_GRACE = 0.5
TUNNEL_ANSWER_WAIT = 0.5

RCP_SESSION_PAYLOAD = (
    "0x0102004000000000040000000000000000010000000000000001000000000000"
)
_SESSION_ID_RE = re.compile(r"<sessionid>\s*(0x[0-9a-fA-F]+)\s*</sessionid>")
_NO_SESSION = "0x00000000"


class AudioBackError(Exception):
    """Playback failed; ``key`` is a translation key under ``exceptions``."""

    def __init__(self, key: str, detail: str = "") -> None:
        super().__init__(f"{key}: {detail}" if detail else key)
        self.key = key
        self.detail = detail


def build_packet(sequence: int, timestamp: int, ssrc: int, payload: bytes) -> bytes:
    """One TPKT + RTP framed audio packet (all fields big-endian)."""
    if not payload or len(payload) > 0xFFFF - 16:
        raise ValueError("payload size out of range")
    header = struct.pack(
        ">BBHBBHII",
        0x03,
        0x00,
        16 + len(payload),
        0x80,
        0x00,
        sequence & 0xFFFF,
        timestamp & 0xFFFFFFFF,
        ssrc & 0xFFFFFFFF,
    )
    return header + payload


def chunk_pcmu(data: bytes) -> Iterator[bytes]:
    """Split mu-law audio into 640-byte chunks; the last is padded with silence."""
    for start in range(0, len(data), PAYLOAD_BYTES):
        chunk = data[start : start + PAYLOAD_BYTES]
        if len(chunk) < PAYLOAD_BYTES:
            chunk += bytes([MULAW_SILENCE]) * (PAYLOAD_BYTES - len(chunk))
        yield chunk


def basic_auth(user: str, password: str) -> str:
    """HTTP Basic header value."""
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return f"Basic {token}"


async def convert_to_pcmu(source: str) -> bytes:
    """Decode any ffmpeg-readable source to raw 8 kHz mono mu-law.

    ``source`` is a local file path or an http(s) URL that the caller already
    validated. Output is capped at ``MAX_DURATION_S`` seconds.
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            # Only plain file/http(s) input: no concat:/subfile:/rtsp: tricks.
            "-protocol_whitelist",
            "file,http,https,tcp,tls,crypto",
            "-i",
            source,
            "-t",
            str(MAX_DURATION_S),
            "-vn",
            "-ar",
            "8000",
            "-ac",
            "1",
            "-f",
            "mulaw",
            "pipe:1",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError as err:  # ffmpeg missing / not executable
        raise AudioBackError("audio_convert_failed", type(err).__name__) from err
    try:
        async with asyncio.timeout(CONVERT_TIMEOUT):
            out, _ = await proc.communicate()
    except TimeoutError as err:
        await _kill(proc)
        raise AudioBackError("audio_convert_failed", "timeout") from err
    except asyncio.CancelledError:
        await _kill(proc)
        raise
    except OSError as err:
        raise AudioBackError("audio_convert_failed", type(err).__name__) from err
    if proc.returncode != 0 or not out:
        raise AudioBackError("audio_convert_failed", f"rc={proc.returncode}")
    return out[:MAX_PCMU_BYTES]


async def _kill(proc: asyncio.subprocess.Process) -> None:
    """Kill and reap a child (no zombies)."""
    with contextlib.suppress(ProcessLookupError):
        proc.kill()
    with contextlib.suppress(Exception):
        await proc.wait()


async def _rcp_get(
    hass: HomeAssistant,
    ip: str,
    user: str,
    password: str,
    query: str,
) -> tuple[int, str]:
    """One authenticated RCP GET; returns (status, body)."""
    ctx = await async_get_camera_ssl_context(hass)
    session = async_get_clientsession(hass)
    try:
        async with asyncio.timeout(REQUEST_TIMEOUT):
            async with session.get(
                f"https://{ip}/rcp.xml?{query}",
                headers={"Authorization": basic_auth(user, password)},
                ssl=ctx,
                allow_redirects=False,
            ) as resp:
                raw = await resp.content.read(4096) if resp.status == 200 else b""
                return resp.status, raw.decode("utf-8", errors="replace")
    except (TimeoutError, aiohttp.ClientError, OSError) as err:
        raise AudioBackError("audio_camera_unreachable", type(err).__name__) from err


async def _open_session(hass: HomeAssistant, ip: str, user: str, password: str) -> str:
    """Open the RCP session and return its id (``0x...``)."""
    status, body = await _rcp_get(
        hass,
        ip,
        user,
        password,
        f"command=0xff0c&direction=WRITE&type=P_OCTET&payload={RCP_SESSION_PAYLOAD}",
    )
    if status == 401:
        raise AudioBackError("audio_auth_rejected")
    match = _SESSION_ID_RE.search(body) if status == 200 else None
    _LOGGER.debug(
        "audio_back: session open http=%s session=%s",
        status,
        match.group(1) if match else None,
    )
    if match is None or match.group(1).lower() == _NO_SESSION:
        raise AudioBackError("audio_session_rejected", f"http={status}")
    return match.group(1)


async def _release_session(
    hass: HomeAssistant, ip: str, user: str, password: str, session_id: str
) -> None:
    """Best-effort ``0xff0d`` release; failures are ignored (app does the same)."""
    with contextlib.suppress(AudioBackError):
        await _rcp_get(
            hass,
            ip,
            user,
            password,
            f"command=0xff0d&direction=WRITE&type=P_OCTET&sessionid={session_id}",
        )


async def _keepalive(
    hass: HomeAssistant, ip: str, user: str, password: str, session_id: str
) -> None:
    """Send the 0xffc2 keepalive every 5 s until cancelled."""
    while True:
        await asyncio.sleep(KEEPALIVE_INTERVAL)
        status, _ = await _rcp_get(
            hass,
            ip,
            user,
            password,
            f"command=0xffc2&type=T_DWORD&direction=READ&sessionid={session_id}",
        )
        if status != 200:
            raise AudioBackError("audio_session_lost", f"keepalive http={status}")


async def _check_tunnel_answer(reader: asyncio.StreamReader) -> None:
    """Fail fast if the camera visibly refuses the tunnel.

    The app never reads the answer, so silence is the normal case: wait only
    briefly. An HTTP error status or an immediate close means rejection.
    """
    try:
        head = await asyncio.wait_for(reader.read(64), TUNNEL_ANSWER_WAIT)
    except (TimeoutError, OSError) as err:
        _LOGGER.debug("audio_back: tunnel stays open (%s)", type(err).__name__)
        return
    _LOGGER.debug("audio_back: tunnel answer %r", head[:64])
    if not head:
        raise AudioBackError("audio_session_rejected", "tunnel closed")
    match = re.match(rb"HTTP/\d\.\d (\d{3})", head)
    if match and not match.group(1).startswith(b"2"):
        raise AudioBackError(
            "audio_session_rejected", f"tunnel http={match.group(1).decode()}"
        )


async def play_pcmu(
    hass: HomeAssistant,
    ip: str,
    user: str,
    password: str,
    pcmu: bytes,
) -> None:
    """Stream mu-law audio into the camera's speaker, then close the session."""
    if not pcmu:
        raise AudioBackError("audio_convert_failed", "empty audio")
    ctx = await async_get_camera_ssl_context(hass)
    session_id = await _open_session(hass, ip, user, password)
    writer: asyncio.StreamWriter | None = None
    keepalive: asyncio.Task[None] | None = None
    try:
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                reader, writer = await asyncio.open_connection(
                    ip, 443, ssl=ctx, server_hostname=ip
                )
                request = (
                    f"GET /media_tunnel/{session_id[2:]}/02/00/01/01 HTTP/1.0\r\n"
                    f"Authorization: {basic_auth(user, password)}\r\n\r\n"
                )
                writer.write(request.encode("ascii"))
                await writer.drain()
        except (TimeoutError, OSError) as err:
            raise AudioBackError(
                "audio_camera_unreachable", type(err).__name__
            ) from err
        await _check_tunnel_answer(reader)

        keepalive = asyncio.create_task(
            _keepalive(hass, ip, user, password, session_id)
        )
        ssrc = int.from_bytes(os.urandom(4), "big")
        started = time.monotonic()
        for seq, chunk in enumerate(chunk_pcmu(pcmu)):
            if keepalive.done():
                # The keepalive loop only ends by failing: surface its error.
                raise keepalive.exception() or AudioBackError("audio_session_lost")
            ts = seq * PAYLOAD_BYTES  # RTP clock = 8 kHz sample count
            try:
                writer.write(build_packet(seq, ts, ssrc, chunk))
                await asyncio.wait_for(writer.drain(), REQUEST_TIMEOUT)
            except (TimeoutError, OSError) as err:
                raise AudioBackError("audio_session_lost", type(err).__name__) from err
            # Real-time pacing, anchored to the start (no drift).
            delay = started + (seq + 1) * PACKET_INTERVAL - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
        # Let the camera play out what it still has buffered before closing.
        await asyncio.sleep(TAIL_GRACE)
    finally:
        try:
            if keepalive is not None:
                keepalive.cancel()
                # return_exceptions: an unexpected task error must not skip
                # the cleanup below, and an outer cancel still propagates.
                await asyncio.gather(keepalive, return_exceptions=True)
            if writer is not None:
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()
        finally:
            # Shielded so a cancelled service call still frees the camera session.
            await asyncio.shield(_release_session(hass, ip, user, password, session_id))


async def _resolve_source(hass: HomeAssistant, media_content_id: str) -> str:
    """Turn a media id into something ffmpeg may read.

    Accepted: ``media-source://`` ids (covers TTS and the media folder) and
    absolute local paths inside ``allowlist_external_dirs``. Arbitrary
    http(s) URLs are deliberately not accepted: they would let any service
    caller make Home Assistant fetch internal addresses (SSRF).
    """
    if media_content_id.startswith("media-source://"):
        from homeassistant.components import media_source
        from homeassistant.components.media_player.browse_media import (
            async_process_play_media_url,
        )

        try:
            play = await media_source.async_resolve_media(hass, media_content_id, None)
        except media_source.Unresolvable as err:
            raise AudioBackError("audio_media_unresolvable", str(err)[:120]) from err
        url = async_process_play_media_url(hass, play.url, allow_relative_url=False)
        if not url.startswith(("http://", "https://")):
            raise AudioBackError("audio_media_unsupported")
        return url
    if os.path.isabs(media_content_id):
        if not await hass.async_add_executor_job(
            hass.config.is_allowed_path, media_content_id
        ):
            raise AudioBackError("audio_path_not_allowed")
        if not await hass.async_add_executor_job(os.path.isfile, media_content_id):
            raise AudioBackError("audio_media_unresolvable", "file not found")
        return media_content_id
    raise AudioBackError("audio_media_unsupported")


def _speaker_level_entity(hass: HomeAssistant, cam_id: str) -> tuple[str, float]:
    """Entity id and current value of the camera's speaker-level number.

    The entity is disabled by default; `play_audio` with a volume needs it
    enabled, because it both sets the level and restores the previous one.
    """
    entity_id = er.async_get(hass).async_get_entity_id(
        "number", DOMAIN, f"bosch_shc_camera_{cam_id}_speaker_level"
    )
    state = hass.states.get(entity_id) if entity_id else None
    try:
        current = float(state.state) if state is not None else None
    except ValueError:
        current = None
    if entity_id is None or current is None or not 0 <= current <= 100:
        raise AudioBackError("audio_volume_unavailable")
    return entity_id, current


async def _set_speaker_level(hass: HomeAssistant, entity_id: str, value: float) -> None:
    await hass.services.async_call(
        "number",
        "set_value",
        {"entity_id": entity_id, "value": value},
        blocking=True,
    )


async def async_play_on_camera(
    hass: HomeAssistant,
    coordinator: BoschCameraCoordinator,
    cam_id: str,
    media_content_id: str,
    volume: float | None = None,
) -> None:
    """Resolve, convert and play ``media_content_id`` on one camera's speaker.

    With ``volume`` (0-100) the speaker level is set for the playback and the
    previous level restored afterwards, also when the playback fails.
    """
    source = ldi_source(coordinator, cam_id)
    if source is None:
        raise AudioBackError("audio_needs_local_interface")
    if ldi_privacy_on(coordinator, cam_id) is True:
        raise AudioBackError("audio_privacy_on")
    lock = _get_cam_lock(coordinator, "_audio_back_locks", cam_id)
    if lock.locked():
        raise AudioBackError("audio_busy")
    async with lock:
        ip, user, password = source
        src = await _resolve_source(hass, media_content_id)
        pcmu = await convert_to_pcmu(src)
        if ldi_privacy_on(coordinator, cam_id) is True:  # changed while converting
            raise AudioBackError("audio_privacy_on")
        if volume is None:
            await play_pcmu(hass, ip, user, password, pcmu)
            return
        # Read under the lock, right before the change, so the restore target
        # is the level that is current for this playback.
        entity_id, previous = _speaker_level_entity(hass, cam_id)
        try:
            await _set_speaker_level(hass, entity_id, volume)
            await play_pcmu(hass, ip, user, password, pcmu)
        finally:
            try:
                await asyncio.shield(_set_speaker_level(hass, entity_id, previous))
            except (HomeAssistantError, OSError):
                _LOGGER.warning(
                    "audio_back: could not restore speaker level %s for %s",
                    previous,
                    cam_id[:8],
                )
