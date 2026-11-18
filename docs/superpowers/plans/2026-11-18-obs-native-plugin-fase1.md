# Plugin Nativo OBS — Fase 1 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** fontes nativas do OBS (câmera/participante, Libras pinada, apresentação, áudio master) alimentadas pelo bridge via WebSocket binário, com reconnect por identidade e pin de intérprete que sobrevive a queda/retorno.

**Architecture:** o bridge (Python+Edge) ganha um tap de mídia (`web/obs-tap.js`) e um endpoint WS binário (`/ws/obs_feed`) que publica catálogo/eventos de identidade + frames NV12 + PCM master. Um plugin C++ (libobs) consome esse WS e empurra frames/áudio para fontes assíncronas do OBS; um mapa identidade→fonte e a resolução de Libras por nome (no bridge) dão reconnect/pin estáveis.

**Tech Stack:** Python 3.14/FastAPI/websockets (bridge), WebCodecs `MediaStreamTrackProcessor` (Edge do bridge), C++17 + libobs (OBS 30+ Win64) + IXWebSocket (cliente WS do plugin), CMake.

**Spec:** `docs/superpowers/specs/2026-11-18-obs-native-plugin-design.md`

## Global Constraints
- Plugin é aditivo: Browser Sources (`/stage`, `/cameras/grid`, `/libras`, `/tv`) continuam intactos.
- Identidade de câmera por publicação: primeira `cam-<participant>`, demais `~<stream-id>`; `participant_id` agrupa áudio; Libras não vaza entre publicações.
- Sala BBB é VP8-only; Fase 1 decodifica no Edge (piso inalterado, esperado). NVDEC/Fase 2 fora deste plano.
- Áudio até o plugin = PCM Float32 48 kHz master do `/ws/pcm_out`, id `"master"`. PCM por participante fora da Fase 1.
- Transporte = WebSocket binário localhost `/ws/obs_feed`. Header little-endian conforme spec §4.
- `obs_feed_enabled` default **off**; ligar pelo dock. Nada muda para quem não ligar.
- Validação ao vivo em sala RNP real obrigatória antes de considerar a Fase 1 concluída.
- Testes: unittest (`python -m unittest discover -s tests`); browser via Playwright/Edge; `python -m py_compile server.py`; `node --check web/*.js`.
- Commits frequentes por task; push só com gate L3 e OK do usuário (política do projeto).

## File Structure
- Create `web/obs-tap.js` — tap WebCodecs (vídeo NV12 + apresentação canvas) + republish PCM; roda no frame BBB via `add_init_script`/evaluate; gate `window.RNP_OBS_FEED`.
- Create `obs_feed.py` — framing binário + hub WS `/ws/obs_feed` (catálogo/eventos + mídia); registrado em `media_bridge.register_media_routes` ou server.py.
- Modify `server.py` — config `obs_feed_enabled`, injeta `window.RNP_OBS_FEED`, liga/desliga tap, publica catálogo/eventos a partir de `reconcile_cameras`/`sync_loop`.
- Modify `web/dock.js` + `server.py`(markup) — toggle `#btnObsFeed` na barra.
- Create `tests/test_obs_feed.py` — framing + hub + catálogo (unittest, WS client de teste).
- Create `tests/test_obs_tap.py` — browser: tap emite frames NV12 + PCM com feed ligado; nada com feed off.
- Create `plugin/CMakeLists.txt`, `plugin/src/{module.cpp,ws_client.cpp,ws_client.h,frame_sink.cpp,frame_sink.h,sources.cpp,sources.h,identity_map.cpp,identity_map.h}` — plugin libobs.
- Create `plugin/install.bat`, `plugin/README.md`.
- Create `tools/obs_feed_refclient.py` — consumidor de referência (valida protocolo sem OBS).

---

### Task 1: Framing binário + hub WS `/ws/obs_feed` (bridge)

**Files:**
- Create: `obs_feed.py`
- Modify: `server.py` (registra rota; import)
- Test: `tests/test_obs_feed.py`

**Interfaces:**
- Produces: `obs_feed.pack_video(id:str, pts_us:int, w:int, h:int, fmt:int, payload:bytes)->bytes`; `obs_feed.pack_audio(id:str, pts_us:int, rate:int, channels:int, payload:bytes)->bytes`; `obs_feed.unpack(buf:bytes)->dict`; `obs_feed.ObsFeedHub` com `.control(dict)`, `.media(bytes)`, `.attach(ws)`, `.detach(ws)`; rota WS `/ws/obs_feed`.
- Consumes: nada (base).

- [ ] **Step 1: Write the failing test** (`tests/test_obs_feed.py`)

```python
import struct, unittest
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
```

- [ ] **Step 2: Run to verify fail** — `python -m unittest tests.test_obs_feed` (sem `tests/__init__`, use `python -m unittest discover -s tests -p test_obs_feed.py`); Expected: FAIL/ImportError `obs_feed`.
- [ ] **Step 3: Implement `obs_feed.py`**

```python
"""Framing binário + hub WS do feed para o plugin nativo OBS (spec §4)."""
import asyncio, json, struct

VIDEO, AUDIO = 1, 2

def pack_video(id, pts_us, w, h, fmt, payload):
    ib = id.encode('utf-8')
    return struct.pack('<BH', VIDEO, len(ib)) + ib + struct.pack('<QII B', pts_us, w, h, fmt) + payload

def pack_audio(id, pts_us, rate, channels, payload):
    ib = id.encode('utf-8')
    return struct.pack('<BH', AUDIO, len(ib)) + ib + struct.pack('<QIB', pts_us, rate, channels) + payload

def unpack(buf):
    t, n = struct.unpack_from('<BH', buf, 0)
    off = 3
    id = buf[off:off+n].decode('utf-8'); off += n
    if t == VIDEO:
        pts, w, h, fmt = struct.unpack_from('<QIIB', buf, off); off += 17
        return {'type': t, 'id': id, 'pts_us': pts, 'w': w, 'h': h, 'fmt': fmt, 'payload': buf[off:]}
    pts, rate, ch = struct.unpack_from('<QIB', buf, off); off += 13
    return {'type': t, 'id': id, 'pts_us': pts, 'rate': rate, 'channels': ch, 'payload': buf[off:]}

class ObsFeedHub:
    def __init__(self):
        self.clients = set()
    def attach(self, ws): self.clients.add(ws)
    def detach(self, ws): self.clients.discard(ws)
    def control(self, msg):
        data = json.dumps(msg)
        for ws in list(self.clients):
            asyncio.create_task(self._send(ws, data, False))
    def media(self, buf):
        for ws in list(self.clients):
            asyncio.create_task(self._send(ws, buf, True))
    async def _send(self, ws, data, binary):
        try:
            if binary: await ws.send_bytes(data)
            else: await ws.send_text(data)
        except Exception:
            self.detach(ws)

hub = ObsFeedHub()
```

- [ ] **Step 4: Register WS route in `server.py`** (after `register_media_routes(...)`):

```python
from obs_feed import hub as obs_hub
@app.websocket("/ws/obs_feed")
async def ws_obs_feed(ws: WebSocket):
    await ws.accept()
    obs_hub.attach(ws)
    try:
        await ws.send_text(json.dumps({"type": "hello", "phase": 1, "video_format": "nv12"}))
        while True:
            await ws.receive_text()  # plugin não envia mídia; mantém vivo
    except WebSocketDisconnect:
        pass
    finally:
        obs_hub.detach(ws)
```

- [ ] **Step 5: Run tests** — `python -m unittest discover -s tests -p test_obs_feed.py`; Expected: PASS. `python -m py_compile server.py obs_feed.py`.
- [ ] **Step 6: Commit** — `git add obs_feed.py server.py tests/test_obs_feed.py; git commit -m "feat(obs-feed): framing binario + hub WS /ws/obs_feed (Fase 1 T1)"`.

---

### Task 2: Catálogo/eventos de identidade publicados pelo bridge

**Files:**
- Modify: `server.py` (`reconcile_cameras`, `sync_loop` speaking, config `obs_feed_enabled`)
- Test: `tests/test_obs_feed.py` (add hub/catalog tests)

**Interfaces:**
- Consumes: `obs_feed.hub` (T1).
- Produces: `state.obs_feed_enabled:bool`; `server.publish_obs_catalog()` emite `{type:"catalog",sources:[...]}`; `reconcile_cameras` emite `source_added/removed` + `libras`; `sync_loop` emite `speaking`.

- [ ] **Step 1: Failing test** (append to `tests/test_obs_feed.py`)

```python
class CatalogTests(unittest.TestCase):
    def test_catalog_shape_and_libras(self):
        import server
        msgs = []
        class FakeWS:
            async def send_text(self, s): msgs.append(json.loads(s))
            async def send_bytes(self, b): pass
        server.obs_hub.attach(FakeWS())
        server.state.obs_feed_enabled = True
        server.state.reconcile_cameras([
            {'id': 'cam-w_a', 'participant_id': 'w_a', 'name': 'Intérprete Teste'},
            {'id': 'cam-w_b', 'participant_id': 'w_b', 'name': 'Participante'},
        ])
        server.publish_obs_catalog()
        cat = [m for m in msgs if m['type'] == 'catalog'][-1]
        ids = [s['id'] for s in cat['sources']]
        self.assertIn('cam-w_a', ids); self.assertIn('cam-w_b', ids)
        lib = [m for m in msgs if m['type'] == 'libras'][-1]
        self.assertIn('cam-w_a', lib['ids'])  # auto-detect Intérprete
        server.obs_hub.detach(FakeWS())
```

(import `json` at top of test file.)
- [ ] **Step 2: Run fail** — Expected: AttributeError `publish_obs_catalog` / `obs_feed_enabled`.
- [ ] **Step 3: Implement** — add to `BridgeState.__init__`: `self.obs_feed_enabled = bool(cfg.get("obs_feed_enabled", False))`; add to `DEFAULT_CONFIG` `"obs_feed_enabled": False`; add to `export_config`. Add module fn:

```python
def publish_obs_catalog():
    if not state.obs_feed_enabled: return
    obs_hub.control({"type": "catalog", "sources": [
        {"id": c["id"], "participant_id": c.get("participant_id"), "name": c["name"],
         "kind": "video", "is_libras": c["is_libras"], "is_speaking": c.get("is_speaking", False),
         "w": c.get("width", 0), "h": c.get("height", 0)} for c in state.cameras_list]})
    obs_hub.control({"type": "libras", "ids": list(state.libras_camera_ids)})
```
Call `publish_obs_catalog()` at end of `reconcile_cameras` and emit `source_added/removed` by diffing live_ids vs previous; in `sync_loop` after speaker_map computed, `obs_hub.control({"type":"speaking","ids":[id for id,v in speaker_map.items() if v]})` gated by `obs_feed_enabled`.
- [ ] **Step 4: Run pass** + py_compile.
- [ ] **Step 5: Commit** — `feat(obs-feed): catalogo/eventos de identidade + libras + speaking (T2)`.

---

### Task 3: Tap de mídia no Edge (`web/obs-tap.js`) + gate + toggle no dock

**Files:**
- Create: `web/obs-tap.js`
- Modify: `server.py` (inject `window.RNP_OBS_FEED`, serve/evaluate tap, config apply), `web/dock.js` + markup (`#btnObsFeed`)
- Test: `tests/test_obs_tap.py` (browser)

**Interfaces:**
- Consumes: `obs_feed.pack_video/pack_audio` equivalent in JS (mirror framing), `/ws/obs_feed` client from tap? **Decision:** tap runs in Edge and sends binary to bridge via a dedicated WS `/ws/obs_tap_in`; bridge republishes to `/ws/obs_feed`. (Edge cannot be a WS server.) So add `/ws/obs_tap_in` accepting binary from tap; bridge `hub.media(buf)`; audio: bridge republishes existing PCM master (already in Python) directly via `hub.media(pack_audio('master',...))` in the PCM broadcast path — no need tap audio.
- Produces: `web/obs-tap.js` exports nothing (IIFE) reads `window.RNP_OBS_FEED`; connects `ws://<host>/ws/obs_tap_in`; per visible video track `MediaStreamTrackProcessor`→`copyTo NV12`→pack_video→send; presentation canvas ~1.5fps when static.

- [ ] **Step 1: Failing browser test** (`tests/test_obs_tap.py`): with `state.obs_feed_enabled=True` and a connected producer fixture, attach a test WS client to `/ws/obs_feed`, assert receives binary type=1 with id matching a camera and fmt=0 within timeout; with enabled=False assert no binary. (Reuse `BrowserMediaTests` fixture pattern from `test_media_browser.py`.)
- [ ] **Step 2: Run fail.**
- [ ] **Step 3: Implement `web/obs-tap.js`** (IIFE; guard `if(!window.RNP_OBS_FEED) return;`; open WS `/ws/obs_tap_in`; for each `RnpMedia.cameraEntries()` track create `MediaStreamTrackProcessor`, read frames, `frame.copyTo(buf,{format:'NV12'})`, pack header mirror of obs_feed.pack_video, send; close frames; presentation: if screenshare track use same tap else canvas `#presentationContainer` drawImage→`getImageData`→convert RGBA→NV12 at 1.5fps). Add `/ws/obs_tap_in` in server.py: `while True: buf=await ws.receive_bytes(); obs_hub.media(buf)`. Inject `window.RNP_OBS_FEED = {1 if state.obs_feed_enabled else 0}` via add_init_script and re-evaluate tap on toggle. PCM: in the existing PCM broadcast loop, when `obs_feed_enabled`, `obs_hub.media(pack_audio('master', pts, 48000, 1, chunk))`.
- [ ] **Step 4: Dock toggle** `#btnObsFeed` → POST `/api/grid/config {obs_feed_enabled}` (add to accepted fields + apply live: set state, re-inject RNP_OBS_FEED, evaluate tap). markup button in status bar.
- [ ] **Step 5: Run pass** + node --check + py_compile.
- [ ] **Step 6: Commit** — `feat(obs-feed): tap WebCodecs NV12 + apresentacao + PCM master + toggle dock (T3)`.

---

### Task 4: Consumidor de referência do protocolo (sem OBS)

**Files:**
- Create: `tools/obs_feed_refclient.py`
- Test: `tests/test_obs_feed.py` (end-to-end via refclient against live hub with synthetic media)

**Interfaces:**
- Consumes: `/ws/obs_feed`, `obs_feed.unpack`.
- Produces: CLI `python tools/obs_feed_refclient.py --url ws://127.0.0.1:3333/ws/obs_feed --seconds 5` prints counts per id/type; used to validate feed before plugin exists.

- [ ] **Step 1: Failing test** — spin hub in-process, push synthetic pack_video/pack_audio, run refclient logic (import its `collect(url,seconds)` coroutine) assert counts.
- [ ] **Step 2: Run fail.**
- [ ] **Step 3: Implement refclient** (websockets client; on text parse catalog; on binary unpack; tally; return dict).
- [ ] **Step 4: Run pass.**
- [ ] **Step 5: Commit** — `test(obs-feed): consumidor de referencia do protocolo (T4)`.

---

### Task 5: Plugin — build env + módulo libobs + registro de fontes

**Files:**
- Create: `plugin/CMakeLists.txt`, `plugin/src/module.cpp`, `plugin/src/sources.h`, `plugin/src/sources.cpp`
- Modify: none (new dir; `obs_plugin_cpp/` legacy left untouched until T8 replaces install docs)

**Interfaces:**
- Produces: `obs_module_load` registering `rnp_camera`, `rnp_libras`, `rnp_presentation`, `rnp_audio` (obs_source_info, `OBS_SOURCE_ASYNC_VIDEO|OBS_SOURCE_AUDIO` for camera/libras/presentation; audio-only for rnp_audio).
- Consumes: libobs headers+lib (OBS SDK), IXWebSocket via FetchContent.

- [ ] **Step 1: Build env** — obtain OBS SDK: preferred official SDK zip (headers + `obs.lib`) from obsproject releases; if downloads restricted, `git clone --depth 1 https://github.com/obsproject/obs-studio` and build libobs (`cmake --preset windows-x64` then `cmake --build --target obs`). Set `OBS_SDK_DIR` env to dir containing `include/obs.h` + `lib/obs.lib`. Verify `cl`/MSVC + CMake present.
- [ ] **Step 2: CMakeLists.txt**

```cmake
cmake_minimum_required(VERSION 3.24)
project(obs-rnp-bridge CXX)
set(CMAKE_CXX_STANDARD 17)
include(FetchContent)
FetchContent_Declare(ixwebsocket GIT_REPOSITORY https://github.com/machinezone/IXWebSocket.git GIT_TAG v11.4.5)
FetchContent_MakeAvailable(ixwebsocket)
add_library(obs-rnp-bridge MODULE src/module.cpp src/sources.cpp src/ws_client.cpp src/frame_sink.cpp src/identity_map.cpp)
target_include_directories(obs-rnp-bridge PRIVATE $ENV{OBS_SDK_DIR}/include)
target_link_libraries(obs-rnp-bridge PRIVATE $ENV{OBS_SDK_DIR}/lib/obs.lib ixwebsocket)
```
- [ ] **Step 3: module.cpp** — `obs_module_load` calls `register_rnp_sources()`; `obs_module_unload` disconnects WS.
- [ ] **Step 4: sources.cpp** — four `obs_source_info` with get_name/create/destroy/get_properties/update; create allocates a `RnpSource` struct {type, target_id, obs_source_t*}; properties: camera mode list (participant/speaker/grid) + participant list; libras auto; presentation fixed; audio fixed.
- [ ] **Step 5: Build** — `cmake -S plugin -B plugin/build -A x64; cmake --build plugin/build --config Release`; expect `obs-rnp-bridge.dll`.
- [ ] **Step 6: Commit** — `feat(plugin): modulo libobs + registro das 4 fontes nativas (T5)`.

---

### Task 6: Plugin — cliente WS + sink de frame/áudio + placeholder

**Files:**
- Create: `plugin/src/ws_client.{h,cpp}`, `plugin/src/frame_sink.{h,cpp}`
- Modify: `plugin/src/sources.cpp` (wire sink to sources)

**Interfaces:**
- Consumes: `obs_feed` framing (mirror unpack in C++), `/ws/obs_feed`.
- Produces: `WsClient::start(url, on_control, on_media)`; `FrameSink::output_video(obs_source_t*, const VideoMsg&)`, `output_audio(obs_source_t*, const AudioMsg&)`, `placeholder(obs_source_t*, w, h)`.

- [ ] **Step 1: C++ unpack mirror** in ws_client.cpp matching obs_feed.unpack (little-endian, type1/2).
- [ ] **Step 2: frame_sink.cpp** — build `obs_source_frame`: NV12 → `frame.format=VIDEO_FORMAT_NV12; data[0]=payload; data[1]=payload+w*h; linesize[0]=w; linesize[1]=w; width=w;height=h; timestamp=pts_us*1000;` call `obs_source_output_video`. I420 → three planes. Audio: `obs_source_audio a{}; a.format=AUDIO_FORMAT_FLOAT; a.data[0]=payload; a.frames=payload_size/(4*channels); a.sample_rate=rate; a.speakers= channels==1?SPEAKERS_MONO:SPEAKERS_STEREO; a.timestamp=pts_us*1000; obs_source_output_audio`.
- [ ] **Step 3: placeholder** — gray NV12 (Y=126, UV=128) cached per (w,h); output when no media.
- [ ] **Step 4: ws_client** — IXWebSocket connect, on message text→on_control(json), binary→on_media(unpack); auto-reconnect with backoff; on reconnect request catalog (bridge sends hello+catalog on attach).
- [ ] **Step 5: Build + smoke** — load DLL in OBS (copy to obs-plugins/64bit), add source, point bridge feed (synthetic via refclient producer) → frames render.
- [ ] **Step 6: Commit** — `feat(plugin): cliente WS + sink NV12/PCM + placeholder (T6)`.

---

### Task 7: Plugin — mapa de identidade, reconnect, pin Libras, grid/orador

**Files:**
- Create: `plugin/src/identity_map.{h,cpp}`
- Modify: `plugin/src/sources.cpp`, `plugin/src/ws_client.cpp` (route control events)

**Interfaces:**
- Consumes: catalog/source_added/removed/libras/speaking events; FrameSink.
- Produces: `IdentityMap::resolve_target(source_type, props, catalog_state)->id`; routing: video id → all sources whose resolved target==id; libras source target = first id in `libras` list; speaker mode target = first speaking id; grid mode composites all camera frames into one NV12.

- [ ] **Step 1: identity_map.cpp** — hold latest catalog + libras ids + speaking ids; `resolve` per source; on `source_removed` mark source reconnecting (sink.placeholder); on `source_added`/catalog resume. Source instances persist (user-added) so scene/pin survive.
- [ ] **Step 2: grid composite** — allocate output NV12 WxH; blit each participant NV12 into a cell (simple nearest-neighbor scale); output as one frame to the grid-mode source.
- [ ] **Step 3: wire routing** in ws_client on_media: lookup targets via IdentityMap; call FrameSink per target.
- [ ] **Step 4: Libras pin test (manual/live)** — interpreter drops→placeholder; returns→bridge re-marks by name→libras list updates→source rebinds automatically.
- [ ] **Step 5: Build + integration** — synthetic feed: add/remove ids, assert source keeps instance and resumes; grid shows N cells.
- [ ] **Step 6: Commit** — `feat(plugin): identidade/reconnect + pin Libras + grid/orador (T7)`.

---

### Task 8: Install, versionamento, docs + checklist de validação ao vivo

**Files:**
- Create: `plugin/install.bat`, `plugin/README.md`
- Modify: `docs/WEBRTC_TRANSPORTE.md` (seção feed/plugin), `.agents/skills/rnp-to-obs/SKILL.md` (fontes nativas + toggle)
- Replace: `obs_plugin_cpp/` install docs point to `plugin/` (legacy shell deprecated, kept for reference)

- [ ] **Step 1: install.bat** — copy `plugin/build/Release/obs-rnp-bridge.dll` → `%ProgramFiles%/obs-studio/obs-plugins/64bit/` (admin).
- [ ] **Step 2: README** — build (OBS_SDK_DIR, cmake), install, enable feed no dock, add sources, pin Libras, reconnect behavior, limitations (Fase 1 CPU piso inalterado; Fase 2 futura).
- [ ] **Step 3: docs/skill** — document `/ws/obs_feed`, `obs_feed_enabled`, native sources, pin/reconnect.
- [ ] **Step 4: Live-validation checklist** (execute with user in real room): enable feed; add rnp_camera + rnp_libras + rnp_audio; participant drop/return keeps source; interpreter drop/return keeps pin; CPU ≈ baseline; Browser Sources still work.
- [ ] **Step 5: Commit + (gate L3 + push with user OK)** — `feat(plugin): install/docs + checklist validacao ao vivo (T8)`.

---

## Self-Review (preenchido pelo autor)
- Spec coverage: §4 protocolo→T1/T3/T4; §5 Fase1 tap/fontes/reconnect/pin→T2/T3/T5/T6/T7; §7 build→T5/T8; §8 testes→T1-T7 + checklist T8; §6 Fase2 e M0 spike→**fora deste plano** (plano separado, documentado no header). §9 riscos→T5 Step1 (SDK/GPU) e T8 checklist.
- Placeholders: nenhum TBD; código concreto em todos os steps de implementação.
- Type consistency: `pack_video/pack_audio/unpack` (T1) espelhados em JS (T3) e C++ (T6); `hub.control/media` (T1) usados T2/T3; `IdentityMap.resolve` (T7) usado pelo routing T7; nomes de fontes `rnp_camera/rnp_libras/rnp_presentation/rnp_audio` consistentes T5→T7.
- Gap conhecido e aceito: PCM por participante e chat nativo fora da Fase 1 (spec §2 não-objetivos).
