import asyncio
import base64
import json
import math
import os
import re
import sys
import time
import urllib.parse
import unicodedata
from collections import deque
from contextlib import asynccontextmanager
from functools import lru_cache
from typing import Dict, List, Optional, Set
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, Response, FileResponse, RedirectResponse, StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
import uvicorn
from playwright.async_api import async_playwright, Browser, BrowserContext, Page, Frame
import pytchat
import emoji
from media_bridge import MEDIA_SOURCE_JS, ensure_media_adapter, register_media_routes, require_same_origin
from obs_feed import hub as obs_hub
from bridge.events import events_hub

from bridge.runtime import SafeLogWriter, configure_stdio_logs, resolve_port as resolve_bind_port

log_dir = configure_stdio_logs("server", os.path.dirname(os.path.abspath(__file__)))


from bridge.config import (
    CAMERA_FORMATS,
    CAMERA_NAME_STYLES,
    CHAT_SOURCE_FILTERS,
    CONTROL_THEMES,
    DEFAULT_CONFIG,
    DEFAULT_CONTROL_THEME,
    DEFAULT_SPEAK_PEAK_THRESHOLD,
    DOCK_BLOCKS,
    ENUM_CAMPOS as _ENUM_CAMPOS,
    GRID_LAYOUT_MODES,
    LIBRAS_SIZES,
    PERFORMANCE_MODES,
    SPEAK_PEAK_MAX,
    SPEAK_PEAK_MIN,
    STAGE_PRESETS,
    compute_dock_asset_version as _dock_asset_version,
    emojize_text,
    erro_enum,
    extract_youtube_video_id,
    is_valid_http_url as _is_valid_http_url,
    lan_ip_candidates as _lan_ip_candidates,
    load_config_file,
    normalize_theme,
    normalized_name,
    parse_block_order,
    parse_speak_threshold,
    resolve_bind_host as _resolve_bind_host_impl,
    resolve_config_path as _resolve_config_path,
    save_config_file,
)

_DEFAULT_CONFIG_FILE = _resolve_config_path(os.path.dirname(os.path.abspath(__file__)))
CONFIG_FILE = _DEFAULT_CONFIG_FILE
DOCK_ASSET_VERSION = _dock_asset_version()

@asynccontextmanager
async def _lifespan(_app):
    try:
        yield
    finally:
        events_hub.close_all()


app = FastAPI(title="RNP & YouTube to OBS Bridge Server", lifespan=_lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?$",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def resolve_bind_host() -> str:
    return _resolve_bind_host_impl(load_disk_config)


def load_disk_config() -> dict:
    return load_config_file(CONFIG_FILE, _DEFAULT_CONFIG_FILE, os.path.dirname(os.path.abspath(__file__)))


def save_disk_config(cfg: dict, best_effort: bool = False):
    return save_config_file(cfg, CONFIG_FILE, best_effort=best_effort)


# --------------------------------------------------------------------------
# Diagnóstico de cadência (Plano A e B de docs/AUDIO_ESTABILIDADE_2026-11.md)
# --------------------------------------------------------------------------
# O stutter é constante e aparece ao mesmo tempo no dock e no /stage. A dúvida
# deixada pelo note não é "se existe gap", e sim em QUAL fronteira ele nasce.
# Estas métricas cobrem cada uma delas na ordem do fluxo:
#   worklet (captura) → guarda bufferedAmount → /ws/pcm_in → event-loop →
#   fila por cliente → player (/control e /stage).
# Anel de tamanho fixo e percentil calculado apenas na leitura: o diagnóstico não
# pode virar carga no event-loop que ele está medindo.
# Fica acima de BridgeState porque `state = BridgeState()` roda em import.
DIAG_JANELA = 512          # ~22 s de chunks de 42,7 ms (2048/48000)
DIAG_LIMITE_GAP_MS = 60.0  # intervalo maior que ~1,4 ciclo de worklet = audível


class Cadencia:
    """Anel fixo de intervalos (ms) entre eventos, com contadores acumulados."""

    def __init__(self, maxlen: int = DIAG_JANELA):
        self.buf = deque(maxlen=maxlen)
        self.t_ultimo = 0.0
        self.t_primeiro = 0.0
        self.total = 0
        self.gaps = 0

    def registrar(self, agora: float):
        """Recebe time.monotonic() de cada evento e contabiliza o intervalo."""
        if not self.t_primeiro:
            self.t_primeiro = agora
        if self.t_ultimo:
            d = (agora - self.t_ultimo) * 1000.0
            self.buf.append(d)
            self.total += 1
            if d > DIAG_LIMITE_GAP_MS:
                self.gaps += 1
        self.t_ultimo = agora

    def resumo(self) -> dict:
        if not self.buf:
            return {}
        v = sorted(self.buf)
        n = len(v)
        janela = (self.t_ultimo - self.t_primeiro) or 1.0
        return {
            "amostras": self.total,
            # Distribuição e gap contam APENAS a janela do anel: 'gaps_gt_60ms' ao lado
            # de um 'max_ms' menor que 60 seria contradictorio e levaria a conclusao
            # errada. O acumulado do historico inteiro vai em campo proprio.
            "gaps_gt_60ms": sum(1 for x in v if x > DIAG_LIMITE_GAP_MS),
            "gaps_acumulado": self.gaps,
            "taxa_hz": round(self.total / janela, 1),
            "min_ms": round(v[0], 1),
            "mediana_ms": round(v[n // 2], 1),
            "p95_ms": round(v[min(n - 1, int(n * 0.95))], 1),
            "max_ms": round(v[-1], 1),
        }

    def registrar_valor(self, ms: float):
        """Registra um valor direto (não um intervalo), para grandezas como o atraso
        do event-loop, onde o que importa é a distribuição do próprio número."""
        agora = time.monotonic()
        if not self.t_primeiro:
            self.t_primeiro = agora
        self.buf.append(ms)
        self.total += 1
        if ms > DIAG_LIMITE_GAP_MS:
            self.gaps += 1
        self.t_ultimo = agora


def _novo_stats_cliente() -> dict:
    """Contadores por ouvinte: cadência de saída, descartes drop-oldest e profundidade
    máxima da fila. Um cliente travado precisa ser visível separadamente dos demais."""
    return {'cadencia': Cadencia(), 'enviados': 0, 'drops': 0, 'fila_max': 0}


class BridgeState:
    def __init__(self):
        cfg = load_disk_config()
        self.connected = False
        self.connecting = False
        self.connection_stats: Optional[dict] = None
        self.connection_stats_received_at: float = 0
        # WebRTC é o modo de produção (validado ao vivo em vídeo, YouTube nativo e
        # compartilhamento com áudio): liga por padrão em qualquer caminho de boot
        # (start.bat, app.pyw, .exe). Só o opt-out explícito mantém o legado JPEG.
        self.webrtc_only = os.environ.get('RNP_WEBRTC_ONLY', '1') != '0'
        self.status_message = "Pronto para conectar."
        self.room_url = cfg.get("room_url", "https://conferenciaweb.rnp.br/ifes/ifes-cefor-01")
        self.user_name = cfg.get("user_name", "OBS Studio")
        self.user_email = cfg.get("user_email", "obs@obs.com")
        self.youtube_url = cfg.get("youtube_url", "")
        self.youtube_auto_connect = bool(cfg.get("youtube_auto_connect", False))
        self.youtube_connected = False
        self.youtube_status = "Desconectado"
        self.control_theme = normalize_theme(cfg.get("control_theme"))
        
        self.cameras_list: List[dict] = []
        self.chat_messages: List[dict] = []
        self.rnp_messages_map: Dict[str, dict] = {}
        self.youtube_messages_list: List[dict] = []
        self.featured_message: Optional[dict] = None
        self.poll_data: Optional[dict] = None
        self.last_active_poll: Optional[dict] = None
        self.published_poll_timestamp: float = 0
        self.poll_display_mode: str = cfg.get("poll_display_mode", "results_only")
        self.poll_display_duration: int = int(cfg.get("poll_display_duration", 15))
        self.poll_force_visible: bool = bool(cfg.get("poll_force_visible", False))
        self.poll_style: str = cfg.get("poll_style", "neon")
        self.poll_nonce: int = 0
        self.poll_dismissed: bool = False
        
        self.screenshare_active = False
        self.presentation_mode = "Nenhum"
        self.browser: Optional[Browser] = None
        self.context: Optional[BrowserContext] = None
        self.page: Optional[Page] = None
        self.bbb_frame: Optional[Frame] = None
        self.playwright = None
        self.latest_camera_frames: Dict[str, bytes] = {}
        self.latest_presentation_frame: Optional[bytes] = None
        self.presentation_seq: int = 0
        self.presentation_refresh_requested: bool = False
        self._last_poll_instance_key: Optional[str] = None
        self.pcm_clients: Set[WebSocket] = set()
        self.peaks_clients: Set[WebSocket] = set()
        # Filas por cliente (bounded) para o broadcast de áudio/picos. Cada cliente
        # tem um sender próprio: um cliente travado (janela minimizada → página
        # WebView2 suspensa que para de drenar o socket) enche a própria fila e
        # descarta os dados mais antigos SEM bloquear o loop de recepção nem os
        # demais clientes (antes o gather esperava por todos → backpressure travava
        # o áudio do OBS inteiro enquanto o painel estivesse minimizado).
        self.pcm_queues: Dict[WebSocket, asyncio.Queue] = {}
        self.peaks_queues: Dict[WebSocket, asyncio.Queue] = {}
        # Diagnosis de cadência por fronteira do áudio (ver Cadencia mais abaixo).
        # 'pcm_chegada' mede o intervalo entre chunks AS SIM QUE O SERVIDOR OS VE;
        # 'pcm_clientes_stats' mede a saida por ouvinte; 'loop_lag' e o unicos
        # ponto comum entre dock e /stage, entao e ele que decide se o gargalo e o
        # proprio servidor. 'capture_stats' chega pela WebSocket de picos (o que o
        # worklet produziu e o que a guarda bufferedAmount jogou fora);
        # 'playback_stats' chega por POST de cada player (rearmas = underrun).
        self.pcm_clientes_stats: Dict[WebSocket, dict] = {}
        self.peaks_clientes_stats: Dict[WebSocket, dict] = {}
        self.pcm_chegada = Cadencia()
        self.loop_lag = Cadencia(maxlen=200)
        self.capture_stats: dict = {}
        self.playback_stats: Dict[str, dict] = {}
        # Ultima excecao que derrubou o socket de captura: o pipeline degrada sem
        # deixar rastro sem isso.
        self.pcm_erro: Optional[str] = None
        self.last_speaker_map: Dict[str, bool] = {}
        self.audio_channels: List[dict] = []
        self.audio_controls: Dict[str, dict] = {}
        self.youtube: Optional[dict] = None
        self.voice_speakers: List[dict] = []
        self.connection_task: Optional[asyncio.Task] = None
        
        # Opções de Grid, Câmeras e Libras
        self.focused_camera_ids: List[str] = []
        self.pinned_camera_ids: List[str] = []
        self.hidden_camera_ids: List[str] = [str(x) for x in cfg.get("hidden_camera_ids", [])]
        # IDs da reunião não são persistentes; versões antigas usavam posições.
        self.libras_camera_ids: List[str] = []
        self.libras_disabled_camera_ids: Set[str] = set()
        self.libras_saved_names: List[str] = list(cfg.get("libras_saved_names", []))
        self.libras_disabled_names: List[str] = list(cfg.get("libras_disabled_names", []))
        self.libras_auto_detect: bool = cfg.get("libras_auto_detect", True)
        self.libras_size: str = cfg.get("libras_size", "equal")
        self.show_camera_names: bool = cfg.get("show_camera_names", True)
        self.show_voice_indicator: bool = bool(cfg.get("show_voice_indicator", True))
        self.camera_name_style: str = cfg.get("camera_name_style", "glass")
        # Acesso LAN (bind 0.0.0.0). Só afeta o host de escuta no boot; o estado
        # guarda o valor para o dock refletir e o /api/config devolver.
        self.lan_access: bool = bool(cfg.get("lan_access", False))
        _fmt = cfg.get("camera_format", "original")
        self.camera_format: str = _fmt if _fmt in CAMERA_FORMATS else "original"
        _limiar = parse_speak_threshold(cfg.get("speak_peak_threshold"))
        self.speak_peak_threshold: float = (
            _limiar if _limiar is not None else DEFAULT_SPEAK_PEAK_THRESHOLD)
        _salva = cfg.get("dock_block_order")
        if isinstance(_salva, list):
            # Migração: ordens salvas antes de um bloco ser fundido/removido (ex.:
            # 'aviso' dentro de 'fontes') perdem a chave órfã em vez de invalidar tudo.
            _salva = [k for k in _salva if k in DOCK_BLOCKS]
        _ordem = parse_block_order(_salva)
        self.dock_block_order: list = _ordem if _ordem is not None else list(DOCK_BLOCKS)
        self.grid_layout_mode: str = cfg.get("grid_layout_mode", "auto")
        self.stage_preset: str = cfg.get("stage_preset", "side-by-side")
        _perf = cfg.get("performance_mode", "full")
        self.performance_mode: str = _perf if _perf in PERFORMANCE_MODES else "full"
        self.custom_camera_names: Dict[str, str] = cfg.get("custom_camera_names", {})

        # Opções de Estilização do Chat
        self.chat_style: str = cfg.get("chat_style", "glass")
        self.chat_font_size: str = cfg.get("chat_font_size", "medium")
        self.chat_max_messages: int = cfg.get("chat_max_messages", 6)
        self.show_chat_avatars: bool = cfg.get("show_chat_avatars", True)
        _chat_src = cfg.get("chat_source_filter", "all")
        self.chat_source_filter: str = _chat_src if _chat_src in CHAT_SOURCE_FILTERS else "all"
        
        # Blindagem Anti-Inatividade
        self.inactivity_bypassed_count: int = 0
        self.last_keep_alive_time: float = 0
        
        self.sync_task: Optional[asyncio.Task] = None
        self.content_sync_task: Optional[asyncio.Task] = None
        self.keep_alive_task: Optional[asyncio.Task] = None
        self.youtube_task: Optional[asyncio.Task] = None

    def set_libras_cameras(self, ids):
        requested = list(dict.fromkeys(str(cid) for cid in ids))
        cameras = {str(c['id']): c for c in self.cameras_list}
        if any(cid not in cameras for cid in requested):
            raise HTTPException(409, 'Uma câmera saiu da sala. Atualize o painel antes de marcar Libras.')
        selected_names = {normalized_name(cameras[cid].get('original_name', cameras[cid].get('name', ''))) for cid in requested}
        selected_participants = {cameras[cid]['participant_id'] for cid in requested if cameras[cid].get('participant_id')}
        for cid, cam in cameras.items():
            original = cam.get('original_name', cam.get('name', '')).strip()
            key = normalized_name(original)
            if cid in requested:
                self.libras_disabled_camera_ids.discard(cid)
                self.libras_disabled_names = [n for n in self.libras_disabled_names if normalized_name(n) != key]
                if key and key not in {normalized_name(n) for n in self.libras_saved_names}:
                    self.libras_saved_names.append(original)
            elif cid in self.libras_camera_ids or cam.get('participant_id') in selected_participants:
                self.libras_disabled_camera_ids.add(cid)
                if key not in selected_names:
                    self.libras_saved_names = [n for n in self.libras_saved_names if normalized_name(n) != key]
                    if key and key not in {normalized_name(n) for n in self.libras_disabled_names}:
                        self.libras_disabled_names.append(original)
            cam['is_libras'] = cid in requested
        self.libras_camera_ids = requested

    def reconcile_cameras(self, captured):
        live_ids = {str(c['id']) for c in captured}
        selected = set(self.libras_camera_ids) & live_ids
        selected_participants = {c['participant_id'] for c in captured if str(c['id']) in selected and c.get('participant_id')}
        self.libras_disabled_camera_ids.intersection_update(live_ids)
        self.pinned_camera_ids = [cid for cid in self.pinned_camera_ids if cid in live_ids]
        self.focused_camera_ids = [cid for cid in self.focused_camera_ids if cid in live_ids]
        self.hidden_camera_ids = [cid for cid in self.hidden_camera_ids if cid in live_ids]
        saved = {normalized_name(n) for n in self.libras_saved_names if normalized_name(n)}
        disabled = {normalized_name(n) for n in self.libras_disabled_names if normalized_name(n)}
        frames, cameras = {}, []
        for cam in captured:
            cid, original = str(cam['id']), cam['name'].strip()
            key = normalized_name(original)
            pid = cam.get('participant_id')
            if pid and pid in selected_participants and cid not in selected:
                self.libras_disabled_camera_ids.add(cid)
            blocked = cid in self.libras_disabled_camera_ids or key in disabled
            auto = self.libras_auto_detect and bool(re.search(r'\b(?:libras|intérprete|interprete|ils)\b', key))
            is_libras = not blocked and (cid in selected or key in saved or auto)
            if is_libras:
                selected.add(cid)
                if pid:
                    selected_participants.add(pid)
            else:
                selected.discard(cid)
            if cam.get('frame'):
                frames[cid] = base64.b64decode(cam['frame'])
            cameras.append({k: v for k, v in cam.items() if k != 'frame'} | {
                'id': cid, 'original_name': original,
                'name': self.custom_camera_names.get(cid, original),
                'is_libras': is_libras, 'is_focused': cid in self.focused_camera_ids,
                'is_pinned': cid in self.pinned_camera_ids,
                'is_hidden': cid in self.hidden_camera_ids})
        self.latest_camera_frames = frames
        self.cameras_list = cameras
        self.libras_camera_ids = [c['id'] for c in cameras if c['id'] in selected]
        events_hub.notify("status")

    def connection_quality(self) -> dict:
        """Qualidade de entrada, usando a pior métrica disponível na janela de 2 s."""
        result = {'level': 'unknown', 'rtt_ms': None, 'jitter_ms': None,
                  'loss_pct': None, 'age_ms': None}
        if self.connecting:
            return dict(result, level='connecting')
        if not self.connected:
            return dict(result, level='disconnected')
        sample = self.connection_stats or {}
        age = sample.get('age_ms')
        if type(age) not in (int, float) or not math.isfinite(age) or age < 0:
            return result
        age += max(0, time.monotonic() - self.connection_stats_received_at) * 1000
        if age > 6000:
            return result
        result['age_ms'] = round(age)
        if sample.get('unavailable') and not sample.get('degraded'):
            return result
        severity = 2 if sample.get('degraded') else -1
        # Faixas operacionais, não um teste de velocidade nem diagnóstico da causa.
        for key, warning, poor in (('rtt_ms', 300, 600), ('jitter_ms', 30, 60), ('loss_pct', 2, 5)):
            value = sample.get(key)
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                continue
            if key == 'loss_pct' and value > 100:
                continue
            result[key] = round(value, 2)
            severity = max(severity, 2 if value >= poor else 1 if value >= warning else 0)
        if severity >= 0:
            result['level'] = ('good', 'fair', 'poor')[severity]
        return result

    def export_config(self) -> dict:
        return {
            "room_url": self.room_url,
            "user_name": self.user_name,
            "user_email": self.user_email,
            "youtube_url": self.youtube_url,
            "youtube_auto_connect": self.youtube_auto_connect,
            "control_theme": self.control_theme,
            "show_camera_names": self.show_camera_names,
            "show_voice_indicator": self.show_voice_indicator,
            "camera_name_style": self.camera_name_style,
            "camera_format": self.camera_format,
            "speak_peak_threshold": self.speak_peak_threshold,
            "dock_block_order": self.dock_block_order,
            "grid_layout_mode": self.grid_layout_mode,
            "stage_preset": self.stage_preset,
            "performance_mode": self.performance_mode,
            "libras_size": self.libras_size,
            "libras_auto_detect": self.libras_auto_detect,
            "libras_saved_names": self.libras_saved_names,
            "poll_display_mode": self.poll_display_mode,
            "poll_display_duration": self.poll_display_duration,
            "poll_force_visible": self.poll_force_visible,
            "poll_style": self.poll_style,
            "chat_style": self.chat_style,
            "chat_font_size": self.chat_font_size,
            "chat_max_messages": self.chat_max_messages,
            "show_chat_avatars": self.show_chat_avatars,
            "chat_source_filter": self.chat_source_filter,
            "custom_camera_names": self.custom_camera_names,
            "libras_disabled_names": self.libras_disabled_names,
            "hidden_camera_ids": list(self.hidden_camera_ids),
            "lan_access": self.lan_access
        }

state = BridgeState()

def log(msg: str):
    state.status_message = msg
    print(f"[Bridge] {msg}", flush=True)
    events_hub.notify("status")

def find_active_bbb_frame(page: Page) -> Frame:
    # O cliente real da reunião é o BBB html5 client (ou o endpoint bigbluebutton).
    frames = page.frames
    for f in frames:
        if "html5client" in f.url or "/bigbluebutton/" in f.url:
            return f
    # Hosts de reunião Mconf (ex.: live-awsNNN.mconf.rnp.br/...), mas NUNCA o portal
    # conferenciaweb.rnp.br/sala/<slug>: o slug da sala pode conter "mconf" (ex.:
    # 'mconf-cefor03') e o predicado amplo escolhia o portal externo, que não tem
    # #app/webcamVideoItem -> o adaptador via zero mídia e o dock travava em 'conectando'.
    for f in frames:
        if "mconf" in f.url and "conferenciaweb" not in f.url and "/sala/" not in f.url:
            return f
    return page.main_frame

register_media_routes(app, lambda: state, find_active_bbb_frame)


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

# --------------------------------------------------------------------------
# YOUTUBE LIVE CHAT ENGINE (pytchat)
# --------------------------------------------------------------------------
async def start_youtube_chat(url_or_id: str):
    vid = extract_youtube_video_id(url_or_id)
    if not vid:
        state.youtube_status = "ID ou URL do YouTube inválido."
        state.youtube_connected = False
        return

    if state.youtube_task and not state.youtube_task.done():
        state.youtube_task.cancel()

    state.youtube_url = url_or_id.strip()
    save_disk_config(state.export_config(), best_effort=True)
    state.youtube_task = asyncio.create_task(youtube_chat_loop(vid))

async def stop_youtube_chat():
    state.youtube_connected = False
    state.youtube_status = "Desconectado"
    if state.youtube_task and not state.youtube_task.done():
        state.youtube_task.cancel()

async def youtube_chat_loop(video_id: str):
    state.youtube_connected = True
    state.youtube_status = f"Conectando ao YouTube ({video_id})..."
    print(f"[YouTube] Iniciando captura do chat para o vídeo {video_id}...")
    try:
        # interruptable=False: o default do pytchat registra signal.signal(SIGINT),
        # que estoura ("signal only works in main thread") porque criamos o chat via
        # asyncio.to_thread (worker). O ciclo de vida já é gerenciado pelo cancelamento
        # da task asyncio, então não precisamos do handler de SIGINT do pytchat.
        chat = await asyncio.to_thread(pytchat.create, video_id=video_id, interruptable=False)
        state.youtube_status = f"Ao Vivo no YouTube ({video_id})"
        print(f"[YouTube] Conectado com sucesso ao chat da Live {video_id}!")

        while state.youtube_connected and chat.is_alive():
            data = await asyncio.to_thread(chat.get)
            # NUNCA iterar data.sync_items() na thread do event-loop: no pytchat,
            # Chatdata.sync_items() é um generator que executa time.sleep(wait_sec)
            # entre itens e time.sleep(1.0) ao final quando não há mensagens novas,
            # congelando o event-loop inteiro do Python por ~1.000 ms a cada ciclo de
            # 2 s e interrompendo o repasse de áudio (/ws/pcm_in -> /ws/pcm_out) para
            # o /stage no OBS. Chatdata.items já contém a lista pronta sem sleep.
            items = data if isinstance(data, list) else getattr(data, "items", None)
            if items is None:
                items = await asyncio.to_thread(lambda: list(data.sync_items()))
            for c in items:
                t_str = ""
                if hasattr(c, 'datetime') and c.datetime:
                    parts = str(c.datetime).split()
                    t_str = parts[-1][:5] if len(parts) > 1 else str(c.datetime)[:5]
                else:
                    t_str = time.strftime("%H:%M")

                avatar_url = ""
                if hasattr(c, 'author') and hasattr(c.author, 'imageUrl'):
                    avatar_url = c.author.imageUrl or ""

                author_name = c.author.name if hasattr(c, 'author') and hasattr(c.author, 'name') else "Usuário YouTube"
                
                msg_text = ""
                if hasattr(c, 'messageEx') and isinstance(c.messageEx, list):
                    parts = []
                    for part in c.messageEx:
                        if isinstance(part, str):
                            parts.append(emojize_text(part))
                        elif isinstance(part, dict) and 'txt' in part:
                            parts.append(emojize_text(str(part['txt'])))
                    msg_text = "".join(parts)
                else:
                    raw_msg = c.message if hasattr(c, 'message') else ""
                    msg_text = emojize_text(raw_msg)

                new_msg = {
                    "id": f"yt_{int(time.time()*1000)}_{len(state.youtube_messages_list)}",
                    "source": "youtube",
                    "user": author_name,
                    "text": msg_text,
                    "time": t_str,
                    "avatar": avatar_url,
                    "timestamp": time.time()
                }

                state.youtube_messages_list.append(new_msg)
                if len(state.youtube_messages_list) > 120:
                    state.youtube_messages_list = state.youtube_messages_list[-120:]

                # Merge com mensagens RNP ordenando cronologicamente
                all_msgs = list(state.rnp_messages_map.values()) + state.youtube_messages_list
                all_msgs.sort(key=lambda x: x.get('timestamp', 0))
                state.chat_messages = all_msgs[-120:]
                events_hub.notify("chat", "status")

            await asyncio.sleep(1.0)

    except asyncio.CancelledError:
        pass
    except Exception as e:
        state.youtube_status = f"Erro no YouTube: {e}"
        print(f"[YouTube] Erro no listener: {e}")
    finally:
        state.youtube_connected = False
        if state.youtube_status.startswith("Ao Vivo"):
            state.youtube_status = "Desconectado"

# --------------------------------------------------------------------------
# RNP BIGBLUEBUTTON ENGINE
# --------------------------------------------------------------------------
async def start_connection(room_url: str, user_name: str, user_email: str):
    """Inicia uma conexão cancelando e aguardando qualquer tentativa anterior (evita duas salas ativas)."""
    previous = state.connection_task
    if previous is not None and not previous.done():
        previous.cancel()
        try:
            await previous
        except BaseException:
            pass
    state.connection_task = asyncio.create_task(run_connection(room_url, user_name, user_email))


async def cancel_connection():
    task = state.connection_task
    if task is not None and not task.done():
        task.cancel()
        try:
            await task
        except BaseException:
            pass
    state.connection_task = None


# Args de launch do navegador de captura (Edge/Chrome headless). Extraído para o
# nível de módulo para que ferramentas de diagnóstico (tools/diag_gpu_decode.py)
# subam o navegador EXATAMENTE como a produção e para run_connection reutilizar.
BROWSER_LAUNCH_ARGS = [
    '--use-fake-ui-for-media-stream',
    '--autoplay-policy=no-user-gesture-required',
    '--disable-web-security',
    '--headless=new',
    # --- Aceleração de Hardware (GPU) & Baixa Latência ---
    '--enable-gpu-rasterization',
    '--enable-zero-copy',
    '--enable-accelerated-video-decode',
    '--enable-accelerated-mjpeg-decode',
    '--enable-features=WebRtcHWDecoding,WebRtcHWEncoding,CanvasOopRasterization',
    '--disable-frame-rate-limit',
    '--ignore-gpu-blocklist',
    *(['--use-gl=angle', '--use-angle=d3d11'] if sys.platform == 'win32' else []),
    # --- Performance & Memória ---
    '--disable-dev-shm-usage',
    '--disable-background-timer-throttling',
    '--disable-backgrounding-occluded-windows',
    '--disable-renderer-backgrounding',
    '--disable-ipc-flooding-protection',
    '--disable-hang-monitor',
    # --- Reduzir overhead visual do browser ---
    '--disable-smooth-scrolling',
    '--disable-default-apps',
    '--no-first-run',
    '--disable-extensions',
    '--disable-component-update',
    '--disable-breakpad',
    '--metrics-recording-only',
    '--mute-audio',
]


def browser_channels() -> list:
    """Ordem de canais do navegador de captura, controlável por RNP_BROWSER_CHANNEL.
    No Playwright, headless=True sem 'channel' sobe o chrome-headless-shell (build
    reduzido, sem pilha de áudio real); channel='msedge'/'chrome'/'chromium' sobe o
    navegador COMPLETO em --headless=new. Valores: 'chromium'/'full' -> Chromium
    completo; 'shell'/'playwright'/'' -> chrome-headless-shell; ausente -> Edge,
    Chrome, Chromium completo, shell (nessa ordem)."""
    _canal_env = os.environ.get('RNP_BROWSER_CHANNEL')
    if _canal_env is None:
        return ["msedge", "chrome", "chromium", None]
    _canal = _canal_env.strip().lower()
    if _canal in ('chromium', 'full'):
        return ["chromium", None]
    if _canal in ('shell', 'headless_shell', 'headless-shell', 'playwright', ''):
        return [None]
    return [_canal_env.strip()]


async def run_connection(room_url: str, user_name: str, user_email: str):
    if state.connected or state.connecting:
        await stop_connection()

    state.connecting = True
    state.connected = False
    state.connection_stats = None
    state.connection_stats_received_at = 0
    state.room_url = room_url.strip()
    state.user_name = user_name.strip() if user_name.strip() else "OBS Studio"
    state.user_email = user_email.strip() if user_email.strip() else "obs@obs.com"

    save_disk_config(state.export_config(), best_effort=True)

    log("Iniciando Chromium headless...")

    try:
        state.playwright = await async_playwright().start()
        launch_args = list(BROWSER_LAUNCH_ARGS)

        browser_obj = None
        # RNP_BROWSER_CHANNEL fixa o navegador de captura sem editar codigo.
        # Isto NAO e so uma questao de marca: no Playwright, headless=True sem
        # 'channel' sobe o chrome-headless-shell (build reduzido, sem pilha de audio
        # real), enquanto channel='chromium'/'msedge'/'chrome' sobe o navegador
        # COMPLETO em --headless=new. Medido ao vivo na sala vila-velha: com o shell o
        # AudioContext avanca a ~0,63x do relogio de parede (clock_ratio de janela) e o
        # event loop do servidor chega a ~1,9 s de atraso; com o Edge completo fica em
        # 0,994x e ~6 ms. Ou seja: o que quebra o audio e o MODO headless reduzido,
        # nao o fabricante do navegador.
        #   'msedge' / 'chrome'            -> navegador do sistema (completo)
        #   'chromium' / 'full'            -> Chromium completo do Playwright
        #   'shell' / 'playwright' / ''    -> chrome-headless-shell (so p/ comparar)
        #   ausente                        -> Edge, Chrome, Chromium completo, shell
        # O ultimo item da ordem default NAO e decorativo: sem ele, uma maquina sem
        # Edge/Chrome cai direto no chrome-headless-shell, que nao tem pilha de audio
        # real e produz o stutter na fonte (medido: clock 0,63x, 62,5% da taxa nominal).
        canais_navegador = browser_channels()
        for ch in canais_navegador:
            try:
                if ch:
                    browser_obj = await state.playwright.chromium.launch(headless=True, channel=ch, args=launch_args)
                else:
                    browser_obj = await state.playwright.chromium.launch(headless=True, args=launch_args)
                if browser_obj:
                    try:
                        _versao = browser_obj.version
                    except Exception:
                        _versao = '?'
                    log(f"Chromium iniciado com sucesso via {ch if ch else 'playwright default (chrome-headless-shell: audio degrada)'} (versao {_versao})!")
                    break
            except Exception:
                continue

        if not browser_obj:
            raise RuntimeError("Nenhum navegador compatível (Edge, Chrome ou Chromium) foi encontrado.")

        state.browser = browser_obj
        state.context = await state.browser.new_context(
            viewport={'width': 1920, 'height': 1080},
            bypass_csp=True,
            java_script_enabled=True,
            ignore_https_errors=True
        )
        try:
            max_peers = int(os.environ.get('RNP_MAX_PEERS', '0'))
        except ValueError:
            max_peers = 0
        await state.context.add_init_script(f'window.RNP_MAX_PEERS = {max_peers};')
        # Modo de desempenho lido pelo adaptador (web/media-source.js) para limitar o
        # encode WebRTC quando 'eco'. Injetado ANTES do adapter para valer desde já.
        await state.context.add_init_script(f'window.RNP_PERF_MODE = {json.dumps(state.performance_mode)};')
        await state.context.add_init_script(MEDIA_SOURCE_JS)
        state.page = await state.context.new_page()

        log(f"Acessando sala RNP: {state.room_url} ...")
        await state.page.goto(state.room_url, timeout=60000)
        await asyncio.sleep(2)

        # 1. Botão Convidado
        try:
            guest_btn = state.page.locator('text="Entrar como convidado"')
            if await guest_btn.count() > 0 and await guest_btn.first.is_visible():
                log("Abrindo formulário de convidado...")
                await guest_btn.first.click()
                await asyncio.sleep(1)
        except Exception:
            pass

        # 2. Formulário Nome / Email
        try:
            name_input = state.page.locator('#user_name, input[name*="name"], input[placeholder*="nome"]')
            if await name_input.count() > 0 and await name_input.first.is_visible():
                log(f"Preenchendo identificação ({state.user_name})...")
                await name_input.first.fill(state.user_name)

            email_input = state.page.locator('#user_email, input[name*="email"], input[placeholder*="email"]')
            if await email_input.count() > 0 and await email_input.first.is_visible():
                await email_input.first.fill(state.user_email)
                await email_input.first.press('Enter')
                log("Formulário de convidado enviado.")
                await asyncio.sleep(3)
        except Exception:
            pass

        # 3. Confirmar entrada (com suporte a sala ainda fechada/aguardando moderador)
        try:
            final_enter = state.page.locator('input[value="Entrar"], button:has-text("Entrar"), a.btn:has-text("Entrar")')
            if await final_enter.count() > 0 and await final_enter.first.is_visible():
                # Verificar se o botão está desabilitado (ex: "A videoconferência ainda não começou")
                if await final_enter.first.is_disabled():
                    log("⏳ Sala ainda não começou. Aguardando o moderador iniciar a sessão...")
                    while state.connecting and await final_enter.first.is_disabled():
                        await asyncio.sleep(2)
                
                if not state.connecting:
                    return

                log("Confirmando entrada na sala...")
                await final_enter.first.click(timeout=10000)
        except Exception as e:
            log(f"Aviso na confirmação de entrada: {e}")

        # 4. Aguardar sessão BigBlueButton carregar
        log("Aguardando carregamento da sessão BigBlueButton...")
        target_frame = None
        for _ in range(45):
            if not state.connecting:
                return
            curr_frame = find_active_bbb_frame(state.page)
            try:
                indicators = curr_frame.locator('#layout, #app, [data-test="webcamVideoItem"], [data-test="listenOnlyBtn"], [aria-label="Somente ouvir"], [aria-label="Listen only"]')
                if await indicators.count() > 0:
                    target_frame = curr_frame
                    break
            except Exception:
                pass
            await asyncio.sleep(1)

        if not target_frame:
            target_frame = find_active_bbb_frame(state.page)
        state.bbb_frame = target_frame
        log("Conectado ao BigBlueButton!")

        # 5. Fechar modal Somente Ouvir
        # Timeout reduzido de 20s para 8s: salas com auto-join (ex.: vila-velha)
        # não exibem o dialog, e esperar 20s à toa atrasa a conexão em ~12s.
        try:
            listen_btn = target_frame.locator('[data-test="listenOnlyBtn"], [aria-label="Somente ouvir"], [aria-label="Listen only"], button:has-text("Somente ouvir")')
            await listen_btn.first.wait_for(state="visible", timeout=10000)
            await listen_btn.first.click()
            log("Modo ouvinte ativado.")
        except Exception:
            pass

        # 6. Abrir chat público
        try:
            chat_btn = target_frame.locator('[aria-label="Bate-papo público"], [aria-label="Public Chat"], [data-test="publicChat"]')
            if await chat_btn.count() > 0:
                await chat_btn.first.click()
                log("Chat público aberto.")
        except Exception:
            pass

        # 7. Iniciar áudio PCM Float32
        log("Iniciando transmissão de áudio PCM de baixa latência...")
        await ensure_media_adapter(target_frame)
        await target_frame.evaluate('(url) => window.RnpMedia.startPcm(url)',
                                    f'ws://127.0.0.1:{os.environ.get("RNP_PORT", "3333")}/ws/pcm_in')

        state.connected = True
        state.connecting = False
        log("Conectado à sala RNP! Sincronizando vídeo, apresentação, áudio, chat e enquetes...")

        if state.sync_task and not state.sync_task.done():
            state.sync_task.cancel()
        state.sync_task = asyncio.create_task(sync_loop())

        if state.content_sync_task and not state.content_sync_task.done():
            state.content_sync_task.cancel()

        if state.keep_alive_task and not state.keep_alive_task.done():
            state.keep_alive_task.cancel()
        state.keep_alive_task = asyncio.create_task(keep_alive_loop())

        # Monitor de latencia do event-loop: nasce junto da conexao para a janela de
        # amostracao comecar zero no mesmo instante em que o audio comeca a fluir.
        if not hasattr(state, 'loop_lag_task') or state.loop_lag_task.done():
            state.loop_lag_task = asyncio.create_task(loop_lag_monitor())

        # Zera os contadores a cada conexao para o diagnostico refletir SO esta sessao.
        state.pcm_chegada = Cadencia()
        state.loop_lag = Cadencia(maxlen=200)
        state.capture_stats = {}
        state.playback_stats = {}

        if state.youtube_auto_connect and state.youtube_url:
            asyncio.create_task(start_youtube_chat(state.youtube_url))

    except asyncio.CancelledError:
        # Cancelada por um connect/disconnect novo: libera o navegador e sai sem marcar como conectado.
        state.connecting = False
        if state.browser:
            try:
                await state.browser.close()
            except Exception:
                pass
            state.browser = None
        raise
    except Exception as e:
        state.connected = False
        state.connecting = False
        log(f"Erro na conexão: {e}")

async def stop_connection():
    log("Desconectando da sala...")
    state.connected = False
    state.connecting = False
    state.connection_stats = None
    state.connection_stats_received_at = 0
    if state.sync_task and not state.sync_task.done():
        state.sync_task.cancel()
    if state.content_sync_task and not state.content_sync_task.done():
        state.content_sync_task.cancel()
    if state.keep_alive_task and not state.keep_alive_task.done():
        state.keep_alive_task.cancel()
    if state.browser:
        try:
            await state.browser.close()
        except Exception:
            pass
        state.browser = None
    if state.playwright:
        try:
            await state.playwright.stop()
        except Exception:
            pass
        state.playwright = None
    state.bbb_frame = None
    state.cameras_list.clear()
    state.latest_camera_frames.clear()
    state.audio_channels.clear()
    state.audio_controls.clear()
    state.libras_camera_ids.clear()
    state.libras_disabled_camera_ids.clear()
    state.latest_presentation_frame = None
    state.presentation_seq = 0
    state.screenshare_active = False
    state.presentation_mode = "Nenhum"
    state.poll_data = None
    state._last_poll_instance_key = None
    log("Desconectado.")

# Batida de 50 ms cujo excedente e o tempo em que o event-loop nao conseguirou
# rodar tarefa nenhuma. E a unica medida que explica, sozinha, um stutter CONSTANTE
# e SIMULTANEO no dock e no /stage: o loop e o unicos ponto compartilhado pelos dois
# ouvintes, entao se ele atrasa, ambos atrasam juntos e a cadencia de chegada deles
# fica em rajadas mesmo com o navegador de captura perfeito.
LOOP_BATIDA_S = 0.05


async def loop_lag_monitor():
    while True:
        t0 = time.monotonic()
        await asyncio.sleep(LOOP_BATIDA_S)
        state.loop_lag.registrar_valor((time.monotonic() - t0 - LOOP_BATIDA_S) * 1000.0)


def _diag_snapshot() -> dict:
    """Retrato do caminho do áudio por fronteira, para ler no /api/status.
    leitura_barata: ordena no maximo 512 floats por anel, 1x por poll de 1 s."""
    ouvintes = []
    for st in state.pcm_clientes_stats.values():
        ouvintes.append({
            'enviados': st['enviados'],
            'drops_oldest': st['drops'],
            'fila_max': st['fila_max'],
            **(st['cadencia'].resumo() or {}),
        })
    return {
        'esperado_hz': round(48000 / 2048, 1),
        'erro_pcm_in': state.pcm_erro,
        'chegada_pcm_in': state.pcm_chegada.resumo(),
        'event_loop_atraso_ms': state.loop_lag.resumo(),
        'captura': state.capture_stats,
        'ouvintes': ouvintes,
        'playback': state.playback_stats,
    }


async def keep_alive_loop():
    while state.connected and state.page:
        try:
            target_frame = find_active_bbb_frame(state.page)
            await target_frame.evaluate('''() => {
                try {
                    const x = 200 + Math.floor(Math.random() * 300);
                    const y = 200 + Math.floor(Math.random() * 300);
                    window.dispatchEvent(new MouseEvent('mousemove', { clientX: x, clientY: y, bubbles: true }));
                    document.dispatchEvent(new MouseEvent('mousemove', { clientX: x, clientY: y, bubbles: true }));
                    window.dispatchEvent(new Event('focus'));
                } catch(e) {}
            }''')
            
            state.last_keep_alive_time = time.time()

            inactivity_selectors = [
                '[data-test="inactivityWarningConfirmBtn"]',
                '[data-test="confirmInactivity"]',
                '[data-test*="inactivity" i] button:has-text("Verificar")',
                '[data-test*="inactivity" i] button:has-text("Confirmar")',
                '.modal:has-text("Verificação de atividade") button:has-text("Verificar")',
                '.modal:has-text("atividade do usuário") button:has-text("Verificar")',
                '[role="dialog"]:has-text("Verificação de atividade") button:has-text("Verificar")',
                '[role="dialog"]:has-text("atividade do usuário") button:has-text("Verificar")',
                'button:has-text("Sim, ainda estou aqui")',
                'button:has-text("I\'m still here")',
                'button:has-text("Stay in meeting")'
            ]

            # O modal "Verificação de atividade do usuário" da RNP pode montar tanto no
            # frame do BigBlueButton quanto no documento externo da sala; varre todos.
            candidate_frames = [target_frame]
            try:
                candidate_frames = state.page.frames
            except Exception:
                pass
            for frame in candidate_frames:
                dismissed = False
                for sel in inactivity_selectors:
                    try:
                        btn = frame.locator(sel)
                        if await btn.count() > 0 and await btn.first.is_visible():
                            # Proteção absoluta: NUNCA clicar em opções ou botões de enquete/votação!
                            is_poll = await btn.first.evaluate('''el => {
                                if (el.closest('#polling-container, [data-test*="poll" i], [class*="poll" i], aside[class*="poll" i], [aria-label*="enquete" i], [aria-label*="poll" i]')) return true;
                                if (el.matches('[data-test*="poll" i], [class*="poll" i], [data-test="pollAnswerOption"]')) return true;
                                const host = el.closest('.modal, [role="dialog"], [role="region"], aside, section');
                                if (host) {
                                    const hTxt = ((host.getAttribute('data-test') || '') + ' ' + (host.textContent || '')).toLowerCase();
                                    if (hTxt.includes('enquete') || hTxt.includes('polling') || hTxt.includes('opções da enquete') || hTxt.includes('pergunta da enquete')) return true;
                                }
                                return false;
                            }''')
                            if is_poll:
                                continue

                            await btn.first.click()
                            state.inactivity_bypassed_count += 1
                            log(f"🛡️ Modal de inatividade da RNP interceptado e confirmado automaticamente ({state.inactivity_bypassed_count}x)!")
                            dismissed = True
                            break
                    except Exception:
                        pass
                if dismissed:
                    break

            # Contabiliza confirmações feitas pelo guard em página (MutationObserver do
            # media-source.js), que resolvem o modal em subsegundo sem passar por aqui.
            try:
                dismissed_in_page = await target_frame.evaluate('() => window._rnpInactivityDismissed || 0')
                if dismissed_in_page > state.inactivity_bypassed_count:
                    state.inactivity_bypassed_count = dismissed_in_page
            except Exception:
                pass
        except Exception:
            pass

        await asyncio.sleep(25)

# Cadência do sync_loop em produção (webrtc_only): cada volta faz evaluate por
# câmera (fps/fala), então 4 Hz custava caro no piso da ponte. 2 Hz mantém os
# chips de fala e o fps da barra responsivos pela metade do custo. O legado
# (JPEG) continua em 0.05 s porque o mosaico de frames depende dessa cadência.
SYNC_INTERVAL_WEBRTC = 0.5
# Modo econômico: metade da cadência (1 Hz) corta pela metade o custo dos evaluate()
# por câmera (fps/fala) no piso da ponte. Só vale em webrtc_only; o legado JPEG
# mantém 0,05 s independente do modo (o mosaico de frames depende dessa cadência).
SYNC_INTERVAL_ECO = 1.0


def sync_interval(webrtc_only: bool, performance_mode: str) -> float:
    """Intervalo-alvo de cada volta do sync_loop, derivado do modo de operação e de
    desempenho. Legado JPEG: 0,05 s. webrtc_only: 0,5 s em 'full', 1,0 s em 'eco'."""
    if not webrtc_only:
        return 0.05
    if performance_mode == 'eco':
        return SYNC_INTERVAL_ECO
    return SYNC_INTERVAL_WEBRTC

# Timeout do evaluate() principal do sync_loop (câmeras/áudio/stats). Se a main
# thread do BBB travar, o evaluate penduraria para sempre e congelaria o loop
# inteiro (chips de fala, fps, chat, enquete). Com timeout a volta é abortada e a
# próxima tenta de novo — degrada graciosamente em vez de travar.
SYNC_EVAL_TIMEOUT = 8.0


async def aplicar_perf_mode_ao_vivo():
    """Re-aplica (ou remove) os tetos de encode nos peers WebRTC já abertos, para o
    performance_mode valer sem reconectar. A cadência do sync_loop lê o novo modo na
    próxima volta. Chamado por /api/grid/config, /api/config/save e /api/config/reset:
    mudar só o estado deixava os peers abertos com os caps antigos (bug da auditoria).
    O adapter tem guarda version===1, então re-avaliar o JS é no-op: só setPerfMode
    re-aplica aos peers abertos."""
    if state.connected and state.page:
        try:
            _frame = find_active_bbb_frame(state.page)
            await asyncio.wait_for(
                _frame.evaluate('(m) => window.RnpMedia?.setPerfMode(m)', state.performance_mode),
                timeout=SYNC_EVAL_TIMEOUT)
        except Exception:
            pass

# --------------------------------------------------------------------------
# Broadcast de áudio/picos por fila (não-bloqueante)
# --------------------------------------------------------------------------
# Cada cliente tem uma fila bounded e um sender próprio. O loop de recepção só faz
# put_nowait (nunca bloqueia); um cliente que para de drenar (ex.: painel WebView2
# minimizado/suspenso) enche a própria fila e descarta os chunks mais antigos para
# se manter "ao vivo", sem travar o áudio dos demais clientes (OBS). Antes o
# broadcast usava asyncio.gather aguardando todos os send_* → um cliente travado
# causava backpressure no WebSocket da sala e o áudio picotava/parava por inteiro.
PCM_QUEUE_MAX = 64     # ~2-3 s de áudio (chunks de ~40-60 ms) antes de descartar
PEAKS_QUEUE_MAX = 32   # picos são leves (JSON dos medidores); janela menor

# (As primitivas de diagnóstico — Cadencia, DIAG_* — ficam acima de BridgeState.)


def _enqueue_latest(queue: asyncio.Queue, item, stats: Optional[dict] = None):
    """Coloca na fila sem bloquear; se estiver cheia, descarta o item mais antigo.
    Cada descarte é contado (Plano B do note): sem este número, 'o cliente perdeu
    áudio' e 'o cliente está ao vivo' são indistinguíveis no /api/status."""
    try:
        queue.put_nowait(item)
    except asyncio.QueueFull:
        if stats is not None:
            stats['drops'] += 1
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
        try:
            queue.put_nowait(item)
        except asyncio.QueueFull:
            pass
    if stats is not None and queue.qsize() > stats['fila_max']:
        stats['fila_max'] = queue.qsize()


async def _client_sender(websocket: WebSocket, queue: asyncio.Queue, stats: Optional[dict] = None):
    """Drena a fila do cliente e envia: ('bin', bytes) → PCM; ('txt', str) → speakers.
    Roda isolado por cliente; se o send bloquear (cliente travado), só esta tarefa
    espera — o loop de recepção e os outros clientes seguem livres.
    Mede a cadência de SAIDA: é o que aquele cliente de fato enxerga, e é o que
    separa 'chegou irregular do navegador' de 'saiu irregular do servidor'."""
    try:
        while True:
            kind, payload = await queue.get()
            if kind == 'bin':
                await websocket.send_bytes(payload)
            else:
                await websocket.send_text(payload)
            if stats is not None:
                stats['enviados'] += 1
                stats['cadencia'].registrar(time.monotonic())
    except Exception:
        pass


async def sync_loop():
    last_slide_check = 0.0
    last_slide_sig = None
    last_slide_shot = 0.0
    last_chat_check = 0.0
    last_poll_check = 0.0
    while state.connected and state.page:
        t_start = time.time()
        try:
            target_frame = find_active_bbb_frame(state.page)
            state.bbb_frame = target_frame
            await ensure_media_adapter(target_frame)

            # 1. Capturar todas as Webcams com aceleracao, canvas persistente e deteccao de audio/fala
            cam_data = await asyncio.wait_for(target_frame.evaluate('''(captureJpeg) => {
                if (!window._camCanvasMap) window._camCanvasMap = {};
                const list = [];
                const seenVideos = new Set();

                // 🎙️ COLETAR NOMES DE QUEM ESTÁ FALANDO NOS TALKING INDICATORS (TOPO)
                const activeTalkerNames = new Set();
                const talkerSelectors = [
                    '[data-test="isTalking"]',
                    'button[data-test="isTalking"]',
                    '[data-test="talkingIndicator"] button',
                    '[data-test="talkingIndicator"]',
                    'div[class*="TalkingIndicatorButton"]',
                    'div[class*="IsTalkingWrapper"]',
                    'div[class*="talkingIndicator"]',
                    'div[class*="Speaking"]',
                    'div[class*="speaking"]',
                    '[class*="talkingUser"]',
                    '[class*="voiceUser"]',
                    '[aria-label*="falando" i]',
                    '[aria-label*="speaking" i]',
                    '[aria-label*="talking" i]'
                ];

                talkerSelectors.forEach(sel => {
                    try {
                        const els = document.querySelectorAll(sel);
                        els.forEach(el => {
                            const isWas = el.getAttribute('data-test') === 'wasTalking' || 
                                          (el.className && typeof el.className === 'string' && el.className.includes('wasTalking'));
                            if (isWas) return;
                            
                            let txt = (el.innerText || el.getAttribute('aria-label') || '').trim();
                            if (txt) {
                                txt = txt.replace(/falando\\s*:?/i, '')
                                         .replace(/speaking\\s*:?/i, '')
                                         .replace(/talking\\s*:?/i, '')
                                         .replace(/microfone\\s*:?/i, '')
                                         .trim();
                                if (txt.length >= 2) {
                                    txt.split('\\n').forEach(part => {
                                        const p = part.trim().toLowerCase();
                                        if (p && p.length >= 2 && !p.includes('opções') && !p.includes('abrir')) {
                                            activeTalkerNames.add(p);
                                        }
                                    });
                                }
                            }
                        });
                    } catch(e) {}
                });

                const videoEntries = window.RnpMedia.cameraEntries();
                videoEntries.forEach((entry) => {
                    const video = entry.video;
                    if (video.id === 'screenshareVideo' || video.closest('#screenshareContainer') || video.closest('[data-test="screenshareVideo"]')) {
                        return;
                    }
                    if (seenVideos.has(video)) return;
                    seenVideos.add(video);

                    const parent = video.closest('[data-test="webcamVideoItem"]') || video.closest('[data-test="webcamItem"]') || video.closest('div[class*="VideoListItem"]') || video.parentElement;
                    
                    let name = entry.name;
                    if (parent) {
                        const dropdown = parent.querySelector('[data-test="dropdownWebcamButton"], [class*="dropdownWebcamButton"]');
                        if (dropdown && dropdown.innerText.trim()) {
                            name = dropdown.innerText.trim();
                        }

                        if (!name) {
                            const squeezedBtn = parent.querySelector('[data-test="webcamOptionsMenuSqueezed"], button[aria-label*="Opções de webcam"], button[aria-label*="Webcam options"]');
                            if (squeezedBtn && squeezedBtn.getAttribute('aria-label')) {
                                name = squeezedBtn.getAttribute('aria-label').replace(/Opções de webcam/i, '').replace(/Webcam options/i, '').trim();
                            }
                        }

                        if (!name) {
                            const anyAria = parent.querySelector('button[aria-label]');
                            if (anyAria && anyAria.getAttribute('aria-label') && !anyAria.getAttribute('aria-label').includes('Abrir')) {
                                name = anyAria.getAttribute('aria-label').replace(/Opções de webcam/i, '').replace(/Webcam options/i, '').trim();
                            }
                        }

                        if (!name) {
                            const spans = Array.from(parent.querySelectorAll('span, [class*="userName"], h2, p, div')).map(s => s.innerText.trim()).filter(Boolean);
                            for (let s of spans) {
                                if (s && !s.includes('Opções') && !s.includes('Abrir') && !s.includes('window') && s.length > 2) {
                                    name = s.split('\\n')[0].trim();
                                    break;
                                }
                            }
                        }
                    }

                    if (!name || name.length < 2) {
                        name = `Câmera ${list.length + 1}`;
                    }

                    // 🎙️ DETECÇÃO INDIVIDUAL DE STATUS DE ÁUDIO / FALA
                    let isMuted = false;
                    let isSpeaking = false;

                    if (parent) {
                        const parentClass = (parent.className && typeof parent.className === 'string') ? parent.className : '';
                        if (parentClass.match(/talking|speaking|isTalking|activeSpeaker|voiceActive/i)) {
                            isSpeaking = true;
                        }

                        const micEls = parent.querySelectorAll('button, svg, i, span, div[class*="mic"], div[class*="audio"], div[class*="voice"], div[class*="status"]');
                        micEls.forEach(m => {
                            const mClass = (m.className && typeof m.className === 'string' ? m.className : (m.className && m.className.baseVal ? m.className.baseVal : '')).toLowerCase();
                            const mAria = (m.getAttribute('aria-label') || m.getAttribute('title') || '').toLowerCase();
                            
                            if (mClass.includes('mute') || mClass.includes('audio_off') || mAria.includes('mudo') || mAria.includes('muted') || mAria.includes('desativado')) {
                                isMuted = true;
                            }
                            if (mClass.includes('speaking') || mClass.includes('talking') || mClass.includes('voiceactive') || mAria.includes('falando') || mAria.includes('speaking')) {
                                isSpeaking = true;
                            }
                        });

                        if (parent.querySelector('[data-test="isTalking"], [class*="speaking"], [class*="isTalking"]')) {
                            isSpeaking = true;
                        }
                    }

                    const camNameLower = name.toLowerCase().trim();
                    if (!isMuted && activeTalkerNames.size > 0) {
                        for (const tName of activeTalkerNames) {
                            if (camNameLower.includes(tName) || tName.includes(camNameLower)) {
                                isSpeaking = true;
                                break;
                            }
                            const tPrefix = tName.replace(/\\.+$/, '').trim();
                            if (tPrefix.length >= 4 && camNameLower.startsWith(tPrefix)) {
                                isSpeaking = true;
                                break;
                            }
                            const camParts = camNameLower.split(/\\s+/).filter(w => w.length > 2);
                            const tParts = tName.split(/\\s+/).filter(w => w.length > 2);
                            if (camParts.length > 0 && tParts.length > 0 && camParts[0] === tParts[0]) {
                                if (tParts.length === 1 || camParts.length === 1 || (camParts.length > 1 && tParts.length > 1 && camParts[1] === tParts[1])) {
                                    isSpeaking = true;
                                    break;
                                }
                            }
                        }
                    }

                    if (isMuted) {
                        isSpeaking = false;
                    }

                    const w = video.videoWidth || video.clientWidth || 903;
                    const h = video.videoHeight || video.clientHeight || 508;
                    
                    let frame = null;
                    if (captureJpeg) {
                        const camKey = entry.id;
                        let canvas = window._camCanvasMap[camKey];
                        if (!canvas) {
                            canvas = document.createElement('canvas');
                            window._camCanvasMap[camKey] = canvas;
                        }
                        if (canvas.width !== w || canvas.height !== h) {
                            canvas.width = w;
                            canvas.height = h;
                        }
                        const ctx = canvas.getContext('2d', { alpha: false, desynchronized: true });
                        ctx.drawImage(video, 0, 0, w, h);
                        frame = canvas.toDataURL('image/jpeg', 0.80).slice(23);
                    }

                    window._fpsSamples = window._fpsSamples || new Map();
                    const q = (video.getVideoPlaybackQuality ? video.getVideoPlaybackQuality() : null);
                    const nowMs = performance.now();
                    const prevFps = window._fpsSamples.get(entry.id);
                    let fps = (prevFps && q && nowMs > prevFps.t) ? (q.totalVideoFrames - prevFps.f) / ((nowMs - prevFps.t) / 1000) : 0;
                    if (fps < 0) fps = 0;
                    window._fpsSamples.set(entry.id, {t: nowMs, f: q ? q.totalVideoFrames : 0});

                    list.push({
                        id: entry.id,
                        participant_id: entry.participant_id,
                        name: name,
                        width: w,
                        height: h,
                        fps: Math.round(fps * 10) / 10,
                        frame: frame,
                        is_speaking: isSpeaking,
                        is_muted: isMuted
                    });
                });

                const liveIds = new Set(list.map(c => c.id));
                for (const id of Object.keys(window._camCanvasMap)) {
                    if (!liveIds.has(id)) delete window._camCanvasMap[id];
                }
                if (window._fpsSamples) {
                    for (const id of [...window._fpsSamples.keys()]) {
                        if (!liveIds.has(id)) window._fpsSamples.delete(id);
                    }
                }
                return {cameras: list, audio: window.RnpMedia.audioInfo(), youtube: window.RnpMedia.youtubeState(),
                    connection_stats: window.RnpConnection?.snapshot() || null};
            }''', not state.webrtc_only), timeout=SYNC_EVAL_TIMEOUT)

            state.audio_channels = cam_data['audio']
            state.youtube = cam_data.get('youtube')
            state.connection_stats = cam_data.get('connection_stats')
            state.connection_stats_received_at = time.monotonic()

            # Fala por pico real do microfone (independe dos indicadores de DOM do BBB).
            # O limiar vem do estado, não de constante: cada sala/operador tem um ganho
            # de microfone diferente e o dock permite ajustar em runtime.
            limiar_fala = state.speak_peak_threshold
            peaks = {}
            for a in cam_data.get('audio', []):
                pid = a.get('participant_id')
                if pid and not str(a.get('id', '')).startswith('screen-audio-'):
                    peaks[pid] = max(peaks.get(pid, 0.0), float(a.get('peak') or 0.0))
            for cam in cam_data['cameras']:
                pid = cam.get('participant_id')
                if pid and peaks.get(pid, 0.0) > limiar_fala:
                    cam['is_speaking'] = True
            cam_pids = {c.get('participant_id') for c in cam_data['cameras'] if c.get('participant_id')}
            state.voice_speakers = [
                {'id': a.get('id'), 'participant_id': a.get('participant_id'), 'name': a.get('name')}
                for a in cam_data.get('audio', [])
                if a.get('participant_id')
                and not str(a.get('id', '')).startswith('screen-audio-')
                and float(a.get('peak') or 0.0) > limiar_fala
                and a['participant_id'] not in cam_pids
            ]

            state.reconcile_cameras(cam_data['cameras'])
            cams_info = state.cameras_list

            # 🎙️ Notificar clientes conectados via WebSocket sobre os oradores ativos em tempo real
            speaker_map = {str(c['id']): bool(c.get('is_speaking', False)) for c in cams_info}
            if speaker_map != state.last_speaker_map and state.pcm_clients:
                state.last_speaker_map = speaker_map
                msg_txt = json.dumps({"type": "speakers", "speakers": speaker_map})
                # Enfileira (não-bloqueante) no sender de cada cliente PCM; um cliente
                # travado não segura o sync_loop.
                for ws_cli, q in list(state.pcm_queues.items()):
                    _enqueue_latest(q, ('txt', msg_txt), state.pcm_clientes_stats.get(ws_cli))

            force_pres_refresh = state.presentation_refresh_requested
            if force_pres_refresh:
                state.presentation_refresh_requested = False
                last_slide_sig = None
                last_slide_shot = 0.0

            # 2. Capturar Apresentação (Screenshare rápido via Canvas)
            screen_data = await asyncio.wait_for(target_frame.evaluate('''(arg) => {
                const captureJpeg = !!(arg && arg.captureJpeg);
                const forceRestore = !!(arg && arg.forceRestore);
                // Ocultar popups de microfone/mudo da RNP ("Clique em ... para ativar seu microfone.")
                // que sobrepõem a borda inferior da área de apresentação.
                if (!document.getElementById('rnp-hide-mic-popup-style')) {
                    const st = document.createElement('style');
                    st.id = 'rnp-hide-mic-popup-style';
                    st.textContent = `
                        [data-test="muteModal"],
                        [data-test="unmuteModal"],
                        [class*="muteModal" i],
                        [class*="muteWarning" i],
                        [role="tooltip"] {
                            display: none !important;
                            visibility: hidden !important;
                            opacity: 0 !important;
                            pointer-events: none !important;
                        }
                    `;
                    (document.head || document.documentElement).appendChild(st);
                }
                const micPopupRe = /ativar seu microfone|unmute your microphone|activar su micr[oó]fono|abrir seu microfone/i;
                const stopSelector = 'body, html, main, #app, #layout, #presentationContainer, [data-test="presentationContainer"], [data-test="presentationArea"], [class*="presentationWrapper"], [data-test="whiteboard"], #svgContainer';
                for (const el of document.querySelectorAll('div, span, p, aside, section')) {
                    if (el.matches(stopSelector) || el.closest('[data-test="chatMessages"], #chat-messages, [data-test="chatMessageItem"]')) continue;
                    const txt = (el.textContent || '').replace(/\\s+/g, ' ').trim();
                    if (!txt || txt.length > 140 || !micPopupRe.test(txt)) continue;
                    if (el.querySelector('video, #presentationContainer, [data-test="presentationContainer"], [data-test="whiteboard"]')) continue;
                    let target = el;
                    while (
                        target.parentElement &&
                        !target.parentElement.matches(stopSelector) &&
                        !target.parentElement.querySelector('video, #presentationContainer, [data-test="presentationContainer"], [data-test="whiteboard"]')
                    ) {
                        const pTxt = (target.parentElement.textContent || '').replace(/\\s+/g, ' ').trim();
                        if (pTxt.length > txt.length + 10 || !micPopupRe.test(pTxt)) break;
                        target = target.parentElement;
                    }
                    if (target.style.display !== 'none') {
                        target.style.setProperty('display', 'none', 'important');
                        target.style.setProperty('visibility', 'hidden', 'important');
                        target.style.setProperty('opacity', '0', 'important');
                        window._rnpHiddenMicPopups = (window._rnpHiddenMicPopups || 0) + 1;
                    }
                }
                if (forceRestore) {
                    const restoreBtn = document.querySelector('[data-test="restorePresentation"], button[aria-label*="Restaurar apresentação" i], button[aria-label*="Restore presentation" i]');
                    if (restoreBtn && !restoreBtn.disabled && !restoreBtn.closest('#polling-container, [data-test*="poll" i], [class*="poll" i]')) {
                        restoreBtn.click();
                    }
                }
                const isLiveScreenVideo = (v) => {
                    if (!v || !(v.videoWidth > 0)) return false;
                    if (v.dataset.localStream === 'true' || v.dataset.currentUserStream === 'true') return false;
                    if (v.closest('[data-user-name], [data-test="webcamVideoItem"], [data-test="webcamItem"], [data-test="webcamItemTalkingUser"]')) return false;
                    const rect = v.getBoundingClientRect();
                    if (rect.width < 200 || rect.height < 150) return false;
                    const tracks = v.srcObject && v.srcObject.getVideoTracks ? v.srcObject.getVideoTracks() : [];
                    if (tracks.length > 0 && !tracks.some(t => t.readyState === 'live')) return false;
                    return true;
                };
                const vidCandidates = Array.from(document.querySelectorAll('#screenshareVideo, #screenshareContainer video, [data-test="screenshareVideo"], [data-test*="screenshare" i] video, [id*="screenshare" i] video, [class*="screenshare" i] video'));
                let vid = vidCandidates.find(isLiveScreenVideo);
                if (!vid) {
                    vid = Array.from(document.querySelectorAll('video')).find(isLiveScreenVideo) || null;
                }
                if (vid) {
                    if (!captureJpeg) return { mode: 'screenshare', frame: null };
                    if (!window._screenCanvas) {
                        window._screenCanvas = document.createElement('canvas');
                    }
                    const canvas = window._screenCanvas;
                    const w = vid.videoWidth || 1920;
                    const h = vid.videoHeight || 1080;
                    if (canvas.width !== w || canvas.height !== h) {
                        canvas.width = w;
                        canvas.height = h;
                    }
                    const ctx = canvas.getContext('2d', { alpha: false, desynchronized: true });
                    ctx.drawImage(vid, 0, 0, w, h);
                    return { mode: 'screenshare', frame: canvas.toDataURL('image/jpeg', 0.80).slice(23) };
                }
                const presCandidates = Array.from(document.querySelectorAll('#presentationContainer, [data-test="presentationContainer"], [data-test="presentationArea"], [class*="presentationWrapper"]'))
                    .filter(p => p && p.offsetWidth > 0 && p.offsetHeight > 0);
                // Escolhe o maior contêiner visível (evita capturar wrapper/miniatura pequena)
                presCandidates.sort((a, b) => (b.offsetWidth * b.offsetHeight) - (a.offsetWidth * a.offsetHeight));
                const pres = presCandidates[0] || null;
                if (pres) {
                    const img = pres.querySelector('image, img');
                    const src = img ? (img.getAttribute('href') || img.getAttribute('xlink:href') || img.src || '') : '';
                    const sig = `${pres.offsetWidth}x${pres.offsetHeight}:${src}:${pres.querySelectorAll('g,path,text,shape,line,rect,circle,polyline,polygon').length}:${(pres.textContent || '').length}:${window._rnpHiddenMicPopups || 0}`;
                    return { mode: 'slides', sig };
                }
                // Se o BBB minimizou a apresentação após fechar o compartilhamento de tela,
                // restaura pelo botão explícito de apresentação (nunca toca em botões de enquete).
                const nowRestoreMs = Date.now();
                if (!window._rnpLastRestorePresAt || (nowRestoreMs - window._rnpLastRestorePresAt) > 5000) {
                    const restoreBtn = document.querySelector('[data-test="restorePresentation"], button[aria-label*="Restaurar apresentação" i], button[aria-label*="Restore presentation" i]');
                    if (restoreBtn && !restoreBtn.disabled && !restoreBtn.closest('#polling-container, [data-test*="poll" i], [class*="poll" i]')) {
                        window._rnpLastRestorePresAt = nowRestoreMs;
                        restoreBtn.click();
                    }
                }
                return null;
            }''', {"captureJpeg": not state.webrtc_only, "forceRestore": force_pres_refresh}), timeout=SYNC_EVAL_TIMEOUT)

            prev_pres_state = (state.screenshare_active, state.presentation_mode, state.latest_presentation_frame is not None)
            prev_pres_bytes = state.latest_presentation_frame

            if screen_data and screen_data.get('mode') == 'screenshare':
                state.latest_presentation_frame = base64.b64decode(screen_data['frame']) if screen_data['frame'] else None
                state.screenshare_active = True
                state.presentation_mode = "Tela Compartilhada (2.5K/1080p)"
                last_slide_sig = None
                last_slide_shot = 0.0
            else:
                if state.screenshare_active:
                    last_slide_sig = None
                    last_slide_shot = 0.0
                now = time.time()
                slide_sig = screen_data.get('sig') if screen_data and screen_data.get('mode') == 'slides' else None
                slide_changed = (slide_sig is not None and slide_sig != last_slide_sig) or (slide_sig is not None and state.latest_presentation_frame is None)
                if slide_changed or (now - last_slide_check >= 1.0):
                    last_slide_check = now
                    ext_video_loc = target_frame.locator('[data-test="videoPlayer"], div[class*="videoPlayer"], [data-test="externalVideoPlayer"], #external-video-player, div[class*="externalVideo"]')
                    if await ext_video_loc.count() > 0 and await ext_video_loc.first.is_visible():
                        if not state.webrtc_only or state.latest_presentation_frame is None or (now - last_slide_shot >= 3.0):
                            try:
                                vid_bytes = await ext_video_loc.first.screenshot(type="jpeg", quality=80, timeout=3000, animations="allow")
                                state.latest_presentation_frame = vid_bytes
                                last_slide_shot = now
                            except Exception:
                                pass
                        state.screenshare_active = True
                        state.presentation_mode = "Vídeo do YouTube (RNP)"
                    elif slide_changed or (now - last_slide_shot >= 5.0):
                        pres_loc = target_frame.locator('#presentationContainer, [data-test="presentationContainer"], [data-test="presentationArea"], [class*="presentationWrapper"]')
                        pres_count = await pres_loc.count()
                        best_cand = None
                        best_area = -1
                        for idx in range(pres_count):
                            cand = pres_loc.nth(idx)
                            try:
                                if not await cand.is_visible():
                                    continue
                                box = await cand.bounding_box()
                                if not box or box["width"] <= 0 or box["height"] <= 0:
                                    continue
                                area = box["width"] * box["height"]
                                if area > best_area:
                                    best_area = area
                                    best_cand = cand
                            except Exception:
                                continue
                        captured_slide = False
                        if best_cand is not None:
                            try:
                                slide_bytes = await best_cand.screenshot(type="jpeg", quality=80, timeout=3000, animations="allow")
                                state.latest_presentation_frame = slide_bytes
                                state.screenshare_active = False
                                state.presentation_mode = "Slides / Apresentação"
                                last_slide_sig = slide_sig
                                last_slide_shot = now
                                captured_slide = True
                            except Exception:
                                pass
                        if not captured_slide and screen_data is None and state.screenshare_active:
                            state.screenshare_active = False
                            state.presentation_mode = "Nenhum"
                    elif screen_data is None and state.screenshare_active:
                        state.screenshare_active = False
                        state.presentation_mode = "Nenhum"

            if state.latest_presentation_frame != prev_pres_bytes:
                state.presentation_seq += 1
                events_hub.notify("status")
            elif (state.screenshare_active, state.presentation_mode, state.latest_presentation_frame is not None) != prev_pres_state:
                events_hub.notify("status")

            now_tick = time.time()

            # 3. Capturar Chat da RNP (a cada ~1.0s; era 0.5s — alivia a main thread
            # do BBB, que é serializada com os evaluate() do /api/media)
            if now_tick - last_chat_check >= 1.0:
                last_chat_check = now_tick
                await extract_rnp_chat(target_frame)

            # 4. Capturar Enquete (a cada ~2.0s)
            if now_tick - last_poll_check >= 2.0:
                last_poll_check = now_tick
                await extract_rnp_poll(target_frame)

        except Exception:
            pass

        elapsed = time.time() - t_start
        sleep_time = max(0.015, sync_interval(state.webrtc_only, state.performance_mode) - elapsed)
        await asyncio.sleep(sleep_time)


# Aliases de compatibilidade
video_sync_loop = sync_loop
content_sync_loop = sync_loop


async def extract_rnp_chat(target_frame):
    try:
        # 3. Capturar Chat da RNP (com abertura automática da aba e múltiplos seletores BBB/Mconf)
        rnp_messages = await asyncio.wait_for(target_frame.evaluate(r'''() => {
                // 1. Garantir que a aba de bate-papo público está aberta no DOM do BBB
                // (inclui seletores de painel vazio e cooldown de 15s para não clicar em loop quando o chat está sem mensagens)
                const hasChatContainer = document.querySelector('[data-test="chatMessageItem"], div.chat-message-container, [data-test="chatUserMessageText"], [data-test="chatMessageList"], [data-test="chatMessages"], #chat-messages, [data-test="chatInput"], textarea[id*="message-input"]');
                const nowMs = Date.now();
                if (!hasChatContainer && (!window._rnpLastChatOpenAttempt || nowMs - window._rnpLastChatOpenAttempt > 15000)) {
                    window._rnpLastChatOpenAttempt = nowMs;
                    const chatOpeners = Array.from(document.querySelectorAll('button, div, a, [role="button"], [role="tab"]')).filter(el => {
                        const t = (el.textContent || '').toLowerCase();
                        const a = (el.getAttribute('aria-label') || '').toLowerCase();
                        const dt = (el.getAttribute('data-test') || '').toLowerCase();
                        return (t.includes('bate-papo público') || a.includes('bate-papo público') || dt === 'publicchat' || dt === 'chatbutton') && !a.includes('opções');
                    });
                    if (chatOpeners.length > 0) {
                        chatOpeners[0].click();
                    }
                }

                // 2. Extrair mensagens de chat com eliminação de nós aninhados duplicados
                function cleanUserName(raw) {
                    if (!raw) return '';
                    let cleaned = raw
                        .replace(/\(Você\)|\(You\)|\(Apresentador\)|\(Presenter\)|\(Moderador\)|\(Moderator\)/gi, '')
                        .replace(/\d{1,2}:\d{2}(:\d{2})?/g, '')
                        .replace(/[•|·:]/g, '')
                        .trim();
                    return (cleaned.length >= 2 && !cleaned.match(/^\d+$/)) ? cleaned : '';
                }

                // Coletar apenas os contêineres raiz de cada mensagem (elimina nós filhos duplicados como content e toolbar)
                const rawContainers = Array.from(document.querySelectorAll(
                    'div[data-test="chatMessageItem"], div.chat-message-container, div[class*="chatMessageItem"]'
                ));
                const containers = rawContainers.filter(c => !rawContainers.some(other => other !== c && other.contains(c)));

                const list = [];
                let lastUser = 'Participante';
                let lastTime = '';
                const userAvatars = {};

                containers.forEach((container, idx) => {
                    // 1. Filtrar avisos e notificações do sistema
                    const msgType = container.getAttribute('data-message-type') || '';
                    const isSystem = msgType.includes('userIsPresenter') || 
                                     msgType === 'system' ||
                                     container.classList.contains('system-message') ||
                                     container.querySelector('[data-test="systemMessageText"]') ||
                                     container.querySelector('[class*="systemMessage"]');

                    if (isSystem) {
                        return;
                    }

                    // 2. Extrair Horário
                    const timeEl = container.querySelector('time, span[class*="time"], [data-test="chatMessageTime"]');
                    if (timeEl && timeEl.innerText.trim()) {
                        lastTime = timeEl.innerText.trim();
                    }

                    // 3. Extrair Nome do Remetente (Identifica se é novo cluster)
                    let rawUser = '';

                    // Método A: Cabeçalho pai do elemento time (no BBB o nome e o <time> ficam juntos no cabeçalho)
                    if (timeEl && timeEl.parentElement) {
                        const headerClone = timeEl.parentElement.cloneNode(true);
                        headerClone.querySelectorAll('time, button, svg, [class*="isYou"], [class*="badge"], span[class*="time"]').forEach(e => e.remove());
                        const parsed = cleanUserName(headerClone.innerText);
                        if (parsed) rawUser = parsed;

                        if (!rawUser) {
                            const candidate = Array.from(timeEl.parentElement.children).find(
                                child => child !== timeEl && !child.contains(timeEl) && cleanUserName(child.innerText)
                            );
                            if (candidate) rawUser = cleanUserName(candidate.innerText);
                        }
                    }

                    // Método B: data-test específico
                    if (!rawUser) {
                        const bbbSender = container.querySelector('[data-test="chatUserMessageSender"], [data-test="chatMessageUserName"]');
                        if (bbbSender) {
                            const clone = bbbSender.cloneNode(true);
                            clone.querySelectorAll('time, button, svg, [class*="isYou"], [class*="badge"]').forEach(e => e.remove());
                            const parsed = cleanUserName(clone.innerText);
                            if (parsed) rawUser = parsed;
                        }
                    }

                    // Método C: classes de nome ou cabeçalho
                    if (!rawUser) {
                        const nameEl = container.querySelector('span[class*="userName"], div[class*="userName"], span[class*="sender"], [class*="sender"], h4, h5, strong');
                        if (nameEl) {
                            const clone = nameEl.cloneNode(true);
                            clone.querySelectorAll('time, button, svg, [class*="isYou"], [class*="badge"]').forEach(e => e.remove());
                            const parsed = cleanUserName(clone.innerText);
                            if (parsed) rawUser = parsed;
                        }
                    }

                    // Método D: aria-label
                    if (!rawUser) {
                        const aria = container.getAttribute('aria-label') || (container.parentElement ? container.parentElement.getAttribute('aria-label') : '') || '';
                        if (aria && (aria.includes(' disse') || aria.includes(' said') || aria.includes('Mensagem de') || aria.includes('Message from') || aria.includes(':'))) {
                            const mMatch = aria.match(/(?:Mensagem de |Message from )?([^:]+?)(?: disse| said|:)/i);
                            if (mMatch) {
                                const parsed = cleanUserName(mMatch[1]);
                                if (parsed) rawUser = parsed;
                            }
                        }
                    }

                    let isNewCluster = false;
                    if (rawUser) {
                        lastUser = rawUser;
                        isNewCluster = true;
                    }

                    // 4. Extrair Avatar com isolamento estrito por usuário
                    const avatarContainer = container.querySelector('[data-test*="Avatar" i], [data-test*="avatar" i], div[class*="avatar" i], div[class*="Avatar" i]');
                    let avatarImg = null;
                    if (avatarContainer) {
                        avatarImg = avatarContainer.querySelector('img');
                    }
                    if (!avatarImg) {
                        avatarImg = container.querySelector('img[class*="avatar" i], img[class*="Avatar" i]');
                    }

                    let currentAvatar = '';
                    const imgSrc = (avatarImg && avatarImg.src) ? avatarImg.src.trim() : '';
                    const isRealPhoto = imgSrc && 
                                        imgSrc.startsWith('http') && 
                                        !imgSrc.startsWith('data:image/svg') && 
                                        !imgSrc.includes('default-avatar') && 
                                        !imgSrc.includes('default_avatar') &&
                                        !imgSrc.includes('avatar-blank') &&
                                        !imgSrc.includes('avatar-fallback');

                    if (isRealPhoto) {
                        currentAvatar = imgSrc;
                        userAvatars[lastUser] = currentAvatar;
                    } else if (isNewCluster) {
                        // Novo cabeçalho de usuário encontrado, mas SEM imagem válida -> participante não tem foto
                        userAvatars[lastUser] = '';
                        currentAvatar = '';
                    } else {
                        // Continuação de mensagem do mesmo usuário no mesmo cluster
                        currentAvatar = userAvatars[lastUser] || '';
                    }

                    // 5. Extrair Conteúdo do Texto
                    const contentEl = container.querySelector(
                        '[data-test="messageContent"], [data-test="chatMessageContent"], [data-test="chatUserMessageText"], div.chat-message-content, div[class*="messageText"], div[class*="content"], div[class*="Text"], p'
                    );

                    if (contentEl) {
                        const clone = contentEl.cloneNode(true);
                        clone.querySelectorAll('.chat-message-toolbar, [data-test="chatMessageToolbar"], button, time, i, svg').forEach(x => x.remove());
                        const cleanText = clone.innerText.trim();

                        const isAutoNotice = cleanText.startsWith('Bem-vindo à') || 
                                             cleanText.includes('gravação desta sessão') || 
                                             cleanText.includes('é agora o apresentador') ||
                                             cleanText.includes('Resultados da enquete') ||
                                             cleanText.match(/^[A-Z]: \d+ voto/);

                        if (cleanText && !isAutoNotice) {
                            const msgId = container.querySelector('[data-chat-message-id]')?.getAttribute('data-chat-message-id') || 
                                          container.getAttribute('data-chat-message-id') || 
                                          container.getAttribute('data-sequence') || 
                                          `msg_${idx}`;

                            list.push({
                                id: `rnp_${msgId}`,
                                source: 'rnp',
                                user: lastUser,
                                text: cleanText,
                                time: lastTime,
                                avatar: currentAvatar || ''
                            });
                        }
                    }
                });

                return list;
            }'''), timeout=SYNC_EVAL_TIMEOUT)

        changed = False
        for m in rnp_messages:
            m['text'] = emojize_text(m['text'])
            msg_key = m.get('id') or f"{m['user']}___{m['text']}___{m['time']}"
            existing = state.rnp_messages_map.get(msg_key)
            if (existing is not None
                    and existing.get('user') == m.get('user')
                    and existing.get('avatar', '') == m.get('avatar', '')
                    and existing.get('time') == m.get('time')):
                continue

            changed = True
            # Se a mensagem possui remetente identificado, purgar qualquer versão antiga com 'Participante'
            if m['user'] != 'Participante':
                for k in list(state.rnp_messages_map.keys()):
                    item = state.rnp_messages_map[k]
                    if item.get('user') == 'Participante' and item.get('text') == m['text']:
                        m['timestamp'] = item.get('timestamp', time.time())
                        del state.rnp_messages_map[k]

            # Isolamento estrito de avatar por usuário
            user_name = m.get('user')
            if user_name and user_name != 'Participante':
                m_avatar = m.get('avatar', '')
                if m_avatar:
                    # Se este usuário possui foto confirmada, atualizar mensagens dele que possam estar sem foto
                    for prev_m in state.rnp_messages_map.values():
                        if prev_m.get('source') == 'rnp' and prev_m.get('user') == user_name and not prev_m.get('avatar'):
                            prev_m['avatar'] = m_avatar
                else:
                    # Se este usuário NÃO possui foto, limpar qualquer contaminação anterior nas mensagens dele
                    for prev_m in state.rnp_messages_map.values():
                        if prev_m.get('source') == 'rnp' and prev_m.get('user') == user_name and prev_m.get('avatar'):
                            prev_m['avatar'] = ''

            if msg_key not in state.rnp_messages_map:
                if 'timestamp' not in m:
                    m['timestamp'] = time.time()
                state.rnp_messages_map[msg_key] = m
            else:
                curr = state.rnp_messages_map[msg_key]
                if m.get('user') and m['user'] != 'Participante':
                    curr['user'] = m['user']
                if 'avatar' in m:
                    curr['avatar'] = m['avatar']
                if m.get('time'):
                    curr['time'] = m['time']

        # Merge e ordenação cronológica (apenas quando houve mensagem nova/alterada ou lista vazia)
        if changed or not state.chat_messages:
            all_msgs = list(state.rnp_messages_map.values()) + state.youtube_messages_list
            all_msgs.sort(key=lambda x: x.get('timestamp', 0))
            state.chat_messages = all_msgs[-120:]
            if changed:
                events_hub.notify("chat", "status")
    except Exception:
        pass


async def extract_rnp_poll(target_frame):
    try:
        # 4. Capturar Enquete Ativa ou Publicada (leitura estritamente passiva / read-only)
        poll_info = await asyncio.wait_for(target_frame.evaluate('''() => {
                // 1. Modal de Votação Ativo (Procura por ID, data-test ou contêiner semântico sem varrer todos os divs com innerText)
                let pollContainer = document.querySelector('#polling-container, [data-test="pollingContainer"], [data-test="pollingModal"], [data-test*="poll" i], aside[class*="poll" i], div[class*="poll" i]');
                if (!pollContainer) {
                    pollContainer = Array.from(document.querySelectorAll('aside, section, [role="dialog"], [role="region"]')).find(el => {
                        const t = el.textContent || '';
                        return (t.includes('Opções da enquete') || t.includes('Pergunta da enquete') || t.includes('Abstenção')) && el.querySelectorAll('button').length > 0;
                    });
                }

                if (pollContainer) {
                    let question = '';
                    const qEl = pollContainer.querySelector('h1, h2, h3, p, [data-test="pollQuestion"], [class*="pollQuestion"]');
                    if (qEl && qEl.innerText.trim()) {
                        question = qEl.innerText.trim();
                    }
                    if (!question) question = 'Opções da Enquete';

                    const options = [];
                    const btns = Array.from(pollContainer.querySelectorAll('button[data-test="pollAnswerOption"], button[class*="pollAnswer"], button'));
                    btns.forEach((btn, idx) => {
                        const txt = btn.innerText.trim();
                        if (txt && !txt.includes('Fechar') && !txt.includes('Close') && !txt.includes('Ocultar') && txt.length < 60) {
                            const cleanTxt = txt.split('\\n')[0].trim();
                            if (cleanTxt && !options.find(o => o.text.toLowerCase() === cleanTxt.toLowerCase())) {
                                options.push({
                                    id: options.length,
                                    text: cleanTxt,
                                    votes: 0,
                                    percentage: 0
                                });
                            }
                        }
                    });

                    if (options.length > 0) {
                        return {
                            is_active: true,
                            status: 'voting',
                            question: question,
                            options: options,
                            total_votes: 0,
                            published: false
                        };
                    }
                }

                // 2. Resultados no Chat
                const chatPolls = Array.from(document.querySelectorAll('div[data-message-type="poll"], [data-test="pollResultItem"], [data-test="pollResultMsg"]'));
                if (chatPolls.length > 0) {
                    const lastPoll = chatPolls[chatPolls.length - 1];
                    const rawText = lastPoll.innerText || '';
                    const lines = rawText.split('\\n').map(l => l.trim()).filter(Boolean);
                    
                    let question = 'Resultados da Enquete';
                    let options = [];
                    let totalVotes = 0;

                    for (let line of lines) {
                        if (line.includes('Resultados da enquete') || line.includes('Resultados') || line.includes('Enquete')) continue;
                        
                        const parts = line.split(/—|:|-/);
                        if (parts.length >= 2) {
                            const label = parts[0].trim();
                            const numMatch = parts[1].match(/\\d+/);
                            if (numMatch && label.length > 1 && !label.includes('Atualização') && !label.includes('http') && !label.match(/^\\d+$/)) {
                                const v = parseInt(numMatch[0]) || 0;
                                const existing = options.find(o => o.text.toLowerCase() === label.toLowerCase());
                                if (!existing) {
                                    options.push({
                                        id: options.length,
                                        text: label,
                                        votes: v,
                                        percentage: 0
                                    });
                                    totalVotes += v;
                                }
                            }
                        } else {
                            const mParen = line.match(/^([^\\d]+)\\s*\\((\\d+)\\)/);
                            if (mParen) {
                                const label = mParen[1].trim();
                                const v = parseInt(mParen[2]) || 0;
                                const existing = options.find(o => o.text.toLowerCase() === label.toLowerCase());
                                if (!existing && label.length > 1) {
                                    options.push({
                                        id: options.length,
                                        text: label,
                                        votes: v,
                                        percentage: 0
                                    });
                                    totalVotes += v;
                                }
                            } else if (options.length === 0 && line.length > 3 && !line.match(/^\\d+:\\d+$/)) {
                                question = line;
                            }
                        }
                    }

                    if (options.length > 0) {
                        options.forEach(o => {
                            o.percentage = totalVotes > 0 ? Math.round((o.votes / totalVotes) * 100) : 0;
                        });

                        return {
                            is_active: true,
                            status: 'published',
                            question: question,
                            options: options,
                            total_votes: totalVotes,
                            published: true,
                            _instance_key: 'chat:' + chatPolls.length
                        };
                    }
                }

                // 3. Anotações no Whiteboard / Slide
                const wbTexts = Array.from(document.querySelectorAll('#whiteboard text, [data-test="whiteboard"] text, svg[class*="whiteboard"] text, g[shape*="poll"] text'));
                if (wbTexts.length > 0) {
                    const textLines = wbTexts.map(t => t.textContent.trim()).filter(Boolean);
                    let q = 'Resultados da Enquete';
                    let opts = [];
                    let tot = 0;

                    for (let line of textLines) {
                        const parts = line.split(/—|:|-/);
                        if (parts.length >= 2) {
                            const label = parts[0].trim();
                            const numMatch = parts[1].match(/\\d+/);
                            if (numMatch && label.length >= 1 && !label.includes('http')) {
                                const v = parseInt(numMatch[0]) || 0;
                                const existing = opts.find(o => o.text.toLowerCase() === label.toLowerCase());
                                if (!existing) {
                                    opts.push({ id: opts.length, text: label, votes: v, percentage: 0 });
                                    tot += v;
                                }
                            }
                        }
                    }

                    if (opts.length > 0) {
                        opts.forEach(o => {
                            o.percentage = tot > 0 ? Math.round((o.votes / tot) * 100) : 0;
                        });
                        return {
                            is_active: true,
                            status: 'published',
                            question: q,
                            options: opts,
                            total_votes: tot,
                            published: true
                        };
                    }
                }

                return null;
            }'''), timeout=SYNC_EVAL_TIMEOUT)

        if poll_info:
            instance_key = poll_info.pop('_instance_key', None) if isinstance(poll_info, dict) else None
            prev_poll = state.poll_data
            prev_opts = [o.get('text') for o in (prev_poll or {}).get('options', [])]
            curr_opts = [o.get('text') for o in poll_info.get('options', [])]
            is_new_poll = (
                not prev_poll
                or prev_poll.get('question') != poll_info.get('question')
                or prev_opts != curr_opts
                or (prev_poll.get('status') != 'voting' and poll_info.get('status') == 'voting')
                or (instance_key is not None and instance_key != state._last_poll_instance_key and prev_poll.get('status') != 'voting')
            )
            just_published = (
                bool(prev_poll)
                and prev_poll.get('status') == 'voting'
                and poll_info.get('status') != 'voting'
            )
            if instance_key is not None:
                state._last_poll_instance_key = instance_key
            if is_new_poll or just_published:
                state.poll_dismissed = False
                state.poll_force_visible = False
                state.poll_nonce += 1
            state.last_active_poll = poll_info
            state.poll_data = poll_info
            if prev_poll != poll_info or is_new_poll or just_published:
                events_hub.notify("poll", "status")
        else:
            # Se não há enquete aberta agora, mas havia uma em votação que acabou de fechar:
            if state.last_active_poll and state.last_active_poll.get('status') == 'voting':
                state.last_active_poll['status'] = 'published'
                state.last_active_poll['published'] = True
                state.last_active_poll['published_at'] = time.time()
                state.poll_data = state.last_active_poll
                state.published_poll_timestamp = time.time()
                state.poll_dismissed = False
                state.poll_nonce += 1
                state.last_active_poll = None
                events_hub.notify("poll", "status")
    except Exception:
        pass

# --------------------------------------------------------------------------
# WEBSOCKET PCM AUDIO STREAMING
# --------------------------------------------------------------------------
@app.websocket("/ws/pcm_in")
async def ws_pcm_in(websocket: WebSocket):
    # Recebe o PCM Float32 do adaptador na sala e enfileira para cada ouvinte.
    # put_nowait nunca bloqueia: se um ouvinte parar de drenar (painel minimizado),
    # a fila dele descarta o mais antigo e o loop de recepção segue sem backpressure
    # no WebSocket da sala (que, se travasse, faria o navegador descartar chunks e o
    # áudio de TODOS — inclusive do OBS — picotar/parar enquanto a janela estivesse
    # minimizada).
    await websocket.accept()
    try:
        while True:
            data = await websocket.receive_bytes()
            state.pcm_chegada.registrar(time.monotonic())
            for ws_cli, q in list(state.pcm_queues.items()):
                _enqueue_latest(q, ('bin', data), state.pcm_clientes_stats.get(ws_cli))
    except WebSocketDisconnect:
        pass
    except Exception as e:
        # Registrar em vez de engolir: com 'except Exception: pass' a queda do
        # /ws/pcm_in ficava invisivel, e o sintoma (audio a 0,5 Hz por reconexao de
        # 2 s do startPcm) nao apontava para lugar nenhum.
        state.pcm_erro = f'{type(e).__name__}: {e}'
        print(f"[PCM] /ws/pcm_in encerrou: {state.pcm_erro}", flush=True)

@app.websocket("/ws/pcm_out")
async def ws_pcm_out(websocket: WebSocket):
    await websocket.accept()
    queue: asyncio.Queue = asyncio.Queue(maxsize=PCM_QUEUE_MAX)
    stats = _novo_stats_cliente()
    state.pcm_clients.add(websocket)
    state.pcm_queues[websocket] = queue
    state.pcm_clientes_stats[websocket] = stats
    sender = asyncio.create_task(_client_sender(websocket, queue, stats))
    try:
        while True:
            await websocket.receive_text()
    except (WebSocketDisconnect, Exception):
        pass
    finally:
        sender.cancel()
        state.pcm_clients.discard(websocket)
        state.pcm_queues.pop(websocket, None)
        state.pcm_clientes_stats.pop(websocket, None)

@app.websocket("/ws/peaks_in")
async def ws_peaks_in(websocket: WebSocket):
    # Picos por trilha empurrados pelo adaptador (media-source.js) na cadência do
    # sampler (60ms). A ponte só repassa o pacote aos clientes da mesa do dock,
    # sem interpretar: o medidor individual deixa de depender de poll de 500ms.
    # O sampler não pode pausar por falta de ouvintes da mesa: o próprio servidor
    # lê os picos (audioInfo) no sync_loop para detecção de fala e chips de voz.
    await websocket.accept()
    try:
        while True:
            msg = await websocket.receive_text()
            # O proprio navegador de captura aproveita este canal para reportar a
            # cadencia de GERACAO dos chunks (Plano A do note) sob a chave '_pcm'.
            # Ela e removida antes do fan-out: a mesa so deve ver os medidores.
            if '"_pcm"' in msg:
                try:
                    pacote = json.loads(msg)
                    estado_pcm = pacote.pop('_pcm', None)
                    if estado_pcm is not None:
                        state.capture_stats = estado_pcm
                    if not pacote:
                        continue
                    msg = json.dumps(pacote)
                except Exception:
                    pass
            for ws_cli, q in list(state.peaks_queues.items()):
                _enqueue_latest(q, ('txt', msg), state.peaks_clientes_stats.get(ws_cli))
    except (WebSocketDisconnect, Exception):
        pass

@app.websocket("/ws/peaks_out")
async def ws_peaks_out(websocket: WebSocket):
    await websocket.accept()
    queue: asyncio.Queue = asyncio.Queue(maxsize=PEAKS_QUEUE_MAX)
    stats = _novo_stats_cliente()
    state.peaks_clients.add(websocket)
    state.peaks_queues[websocket] = queue
    state.peaks_clientes_stats[websocket] = stats
    sender = asyncio.create_task(_client_sender(websocket, queue, stats))
    try:
        while True:
            await websocket.receive_text()
    except (WebSocketDisconnect, Exception):
        pass
    finally:
        sender.cancel()
        state.peaks_clients.discard(websocket)
        state.peaks_queues.pop(websocket, None)
        state.peaks_clientes_stats.pop(websocket, None)

# --------------------------------------------------------------------------
# API REST
# --------------------------------------------------------------------------
# ÍCONES E CONTROLE DO SERVIDOR
# --------------------------------------------------------------------------
@app.get("/favicon.ico")
async def get_favicon():
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app_icon.ico")
    if os.path.exists(p):
        return FileResponse(p, media_type="image/x-icon")
    return Response(status_code=204)

@app.get("/app_icon.png")
async def get_app_icon_png():
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app_icon.png")
    if os.path.exists(p):
        return FileResponse(p, media_type="image/png")
    return Response(status_code=204)

@app.post("/api/restart")
async def api_restart(req: Request):
    require_same_origin(req)
    # Reinício forçado da ponte: derruba o estado, cancela as tarefas SEM esperar
    # preso por uma task travada, fecha o navegador no melhor esforço e reconecta
    # com a config salva. Recupera uma ponte engasgada onde o 'Conectar' comum
    # (que só chama start_connection) não consegue subir de novo.
    log("Reiniciando a ponte (reset completo)...")
    # Derruba os wait-loops (ex.: 'sala ainda não começou') que testam state.connecting.
    state.connecting = False
    state.connected = False
    alvos = [state.connection_task, state.sync_task, state.content_sync_task,
             state.keep_alive_task, state.youtube_task]
    for t in alvos:
        if t and not t.done():
            t.cancel()
    vivos = [t for t in alvos if t and not t.done()]
    if vivos:
        await asyncio.wait(vivos, timeout=3)
    # Fecha navegador/playwright com timeout para não vazar um Edge nem travar aqui.
    for recurso in (state.context, state.browser):
        try:
            if recurso:
                await asyncio.wait_for(recurso.close(), timeout=5)
        except Exception:
            pass
    try:
        if state.playwright:
            await asyncio.wait_for(state.playwright.stop(), timeout=5)
    except Exception:
        pass
    state.browser = None
    state.context = None
    state.page = None
    state.bbb_frame = None
    state.playwright = None
    state.cameras_list = []
    state.audio_channels = []
    state.voice_speakers = []
    # Reconecta do zero, em background, com a config salva.
    state.connection_task = asyncio.create_task(
        run_connection(state.room_url, state.user_name, state.user_email))
    return JSONResponse({"status": "restarting"})


@app.post("/api/server/stop")
async def api_server_stop(req: Request):
    require_same_origin(req)
    client_host = (req.client.host if req.client else '') or ''
    if client_host not in ('127.0.0.1', '::1', 'localhost', 'testclient'):
        return JSONResponse(
            {"status": "error", "message": "Encerramento do servidor permitido apenas localmente."},
            status_code=403,
        )
    async def _delayed_stop():
        await asyncio.sleep(0.5)
        await stop_connection()
        os._exit(0)
    asyncio.create_task(_delayed_stop())
    return JSONResponse({"status": "shutting_down", "message": "Servidor finalizado com sucesso."})

async def _delayed_restart_process():
    await asyncio.sleep(0.25)
    await stop_connection()
    os._exit(42)

@app.post("/api/server/restart")
async def api_server_restart(req: Request):
    require_same_origin(req)
    client_host = (req.client.host if req.client else '') or ''
    if client_host not in ('127.0.0.1', '::1', 'localhost', 'testclient'):
        return JSONResponse(
            {"status": "error", "message": "Reinício do servidor permitido apenas localmente."},
            status_code=403,
        )
    if os.environ.get("RNP_SUPERVISED") != "1":
        return JSONResponse({
            "status": "manual_restart_required",
            "supervised": False,
            "message": "Servidor iniciado fora do lançador principal; feche e reabra o aplicativo para aplicar a interface de rede."
        })
    asyncio.create_task(_delayed_restart_process())
    return JSONResponse({"status": "restarting", "supervised": True, "message": "Reiniciando servidor com a nova configuração..."})

@app.post("/api/presentation/refresh")
async def api_presentation_refresh(req: Request):
    require_same_origin(req)
    state.presentation_refresh_requested = True
    state.screenshare_active = False
    events_hub.notify("status")
    return JSONResponse({"status": "ok", "message": "Sincronização de apresentação solicitada."})

@app.post("/api/connect")
async def api_connect(req: Request):
    require_same_origin(req)
    data = await req.json()
    room_url = str(data.get("room_url", state.room_url) or "").strip()
    if not _is_valid_http_url(room_url):
        return JSONResponse(
            {"status": "error", "message": "room_url deve ser uma URL http:// ou https:// válida."},
            status_code=400,
        )
    user_name = data.get("user_name", state.user_name)
    user_email = data.get("user_email", state.user_email)
    await start_connection(room_url, user_name, user_email)
    return JSONResponse({"status": "connecting", "message": "Iniciando conexão com a sala..."})

@app.post("/api/disconnect")
async def api_disconnect(req: Request):
    require_same_origin(req)
    await cancel_connection()
    await stop_connection()
    return JSONResponse({"status": "disconnected"})

@app.post("/api/youtube/connect")
async def api_youtube_connect(req: Request):
    require_same_origin(req)
    data = await req.json()
    yt_url = data.get("youtube_url", "")
    await start_youtube_chat(yt_url)
    return JSONResponse({"status": "ok", "youtube_status": state.youtube_status})

@app.post("/api/youtube/disconnect")
async def api_youtube_disconnect(req: Request):
    require_same_origin(req)
    await stop_youtube_chat()
    return JSONResponse({"status": "disconnected", "youtube_status": state.youtube_status})

@app.post("/api/chat/highlight")
async def api_chat_highlight(req: Request):
    require_same_origin(req)
    data = await req.json()
    msg = data.get("message")
    if msg and isinstance(msg, dict) and "text" in msg:
        msg["text"] = emojize_text(msg["text"])
    state.featured_message = msg
    events_hub.notify("chat", "status")
    return JSONResponse({"status": "ok", "featured_message": state.featured_message})

@app.post("/api/poll/show")
async def api_poll_show(req: Request):
    require_same_origin(req)
    state.poll_force_visible = True
    state.poll_dismissed = False
    state.poll_nonce += 1
    events_hub.notify("poll", "status")
    return JSONResponse({"status": "shown", "poll_nonce": state.poll_nonce})

@app.post("/api/poll/hide")
async def api_poll_hide(req: Request):
    require_same_origin(req)
    state.poll_force_visible = False
    state.poll_dismissed = True
    events_hub.notify("poll", "status")
    return JSONResponse({"status": "hidden"})

@app.post("/api/poll/clear")
async def api_poll_clear(req: Request):
    require_same_origin(req)
    state.poll_data = None
    state.last_active_poll = None
    state.published_poll_timestamp = 0
    state.poll_force_visible = False
    state.poll_dismissed = True
    state.poll_nonce += 1
    events_hub.notify("poll", "status")
    return JSONResponse({"status": "cleared"})

@app.post("/api/poll/simulate")
async def api_poll_simulate(req: Request):
    require_same_origin(req)
    state.poll_data = {
        "question": "Exemplo: Você está gostando da transmissão ao vivo?",
        "options": [
            {"text": "Sim, excelente qualidade!", "votes": 42, "percentage": 70},
            {"text": "Sim, mas pode melhorar o áudio", "votes": 12, "percentage": 20},
            {"text": "Ainda avaliando", "votes": 6, "percentage": 10}
        ],
        "total_votes": 60,
        "is_active": True,
        "status": "results",
        "published": True
    }
    state.poll_force_visible = True
    state.poll_dismissed = False
    state.poll_nonce += 1
    events_hub.notify("poll", "status")
    return JSONResponse({"status": "simulated", "poll": state.poll_data})


def _poll_payload() -> dict:
    return {
        "poll": state.poll_data,
        "poll_display_mode": state.poll_display_mode,
        "poll_display_duration": state.poll_display_duration,
        "poll_force_visible": state.poll_force_visible,
        "poll_style": state.poll_style,
        "poll_nonce": state.poll_nonce,
        "poll_dismissed": state.poll_dismissed,
    }


@app.get("/api/poll")
async def api_poll():
    return JSONResponse(_poll_payload(), headers={"Cache-Control": "no-store, no-cache"})

@app.post("/api/poll/config")
async def api_poll_config(req: Request):
    require_same_origin(req)
    data = await req.json()
    if "poll_display_mode" in data:
        state.poll_display_mode = data["poll_display_mode"]
        if state.poll_display_mode != "hidden":
            state.poll_dismissed = False
    if "poll_display_duration" in data:
        state.poll_display_duration = int(data["poll_display_duration"])
    if "poll_force_visible" in data:
        state.poll_force_visible = bool(data["poll_force_visible"])
        if state.poll_force_visible:
            state.poll_dismissed = False
            state.poll_nonce += 1
        else:
            state.poll_dismissed = True
    if "poll_style" in data:
        state.poll_style = data["poll_style"]
    
    if any(k in data for k in ("poll_style", "poll_display_mode", "poll_display_duration")):
        state.poll_nonce += 1
        if state.poll_display_mode != "hidden":
            state.poll_dismissed = False
            state.poll_force_visible = True
    
    save_disk_config(state.export_config())
    events_hub.notify("poll", "status")
    return JSONResponse({"status": "ok"})

@app.get("/api/debug/screenshot")
async def api_debug_screenshot():
    if state.page:
        try:
            img = await state.page.screenshot(type="jpeg", quality=80)
            return Response(content=img, media_type="image/jpeg", headers={"Cache-Control": "no-store"})
        except Exception as e:
            return JSONResponse({"error": str(e)})
    return JSONResponse({"error": "no_page"})

@app.post("/api/grid/config")
async def api_grid_config(req: Request):
    require_same_origin(req)
    data = await req.json()
    # Valida antes de mutar qualquer campo: um valor inválido não pode deixar metade
    # do payload aplicada e a outra metade salva em disco.
    if "speak_peak_threshold" in data:
        limiar = parse_speak_threshold(data["speak_peak_threshold"])
        if limiar is None:
            return JSONResponse(
                {"status": "error",
                 "message": f"speak_peak_threshold deve ser um número entre {SPEAK_PEAK_MIN} e {SPEAK_PEAK_MAX}"},
                status_code=400)
        data["speak_peak_threshold"] = limiar
    if "dock_block_order" in data:
        ordem = parse_block_order(data["dock_block_order"])
        if ordem is None:
            return JSONResponse(
                {"status": "error",
                 "message": f"dock_block_order deve ser uma permutação de {list(DOCK_BLOCKS)}"},
                status_code=400)
        data["dock_block_order"] = ordem
    erro = erro_enum(data)
    if erro:
        return JSONResponse({"status": "error", "message": erro}, status_code=400)
    # Foco é um CONJUNTO (a tela /tv destaca todos em spotlight). O campo legado
    # focused_camera_id continua aceito: single vira lista de 1, null limpa.
    if "focused_camera_ids" in data:
        ids = data["focused_camera_ids"]
        if not isinstance(ids, list) or any(not isinstance(x, str) for x in ids):
            return JSONResponse(
                {"status": "error", "message": "focused_camera_ids deve ser uma lista de IDs de câmera"},
                status_code=400)
        data["focused_camera_ids"] = [str(x) for x in ids]
    if "focused_camera_id" in data:
        leg = data["focused_camera_id"]
        if leg is not None and not isinstance(leg, str):
            return JSONResponse(
                {"status": "error", "message": "focused_camera_id deve ser um ID de câmera ou null"},
                status_code=400)
        data["focused_camera_ids"] = [str(leg)] if leg is not None else []
    if "custom_name" in data:
        nome = data["custom_name"]
        if not isinstance(nome, str) or len(nome) > 80:
            return JSONResponse(
                {"status": "error", "message": "custom_name deve ser texto de até 80 caracteres"},
                status_code=400)
    if "focused_camera_ids" in data:
        state.focused_camera_ids = data["focused_camera_ids"]
    if "pinned_camera_ids" in data:
        state.pinned_camera_ids = [str(x) for x in data["pinned_camera_ids"]]
    if "hidden_camera_ids" in data:
        ids = data["hidden_camera_ids"]
        if isinstance(ids, list):
            state.hidden_camera_ids = [str(x) for x in ids]
    if "libras_camera_ids" in data:
        state.set_libras_cameras(data["libras_camera_ids"])
    if "libras_size" in data:
        state.libras_size = data["libras_size"]
    if "show_camera_names" in data:
        state.show_camera_names = bool(data["show_camera_names"])
    if "show_voice_indicator" in data:
        state.show_voice_indicator = bool(data["show_voice_indicator"])
    if "camera_name_style" in data:
        state.camera_name_style = data["camera_name_style"]
    if "grid_layout_mode" in data:
        state.grid_layout_mode = data["grid_layout_mode"]
    if "camera_format" in data:
        fmt = str(data["camera_format"])
        if fmt in CAMERA_FORMATS:
            state.camera_format = fmt
    if "speak_peak_threshold" in data:
        state.speak_peak_threshold = data["speak_peak_threshold"]
    if "dock_block_order" in data:
        state.dock_block_order = data["dock_block_order"]
    if "stage_preset" in data:
        state.stage_preset = data["stage_preset"]
    if "performance_mode" in data:
        state.performance_mode = data["performance_mode"]
        await aplicar_perf_mode_ao_vivo()
    if "custom_name" in data and "cam_id" in data:
        c_name = data["custom_name"].strip()
        cid_str = str(data["cam_id"])
        if c_name:
            state.custom_camera_names[cid_str] = c_name
        else:
            # Apaga a personalização e volta para o nome padrão da RNP!
            state.custom_camera_names.pop(cid_str, None)
    
    save_disk_config(state.export_config())
    events_hub.notify("status")
    return JSONResponse({"status": "ok", "libras_camera_ids": state.libras_camera_ids, "libras_saved_names": state.libras_saved_names})

@app.post("/api/camera/toggle_hide")
async def api_camera_toggle_hide(req: Request):
    require_same_origin(req)
    try:
        data = await req.json()
    except Exception:
        return JSONResponse({"status": "error", "message": "JSON inválido"}, status_code=400)
    cid = str(data.get("cam_id", ""))
    if not cid:
        return JSONResponse({"status": "error", "message": "cam_id obrigatório"}, status_code=400)
    if cid in state.hidden_camera_ids:
        state.hidden_camera_ids = [x for x in state.hidden_camera_ids if x != cid]
    else:
        state.hidden_camera_ids.append(cid)
    save_disk_config(state.export_config())
    events_hub.notify("status")
    return JSONResponse({"status": "ok", "hidden_camera_ids": state.hidden_camera_ids})

@app.post("/api/libras/toggle_auto")
async def api_libras_toggle_auto(req: Request):
    require_same_origin(req)
    state.libras_auto_detect = not state.libras_auto_detect
    save_disk_config(state.export_config())
    events_hub.notify("status")
    return JSONResponse({"status": "ok", "libras_auto_detect": state.libras_auto_detect})

@app.post("/api/libras/clear_saved")
async def api_libras_clear_saved(req: Request):
    require_same_origin(req)
    state.libras_saved_names = []
    state.libras_camera_ids = []
    state.libras_disabled_camera_ids = set()
    state.libras_disabled_names = []
    for cam in state.cameras_list:
        cam['is_libras'] = False
    save_disk_config(state.export_config())
    events_hub.notify("status")
    return JSONResponse({"status": "ok", "libras_saved_names": [], "libras_camera_ids": []})

@app.post("/api/chat/config")
async def api_chat_config(req: Request):
    require_same_origin(req)
    data = await req.json()
    erro = erro_enum(data)
    if erro:
        return JSONResponse({"status": "error", "message": erro}, status_code=400)
    if "chat_style" in data:
        state.chat_style = data["chat_style"]
    if "chat_font_size" in data:
        state.chat_font_size = data["chat_font_size"]
    if "chat_max_messages" in data:
        state.chat_max_messages = int(data["chat_max_messages"])
    if "show_chat_avatars" in data:
        state.show_chat_avatars = bool(data["show_chat_avatars"])
    if "chat_source_filter" in data:
        state.chat_source_filter = data["chat_source_filter"]
    
    save_disk_config(state.export_config())
    events_hub.notify("chat", "status")
    return JSONResponse({
        "status": "ok",
        "show_chat_avatars": state.show_chat_avatars,
        "chat_source_filter": state.chat_source_filter,
    })

@app.post("/api/theme/set")
async def api_theme_set(req: Request):
    require_same_origin(req)
    data = await req.json()
    theme = data.get("theme")
    if theme is None:
        # Sem campo explícito não se aplica o padrão: isso sobrescreveria a
        # preferência vigente do operador numa chamada acidental.
        return JSONResponse({"status": "error", "message": "Campo 'theme' obrigatório"}, status_code=400)
    if theme in CONTROL_THEMES:
        state.control_theme = theme
        save_disk_config(state.export_config())
        events_hub.notify("status")
        return JSONResponse({"status": "ok", "control_theme": state.control_theme})
    return JSONResponse({"status": "error", "message": "Tema inválido"}, status_code=400)

@app.post("/api/config/save")
async def api_config_save(req: Request):
    require_same_origin(req)
    data = await req.json()
    erro = erro_enum(data)
    if erro:
        return JSONResponse({"status": "error", "message": erro}, status_code=400)
    if "room_url" in data:
        r_url = str(data["room_url"] or "").strip()
        if r_url and not _is_valid_http_url(r_url):
            return JSONResponse(
                {"status": "error", "message": "room_url deve ser uma URL http:// ou https:// válida."},
                status_code=400,
            )
        state.room_url = r_url
    if "user_name" in data: state.user_name = data["user_name"].strip()
    if "user_email" in data: state.user_email = data["user_email"].strip()
    if "youtube_url" in data: state.youtube_url = data["youtube_url"].strip()
    if "youtube_auto_connect" in data: state.youtube_auto_connect = bool(data["youtube_auto_connect"])
    if "control_theme" in data: state.control_theme = normalize_theme(data["control_theme"])
    if "show_camera_names" in data: state.show_camera_names = bool(data["show_camera_names"])
    if "show_voice_indicator" in data: state.show_voice_indicator = bool(data["show_voice_indicator"])
    if "camera_name_style" in data: state.camera_name_style = data["camera_name_style"]
    if "grid_layout_mode" in data: state.grid_layout_mode = data["grid_layout_mode"]
    if "stage_preset" in data: state.stage_preset = data["stage_preset"]
    if "performance_mode" in data:
        state.performance_mode = data["performance_mode"]
        await aplicar_perf_mode_ao_vivo()
    if "libras_size" in data: state.libras_size = data["libras_size"]
    if "libras_saved_names" in data: state.libras_saved_names = [str(x) for x in data["libras_saved_names"]]
    if "poll_display_mode" in data: state.poll_display_mode = data["poll_display_mode"]
    if "poll_display_duration" in data: state.poll_display_duration = int(data["poll_display_duration"])
    if "poll_force_visible" in data: state.poll_force_visible = bool(data["poll_force_visible"])
    if "chat_style" in data: state.chat_style = data["chat_style"]
    if "chat_font_size" in data: state.chat_font_size = data["chat_font_size"]
    if "chat_max_messages" in data: state.chat_max_messages = int(data["chat_max_messages"])
    if "show_chat_avatars" in data: state.show_chat_avatars = bool(data["show_chat_avatars"])
    if "chat_source_filter" in data: state.chat_source_filter = data["chat_source_filter"]
    if "custom_camera_names" in data: state.custom_camera_names = data["custom_camera_names"]
    if "libras_camera_ids" in data: state.set_libras_cameras(data["libras_camera_ids"])
    # lan_access muda o host de bind, que só é lido no boot do uvicorn. Salvamos o
    # valor e avisamos o dock que precisa reiniciar o app para valer.
    restart_needed = False
    if "lan_access" in data:
        novo_lan = bool(data["lan_access"])
        if novo_lan != state.lan_access:
            restart_needed = True
        state.lan_access = novo_lan

    save_disk_config(state.export_config())
    events_hub.notify("all")
    return JSONResponse({"status": "saved", "restart_needed": restart_needed, "config": state.export_config()})

@app.post("/api/config/reset")
async def api_config_reset(req: Request):
    require_same_origin(req)
    cfg = DEFAULT_CONFIG.copy()
    state.room_url = cfg["room_url"]
    state.user_name = cfg["user_name"]
    state.user_email = cfg["user_email"]
    state.youtube_url = cfg["youtube_url"]
    state.show_camera_names = cfg["show_camera_names"]
    state.show_voice_indicator = cfg["show_voice_indicator"]
    state.camera_name_style = cfg["camera_name_style"]
    state.grid_layout_mode = cfg["grid_layout_mode"]
    state.camera_format = cfg.get("camera_format", "original")
    state.stage_preset = cfg["stage_preset"]
    state.performance_mode = cfg.get("performance_mode", "full")
    await aplicar_perf_mode_ao_vivo()
    state.libras_size = cfg["libras_size"]
    state.libras_saved_names = []
    state.libras_disabled_names = []
    state.libras_disabled_camera_ids.clear()
    state.poll_display_mode = "results_only"
    state.poll_display_duration = 15
    state.poll_force_visible = False
    state.chat_style = cfg["chat_style"]
    state.chat_font_size = cfg["chat_font_size"]
    state.chat_max_messages = cfg["chat_max_messages"]
    state.show_chat_avatars = cfg.get("show_chat_avatars", True)
    state.chat_source_filter = cfg.get("chat_source_filter", "all")
    state.custom_camera_names = {}
    state.libras_camera_ids = []
    save_disk_config(cfg)
    events_hub.notify("all")
    return JSONResponse({"status": "reset", "config": cfg})

@app.get("/api/config")
async def api_config_get():
    return JSONResponse(state.export_config(), headers={"Cache-Control": "no-store, no-cache"})

_MAX_PLAYBACK_CLIENTS = 32


@app.post("/api/pcm_playback")
async def api_pcm_playback(req: Request):
    """Cada player (/control e /stage) reporta a propria cadencia de chegada e,
    sobretudo, quantas vezes o agendamento teve de re-armar: re-armar e underrun
    audivel. Sem isso, 'chegou irregular' e 'picotou no player' sao indistingiveis.
    Custa 1 POST a cada 2 s por aba; nao entra no caminho do audio."""
    require_same_origin(req)
    try:
        dados = await req.json()
        if not isinstance(dados, dict):
            return JSONResponse({"status": "erro", "detalhe": "payload deve ser objeto JSON"}, status_code=400)
        cliente = str(dados.get('client') or '?')[:40]
        if cliente not in state.playback_stats and len(state.playback_stats) >= _MAX_PLAYBACK_CLIENTS:
            oldest = next(iter(state.playback_stats))
            state.playback_stats.pop(oldest, None)
        state.playback_stats[cliente] = dados
        return JSONResponse({"status": "ok"})
    except Exception as e:
        return JSONResponse({"status": "erro", "detalhe": str(e)}, status_code=400)

def _status_payload() -> dict:
    # is_focused é recalculado aqui (não só no reconcile) para o dock e a /tv
    # refletirem o conjunto de foco imediatamente, sem esperar o próximo sync_loop.
    focados = set(state.focused_camera_ids)
    ocultos = set(state.hidden_camera_ids)
    cameras_atual = [{**c, 'is_focused': c['id'] in focados, 'is_hidden': c['id'] in ocultos} for c in state.cameras_list]
    return {
        "connected": state.connected,
        "connecting": state.connecting,
        "status_message": state.status_message,
        "connection_quality": state.connection_quality(),
        "inbound_video": ((state.connection_stats or {}).get('video_decode')
                          if (time.monotonic() - state.connection_stats_received_at) < 6 else None),
        "pcm_diag": _diag_snapshot(),
        "lan_access": state.lan_access,
        "bind_host": resolve_bind_host(),
        "server_supervised": os.environ.get("RNP_SUPERVISED") == "1",
        "lan_port": resolve_bind_port(),
        "lan_ips": _lan_ip_candidates(),
        "room_url": state.room_url,
        "user_name": state.user_name,
        "user_email": state.user_email,
        "youtube_url": state.youtube_url,
        "youtube_connected": state.youtube_connected,
        "youtube_status": state.youtube_status,
        "youtube_auto_connect": state.youtube_auto_connect,
        "control_theme": state.control_theme,
        "cameras": cameras_atual,
        "cameras_count": len(state.cameras_list),
        "webrtc_only": state.webrtc_only,
        "youtube": state.youtube,
        "voice_speakers": state.voice_speakers,
        "speak_peak_threshold": state.speak_peak_threshold,
        "focused_camera_ids": list(state.focused_camera_ids),
        "focused_camera_id": state.focused_camera_ids[0] if state.focused_camera_ids else None,
        "pinned_camera_ids": state.pinned_camera_ids,
        "hidden_camera_ids": list(state.hidden_camera_ids),
        "libras_camera_ids": state.libras_camera_ids,
        "libras_saved_names": state.libras_saved_names,
        "libras_auto_detect": state.libras_auto_detect,
        "libras_size": state.libras_size,
        "show_camera_names": state.show_camera_names,
        "show_voice_indicator": state.show_voice_indicator,
        "camera_name_style": state.camera_name_style,
        "camera_format": state.camera_format,
        "grid_layout_mode": state.grid_layout_mode,
        "stage_preset": state.stage_preset,
        "performance_mode": state.performance_mode,
        "chat_style": state.chat_style,
        "chat_font_size": state.chat_font_size,
        "chat_max_messages": state.chat_max_messages,
        "show_chat_avatars": state.show_chat_avatars,
        "chat_source_filter": state.chat_source_filter,
        "featured_message": state.featured_message,
        "poll": state.poll_data,
        "poll_display_mode": state.poll_display_mode,
        "poll_display_duration": state.poll_display_duration,
        "poll_force_visible": state.poll_force_visible,
        "poll_style": state.poll_style,
        "poll_nonce": state.poll_nonce,
        "poll_dismissed": state.poll_dismissed,
        "custom_camera_names": state.custom_camera_names,
        "inactivity_bypassed_count": state.inactivity_bypassed_count,
        "screenshare_active": state.screenshare_active,
        "presentation_mode": state.presentation_mode,
        "has_presentation": state.latest_presentation_frame is not None,
        "presentation_seq": state.presentation_seq,
        "pcm_listeners": len(state.pcm_clients),
        "chat_messages": state.chat_messages,
        "chat_messages_count": len(state.chat_messages),
    }


def _chat_payload(source: Optional[str] = None) -> dict:
    eff_source = source if source in CHAT_SOURCE_FILTERS else state.chat_source_filter
    if eff_source == "rnp":
        msgs = [m for m in state.chat_messages if m.get("source") != "youtube"]
    elif eff_source == "youtube":
        msgs = [m for m in state.chat_messages if m.get("source") == "youtube"]
    else:
        msgs = state.chat_messages
    return {
        "messages": msgs,
        "featured_message": state.featured_message,
        "chat_style": state.chat_style,
        "chat_font_size": state.chat_font_size,
        "chat_max_messages": state.chat_max_messages,
        "show_chat_avatars": state.show_chat_avatars,
        "chat_source_filter": eff_source,
    }


@app.get("/api/status")
async def api_status():
    return JSONResponse(_status_payload(), headers={"Cache-Control": "no-store, no-cache, must-revalidate"})


@app.get("/api/chat")
async def api_chat(source: Optional[str] = None):
    return JSONResponse(_chat_payload(source), headers={"Cache-Control": "no-store, no-cache"})


@app.get("/api/events")
async def api_events(
    topics: str = "status",
    source: Optional[str] = None,
    once: bool = False,
):
    """Stream Server-Sent Events (SSE) para integrações externas e probes.

    `once=1` entrega apenas o snapshot inicial e encerra.
    """
    requested = {t.strip() for t in topics.split(",") if t.strip()}
    builders = {
        "status": _status_payload,
        "chat": lambda: _chat_payload(source),
        "poll": _poll_payload,
    }
    gen = events_hub.stream(
        requested,
        builders,
        max_events=len({t for t in requested if t in builders}) or 1 if once else None,
    )
    return StreamingResponse(
        gen,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "X-Accel-Buffering": "no",
        },
    )


@app.websocket("/ws/events")
async def ws_events(
    websocket: WebSocket,
    topics: str = "status",
    source: Optional[str] = None,
):
    """Stream WebSocket de eventos para dock e overlays (não consome o limite de 6 sockets HTTP/1.1)."""
    await websocket.accept()
    requested = {t.strip() for t in topics.split(",") if t.strip()}
    builders = {
        "status": _status_payload,
        "chat": lambda: _chat_payload(source),
        "poll": _poll_payload,
    }
    await events_hub.serve_websocket(websocket, requested, builders)

# --------------------------------------------------------------------------
# OVERLAYS HTML & PAINEL (/control, /stage, /libras, /poll, /tv, /cameras/grid, /chat, /presentation)
# Templates extraídos para web/templates/*.html e ativos compartilhados em bridge/overlay_assets.py.
# --------------------------------------------------------------------------
from bridge.overlay_assets import (
    CAM_FORMAT_CSS,
    CHAT_THEMES_CSS,
    NAME_TAG_CSS,
    PCM_AUDIO_SCRIPT,
    SPEAKING_CSS,
)
from bridge.overlays import register_overlay_routes

register_overlay_routes(
    app,
    get_state=lambda: state,
    get_dock_asset_version=lambda: DOCK_ASSET_VERSION,
    get_lan_ips=_lan_ip_candidates,
    get_bind_port=resolve_bind_port,
)

# --------------------------------------------------------------------------
# ÁUDIO: apenas o alias para o receptor WebRTC individual.
# O master (participantes + apresentações) é reproduzido pelo /stage via
# PCM_AUDIO_SCRIPT. Não existe mais um segundo player PCM aqui: dois masters
# ligados ao mesmo tempo duplicavam o consumo no OBS e causavam eco.
# Os links individuais ficam no rack de áudio do painel (/control).
# --------------------------------------------------------------------------
@app.get("/audio")
async def get_audio_receiver(source: Optional[str] = None, vol: Optional[float] = 1.0):
    if not source:
        raise HTTPException(404, 'O master de áudio agora vem do /stage; use os links individuais do painel.')
    query = urllib.parse.urlencode({'source': source, 'kind': 'audio', 'volume': vol, 'overlay': '1'})
    return RedirectResponse('/webrtc?' + query)


# Frames Brutos
@app.get("/raw_frame/camera/{cam_id}")
async def get_raw_camera_frame(cam_id: str):
    frame = state.latest_camera_frames.get(str(cam_id))
    if frame:
        return Response(content=frame, media_type="image/jpeg", headers={"Cache-Control": "no-store, no-cache, must-revalidate"})
    
    display_name = state.custom_camera_names.get(str(cam_id), f"Câmera {cam_id}")
    is_libras = (str(cam_id) in [str(x) for x in state.libras_camera_ids])
    icon = "🤟" if is_libras else "🎥"
    subtext = "Intérprete de Libras" if is_libras else "Vídeo da RNP Conectado"

    placeholder_svg = f'''<svg xmlns="http://www.w3.org/2000/svg" width="903" height="508" viewBox="0 0 903 508">
      <rect width="903" height="508" fill="#0b1120"/>
      <rect x="8" y="8" width="887" height="492" rx="12" fill="#0f172a" stroke="{('#06b6d4' if is_libras else '#1e293b')}" stroke-width="2"/>
      <circle cx="451" cy="220" r="46" fill="#1e293b" stroke="{('#06b6d4' if is_libras else '#38bdf8')}" stroke-width="2"/>
      <text x="451" y="232" fill="{('#06b6d4' if is_libras else '#38bdf8')}" font-size="32" font-family="sans-serif" text-anchor="middle">{icon}</text>
      <text x="451" y="305" fill="#f8fafc" font-size="22" font-weight="bold" font-family="sans-serif" text-anchor="middle">{display_name}</text>
      <text x="451" y="335" fill="#94a3b8" font-size="14" font-family="sans-serif" text-anchor="middle">{subtext}</text>
    </svg>'''
    return Response(content=placeholder_svg, media_type="image/svg+xml", headers={"Cache-Control": "no-store"})

@app.get("/raw_frame/presentation")
async def get_raw_presentation_frame():
    if state.latest_presentation_frame:
        return Response(content=state.latest_presentation_frame, media_type="image/jpeg", headers={"Cache-Control": "no-store, no-cache, must-revalidate"})
    
    placeholder_svg = '''<svg xmlns="http://www.w3.org/2000/svg" width="1920" height="1080" viewBox="0 0 1920 1080">
      <rect width="1920" height="1080" fill="none"/>
      <rect x="20" y="20" width="1880" height="1040" rx="16" fill="rgba(15, 23, 42, 0.75)" stroke="rgba(56, 189, 248, 0.3)" stroke-width="2"/>
      <circle cx="960" cy="460" r="60" fill="rgba(30, 41, 59, 0.8)" stroke="#38bdf8" stroke-width="2"/>
      <text x="960" y="475" fill="#38bdf8" font-size="44" font-family="sans-serif" text-anchor="middle">📊</text>
      <text x="960" y="580" fill="#f8fafc" font-size="34" font-weight="bold" font-family="sans-serif" text-anchor="middle">Apresentação / Slides da RNP</text>
      <text x="960" y="625" fill="#94a3b8" font-size="20" font-family="sans-serif" text-anchor="middle">Aguardando compartilhamento de tela ou slides do palestrante</text>
    </svg>'''
    return Response(content=placeholder_svg, media_type="image/svg+xml", headers={"Cache-Control": "no-store"})

# --------------------------------------------------------------------------
# STREAMS MJPEG CONTÍNUOS DE ALTA PERFORMANCE PARA OBS STUDIO
# --------------------------------------------------------------------------
@app.get("/stream/camera/{cam_id}")
async def stream_camera(cam_id: str):
    cid = str(cam_id)
    async def frame_generator():
        last_frame_bytes = None
        try:
            while True:
                frame = state.latest_camera_frames.get(cid)
                if frame and frame != last_frame_bytes:
                    last_frame_bytes = frame
                    yield (b"--frame\r\n"
                           b"Content-Type: image/jpeg\r\n"
                           b"Content-Length: " + str(len(frame)).encode() + b"\r\n\r\n" +
                           frame + b"\r\n")
                await asyncio.sleep(0.025)
        except (asyncio.CancelledError, GeneratorExit):
            pass

    return StreamingResponse(
        frame_generator(),
        media_type="multipart/x-mixed-replace; boundary=frame",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate", "Pragma": "no-cache"}
    )

@app.get("/stream/presentation")
async def stream_presentation():
    async def frame_generator():
        last_frame_bytes = None
        try:
            while True:
                frame = state.latest_presentation_frame
                if frame and frame != last_frame_bytes:
                    last_frame_bytes = frame
                    yield (b"--frame\r\n"
                           b"Content-Type: image/jpeg\r\n"
                           b"Content-Length: " + str(len(frame)).encode() + b"\r\n\r\n" +
                           frame + b"\r\n")
                await asyncio.sleep(0.033)
        except (asyncio.CancelledError, GeneratorExit):
            pass

    return StreamingResponse(
        frame_generator(),
        media_type="multipart/x-mixed-replace; boundary=frame",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate", "Pragma": "no-cache"}
    )


if __name__ == "__main__":
    _host = resolve_bind_host()
    _port = resolve_bind_port()
    if _host == "0.0.0.0":
        _ips = _lan_ip_candidates()
        print(f"[Bridge] Acesso LAN ativo. Outras máquinas: http://{(_ips[0] if _ips else '<IP>') }:{_port}/tv", flush=True)
    uvicorn.run(app, host=_host, port=_port, log_level="warning", http="h11")

