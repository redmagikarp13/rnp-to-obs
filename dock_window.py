"""Lançador leve do painel: abre no navegador padrão e mantém ícone na bandeja do Windows.

Em vez de carregar uma instância extra de Chromium/WebView2 (pywebview / Edge --app=),
abre o /control no navegador comum do usuário (ou o operador usa como Dock do OBS) e
mantém apenas um ícone leve na bandeja do sistema (Win32 Shell_NotifyIconW via ctypes,
zero dependências externas) para reabrir o painel ou encerrar o servidor com segurança.
"""
import ctypes
from ctypes import wintypes
import os
import sys
import threading
import webbrowser

from bridge.runtime import resolve_port as _resolve_port


def server_base_url() -> str:
    return f"http://127.0.0.1:{_resolve_port()}"


SERVER_URL = f"{server_base_url()}/control"
TRAY_TOOLTIP = "RNP to OBS — Ponte ativa"

_TRAY_HWND = None
_STOP_EVENT = threading.Event()

# IDs de menu da bandeja
_CMD_OPEN_CONTROL = 1001
_CMD_OPEN_TV = 1002
_CMD_COPY_STAGE = 1003
_CMD_EXIT = 1099


def _icon_path() -> str:
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    candidate = os.path.join(base, "app_icon.ico")
    return candidate if os.path.exists(candidate) else ""


def abrir_no_navegador(url: str | None = None) -> bool:
    """Abre a URL do painel no navegador padrão do sistema."""
    target = url or f"{server_base_url()}/control"
    try:
        return bool(webbrowser.open(target, new=2))
    except Exception:
        return False


def _copiar_texto_windows(texto: str):
    if sys.platform != "win32":
        return
    try:
        CF_UNICODETEXT = 13
        GMEM_MOVEABLE = 0x0002
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        kernel32.GlobalAlloc.restype = ctypes.c_void_p
        kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        user32.OpenClipboard.argtypes = [ctypes.c_void_p]
        user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
        user32.SetClipboardData.restype = ctypes.c_void_p

        data = (texto + "\0").encode("utf-16-le")
        hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not hmem:
            return
        ptr = kernel32.GlobalLock(hmem)
        ctypes.memmove(ptr, data, len(data))
        kernel32.GlobalUnlock(hmem)
        if user32.OpenClipboard(None):
            try:
                user32.EmptyClipboard()
                user32.SetClipboardData(CF_UNICODETEXT, hmem)
            finally:
                user32.CloseClipboard()
    except Exception:
        pass


def fechar_janela_ativa():
    """Encerra o ícone da bandeja (chamado quando /api/server/stop finaliza o servidor)."""
    global _TRAY_HWND
    _STOP_EVENT.set()
    hwnd = _TRAY_HWND
    if hwnd and sys.platform == "win32":
        try:
            WM_CLOSE = 0x0010
            user32 = ctypes.windll.user32
            user32.PostMessageW.argtypes = [ctypes.c_void_p, wintypes.UINT, ctypes.c_size_t, ctypes.c_ssize_t]
            user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        except Exception:
            pass
    _TRAY_HWND = None


def _run_win32_tray(url: str, ao_fechar=None):
    """Cria ícone nativo na bandeja do Windows (Shell_NotifyIconW) e roda o loop de mensagens."""
    global _TRAY_HWND

    user32 = ctypes.windll.user32
    shell32 = ctypes.windll.shell32
    kernel32 = ctypes.windll.kernel32

    LRESULT = ctypes.c_ssize_t
    WPARAM = ctypes.c_size_t
    LPARAM = ctypes.c_ssize_t
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_void_p, wintypes.UINT, WPARAM, LPARAM)

    WM_DESTROY = 0x0002
    WM_CLOSE = 0x0010
    WM_COMMAND = 0x0111
    WM_USER = 0x0400
    WM_TRAYICON = WM_USER + 20
    WM_LBUTTONDBLCLK = 0x0203
    WM_RBUTTONUP = 0x0205
    WM_CONTEXTMENU = 0x007B

    NIM_ADD = 0x00000000
    NIM_DELETE = 0x00000002
    NIF_MESSAGE = 0x00000001
    NIF_ICON = 0x00000002
    NIF_TIP = 0x00000004

    IMAGE_ICON = 1
    LR_LOADFROMFILE = 0x0010
    LR_DEFAULTSIZE = 0x0040
    IDI_APPLICATION = 32512

    MF_STRING = 0x0000
    MF_SEPARATOR = 0x0800
    TPM_RIGHTBUTTON = 0x0002
    TPM_BOTTOMALIGN = 0x0020
    TPM_LEFTALIGN = 0x0000

    class WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", ctypes.c_void_p),
            ("hIcon", ctypes.c_void_p),
            ("hCursor", ctypes.c_void_p),
            ("hbrBackground", ctypes.c_void_p),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
            ("hIconSm", ctypes.c_void_p),
        ]

    class NOTIFYICONDATAW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("hWnd", ctypes.c_void_p),
            ("uID", wintypes.UINT),
            ("uFlags", wintypes.UINT),
            ("uCallbackMessage", wintypes.UINT),
            ("hIcon", ctypes.c_void_p),
            ("szTip", wintypes.WCHAR * 128),
        ]

    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = ctypes.c_void_p
    user32.DefWindowProcW.argtypes = [ctypes.c_void_p, wintypes.UINT, WPARAM, LPARAM]
    user32.DefWindowProcW.restype = LRESULT
    user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
    user32.RegisterClassExW.restype = wintypes.ATOM
    user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p]
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
    ]
    user32.CreateWindowExW.restype = ctypes.c_void_p
    user32.DestroyWindow.argtypes = [ctypes.c_void_p]
    user32.LoadImageW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT]
    user32.LoadImageW.restype = ctypes.c_void_p
    user32.LoadIconW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    user32.LoadIconW.restype = ctypes.c_void_p
    user32.DestroyIcon.argtypes = [ctypes.c_void_p]
    user32.CreatePopupMenu.restype = ctypes.c_void_p
    user32.AppendMenuW.argtypes = [ctypes.c_void_p, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
    user32.SetMenuDefaultItem.argtypes = [ctypes.c_void_p, wintypes.UINT, wintypes.UINT]
    user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
    user32.TrackPopupMenu.argtypes = [
        ctypes.c_void_p, wintypes.UINT, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p,
    ]
    user32.DestroyMenu.argtypes = [ctypes.c_void_p]
    user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), ctypes.c_void_p, wintypes.UINT, wintypes.UINT]
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
    shell32.Shell_NotifyIconW.restype = wintypes.BOOL

    hinst = kernel32.GetModuleHandleW(None)
    class_name = f"RnpToObsTray_{os.getpid()}_{threading.get_ident()}"

    def _show_menu(hwnd):
        hmenu = user32.CreatePopupMenu()
        if not hmenu:
            return
        try:
            user32.AppendMenuW(hmenu, MF_STRING, _CMD_OPEN_CONTROL, "Abrir Painel no Navegador")
            user32.AppendMenuW(hmenu, MF_STRING, _CMD_OPEN_TV, "Abrir Tela de Retorno (/tv)")
            user32.AppendMenuW(hmenu, MF_STRING, _CMD_COPY_STAGE, "Copiar URL do Palco (/stage)")
            user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(hmenu, MF_STRING, _CMD_EXIT, "Parar Servidor e Sair")
            user32.SetMenuDefaultItem(hmenu, _CMD_OPEN_CONTROL, 0)
            pt = wintypes.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            user32.SetForegroundWindow(hwnd)
            user32.TrackPopupMenu(hmenu, TPM_LEFTALIGN | TPM_BOTTOMALIGN | TPM_RIGHTBUTTON, pt.x, pt.y, 0, hwnd, None)
        finally:
            user32.DestroyMenu(hmenu)

    def _wnd_proc(hwnd, msg, wparam, lparam):
        if msg == WM_TRAYICON:
            ev = lparam & 0xFFFF
            if ev == WM_LBUTTONDBLCLK:
                abrir_no_navegador(url)
                return 0
            if ev in (WM_RBUTTONUP, WM_CONTEXTMENU):
                _show_menu(hwnd)
                return 0
        elif msg == WM_COMMAND:
            cmd = wparam & 0xFFFF
            if cmd == _CMD_OPEN_CONTROL:
                abrir_no_navegador(url)
                return 0
            if cmd == _CMD_OPEN_TV:
                abrir_no_navegador(f"{server_base_url()}/tv")
                return 0
            if cmd == _CMD_COPY_STAGE:
                _copiar_texto_windows(f"{server_base_url()}/stage")
                return 0
            if cmd == _CMD_EXIT:
                user32.DestroyWindow(hwnd)
                return 0
        elif msg == WM_CLOSE:
            user32.DestroyWindow(hwnd)
            return 0
        elif msg == WM_DESTROY:
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    wndproc_ref = WNDPROC(_wnd_proc)
    wc = WNDCLASSEXW()
    wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
    wc.lpfnWndProc = wndproc_ref
    wc.hInstance = hinst
    wc.lpszClassName = class_name
    if not user32.RegisterClassExW(ctypes.byref(wc)):
        raise OSError("Falha ao registrar classe Win32 da bandeja.")

    hwnd = user32.CreateWindowExW(0, class_name, "RNP to OBS Tray", 0, 0, 0, 0, 0, None, None, hinst, None)
    if not hwnd:
        user32.UnregisterClassW(class_name, hinst)
        raise OSError("Falha ao criar janela oculta da bandeja.")

    ico_file = _icon_path()
    hicon = None
    owns_icon = False
    if ico_file:
        hicon = user32.LoadImageW(None, ico_file, IMAGE_ICON, 0, 0, LR_LOADFROMFILE | LR_DEFAULTSIZE)
        owns_icon = bool(hicon)
    if not hicon:
        hicon = user32.LoadIconW(None, ctypes.c_void_p(IDI_APPLICATION))

    nid = NOTIFYICONDATAW()
    nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
    nid.hWnd = hwnd
    nid.uID = 1
    nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
    nid.uCallbackMessage = WM_TRAYICON
    nid.hIcon = hicon
    nid.szTip = f"{TRAY_TOOLTIP} (porta {_resolve_port()})"[:127]

    shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))
    _TRAY_HWND = hwnd
    try:
        msg = wintypes.MSG()
        while not _STOP_EVENT.is_set() and user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
    finally:
        _TRAY_HWND = None
        shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
        if owns_icon and hicon:
            user32.DestroyIcon(hicon)
        user32.UnregisterClassW(class_name, hinst)
        if ao_fechar:
            ao_fechar()


def launch_app_window(ao_fechar=None, open_browser: bool = True):
    """Abre o painel no navegador padrão e mantém a bandeja ativa até o encerramento."""
    _STOP_EVENT.clear()
    url = f"{server_base_url()}/control"
    if open_browser:
        abrir_no_navegador(url)
    if sys.platform == "win32":
        try:
            _run_win32_tray(url, ao_fechar=ao_fechar)
            return
        except Exception:
            pass
    try:
        while not _STOP_EVENT.wait(0.5):
            pass
    except KeyboardInterrupt:
        pass
    finally:
        if ao_fechar:
            ao_fechar()
