# Plugin Nativo OBS para a Ponte RNP — Design Doc

Data: 2026-11-18
Estado: proposto para revisão humana (brainstorming arquitetural concluído; decisões travadas abaixo)
Branch de trabalho sugerida: `feat/obs-native-plugin` (a partir da `main` atual, v1.1.16+)

**Goal:** fontes nativas do OBS (libobs) que consomem a mídia da sala RNP via bridge local, com reconnect por identidade e pinagem de intérprete de Libras que sobrevive a queda/retorno — e, na Fase 2, decode de VP8 em hardware (NVDEC) para derrubar o piso de CPU.

**Architecture:** o bridge Python+Edge continua sendo o *participante da sala* e o *cérebro de identidade/reconnect*; um plugin C++ (libobs) registra fontes nativas que recebem frames/áudio do bridge por WebSocket binário em localhost. Fase 1 = frames crus decodificados no Edge; Fase 2 = VP8 codificado em passthrough + decode NVDEC no plugin.

**Tech Stack:** C++17 + libobs (OBS Studio 30+, Windows 64-bit), FFmpeg com `vp8_cuvid` (Fase 2), WebSocket binário (bridge FastAPI/`websockets` ↔ plugin), WebCodecs `MediaStreamTrackProcessor`/`RTCRtpScriptTransform` no Edge do bridge.

**Spec relacionadas:** `docs/WEBRTC_TRANSPORTE.md` (transporte atual), `docs/superpowers/specs/2026-10-13-dock-control-redesign-design.md` (dock).

## Global Constraints
- O plugin é **aditivo**: o caminho atual de Browser Sources (`/stage`, `/cameras/grid`, `/libras`, `/tv`) continua funcionando intacto; nada é removido.
- Identidade de câmera é **por publicação** (primeira = `cam-<participant>`, demais = `~<stream-id>`); `participant_id` agrupa áudio (1 canal por participante) e não vaza Libras entre publicações.
- A sala BBB é **VP8-only** (SDP só VP8+RTX); nenhum browser faz HW decode de VP8 no Windows. NVDEC decodifica VP8, mas só via caminho nativo (FFmpeg `vp8_cuvid` / Video Codec SDK).
- Áudio até o plugin = **PCM Float32 48 kHz** do `/ws/pcm_out` (decisão travada); não Opus passthrough.
- Transporte bridge↔plugin = **WebSocket binário em localhost** (decisão travada); não named pipe/shared memory, não MJPEG.
- Validação ao vivo em sala RNP real é obrigatória antes de considerar cada fase concluída (política do projeto).
- Não usar `--dangerously-skip-permissions` em nenhuma delegação a agente externo.

---

## 1. Contexto e problema
Hoje: bridge (Playwright Edge headless participante BBB) → WebRTC local → Browser Sources (CEF) no OBS. O piso de CPU (~245% gpu-process, ~396% árvore, sem consumidor) é **decode VP8 por software (libvpx)** no Edge; trocar de browser não resolve (nenhum faz HW VP8 no Windows). O CEF do OBS ainda decodifica de novo a perna de saída (mitigado com H264+HW decode, mas o piso de entrada permanece).

Um plugin nativo remove o CEF do lado do OBS e, na Fase 2, move o decode de VP8 para NVDEC (hardware), atacando o piso. O plugin **não** entra na sala sozinho (libobs não tem cliente WebRTC/BBB); ele consome o bridge.

O `obs_plugin_cpp/` existente é **casca não integrada** (`connectToRoom` só seta flag; README promete GPU/DirectX inexistentes). Será **reescrito**, não estendido.

## 2. Objetivos / não-objetivos
**Objetivos**
- Fontes nativas: câmera de participante (selecionável / orador ativo / grid), apresentação/slides, **Libras pinada**, áudio.
- Reconnect por identidade: fonte sobrevive a queda/retorno da mesma pessoa sem reconfigurar cena.
- Pin de intérprete por identidade fixa (nome salvo / auto-detect), rebind automático ao retornar.
- Fase 2: decode VP8 em NVDEC no plugin (passthrough codificado), derrubando o piso de CPU do bridge.
**Não-objetivos**
- Substituir o bridge ou o dock; entrar na sala BBB pelo plugin (libwebrtc) — rejeitado.
- Chat overlay nativo nesta versão (fica no Browser Source `/chat`); pode vir depois.
- Suporte a macOS/Linux nesta versão (Windows 64-bit primeiro).

## 3. Arquitetura geral
```
Sala BBB/Mconf (VP8+Opus)
   │  WebRTC (participante)
   ▼
Bridge Python + Edge headless  ── cérebro de identidade/reconnect (media-source.js, reconcile)
   │  tap de mídia (web/obs-tap.js)
   │  Fase 1: VideoFrame crus (NV12/I420)   Fase 2: EncodedVideoFrame VP8
   │  + PCM Float32 48k (/ws/pcm_out)
   ▼  WebSocket binário localhost (/ws/obs_feed)
Plugin C++ libobs (obs-rnp-bridge.dll)
   │  Fase 1: obs_source_output_video(frame cru)
   │  Fase 2: FFmpeg vp8_cuvid (NVDEC) → obs_source_output_video
   │  áudio: obs_source_output_audio(PCM)
   ▼
Pipeline OBS (cenas, mixers) — fontes nativas com propriedades (participante, fixar Libras)
```
O bridge publica **catálogo + eventos de identidade** no mesmo WS (quem entrou/saiu, quem é Libras, quem fala). O plugin mantém um mapa `identidade → obs_source_t` persistente.

## 4. Protocolo bridge↔plugin (`/ws/obs_feed`)
Dois canais lógicos no mesmo WS:
- **Controle = mensagens texto JSON**: `{type:"catalog", sources:[{id, participant_id, name, kind, is_libras, is_speaking, w, h}]}`, `{type:"source_added"/"source_removed", id, ...}`, `{type:"libras", ids:[...]}`, `{type:"speaking", ids:[...]}`, `{type:"hello", phase:1|2, video_format:"nv12"|"vp8"}`.
- **Mídia = mensagens binárias** com header fixo, little-endian:
  - vídeo: `[u8 type=1][u16 id_len][id bytes][u64 pts_us][u32 w][u32 h][u8 fmt(0=NV12,1=I420,2=VP8)][payload]`
  - áudio: `[u8 type=2][u16 id_len][id bytes][u64 pts_us][u32 sample_rate][u8 channels][payload float32 interleaved]`
- `id` = identidade estável da publicação (vídeo); áudio = `"master"` (mix PCM do `/ws/pcm_out`). PCM por participante fica fora da Fase 1 ( exigiria tap por canal que não existe hoje).
- Backpressure: bridge descarta frames de vídeo se o WS estiver saturado (prioriza frescor); áudio nunca descarta (buffer limitado).
- Reconexão do WS: plugin reconecta com backoff; ao reconectar recebe `catalog` completo e ressincroniza o mapa.

## 5. Fase 1 — frames crus + fontes nativas + reconnect/pin
**Tap no bridge (`web/obs-tap.js`):** para cada trilha de vídeo visível, `new MediaStreamTrackProcessor({track})` → `VideoFrame` → `copyTo(buf, {format:'NV12'})` → envia binário tipo 1. Reusa o Proxy/identidade de `connection-quality.js`/`media-source.js`. **Apresentação:** quando há screenshare com trilha, usa o mesmo tap de vídeo; quando é slide estático, captura o canvas de `#presentationContainer` a ~1-2 fps e envia como NV12 (fmt 0). **Áudio:** repassa o PCM master já existente (`/ws/pcm_out`) como binário tipo 2, id `"master"`. Gate por config `obs_feed_enabled` (default off; ligar pelo dock).
**Plugin:** fonte assíncrona (`OBS_SOURCE_ASYNC_VIDEO | OBS_SOURCE_AUDIO`); thread de rede lê WS e chama `obs_source_output_video`/`obs_source_output_audio`. Placeholder (frame cinza + rótulo) quando a fonte está sem mídia.
**Fontes registradas:** `rnp_camera` (propriedades: participante específico / orador ativo via `is_speaking` / **grid** = plugin compõe todos os frames dos participantes num único frame NV12 de saída), `rnp_presentation`, `rnp_libras` (pin), `rnp_audio` (master).
**Reconnect:** mapa `identidade → obs_source_t` nunca destrói a fonte no `source_removed`; marca "reconectando" (placeholder). No `source_added` da mesma identidade, rebind. Cena/pin sobrevivem.
**Pin Libras:** fonte `rnp_libras` alvo = identidade fixa resolvida pelo bridge (nome salvo / auto-detect `Libras|Intérprete|ILS`); bridge re-marca no `reconcile` quando a pessoa volta; plugin rebind automático. Propriedade "fixar intérprete" + dropdown de nome.
**Critério de aceite Fase 1:** fontes nativas renderizam em OBS real; participante cai e volta → mesma fonte continua na cena; intérprete cai e volta → continua pinado; CPU ≈ atual (piso inalterado, esperado).

## 6. Fase 2 — passthrough VP8 + NVDEC no plugin
**Tap no bridge:** `RTCRtpScriptTransform` no receiver → `RTCEncodedVideoFrame` (VP8 já depacotizado pelo WebRTC) → binário tipo 1 fmt=2 **sem decodificar** no Edge. Remove o decode software de entrada do bridge.
**Plugin:** FFmpeg `vp8_cuvid` (NVDEC) decodifica os frames VP8 → NV12 → `obs_source_output_video`. Fallback automático para o caminho cru da Fase 1 se cuvid/GPU indisponível.
**Sincronismo A/V:** pts_us do header alinha vídeo (NVDEC) e áudio (PCM); jitter buffer pequeno no plugin.
**Build:** FFmpeg compilado com `--enable-cuda-nvdec --enable-cuvid` (ou Video Codec SDK direto); dependência de GPU NVIDIA no host do OBS.
**Spike obrigatório antes de commitment:** processo nativo mínimo decodificando VP8 da sala via `vp8_cuvid` e medindo CPU/GPU, confirmando o ganho antes de integrar ao plugin.
**Critério de aceite Fase 2:** piso de CPU do bridge desaba (decode sai do Edge); vídeo flui em OBS real; queda/retorno e pin continuam funcionando; fallback cru testado.

## 7. Build & empacotamento
- C++17, CMake contra OBS SDK (libobs + obs-frontend-api p/ propriedades), Windows 64-bit, OBS 30+.
- Reescrever `obs_plugin_cpp/` (shell atual) → `plugin/` com `CMakeLists.txt`, fontes por tipo, cliente WS, decoder FFmpeg (Fase 2).
- `install.bat` copia a DLL para `obs-plugins/64bit/`; versionamento acompanha os releases do bridge.
- Bridge: novo endpoint `/ws/obs_feed` + `web/obs-tap.js` + config `obs_feed_enabled`; suíte de testes do protocolo.

## 8. Testes & validação
- Unidade: framing binário, mapa de identidade/reconnect, resolução de pin Libras, fallback de codec.
- Integração: plugin carrega no OBS, fontes aparecem, renderizam frames de um feed sintético.
- Ao vivo (obrigatório por fase): sala RNP real; derrubar/retornar participante e intérprete; medir CPU Fase 1 vs Fase 2; confirmar HW decode (getStats/gerenciador de tarefas GPU).
- Coexistência: Browser Sources continuam funcionando com o plugin instalado.

## 9. Riscos / questões abertas
- FFmpeg com cuvid no host do OBS: dependência de GPU NVIDIA; sem GPU → fallback Fase 1 (ganho de CPU não vem).
- `RTCRtpScriptTransform`/`MediaStreamTrackProcessor` disponibilidade no Edge headless (validar no spike).
- Latência extra do hop WS+decode nativo vs Browser Source (medir).
- OBS version drift da API libobs (fixar OBS 30+).
- Fora do escopo: chat nativo, macOS/Linux, entrar na sala pelo plugin.

## 10. Fases & marcos
1. **M0 spike:** `vp8_cuvid` decodifica VP8 da sala em processo mínimo + mede CPU (decide viabilidade da Fase 2).
2. **M1 Fase 1:** protocolo WS + tap cru + fontes nativas + reconnect/pin; aceite ao vivo.
3. **M2 Fase 2:** passthrough + NVDEC + fallback; aceite ao vivo com queda de CPU.
4. **M3 empacotamento:** build/install/versionamento + docs; release.
Paralelo (fora do nosso controle): pedir à RNP/Mconf habilitar VP9/H264 (solução limpa; se vier, HW decode entra até no browser e a Fase 2 perde urgência).
