"""Paths for the local workspace. Runtime files are generated outside the source tree."""
from os import environ
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = Path(environ.get("CRM_DATA_DIR", ROOT / "var")).resolve()
DATABASE = Path(environ.get("CRM_DB", DATA / "crm.sqlite3")).resolve()
CARDS = Path(environ.get("CRM_CARDS", DATA / "cards")).resolve()
