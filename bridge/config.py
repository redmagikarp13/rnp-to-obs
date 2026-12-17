"""Configuração persistente, constantes de enumeração e validações da ponte."""
from functools import lru_cache
import json
import os
import re
import socket
import sys
import time
import unicodedata
import urllib.parse

import emoji

PROJECT_ROOT = getattr(sys, "_MEIPASS", os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@lru_cache(maxsize=512)
def emojize_text(text: str) -> str:
    if not text:
        return ""
    try:
        return emoji.emojize(text, language='alias')
    except Exception:
        return text


def resolve_config_path(base_dir: str = PROJECT_ROOT) -> str:
    """Config ao lado do executável; se o diretório não for gravável (ex.: instalado
    em Program Files sem admin), cai para %APPDATA%/RNP_to_OBS/config.json."""
    explicit = os.environ.get('RNP_CONFIG_FILE')
    if explicit:
        return explicit
    local = os.path.join(base_dir, "config.json")
    try:
        probe = local + '.wtest'
        with open(probe, 'w') as f:
            f.write('')
        os.remove(probe)
        return local
    except OSError:
        pass
    appdata = os.path.join(os.environ.get('APPDATA', os.path.expanduser('~')), 'RNP_to_OBS')
    os.makedirs(appdata, exist_ok=True)
    return os.path.join(appdata, 'config.json')


def is_valid_http_url(url: str) -> bool:
    """Aceita apenas URLs http(s) com host válido (evita file://, chrome://, javascript:)."""
    if not isinstance(url, str) or not url.strip():
        return False
    try:
        parsed = urllib.parse.urlparse(url.strip())
        return parsed.scheme in ("http", "https") and bool(parsed.netloc)
    except Exception:
        return False


CAMERA_FORMATS = ('auto', 'original', 'retrato', 'paisagem', 'quadrada', 'esticado')

LIBRAS_SIZES = ('equal', 'huge', 'large', 'medium')
CAMERA_NAME_STYLES = (
    'glass', 'pill', 'minimal', 'glow', 'ifes', 'ifes-dark',
    'broadcast', 'cyber', 'gradient', 'frosted',
)
GRID_LAYOUT_MODES = ('auto', 'row', 'column', 'grid')
STAGE_PRESETS = (
    'side-by-side', 'bottom-bar', 'top-bar', 'pip-bottom-right', 'pip-top-right',
    'split-50-50', 'slide-only', 'cameras-only', 'camera-libras', 'grid-libras',
)
CHAT_SOURCE_FILTERS = ('all', 'rnp', 'youtube')
PERFORMANCE_MODES = ('full', 'eco')

ENUM_CAMPOS = {
    'libras_size': LIBRAS_SIZES,
    'camera_name_style': CAMERA_NAME_STYLES,
    'grid_layout_mode': GRID_LAYOUT_MODES,
    'stage_preset': STAGE_PRESETS,
    'chat_source_filter': CHAT_SOURCE_FILTERS,
    'performance_mode': PERFORMANCE_MODES,
}


def erro_enum(data: dict):
    """Mensagem de erro se algum campo de enumeração presente em `data` tiver valor
    fora da lista; None se todos ausentes ou válidos."""
    for campo, permitidos in ENUM_CAMPOS.items():
        if campo in data and data[campo] not in permitidos:
            return f"{campo} deve ser um de {list(permitidos)}"
    return None


DEFAULT_SPEAK_PEAK_THRESHOLD = 0.02
SPEAK_PEAK_MIN = 0.005
SPEAK_PEAK_MAX = 0.5


def parse_speak_threshold(value):
    """Devolve o limiar como float dentro da faixa, ou None se inválido."""
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not (SPEAK_PEAK_MIN <= parsed <= SPEAK_PEAK_MAX):
        return None
    return parsed


DOCK_BLOCKS = (
    'mixer', 'fontes', 'palco-preview', 'cameras', 'chat',
    'palco-presets', 'palco-libras', 'enquete', 'slides',
)


def compute_dock_asset_version(web_dir: str | None = None) -> int:
    """Soma dos mtimes dos assets do dock: muda quando qualquer um muda."""
    total = 0
    base = web_dir or os.path.join(PROJECT_ROOT, 'web')
    for nome in (
        'dock.css', 'dock.js', 'audio-mixer.js', 'overlay-events.js',
        'media-source.js', 'connection-quality.js', 'fonts.css',
    ):
        try:
            total += int(os.path.getmtime(os.path.join(base, nome)))
        except OSError:
            pass
    return total


def parse_block_order(value):
    """Devolve a ordem como lista válida (permutação de DOCK_BLOCKS), ou None."""
    if not isinstance(value, (list, tuple)):
        return None
    if sorted(value) != sorted(DOCK_BLOCKS):
        return None
    return list(value)


CONTROL_THEMES = ('broadcast', 'ifes')
DEFAULT_CONTROL_THEME = 'broadcast'


def normalize_theme(value) -> str:
    """Devolve um tema válido; qualquer valor desconhecido vira o padrão."""
    return value if value in CONTROL_THEMES else DEFAULT_CONTROL_THEME


DEFAULT_CONFIG = {
    "room_url": "https://conferenciaweb.rnp.br/ifes/ifes-cefor-01",
    "user_name": "OBS Studio",
    "user_email": "obs@obs.com",
    "youtube_url": "",
    "youtube_auto_connect": False,
    "control_theme": DEFAULT_CONTROL_THEME,
    "show_camera_names": True,
    "show_voice_indicator": True,
    "camera_name_style": "glass",
    "grid_layout_mode": "auto",
    "camera_format": "original",
    "speak_peak_threshold": DEFAULT_SPEAK_PEAK_THRESHOLD,
    "dock_block_order": list(DOCK_BLOCKS),
    "stage_preset": "side-by-side",
    "libras_size": "equal",
    "libras_auto_detect": True,
    "libras_saved_names": [],
    "poll_display_mode": "results_only",
    "poll_display_duration": 15,
    "poll_force_visible": False,
    "poll_style": "neon",
    "chat_style": "glass",
    "chat_font_size": "medium",
    "chat_max_messages": 6,
    "show_chat_avatars": True,
    "chat_source_filter": "all",
    "custom_camera_names": {},
    "libras_camera_ids": [],
    "performance_mode": "full",
    "lan_access": False,
}

_BIND_HOST_CACHE = None
_LAN_IPS_CACHE = {'ts': 0.0, 'ips': []}


def lan_ip_candidates() -> list:
    """IPs IPv4 locais (sem loopback) ordenados, cacheados por 30 s."""
    now = time.monotonic()
    if now - _LAN_IPS_CACHE['ts'] < 30.0 and _LAN_IPS_CACHE['ips']:
        return _LAN_IPS_CACHE['ips']
    ips = []
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith('127.') and ip not in ips:
                ips.append(ip)
    except Exception:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('8.8.8.8', 80))
        primary = s.getsockname()[0]
        s.close()
        if primary and not primary.startswith('127.'):
            ips = [primary] + [ip for ip in ips if ip != primary]
    except Exception:
        pass
    _LAN_IPS_CACHE['ts'] = now
    _LAN_IPS_CACHE['ips'] = ips
    return ips


def resolve_bind_host(load_cfg_fn) -> str:
    """Host de bind do uvicorn (cacheado no boot)."""
    global _BIND_HOST_CACHE
    if _BIND_HOST_CACHE is not None:
        return _BIND_HOST_CACHE
    env_host = os.environ.get('RNP_HOST')
    if env_host:
        _BIND_HOST_CACHE = env_host
        return _BIND_HOST_CACHE
    try:
        if load_cfg_fn().get('lan_access'):
            _BIND_HOST_CACHE = '0.0.0.0'
            return _BIND_HOST_CACHE
    except Exception:
        pass
    _BIND_HOST_CACHE = '127.0.0.1'
    return _BIND_HOST_CACHE


def load_config_file(config_file: str, default_config_file: str, bundled_dir: str = PROJECT_ROOT) -> dict:
    if os.path.exists(config_file):
        try:
            with open(config_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                cfg = DEFAULT_CONFIG.copy()
                cfg.update(data)
                cfg["control_theme"] = normalize_theme(cfg.get("control_theme"))
                return cfg
        except Exception as e:
            print(f"[Config] Erro ao carregar config.json: {e}")
    bundled = os.path.join(bundled_dir, "config.json")
    if (
        config_file == default_config_file
        and os.path.abspath(bundled) != os.path.abspath(config_file)
        and os.path.exists(bundled)
    ):
        try:
            with open(bundled, "r", encoding="utf-8") as f:
                cfg = DEFAULT_CONFIG.copy()
                cfg.update(json.load(f))
                cfg["control_theme"] = normalize_theme(cfg.get("control_theme"))
                print(f"[Config] Roaming ausente; semeado do config empacotado (lan_access={cfg.get('lan_access')}).")
                return cfg
        except Exception as e:
            print(f"[Config] Erro ao semear do config empacotado: {e}")
    return DEFAULT_CONFIG.copy()


def save_config_file(cfg: dict, config_file: str, best_effort: bool = False):
    try:
        with open(config_file + '.tmp', "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=4, ensure_ascii=False)
            f.flush()
        os.replace(config_file + '.tmp', config_file)
        print(f"[Config] Configurações salvas com sucesso em {config_file}")
    except Exception as e:
        print(f"[Config] Erro ao salvar config.json: {e}")
        if not best_effort:
            raise


def extract_youtube_video_id(url_or_id: str) -> str:
    if not url_or_id:
        return ""
    url_or_id = url_or_id.strip()
    match = re.search(r'(?:v=|\/|be\/|live\/)([0-9A-Za-z_-]{11})', url_or_id)
    if match:
        return match.group(1)
    if len(url_or_id) == 11 and re.match(r'^[0-9A-Za-z_-]{11}$', url_or_id):
        return url_or_id
    return url_or_id


def normalized_name(name: str) -> str:
    return ' '.join(unicodedata.normalize('NFC', name).casefold().split())
