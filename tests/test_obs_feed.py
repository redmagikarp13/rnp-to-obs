"""Testes do framing binário + hub WS do feed para o plugin nativo OBS (Fase 1 T1/T2)."""
import asyncio
import json
import struct
import unittest

import obs_feed


class FramingTests(unittest.TestCase):
    def test_video_roundtrip(self):
        payload = b'\x00' * 16
        buf = obs_feed.pack_video('cam-w_a', 123456789, 320, 180, 0, payload)
        d = obs_feed.unpack(buf)
        self.assertEqual(d['type'], 1)
        self.assertEqual(d['id'], 'cam-w_a')
        self.assertEqual(d['pts_us'], 123456789)
        self.assertEqual((d['w'], d['h'], d['fmt']), (320, 180, 0))
        self.assertEqual(d['payload'], payload)

    def test_audio_roundtrip(self):
        payload = struct.pack('<4f', 0.1, -0.1, 0.2, -0.2)
        buf = obs_feed.pack_audio('master', 42, 48000, 1, payload)
        d = obs_feed.unpack(buf)
        self.assertEqual(d['type'], 2)
        self.assertEqual(d['id'], 'master')
        self.assertEqual(d['rate'], 48000)
        self.assertEqual(d['channels'], 1)
        self.assertEqual(d['payload'], payload)

    def test_header_little_endian_layout(self):
        buf = obs_feed.pack_video('x', 1, 2, 3, 0, b'')
        self.assertEqual(buf[0], 1)
        self.assertEqual(struct.unpack_from('<H', buf, 1)[0], 1)  # id_len
        self.assertEqual(buf[3:4], b'x')


class _FakeWs:
    def __init__(self, gate: asyncio.Event | None = None, fail_after: int | None = None):
        self.texts: list[str] = []
        self.binaries: list[bytes] = []
        self.gate = gate
        self.fail_after = fail_after
        self._count = 0

    async def send_text(self, data: str):
        await self._step()
        self.texts.append(data)

    async def send_bytes(self, data: bytes):
        await self._step()
        self.binaries.append(data)

    async def _step(self):
        if self.gate is not None:
            await self.gate.wait()
        self._count += 1
        if self.fail_after is not None and self._count > self.fail_after:
            raise RuntimeError("socket closed")


class HubBackpressureTests(unittest.IsolatedAsyncioTestCase):
    async def test_slow_client_drops_oldest_video_without_blocking_fast_client(self):
        hub = obs_feed.ObsFeedHub(video_queue_max=2, priority_queue_max=8)
        gate = asyncio.Event()
        slow = _FakeWs(gate=gate)
        fast = _FakeWs()
        hub.attach(slow)
        hub.attach(fast)

        # Envia 5 frames de vídeo + 1 controle enquanto 'slow' está bloqueado
        for i in range(5):
            hub.media(obs_feed.pack_video('cam-1', i, 16, 16, 0, bytes([i])))
        hub.control({"type": "catalog", "sources": []})
        hub.media(obs_feed.pack_audio('master', 99, 48000, 1, b'\x01\x02\x03\x04'))

        await asyncio.sleep(0.05)
        # Cliente rápido já recebeu tudo sem ser bloqueado pelo lento
        self.assertEqual(len(fast.texts), 1)
        self.assertEqual(json.loads(fast.texts[0])["type"], "catalog")
        fast_pts = [obs_feed.unpack(b)["pts_us"] for b in fast.binaries]
        self.assertIn(99, fast_pts)

        # Libera cliente lento: controle + áudio preservados, vídeo manteve apenas os mais recentes
        gate.set()
        await asyncio.sleep(0.05)
        self.assertEqual(len(slow.texts), 1)
        slow_unpacked = [obs_feed.unpack(b) for b in slow.binaries]
        slow_audio = [u for u in slow_unpacked if u["type"] == obs_feed.AUDIO]
        slow_video = [u for u in slow_unpacked if u["type"] == obs_feed.VIDEO]
        self.assertEqual(len(slow_audio), 1)
        self.assertLessEqual(len(slow_video), 3)  # 1 em voo no gate + até 2 na fila
        self.assertEqual(slow_video[-1]["pts_us"], 4)  # frame mais recente preservado
        self.assertGreaterEqual(hub.stats()["video_drops"], 2)

        hub.detach(slow)
        hub.detach(fast)
        self.assertEqual(hub.stats()["clients"], 0)

    async def test_broken_client_is_detached_automatically(self):
        hub = obs_feed.ObsFeedHub()
        broken = _FakeWs(fail_after=0)
        hub.attach(broken)
        hub.control({"type": "ping"})
        await asyncio.sleep(0.05)
        self.assertEqual(hub.stats()["clients"], 0)
