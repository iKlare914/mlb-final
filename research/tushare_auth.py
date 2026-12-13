"""Read the Tushare token only when a download requires it."""

import os
from getpass import getpass
from pathlib import Path

from dotenv import load_dotenv


def get_tushare_token():
    load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=False)
    token = os.getenv("TUSHARE_TOKEN", "").strip() or getpass("Tushare Token: ").strip()
    if not token:
        raise SystemExit("Tushare Token 不能为空")
    return token
