"""Framing binário + hub WS do feed para o plugin nativo OBS (spec §4)."""
import asyncio
from collections import deque
import json
import struct
from typing import Dict, Optional, Tuple

VIDEO, AUDIO = 1, 2
VIDEO_QUEUE_MAX = 4
PRIORITY_QUEUE_MAX = 64


def pack_video(id: str, pts_us: int, w: int, h: int, fmt: int, payload: bytes) -> bytes:
    """Empacota frame de vídeo com header little-endian (type=1)."""
    ib = id.encode("utf-8")
    return struct.pack("<BH", VIDEO, len(ib)) + ib + struct.pack("<QIIB", pts_us, w, h, fmt) + payload


def pack_audio(id: str, pts_us: int, rate: int, channels: int, payload: bytes) -> bytes:
    """Empacota bloco de áudio PCM Float32 com header little-endian (type=2)."""
    ib = id.encode("utf-8")
    return struct.pack("<BH", AUDIO, len(ib)) + ib + struct.pack("<QIB", pts_us, rate, channels) + payload


def unpack(buf: bytes) -> dict:
    """Desempacota mensagem binária de vídeo ou áudio para dict."""
    t, n = struct.unpack_from("<BH", buf, 0)
    off = 3
    id_str = buf[off:off + n].decode("utf-8")
    off += n
    if t == VIDEO:
        pts, w, h, fmt = struct.unpack_from("<QIIB", buf, off)
        off += 17
        return {"type": t, "id": id_str, "pts_us": pts, "w": w, "h": h, "fmt": fmt, "payload": buf[off:]}
    pts, rate, ch = struct.unpack_from("<QIB", buf, off)
    off += 13
    return {"type": t, "id": id_str, "pts_us": pts, "rate": rate, "channels": ch, "payload": buf[off:]}


class _ClientFeed:
    """Estado de envio por cliente OBS: fila prioritária (controle/áudio) + vídeo drop-oldest."""

    __slots__ = ("priority", "video", "wakeup", "sender", "sent", "video_drops", "priority_drops")

    def __init__(self, video_max: int, priority_max: int):
        self.priority: deque[Tuple[bool, object]] = deque()
        self.video: deque[Tuple[bool, bytes]] = deque()
        self.wakeup = asyncio.Event()
        self.sender: Optional[asyncio.Task] = None
        self.sent = 0
        self.video_drops = 0
        self.priority_drops = 0


class ObsFeedHub:
    """Hub WebSocket com backpressure por cliente e ordenação FIFO garantida.

    Spec §4: vídeo descarta frames antigos quando o cliente não drena (prioriza frescor);
    controle JSON e áudio PCM entram em fila prioritária separada. Um único sender por
    cliente evita explosão de tasks e entregas fora de ordem.
    """

    def __init__(self, video_queue_max: int = VIDEO_QUEUE_MAX, priority_queue_max: int = PRIORITY_QUEUE_MAX):
        self.video_queue_max = max(1, int(video_queue_max))
        self.priority_queue_max = max(1, int(priority_queue_max))
        self._feeds: Dict[object, _ClientFeed] = {}

    @property
    def clients(self):
        return set(self._feeds.keys())

    def attach(self, ws):
        if ws in self._feeds:
            return
        feed = _ClientFeed(self.video_queue_max, self.priority_queue_max)
        self._feeds[ws] = feed
        try:
            loop = asyncio.get_running_loop()
            feed.sender = loop.create_task(self._sender_loop(ws, feed))
        except RuntimeError:
            feed.sender = None

    def detach(self, ws):
        feed = self._feeds.pop(ws, None)
        if feed and feed.sender:
            try:
                current = asyncio.current_task()
            except RuntimeError:
                current = None
            if feed.sender is not current and not feed.sender.done():
                feed.sender.cancel()

    def _ensure_sender(self, ws, feed: _ClientFeed):
        if feed.sender is None or feed.sender.done():
            try:
                loop = asyncio.get_running_loop()
                feed.sender = loop.create_task(self._sender_loop(ws, feed))
            except RuntimeError:
                pass

    def _enqueue_priority(self, ws, feed: _ClientFeed, binary: bool, payload):
        if len(feed.priority) >= self.priority_queue_max:
            feed.priority.popleft()
            feed.priority_drops += 1
        feed.priority.append((binary, payload))
        self._ensure_sender(ws, feed)
        feed.wakeup.set()

    def _enqueue_video(self, ws, feed: _ClientFeed, payload: bytes):
        if len(feed.video) >= self.video_queue_max:
            feed.video.popleft()
            feed.video_drops += 1
        feed.video.append((True, payload))
        self._ensure_sender(ws, feed)
        feed.wakeup.set()

    def control(self, msg: dict):
        data = json.dumps(msg)
        for ws, feed in list(self._feeds.items()):
            self._enqueue_priority(ws, feed, False, data)

    def media(self, buf: bytes):
        is_video = bool(buf) and buf[0] == VIDEO
        for ws, feed in list(self._feeds.items()):
            if is_video:
                self._enqueue_video(ws, feed, buf)
            else:
                self._enqueue_priority(ws, feed, True, buf)

    async def _sender_loop(self, ws, feed: _ClientFeed):
        try:
            while ws in self._feeds:
                while feed.priority or feed.video:
                    if feed.priority:
                        binary, payload = feed.priority.popleft()
                    else:
                        binary, payload = feed.video.popleft()
                    if binary:
                        await ws.send_bytes(payload)
                    else:
                        await ws.send_text(payload)
                    feed.sent += 1
                feed.wakeup.clear()
                if not feed.priority and not feed.video:
                    await feed.wakeup.wait()
        except asyncio.CancelledError:
            raise
        except Exception:
            self.detach(ws)

    def stats(self) -> dict:
        return {
            "clients": len(self._feeds),
            "sent": sum(f.sent for f in self._feeds.values()),
            "video_drops": sum(f.video_drops for f in self._feeds.values()),
            "priority_drops": sum(f.priority_drops for f in self._feeds.values()),
        }


hub = ObsFeedHub()
