"""
Shared helpers for all Data Swiss Knife page routers.

  load_config()     read C:\\Apps\\dsk-api\\config\\content_page.json (every request, no recycle needed)
  ok() / fail()     the common response shape { "data": ..., "error": null | "message" }
  connect()         SQL Server connection through the System DSN in config "connection"
  to_json_value()   SQL value -> JSON value
  tab_sections()    the config sections of the extra tabs (tabs[].section)
"""
import datetime
import decimal
import json
from pathlib import Path

import pyodbc
from fastapi.responses import JSONResponse

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "content_page.json"


# ---------------------------------------------------------------- responses
def ok(data, status=200):
    return JSONResponse({"data": data, "error": None}, status_code=status)


def fail(message, status=500):
    return JSONResponse({"data": None, "error": message}, status_code=status)


# ---------------------------------------------------------------- config
def load_config() -> dict:
    with open(CONFIG_PATH, encoding="utf-8-sig") as f:   # -sig: tolerates a BOM from Notepad
        return json.load(f)


def tab_sections(cfg: dict) -> list:
    """The config sections of the extra tabs, in tab order:
    "tabs": [{ ..., "section": "collect" }]  ->  cfg["collect"]"""
    out = []
    for t in cfg.get("tabs") or []:
        name = t.get("section") if isinstance(t, dict) else None
        if name and isinstance(cfg.get(name), dict):
            out.append(cfg[name])
    return out


def tab_section(cfg: dict, name: str):
    """One tab section by name – only if a tab really points to it (never e.g. 'connection')."""
    linked = [t.get("section") for t in cfg.get("tabs") or [] if isinstance(t, dict)]
    sec = cfg.get(name) if name in linked else None
    return sec if isinstance(sec, dict) else None


# ---------------------------------------------------------------- SQL
def to_json_value(v):
    if v is None or isinstance(v, (str, int, float, bool)):
        return v
    if isinstance(v, decimal.Decimal):
        return float(v)
    if isinstance(v, (datetime.datetime, datetime.date, datetime.time)):
        return v.isoformat(sep=" ") if isinstance(v, datetime.datetime) else v.isoformat()
    if isinstance(v, (bytes, bytearray)):
        return v.hex()
    return str(v)


def connect(conn_cfg: dict):
    conn_str = (
        f"DSN={conn_cfg['dsn']};"
        f"UID={conn_cfg['uid']};"
        f"PWD={conn_cfg['pwd']};"
    )
    timeout = int(conn_cfg.get("loginTimeout", 15))
    cn = pyodbc.connect(conn_str, timeout=timeout, autocommit=True)
    cn.timeout = int(conn_cfg.get("queryTimeout", 60))       # seconds per query

    # Unicode: fetch ALL text (VARCHAR too) as UTF-16 from the driver.
    # Without this, VARCHAR values pass through the server's Windows ANSI code page
    # and any character outside it (Hebrew on an English server, Ø, ±, µ, ≤ ...) becomes "?".
    cn.setdecoding(pyodbc.SQL_CHAR, encoding="utf-16le", ctype=pyodbc.SQL_WCHAR)
    cn.setdecoding(pyodbc.SQL_WCHAR, encoding="utf-16le")
    cn.setencoding(encoding="utf-16le")                      # parameters sent as NVARCHAR
    return cn
