"""Upload a print to a printer's internal storage over its port-6000 file tunnel (#2762).

H2-series and P2S printers keep sliced files on internal eMMC. Their FTPS on
port 990 serves external storage only, so without a USB stick every ``STOR``
answers ``553`` and the FTPS dispatch cannot work at all. Bambu Studio sends to
these printers over a separate TLS service on port 6000 ("BambuTunnelLocal")
and starts the job from ``brtc://emmc/<name>``. This module speaks that upload.

The wire, as documented by ClusterM/open-bambu-networking (AGPL-3.0, research
notes ``06.04-port-6000.md`` and ``08.14-file-transfer.md``); this is an
independent Python implementation of those notes, no code was copied:

- Implicit TLS on 6000. Every frame is a 16-byte little-endian header
  (payload length, magic, sequence, 0) followed by the payload. The magic's
  byte 6 is the subchannel (1 login, 2 control), byte 7 the direction
  (1 client, 0 printer).
- Login on subchannel 1: ``bblp`` and the LAN access code, 8 bytes each,
  NUL padded. Then a stream setup (``mtype`` 12291) on subchannel 2, after
  which subchannel 2 carries JSON commands (``mtype`` 12289).
- ``cmdtype`` 7 asks which storages take uploads (``upload_storage``).
- ``cmdtype`` 5 uploads, all on one ``sequence``: an init the printer answers
  with ``result`` 1 (new) or 19 (exists, overwritten) and its chunk size in
  KiB, then every chunk back to back (JSON head, ``\\n\\n``, the bytes; the
  last carries the md5 of the whole file), then exactly one final reply with
  ``result`` 0. The P2S refuses a pipeline that waits for per-chunk replies
  (``-9203``), so nothing is awaited between chunks.

On A1 and P1 printers port 6000 is the camera, which is why the dispatcher only
comes here for a printer whose report sets ``fun`` bit 31 and whose media
ability names ``emmc``; everything else keeps FTPS exactly as before.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import ssl
import struct
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

logger = logging.getLogger(__name__)

TUNNEL_PORT = 6000

MAGIC_LOGIN_CLIENT = 0x0101013F
MAGIC_LOGIN_PRINTER = 0x0001013F
MAGIC_CTRL_CLIENT = 0x0102013F
MAGIC_CTRL_PRINTER = 0x0002013F

MTYPE_CTRL = 12289
MTYPE_SETUP = 12291

CMD_UPLOAD = 5
CMD_MEDIA_ABILITY = 7

RESULT_SUCCESS = 0
RESULT_CONTINUE = 1
RESULT_FILE_EXIST = 19

INTERNAL_STORAGE = "emmc"

# Bit 31 of the report's ``fun``: the printer serves the file tunnel and takes
# ``brtc://`` print URLs. Set on H2-series and P2S, absent on A1/P1 (which do
# not send ``fun`` at all).
FUN_FILE_TUNNEL_BIT = 1 << 31

_HEADER = struct.Struct("<IIII")
_SEPARATOR = b"\n\n"
_REPLY_TIMEOUT = 30.0
_MAX_FRAME = 16 * 1024 * 1024


class TunnelError(Exception):
    """The tunnel refused, broke or did not answer. ``result`` is the printer's code when it gave one."""

    def __init__(self, message: str, result: int | None = None):
        super().__init__(message)
        self.result = result


@dataclass(frozen=True)
class TunnelReply:
    login: bool = False
    mtype: int | None = None
    cmdtype: int | None = None
    sequence: int | None = None
    result: int | None = None
    reply: dict | None = None


def fun_has_file_tunnel(fun: object) -> bool | None:
    """Does a report's ``fun`` value say the printer has the file tunnel? None when unreadable."""
    try:
        value = fun if isinstance(fun, int) else int(str(fun).strip(), 16)
    except (TypeError, ValueError):
        return None
    return bool(value & FUN_FILE_TUNNEL_BIT)


def should_upload_over_tunnel(state: object | None) -> bool:
    """Should a dispatch to the printer in *state* go over the file tunnel instead of FTPS?

    Only on positive evidence from both sides: the report's ``fun`` says the
    printer has the tunnel, and the printer said its external slot is empty
    (FTPS would answer 553). With a stick in, FTPS stays, so nothing changes
    for setups that work today. Duck-typed on ``PrinterState``.
    """
    if state is None or getattr(state, "file_tunnel", None) is not True:
        return False
    return bool(getattr(state, "sdcard_reported", False)) and not getattr(state, "sdcard", False)


def internal_storage_url(filename: str) -> str:
    """The ``project_file`` URL for a file uploaded to internal storage."""
    return f"brtc://{INTERNAL_STORAGE}/{filename}"


def encode_frame(magic: int, seq: int, payload: bytes) -> bytes:
    return _HEADER.pack(len(payload), magic, seq & 0xFFFFFFFF, 0) + payload


def decode_frames(buf: bytes) -> tuple[list[tuple[int, bytes]], bytes]:
    """Whole frames at the front of *buf* as (magic, payload), and the unread rest."""
    frames: list[tuple[int, bytes]] = []
    view = memoryview(buf)
    pos = 0
    while len(buf) - pos >= _HEADER.size:
        length, magic, _seq, _reserved = _HEADER.unpack_from(view, pos)
        if length > _MAX_FRAME:
            raise TunnelError(f"tunnel frame of {length} bytes is not a file tunnel reply")
        end = pos + _HEADER.size + length
        if len(buf) < end:
            break
        frames.append((magic, bytes(view[pos + _HEADER.size : end])))
        pos = end
    return frames, bytes(view[pos:])


def parse_reply(payload: bytes) -> TunnelReply | None:
    """The JSON head of a control frame, or None for anything that is not one."""
    head = payload.split(_SEPARATOR, 1)[0]
    try:
        data = json.loads(head.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None

    def _int(key: str) -> int | None:
        value = data.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    reply = data.get("reply")
    return TunnelReply(
        mtype=_int("mtype"),
        cmdtype=_int("cmdtype"),
        sequence=_int("sequence"),
        result=_int("result"),
        reply=reply if isinstance(reply, dict) else None,
    )


def _ssl_context() -> ssl.SSLContext:
    # The printer's leaf is self-signed (CN=<serial>), as on FTPS and MQTT.
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


class FileTunnel:
    """One logged-in session on the printer's port-6000 file tunnel."""

    def __init__(self, ip_address: str, access_code: str, port: int = TUNNEL_PORT, timeout: float = _REPLY_TIMEOUT):
        self._ip = ip_address
        self._access_code = access_code
        self._port = port
        self._timeout = timeout
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._reader_task: asyncio.Task | None = None
        self._replies: list[TunnelReply] = []
        self._changed = asyncio.Event()
        self._failed: Exception | None = None
        self._frame_seq = 0
        self._cmd_seq = 0

    async def __aenter__(self) -> FileTunnel:
        await self.connect()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.close()

    async def connect(self) -> None:
        try:
            self._reader, self._writer = await asyncio.wait_for(
                asyncio.open_connection(self._ip, self._port, ssl=_ssl_context()), timeout=self._timeout
            )
        except (TimeoutError, OSError, ssl.SSLError) as e:
            raise TunnelError(
                f"could not open the file tunnel on {self._ip}:{self._port}: {e or type(e).__name__}"
            ) from e
        self._reader_task = asyncio.create_task(self._read_loop())
        try:
            login = self._access_code.encode("utf-8")[:8]
            self._send(MAGIC_LOGIN_CLIENT, b"bblp".ljust(8, b"\0") + login.ljust(8, b"\0"))
            await self._take(lambda r: r.login, "tunnel login")
            setup = {
                "sequence": 0,
                "mtype": MTYPE_SETUP,
                "req": {"t_av": 0, "mtype": MTYPE_CTRL, "peer_t": 3, "pid": "", "ver": ""},
            }
            self._send(MAGIC_CTRL_CLIENT, json.dumps(setup, separators=(",", ":")).encode())
            ack = await self._take(lambda r: r.mtype == MTYPE_SETUP, "tunnel setup")
            if ack.result != RESULT_SUCCESS:
                raise TunnelError(f"tunnel setup refused (result {ack.result}); check the access code", ack.result)
        except BaseException:
            await self.close()
            raise

    async def close(self) -> None:
        if self._reader_task is not None:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except (asyncio.CancelledError, Exception):
                pass
            self._reader_task = None
        if self._writer is not None:
            try:
                self._writer.close()
                await asyncio.wait_for(self._writer.wait_closed(), timeout=5)
            except (TimeoutError, OSError, ssl.SSLError):
                pass
            except Exception:  # noqa: BLE001 - closing must never raise
                pass
            self._writer = None

    async def _read_loop(self) -> None:
        assert self._reader is not None
        buf = b""
        try:
            while True:
                chunk = await self._reader.read(65536)
                if not chunk:
                    raise TunnelError(f"{self._ip}:{self._port} closed the file tunnel")
                frames, buf = decode_frames(buf + chunk)
                for magic, payload in frames:
                    if magic == MAGIC_LOGIN_PRINTER:
                        self._replies.append(TunnelReply(login=True))
                    elif magic == MAGIC_CTRL_PRINTER:
                        reply = parse_reply(payload)
                        if reply is not None:
                            self._replies.append(reply)
                if frames:
                    self._changed.set()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - surfaced to whoever waits next
            self._failed = e if isinstance(e, TunnelError) else TunnelError(f"file tunnel on {self._ip}: {e}")
            self._changed.set()

    def _send(self, magic: int, payload: bytes) -> None:
        if self._writer is None:
            raise TunnelError("file tunnel is not open")
        self._frame_seq = (self._frame_seq + 1) & 0xFFFFFFFF
        self._writer.write(encode_frame(magic, self._frame_seq, payload))

    async def _drain(self) -> None:
        assert self._writer is not None
        try:
            await self._writer.drain()
        except (OSError, ssl.SSLError) as e:
            raise TunnelError(f"file tunnel on {self._ip} broke while sending: {e}") from e

    async def _take(self, test: Callable[[TunnelReply], bool], what: str) -> TunnelReply:
        """The first reply passing *test*, dropping the stale ones queued before it."""
        await self._drain()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._timeout
        while True:
            for i, reply in enumerate(self._replies):
                if test(reply):
                    del self._replies[: i + 1]
                    return reply
            if self._failed is not None:
                raise TunnelError(f"{what}: {self._failed}")
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TunnelError(f"{what}: no answer from {self._ip}:{self._port} in {self._timeout:.0f} s")
            self._changed.clear()
            try:
                await asyncio.wait_for(self._changed.wait(), timeout=remaining)
            except TimeoutError:
                pass

    def _command(self, cmdtype: int, sequence: int, req: dict) -> bytes:
        return json.dumps(
            {"mtype": MTYPE_CTRL, "cmdtype": cmdtype, "sequence": sequence, "req": req}, separators=(",", ":")
        ).encode()

    def _next_sequence(self) -> int:
        self._cmd_seq += 1
        return self._cmd_seq

    async def upload_storages(self) -> list[str]:
        """Storages the printer takes uploads on (``cmdtype`` 7), e.g. ``["emmc", "udisk"]``."""
        seq = self._next_sequence()
        self._send(
            MAGIC_CTRL_CLIENT, self._command(CMD_MEDIA_ABILITY, seq, {"peer": "studio", "api_version": 3, "peer_t": 3})
        )
        reply = await self._take(lambda r: r.cmdtype == CMD_MEDIA_ABILITY and r.sequence == seq, "media ability")
        if reply.result != RESULT_SUCCESS:
            raise TunnelError(f"media ability refused (result {reply.result})", reply.result)
        body = reply.reply or {}
        storages = body.get("upload_storage")
        if not isinstance(storages, list):
            storages = body.get("storage")
        return [s for s in storages or [] if isinstance(s, str)]

    async def upload(
        self,
        local_path: Path,
        remote_name: str,
        storage: str = INTERNAL_STORAGE,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> None:
        """Send *local_path* into *storage* as *remote_name*; returns once the printer confirms all of it."""
        name = PurePosixPath(remote_name).name
        if not name:
            raise TunnelError(f"no file name in {remote_name!r}")
        body = await asyncio.to_thread(Path(local_path).read_bytes)
        total = len(body)
        md5 = hashlib.md5(body, usedforsecurity=False).hexdigest()
        seq = self._next_sequence()

        def ours(r: TunnelReply) -> bool:
            return r.cmdtype == CMD_UPLOAD and r.sequence == seq

        self._send(
            MAGIC_CTRL_CLIENT,
            self._command(CMD_UPLOAD, seq, {"type": "model", "storage": storage, "path": name, "total": total}),
        )
        init = await self._take(ours, f"upload {name}")
        if init.result not in (RESULT_CONTINUE, RESULT_FILE_EXIST):
            raise TunnelError(f"upload {name}: the printer refused it (result {init.result})", init.result)
        chunk_kib = (init.reply or {}).get("chunk_size")
        if not isinstance(chunk_kib, int) or chunk_kib <= 0:
            raise TunnelError(f"upload {name}: the printer gave no chunk size")
        chunk = chunk_kib * 1024
        offset = (init.reply or {}).get("offset") or 0
        if not isinstance(offset, int) or not 0 <= offset <= total:
            offset = 0

        frag_id = 0
        while True:
            piece = body[offset : offset + chunk]
            last = offset + len(piece) >= total
            req: dict = {"frag_id": frag_id, "offset": offset, "size": len(piece)}
            if last:
                req["file_md5"] = md5
            self._send(MAGIC_CTRL_CLIENT, self._command(CMD_UPLOAD, seq, req) + _SEPARATOR + piece)
            # Flow control only: drain() waits for the socket buffer, it does
            # not wait for a reply, which the pipeline must not do.
            await self._drain()
            offset += len(piece)
            frag_id += 1
            if progress_callback is not None:
                try:
                    progress_callback(offset, total)
                except Exception:  # noqa: BLE001 - progress is cosmetic
                    pass
            if last:
                break

        done = await self._take(lambda r: ours(r) and r.result != RESULT_CONTINUE, f"upload {name}")
        if done.result != RESULT_SUCCESS:
            raise TunnelError(f"upload {name}: the printer did not take it (result {done.result})", done.result)


async def upload_to_internal_storage(
    ip_address: str,
    access_code: str,
    local_path: Path,
    remote_name: str,
    progress_callback: Callable[[int, int], None] | None = None,
    timeout: float = _REPLY_TIMEOUT,
    port: int = TUNNEL_PORT,
) -> None:
    """Check the printer takes uploads on internal storage, then upload there. Raises TunnelError."""
    async with FileTunnel(ip_address, access_code, port=port, timeout=timeout) as tunnel:
        storages = await tunnel.upload_storages()
        if INTERNAL_STORAGE not in storages:
            raise TunnelError(f"printer does not take uploads on internal storage (offers {storages})")
        await tunnel.upload(local_path, remote_name, INTERNAL_STORAGE, progress_callback)
        logger.info(
            "Uploaded %s to %s internal storage over the file tunnel", PurePosixPath(remote_name).name, ip_address
        )
