"""Testes do hub SSE (/api/events), hardening de /api/pcm_playback e assets autocontidos."""
import asyncio
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from bridge.events import EventHub
import server


class EventHubTests(unittest.IsolatedAsyncioTestCase):
    async def test_initial_snapshot_and_coalesced_updates(self):
        hub = EventHub()
        counter = {"n": 0}

        def build_status():
            counter["n"] += 1
            return {"seq": counter["n"]}

        gen = hub.stream({"status"}, {"status": build_status}, keepalive_s=5.0, max_events=2)
        first = await gen.__anext__()
        self.assertIn("event: status\n", first)
        self.assertIn('"seq": 1', first)
        self.assertEqual(hub.subscriber_count, 1)

        # Múltiplas notificações em rajada devem coalescer em uma única entrega
        hub.notify("status")
        hub.notify("status")
        hub.notify("chat")  # tópico não assinado -> ignorado
        second = await gen.__anext__()
        self.assertIn("event: status\n", second)
        self.assertIn('"seq": 2', second)

        with self.assertRaises(StopAsyncIteration):
            await gen.__anext__()
        self.assertEqual(hub.subscriber_count, 0)

    async def test_keepalive_on_timeout(self):
        hub = EventHub()
        gen = hub.stream({"status"}, {"status": lambda: {"ok": True}}, keepalive_s=0.02)
        first = await gen.__anext__()
        self.assertIn("event: status", first)
        ka = await gen.__anext__()
        self.assertEqual(ka, ": keepalive\n\n")
        await gen.aclose()
        self.assertEqual(hub.subscriber_count, 0)


class ApiEventsAndHardeningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg_patch = patch.object(server, 'CONFIG_FILE', os.path.join(self.tmp.name, 'config.json'))
        self.cfg_patch.start()
        self.state = server.BridgeState()
        self.state_patch = patch.object(server, 'state', self.state)
        self.state_patch.start()
        self.client = TestClient(server.app)

    def tearDown(self):
        self.state_patch.stop()
        self.cfg_patch.stop()
        self.tmp.cleanup()

    def test_sse_endpoint_delivers_initial_snapshot_and_headers(self):
        res = self.client.get('/api/events?topics=status,poll&once=1')
        self.assertEqual(res.status_code, 200)
        self.assertIn('text/event-stream', res.headers['content-type'])
        self.assertIn('no-store', res.headers['cache-control'])
        self.assertIn('event: poll\n', res.text)
        self.assertIn('event: status\n', res.text)
        # Confere que o data é JSON válido
        for block in res.text.strip().split('\n\n'):
            data_line = next(l for l in block.splitlines() if l.startswith('data: '))
            parsed = json.loads(data_line[6:])
            self.assertIsInstance(parsed, dict)

    def test_sse_chat_topic_respects_source_filter(self):
        self.state.chat_messages = [
            {'id': '1', 'user': 'Ana', 'text': 'Oi RNP', 'source': 'rnp'},
            {'id': '2', 'user': 'Beto', 'text': 'Oi YT', 'source': 'youtube'},
        ]
        res = self.client.get('/api/events?topics=chat&source=youtube&once=1')
        self.assertEqual(res.status_code, 200)
        data_line = next(l for l in res.text.splitlines() if l.startswith('data: '))
        payload = json.loads(data_line[6:])
        self.assertEqual([m['id'] for m in payload['messages']], ['2'])

    def test_overlays_and_dock_load_overlay_events_and_local_fonts(self):
        for route in ('/control', '/stage', '/libras', '/poll', '/tv', '/cameras/grid', '/chat', '/chat/featured'):
            res = self.client.get(route)
            html = res.text
            self.assertIn('/assets/overlay-events.js', html, f'{route} deve carregar overlay-events.js')
            self.assertNotIn('fonts.googleapis.com', html, f'{route} não deve depender do Google Fonts CDN')
            self.assertIn('no-store', res.headers.get('cache-control', ''), f'{route} deve desabilitar cache no CEF/OBS')
        fonts_css = self.client.get('/assets/fonts.css')
        self.assertEqual(fonts_css.status_code, 200)
        self.assertIn('/assets/fonts/', fonts_css.text)
        js = self.client.get('/assets/overlay-events.js')
        self.assertEqual(js.status_code, 200)
        self.assertIn('WebSocket', js.text)

    def test_extract_rnp_poll_resets_dismissed_on_repeated_poll_same_question(self):
        polls = [
            {'is_active': True, 'status': 'voting', 'question': 'Opções da Enquete', 'options': [{'id': 0, 'text': 'Sim', 'votes': 0, 'percentage': 0}], 'total_votes': 0, 'published': False},
            {'is_active': True, 'status': 'published', 'question': 'Opções da Enquete', 'options': [{'id': 0, 'text': 'Sim', 'votes': 5, 'percentage': 100}], 'total_votes': 5, 'published': True, '_instance_key': 'chat:1'},
            {'is_active': True, 'status': 'voting', 'question': 'Opções da Enquete', 'options': [{'id': 0, 'text': 'Sim', 'votes': 0, 'percentage': 0}], 'total_votes': 0, 'published': False},
            {'is_active': True, 'status': 'published', 'question': 'Opções da Enquete', 'options': [{'id': 0, 'text': 'Sim', 'votes': 3, 'percentage': 100}], 'total_votes': 3, 'published': True, '_instance_key': 'chat:2'},
        ]

        class _FakeFrame:
            def __init__(self, seq):
                self._seq = iter(seq)
            async def evaluate(self, _script):
                return next(self._seq)

        async def _run():
            frame = _FakeFrame(polls)
            await server.extract_rnp_poll(frame)
            n1 = self.state.poll_nonce
            await server.extract_rnp_poll(frame)
            n2 = self.state.poll_nonce
            self.assertGreater(n2, n1)
            self.state.poll_dismissed = True
            await server.extract_rnp_poll(frame)
            n3 = self.state.poll_nonce
            self.assertFalse(self.state.poll_dismissed)
            self.assertGreater(n3, n2)
            self.state.poll_dismissed = True
            await server.extract_rnp_poll(frame)
            n4 = self.state.poll_nonce
            self.assertFalse(self.state.poll_dismissed)
            self.assertGreater(n4, n3)

        asyncio.run(_run())

    def test_ws_events_delivers_snapshot_and_push_on_mutation(self):
        with self.client.websocket_connect('/ws/events?topics=status,poll') as ws:
            first = json.loads(ws.receive_text())
            second = json.loads(ws.receive_text())
            topics_seen = {first['event'], second['event']}
            self.assertEqual(topics_seen, {'poll', 'status'})
            # Dispara mutação de enquete -> recebe push imediato pelo WS
            r = self.client.post('/api/poll/simulate')
            self.assertEqual(r.status_code, 200)
            pushed = [json.loads(ws.receive_text()), json.loads(ws.receive_text())]
            self.assertEqual({m['event'] for m in pushed}, {'poll', 'status'})
            poll_msg = next(m for m in pushed if m['event'] == 'poll')
            self.assertTrue(poll_msg['data']['poll']['is_active'])

    def test_pcm_playback_rejects_external_origin_and_bounds_clients(self):
        res = self.client.post(
            '/api/pcm_playback',
            json={'client': '/stage', 'chunks': 1},
            headers={'Origin': 'https://evil.example', 'Host': 'localhost:3333'},
        )
        self.assertEqual(res.status_code, 403)
        # Não permite crescimento ilimitado de playback_stats
        for i in range(45):
            r = self.client.post('/api/pcm_playback', json={'client': f'/c-{i}', 'chunks': i})
            self.assertEqual(r.status_code, 200)
        self.assertLessEqual(len(self.state.playback_stats), server._MAX_PLAYBACK_CLIENTS)

    def test_presentation_refresh_and_server_restart_endpoints(self):
        r_pres = self.client.post('/api/presentation/refresh')
        self.assertEqual(r_pres.status_code, 200)
        self.assertTrue(self.state.presentation_refresh_requested)
        # Sem RNP_SUPERVISED=1, /api/server/restart orienta reinício manual com segurança
        with patch.dict(os.environ, {'RNP_SUPERVISED': ''}, clear=False):
            r_rst = self.client.post('/api/server/restart')
            self.assertEqual(r_rst.status_code, 200)
            self.assertEqual(r_rst.json()['status'], 'manual_restart_required')


if __name__ == '__main__':
    unittest.main()
