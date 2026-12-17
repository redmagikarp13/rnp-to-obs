"""Utilitários compartilhados de runtime (logging seguro e porta)."""
import os
import sys


class SafeLogWriter:
    """Wrapper resiliente para stdout/stderr quando o app roda sem console (pythonw/.exe)."""

    def __init__(self, filepath=None):
        self.file = None
        if filepath:
            try:
                os.makedirs(os.path.dirname(filepath), exist_ok=True)
                self.file = open(filepath, "a", encoding="utf-8", errors="replace")
            except Exception:
                pass

    def write(self, s):
        if self.file:
            try:
                self.file.write(s)
                self.file.flush()
            except Exception:
                pass

    def flush(self):
        if self.file:
            try:
                self.file.flush()
            except Exception:
                pass

    def isatty(self):
        return False

    def reconfigure(self, **kwargs):
        pass


def configure_stdio_logs(prefix: str, fallback_dir: str) -> str:
    """Garante UTF-8 no console ou redireciona stdout/stderr para arquivos em %LOCALAPPDATA%."""
    log_dir = os.path.join(os.environ.get("LOCALAPPDATA", fallback_dir), "RNP_to_OBS")
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name)
        if stream is None or not hasattr(stream, "isatty"):
            setattr(sys, stream_name, SafeLogWriter(os.path.join(log_dir, f"{prefix}_{stream_name}.log")))
        elif hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except Exception:
                pass
    return log_dir


def resolve_port(default: int = 3333) -> int:
    """Lê a porta HTTP da variável RNP_PORT, caindo para o padrão se ausente/inválida."""
    try:
        port = int(os.environ.get("RNP_PORT", str(default)))
        return port if 0 < port < 65536 else default
    except (TypeError, ValueError):
        return default
