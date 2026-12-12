import os
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
SESSION_SECRET = os.environ.get("SESSION_SECRET", "")
if not SESSION_SECRET or SESSION_SECRET == "replace-with-a-long-random-secret":
    raise RuntimeError("Set SESSION_SECRET to a unique random value before starting the app.")
DATABASE_URL = os.environ.get(
    "DATABASE_URL", f"sqlite:///{(ROOT_DIR / 'data' / 'hsa.db').as_posix()}"
)
RECEIPTS_DIR = Path(os.environ.get("RECEIPTS_DIR", str(ROOT_DIR / "storage" / "receipts")))
if not RECEIPTS_DIR.is_absolute():
    RECEIPTS_DIR = ROOT_DIR / RECEIPTS_DIR
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "0").lower() in {"1", "true", "yes"}
MAX_RECEIPT_BYTES = 10 * 1024 * 1024
