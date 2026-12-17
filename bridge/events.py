"""Hub de eventos em tempo real (WebSocket /ws/events + SSE /api/events) com coalescência por tópico.

Substitui o polling HTTP intenso do dock e dos Browser Sources (/stage, /libras,
/cameras/grid, /tv, /poll, /chat, /chat/featured). Cada assinante guarda apenas
um conjunto de tópicos sujos + um asyncio.Event: múltiplos eventos em rajada são
coalescidos em uma única entrega, sem fila ilimitada e sem backpressure sobre o
event loop (recurso crítico do pipeline de áudio PCM).

Por que `/ws/events` é o transporte padrão dos overlays/dock:
Em HTTP/1.1, o Chromium/CEF do OBS impõe limite de 6 sockets simultâneos por origem
(`localhost:3333`). Se 6 Browser Sources mantiverem `EventSource` HTTP aberto, qualquer
`fetch()` ou novo overlay trava aguardando socket livre. WebSockets têm limite próprio
(255/origem) e encerramento imediato em disconnect/shutdown. `/api/events` (SSE) continua
disponível para integrações externas e probes.
"""
import asyncio
import json
from typing import Callable, Dict, Iterable, Optional, Set


class _Subscriber:
    __slots__ = ("topics", "dirty", "wakeup", "loop", "closed")

    def __init__(self, topics: Set[str], loop: asyncio.AbstractEventLoop):
        self.topics = set(topics)
        self.dirty: Set[str] = set()
        self.wakeup = asyncio.Event()
        self.loop = loop
        self.closed = False

    def wake(self):
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self.loop:
            self.wakeup.set()
        else:
            try:
                self.loop.call_soon_threadsafe(self.wakeup.set)
            except RuntimeError:
                pass

    def mark(self, topics: Iterable[str]):
        if self.closed:
            return
        matched = False
        for t in topics:
            if t == "all":
                self.dirty.update(self.topics)
                matched = True
            elif t in self.topics:
                self.dirty.add(t)
                matched = True
        if matched:
            self.wake()

    def close(self):
        self.closed = True
        self.wake()


class EventHub:
    """Pub/sub leve com coalescência por tópico para /ws/events e /api/events."""

    def __init__(self):
        self._subs: Set[_Subscriber] = set()

    @property
    def subscriber_count(self) -> int:
        return len(self._subs)

    def notify(self, *topics: str):
        if not topics or not self._subs:
            return
        for sub in list(self._subs):
            sub.mark(topics)

    def close_all(self):
        """Encerra todos os assinantes ativos imediatamente (usado no shutdown)."""
        for sub in list(self._subs):
            sub.close()

    async def stream(
        self,
        topics: Set[str],
        builders: Dict[str, Callable[[], dict]],
        keepalive_s: float = 15.0,
        check_interval_s: float = 1.0,
        max_events: Optional[int] = None,
    ):
        """Async generator no formato text/event-stream (SSE).

        Nota: não chama `req.is_disconnected()` aqui — o `StreamingResponse` do
        Starlette já monitora `http.disconnect` em paralelo e cancela o generator.
        """
        loop = asyncio.get_running_loop()
        valid_topics = {t for t in topics if t in builders}
        if not valid_topics:
            valid_topics = {"status"} if "status" in builders else set(builders.keys())

        sub = _Subscriber(valid_topics, loop)
        self._subs.add(sub)
        last_serialized: Dict[str, str] = {}
        sent = 0
        last_activity = loop.time()
        wait_step = min(keepalive_s, check_interval_s) if check_interval_s > 0 else keepalive_s

        try:
            for topic in sorted(valid_topics):
                raw = json.dumps(builders[topic](), ensure_ascii=False)
                last_serialized[topic] = raw
                yield f"event: {topic}\ndata: {raw}\n\n"
                sent += 1
                last_activity = loop.time()
                if max_events is not None and sent >= max_events:
                    return

            while not sub.closed:
                woken_by_notify = False
                try:
                    await asyncio.wait_for(sub.wakeup.wait(), timeout=wait_step)
                    woken_by_notify = True
                except asyncio.TimeoutError:
                    pass

                if sub.closed:
                    break

                if woken_by_notify:
                    sub.wakeup.clear()
                    pending = sorted(sub.dirty)
                    sub.dirty.clear()
                else:
                    pending = sorted(valid_topics)

                emitted_any = False
                for topic in pending:
                    builder = builders.get(topic)
                    if not builder:
                        continue
                    raw = json.dumps(builder(), ensure_ascii=False)
                    if not woken_by_notify and raw == last_serialized.get(topic):
                        continue
                    last_serialized[topic] = raw
                    yield f"event: {topic}\ndata: {raw}\n\n"
                    sent += 1
                    emitted_any = True
                    last_activity = loop.time()
                    if max_events is not None and sent >= max_events:
                        return

                if not emitted_any and (loop.time() - last_activity) >= keepalive_s:
                    yield ": keepalive\n\n"
                    last_activity = loop.time()
        except asyncio.CancelledError:
            raise
        finally:
            sub.closed = True
            self._subs.discard(sub)

    async def serve_websocket(
        self,
        ws,
        topics: Set[str],
        builders: Dict[str, Callable[[], dict]],
        check_interval_s: float = 1.0,
    ):
        """Entrega snapshots e atualizações coalescidas por WebSocket (/ws/events)."""
        loop = asyncio.get_running_loop()
        valid_topics = {t for t in topics if t in builders}
        if not valid_topics:
            valid_topics = {"status"} if "status" in builders else set(builders.keys())

        sub = _Subscriber(valid_topics, loop)
        self._subs.add(sub)
        last_serialized: Dict[str, str] = {}

        async def _reader():
            try:
                while not sub.closed:
                    await ws.receive_text()
            except Exception:
                sub.close()

        reader_task = loop.create_task(_reader())
        try:
            for topic in sorted(valid_topics):
                payload = builders[topic]()
                raw = json.dumps(payload, ensure_ascii=False)
                last_serialized[topic] = raw
                await asyncio.wait_for(
                    ws.send_text(json.dumps({"event": topic, "data": payload}, ensure_ascii=False)),
                    timeout=2.0,
                )

            while not sub.closed:
                woken_by_notify = False
                try:
                    await asyncio.wait_for(sub.wakeup.wait(), timeout=check_interval_s)
                    woken_by_notify = True
                except asyncio.TimeoutError:
                    pass

                if sub.closed:
                    break

                if woken_by_notify:
                    sub.wakeup.clear()
                    pending = sorted(sub.dirty)
                    sub.dirty.clear()
                else:
                    pending = sorted(valid_topics)

                for topic in pending:
                    builder = builders.get(topic)
                    if not builder:
                        continue
                    payload = builder()
                    raw = json.dumps(payload, ensure_ascii=False)
                    if not woken_by_notify and raw == last_serialized.get(topic):
                        continue
                    last_serialized[topic] = raw
                    await asyncio.wait_for(
                        ws.send_text(json.dumps({"event": topic, "data": payload}, ensure_ascii=False)),
                        timeout=2.0,
                    )
        except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
            pass
        finally:
            sub.closed = True
            self._subs.discard(sub)
            if not reader_task.done():
                reader_task.cancel()
                try:
                    await reader_task
                except (asyncio.CancelledError, Exception):
                    pass


events_hub = EventHub()
