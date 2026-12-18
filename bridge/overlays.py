"""Renderização de templates HTML (web/templates/*.html) e registro das rotas de overlays e dock."""
from functools import lru_cache
import json
from pathlib import Path
import sys
from typing import Callable, Optional

from fastapi.responses import HTMLResponse, RedirectResponse

from bridge.overlay_assets import (
    CAM_FORMAT_CSS,
    NAME_TAG_CSS,
    PCM_AUDIO_SCRIPT,
    SPEAKING_CSS,
)

_ROOT_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
TEMPLATES_DIR = _ROOT_DIR / "web" / "templates"
_NO_CACHE_HEADERS = {"Cache-Control": "no-store, no-cache, must-revalidate"}
_NO_CACHE_CONTROL_HEADERS = {"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"}


@lru_cache(maxsize=32)
def _load_template(name: str) -> str:
    return (TEMPLATES_DIR / name).read_text(encoding="utf-8")


def render_template(name: str, **context) -> str:
    html = _load_template(name)
    for key, value in context.items():
        html = html.replace(f"__TPL_{key}__", "" if value is None else str(value))
    return html


def register_overlay_routes(
    app,
    get_state: Callable,
    get_dock_asset_version: Callable[[], int],
    get_lan_ips: Callable[[], list],
    get_bind_port: Callable[[], int],
):
    """Registra /control, /stage, /libras, /poll, /tv, /cameras/grid, /chat, /chat/featured e /presentation."""

    @app.get("/")
    @app.get("/dock")
    async def root_redirect():
        return RedirectResponse(url="/control")

    @app.get("/control", response_class=HTMLResponse)
    async def get_control_panel():
        state = get_state()

        def sel(val, expected):
            return "selected" if val == expected else ""

        ifes_logo = (
            '<img src="/assets/ifes-logo.png" alt="Ifes" '
            'title="Instituto Federal do Espírito Santo" '
            'style="height: 30px; width: auto; margin-left: 9px; vertical-align: -9px">'
            if state.control_theme == "ifes" else ""
        )
        lan_ips = get_lan_ips()
        lan_port = get_bind_port()
        lan_url_tv = f"http://{lan_ips[0]}:{lan_port}/tv" if lan_ips else ""
        lan_url_control = f"http://{lan_ips[0]}:{lan_port}/control" if lan_ips else ""

        webrtc_notice_html = (
            '<p >Modo WebRTC: use /stage para câmeras, Libras e compartilhamento de tela. '
            'O master de áudio também sai pelo /stage (marque "Controlar áudio via OBS" e '
            'desligue "Shutdown source when not visible"). Slides estáticos mantêm captura '
            'pontual; previews JPEG de câmeras e grid legado permanecem desativados.</p>'
            if state.webrtc_only else ""
        )

        html_content = render_template(
            "control.html",
            DOCK_ASSET_VERSION=get_dock_asset_version(),
            STATE_CONTROL_THEME=state.control_theme,
            IFES_LOGO=ifes_logo,
            SEL_TH_BROADCAST=sel(state.control_theme, "broadcast"),
            SEL_TH_IFES=sel(state.control_theme, "ifes"),
            STATE_PERFORMANCE_MODE=state.performance_mode,
            PERF_MODE_LABEL="Econômico" if state.performance_mode == "eco" else "Cheio",
            STATE_ROOM_URL=state.room_url,
            STATE_USER_NAME=state.user_name,
            STATE_USER_EMAIL=state.user_email,
            STATE_YOUTUBE_URL=state.youtube_url,
            CHK_YT_AUTO_CONNECT="checked" if state.youtube_auto_connect else "",
            DOCK_ORDER_CSV=",".join(state.dock_block_order),
            STATE_SPEAK_PEAK_THRESHOLD=state.speak_peak_threshold,
            CHK_LAN_ACCESS="checked" if state.lan_access else "",
            LAN_ACCESS_LABEL="Ligado" if state.lan_access else "Desligado",
            LAN_BOX_DISPLAY="block" if state.lan_access else "none",
            LAN_URL_TV=lan_url_tv,
            LAN_URL_CONTROL=lan_url_control,
            LAN_PORT=lan_port,
            WEBRTC_NOTICE_HTML=webrtc_notice_html,
            CHK_SHOW_NAMES="checked" if state.show_camera_names else "",
            CHK_SHOW_VOICE_INDICATOR="checked" if state.show_voice_indicator else "",
            SEL_GLASS=sel(state.camera_name_style, "glass"),
            SEL_PILL=sel(state.camera_name_style, "pill"),
            SEL_MIN=sel(state.camera_name_style, "minimal"),
            SEL_GLOW=sel(state.camera_name_style, "glow"),
            SEL_IFES=sel(state.camera_name_style, "ifes"),
            SEL_IFES_DARK=sel(state.camera_name_style, "ifes-dark"),
            SEL_BROADCAST=sel(state.camera_name_style, "broadcast"),
            SEL_CYBER=sel(state.camera_name_style, "cyber"),
            SEL_GRADIENT=sel(state.camera_name_style, "gradient"),
            SEL_FROSTED=sel(state.camera_name_style, "frosted"),
            SEL_LAYOUT_AUTO=sel(state.grid_layout_mode, "auto"),
            SEL_LAYOUT_ROW=sel(state.grid_layout_mode, "row"),
            SEL_LAYOUT_COL=sel(state.grid_layout_mode, "column"),
            SEL_LAYOUT_GRID=sel(state.grid_layout_mode, "grid"),
            SEL_FMT_AUTO=sel(state.camera_format, "auto"),
            SEL_FMT_ORIGINAL=sel(state.camera_format, "original"),
            SEL_FMT_RETRATO=sel(state.camera_format, "retrato"),
            SEL_FMT_PAISAGEM=sel(state.camera_format, "paisagem"),
            SEL_FMT_QUADRADA=sel(state.camera_format, "quadrada"),
            SEL_FMT_ESTICADO=sel(state.camera_format, "esticado"),
            SEL_LIB_EQUAL=sel(state.libras_size, "equal"),
            SEL_LIB_HUGE=sel(state.libras_size, "huge"),
            SEL_LIB_LARGE=sel(state.libras_size, "large"),
            SEL_LIB_MED=sel(state.libras_size, "medium"),
            SEL_PM_RESULTS=sel(state.poll_display_mode, "results_only"),
            SEL_PM_ALWAYS=sel(state.poll_display_mode, "always"),
            SEL_PM_HIDDEN=sel(state.poll_display_mode, "hidden"),
            SEL_PD_10=sel(state.poll_display_duration, 10),
            SEL_PD_15=sel(state.poll_display_duration, 15),
            SEL_PD_30=sel(state.poll_display_duration, 30),
            SEL_PD_60=sel(state.poll_display_duration, 60),
            SEL_PD_INF=sel(state.poll_display_duration, 0),
            SEL_PSTYLE_IFES=sel(state.poll_style, "ifes"),
            SEL_PSTYLE_IFES_DARK=sel(state.poll_style, "ifes-dark"),
            SEL_PSTYLE_NEON=sel(state.poll_style, "neon"),
            SEL_PSTYLE_GLASS=sel(state.poll_style, "glass"),
            SEL_PSTYLE_BCAST=sel(state.poll_style, "broadcast"),
            SEL_PSTYLE_BUBBLES=sel(state.poll_style, "bubbles"),
            SEL_PSTYLE_CYBER=sel(state.poll_style, "cyber"),
            SEL_PSTYLE_GRAD=sel(state.poll_style, "gradient"),
            SEL_PSTYLE_FROST=sel(state.poll_style, "frosted"),
            SEL_PSTYLE_MIN=sel(state.poll_style, "minimal"),
            SEL_CHAT_IFES=sel(state.chat_style, "ifes"),
            SEL_CHAT_IFES_DARK=sel(state.chat_style, "ifes-dark"),
            SEL_CHAT_GLASS=sel(state.chat_style, "glass"),
            SEL_CHAT_STREAMER=sel(state.chat_style, "streamer"),
            SEL_CHAT_BCAST=sel(state.chat_style, "broadcast"),
            SEL_CHAT_NEON=sel(state.chat_style, "neon"),
            SEL_CHAT_CYBER=sel(state.chat_style, "cyber"),
            SEL_CHAT_GRADIENT=sel(state.chat_style, "gradient"),
            SEL_CHAT_FROSTED=sel(state.chat_style, "frosted"),
            SEL_CHAT_MIN=sel(state.chat_style, "minimal"),
            SEL_CHAT_BUBBLES=sel(state.chat_style, "bubbles"),
            SEL_SIZE_SMALL=sel(state.chat_font_size, "small"),
            SEL_SIZE_MED=sel(state.chat_font_size, "medium"),
            SEL_SIZE_LARGE=sel(state.chat_font_size, "large"),
            SEL_MAX_4=sel(state.chat_max_messages, 4),
            SEL_MAX_6=sel(state.chat_max_messages, 6),
            SEL_MAX_8=sel(state.chat_max_messages, 8),
            SEL_MAX_12=sel(state.chat_max_messages, 12),
            CHK_CHAT_AVATARS="checked" if state.show_chat_avatars else "",
            CLS_CHAT_SRC_ALL="active-preset" if state.chat_source_filter == "all" else "",
            CLS_CHAT_SRC_RNP="active-preset" if state.chat_source_filter == "rnp" else "",
            CLS_CHAT_SRC_YT="active-preset" if state.chat_source_filter == "youtube" else "",
            PCM_AUDIO_SCRIPT=PCM_AUDIO_SCRIPT,
        )
        return HTMLResponse(content=html_content, headers=_NO_CACHE_CONTROL_HEADERS)

    @app.get("/stage")
    async def get_stage_overlay(
        preset: Optional[str] = None,
        libras_size: Optional[str] = None,
        camfmt: Optional[str] = None,
    ):
        state = get_state()
        return HTMLResponse(
            content=render_template(
                "stage.html",
                NAME_TAG_CSS=NAME_TAG_CSS,
                CAM_FORMAT_CSS=CAM_FORMAT_CSS,
                SPEAKING_CSS=SPEAKING_CSS,
                WEBRTC_ONLY_JSON=json.dumps(state.webrtc_only),
                PRESET=preset or "",
                LIBRAS_SIZE=libras_size or "",
                CAMFMT=camfmt or "",
                PCM_AUDIO_SCRIPT=PCM_AUDIO_SCRIPT,
            ),
            headers=_NO_CACHE_CONTROL_HEADERS,
        )

    @app.get("/libras")
    async def get_libras_overlay(cam_id: Optional[str] = None, camfmt: Optional[str] = None):
        state = get_state()
        fallback_img = "" if state.webrtc_only else '<img id="librasFeed" src="/raw_frame/camera/1">'
        return HTMLResponse(
            content=render_template(
                "libras.html",
                NAME_TAG_CSS=NAME_TAG_CSS,
                CAM_FORMAT_CSS=CAM_FORMAT_CSS,
                SPEAKING_CSS=SPEAKING_CSS,
                LIBRAS_FALLBACK_IMG=fallback_img,
                CAM_ID=cam_id or "",
                CAMFMT=camfmt or "",
                WEBRTC_ONLY_JSON=json.dumps(state.webrtc_only),
            ),
            headers=_NO_CACHE_CONTROL_HEADERS,
        )

    @app.get("/poll")
    async def get_poll_overlay(
        mode: Optional[str] = None,
        duration: Optional[int] = None,
        theme: Optional[str] = None,
    ):
        return HTMLResponse(
            content=render_template(
                "poll.html",
                MODE=mode or "",
                DURATION_JS=duration if duration is not None else "null",
                THEME=theme or "",
            ),
            headers=_NO_CACHE_CONTROL_HEADERS,
        )

    @app.get("/tv")
    async def get_tv_page(chat: Optional[str] = None):
        chat_flag = "0" if (chat is not None and str(chat).lower() in ("0", "false", "off", "no")) else "1"
        return HTMLResponse(
            content=render_template("tv.html", CHAT_FLAG=chat_flag),
            headers=_NO_CACHE_CONTROL_HEADERS,
        )

    @app.get("/cameras/grid")
    @app.get("/grid")
    async def get_cameras_grid_overlay(
        layout: Optional[str] = None,
        names: Optional[int] = None,
        style: Optional[str] = None,
        camfmt: Optional[str] = None,
    ):
        state = get_state()
        return HTMLResponse(
            content=render_template(
                "cameras_grid.html",
                NAME_TAG_CSS=NAME_TAG_CSS,
                CAM_FORMAT_CSS=CAM_FORMAT_CSS,
                SPEAKING_CSS=SPEAKING_CSS,
                LAYOUT=layout or "",
                NAMES_JS=names if names is not None else "null",
                STYLE=style or "",
                CAMFMT=camfmt or "",
                WEBRTC_ONLY_JSON=json.dumps(state.webrtc_only),
            ),
            headers=_NO_CACHE_CONTROL_HEADERS,
        )

    @app.get("/chat")
    async def get_chat_overlay(
        style: Optional[str] = None,
        size: Optional[str] = None,
        max_msgs: Optional[int] = None,
        avatar: Optional[int] = None,
        source: Optional[str] = None,
    ):
        return HTMLResponse(
            content=render_template(
                "chat.html",
                STYLE=style or "",
                SIZE=size or "",
                MAX_MSGS_JS=max_msgs if max_msgs is not None else "null",
                AVATAR_JS=avatar if avatar is not None else "null",
                SOURCE=source or "",
            ),
            headers=_NO_CACHE_CONTROL_HEADERS,
        )

    @app.get("/chat/featured")
    async def get_chat_featured_overlay(
        style: Optional[str] = None,
        avatar: Optional[int] = None,
    ):
        return HTMLResponse(
            content=render_template(
                "chat_featured.html",
                AVATAR_JS=avatar if avatar is not None else "null",
                STYLE=style or "",
            ),
            headers=_NO_CACHE_CONTROL_HEADERS,
        )

    @app.get("/presentation")
    async def get_presentation_overlay():
        return HTMLResponse(
            content=render_template("presentation.html"),
            headers=_NO_CACHE_CONTROL_HEADERS,
        )
