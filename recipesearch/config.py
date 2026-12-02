"""Runtime configuration, all from environment variables (see README)."""
import os


def _int(name, default):
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def _flag(name, default=True):
    v = os.environ.get(name)
    return default if v is None else v.strip().lower() not in ("0", "false", "no", "off", "")


DATA_DIR = os.environ.get("DATA_DIR", "/data")          # recipes.db, vocab, OCR cache live here (persistent volume)
BOOKS_DIR = os.environ.get("BOOKS_DIR", "/books")       # libraries must be inside this (read-only mount is fine)
BIND = os.environ.get("BIND", "0.0.0.0")
PORT = _int("PORT", 8765)
WORKERS = max(1, _int("INGEST_WORKERS", min(4, max(1, (os.cpu_count() or 2) // 2))))   # OCR is heavy; stay polite on a shared server
SCAN_INTERVAL = _int("SCAN_INTERVAL", 900)              # seconds between automatic scans; 0 = only manual scans
SETTLE_SECONDS = _int("SETTLE_SECONDS", 60)             # ignore files modified more recently than this (still copying)
OCR = _flag("OCR", True)                                # OCR PDFs whose text layer is missing or garbled
OCR_LANG = os.environ.get("OCR_LANG", "eng")            # tesseract language(s), e.g. eng+spa
OLLAMA_URL = os.environ.get("OLLAMA_URL", "").rstrip("/")   # optional: enables the LLM title-repair pass
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "qwen3:8b")
APP_USER = os.environ.get("APP_USER", "")               # set both to require HTTP basic auth
APP_PASS = os.environ.get("APP_PASS", "")


def db_path():
    return os.path.join(DATA_DIR, "recipes.db")


def vocab_path():
    return os.path.join(DATA_DIR, "vocab.txt")


def ocr_dir():
    return os.path.join(DATA_DIR, "ocr_cache")


def tmp_dir():
    return os.path.join(DATA_DIR, "tmp")
