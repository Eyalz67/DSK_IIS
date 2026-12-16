"""
Content Page – the data for ALL tabs (one procedure call, used by ContentPage.html and Collect.html)
  GET  /api/contentpage/config   -> the config without the "connection" section
  POST /api/contentpage/run      -> runs the procedure, returns only the fields any tab needs

Config file: C:\\Apps\\dsk-api\\config\\content_page.json (see routers/common.py)
"""
import json
import re

import pyodbc
from fastapi import APIRouter
from pydantic import BaseModel, Field

from .common import CONFIG_PATH, connect, fail, load_config, ok, tab_sections, to_json_value

router = APIRouter(prefix="/api/contentpage", tags=["Content Page"])

# procedure name cannot be a SQL parameter, so it is validated instead
# {field} placeholders inside a field's "link" template
LINK_FIELD_RE = re.compile(r"\{\s*([^{}]+?)\s*\}")



def link_fields(link) -> list:
    """Fields a "link" needs: the {fields} of its URL(s), plus the "case" field.
    link is a text ".../{wo_nbr}" or {"case": "...", "when": {value: url}, "else": url}."""
    if isinstance(link, str):
        return LINK_FIELD_RE.findall(link)
    if isinstance(link, dict):
        urls = list((link.get("when") or {}).values()) + [link.get("else") or ""]
        out = [str(link["case"]).strip()] if link.get("case") else []
        for u in urls:
            out += LINK_FIELD_RE.findall(str(u))
        return out
    return []


PROC_NAME_RE = re.compile(r"^(\[?[A-Za-z_][A-Za-z0-9_]*\]?\.){0,2}\[?[A-Za-z_][A-Za-z0-9_]*\]?$")


def needed_fields(cfg: dict) -> list:
    """Every SQL field any tab needs, without duplicates:
    main "fields", openTasks role fields + detail fields, and for every extra tab
    its "fields" plus their "send_fields" and the {fields} of their "link"."""
    names = [f.get("field") for f in cfg.get("fields", [])]
    ot = cfg.get("openTasks") or {}
    names += [ot.get(k) for k in ("calcPart", "calcSR", "calcSerial", "calcINSP")]
    names += list(ot.get("inspGroupBy") or [])
    for sec in tab_sections(cfg):
        for f in sec.get("fields", []):
            if isinstance(f, dict):
                names.append(f.get("field"))
                names += list(f.get("send_fields") or [])     # collect fields: what is sent to NiFi
                names += link_fields(f.get("link"))           # "link": its {fields} and its "case" field
    for section in ("missingSR", "missingINSP"):
        names += [f.get("field") for f in (ot.get(section) or {}).get("fields", [])]
    out, seen = [], set()
    for n in names:
        if n and n.lower() not in seen:
            seen.add(n.lower())
            out.append(n)
    return out


# ---------------------------------------------------------------- endpoints
@router.get("/config")
def get_config():
    try:
        cfg = load_config()
    except FileNotFoundError:
        return fail(f"Config file not found: {CONFIG_PATH}")
    except json.JSONDecodeError as e:
        return fail(f"Config file is not valid JSON: {e}")

    cfg.pop("connection", None)          # never send credentials / NiFi address to the browser
    return ok(cfg)


class RunRequest(BaseModel):
    mainpart: str = Field(..., min_length=1, max_length=100)
    mainserial: str | None = Field(None, max_length=100)
    dbg: bool = False          # True -> return ALL columns of the procedure, ignore the config


@router.post("/run")
def run(req: RunRequest):
    try:
        cfg = load_config()
    except Exception as e:
        return fail(f"Cannot read config: {e}")

    conn_cfg = cfg.get("connection", {})
    proc = conn_cfg.get("procedure", "")
    if not PROC_NAME_RE.match(proc):
        return fail(f"Invalid procedure name in config: {proc!r}")

    wanted = needed_fields(cfg)
    mainpart = req.mainpart.strip()
    mainserial = (req.mainserial or "").strip() or None

    sql = f"SET NOCOUNT ON; EXEC {proc} @mainpart = ?, @mainserial = ?;"

    try:
        with connect(conn_cfg) as cn:
            cur = cn.cursor()
            cur.execute(sql, mainpart, mainserial)

            # skip anything before the first real result set
            while cur.description is None:
                if not cur.nextset():
                    return ok({"rows": [], "missingFields": wanted})

            sql_cols = [d[0] for d in cur.description]

            if req.dbg:
                # debug: every column, original SQL names, SQL order
                rows = [{c: to_json_value(v) for c, v in zip(sql_cols, r)} for r in cur.fetchall()]
                print(f"[contentpage] DEBUG {proc} mainpart={mainpart!r} rows={len(rows)}", flush=True)
                return ok({"rows": rows, "columns": sql_cols, "missingFields": []})

            index = {name.lower(): i for i, name in enumerate(sql_cols)}
            present = [f for f in wanted if f.lower() in index]
            missing = [f for f in wanted if f.lower() not in index]

            rows = []
            for r in cur.fetchall():
                rows.append({f: to_json_value(r[index[f.lower()]]) for f in present})

    except pyodbc.Error as e:
        # message only (no connection string) is returned to the page
        msg = str(e.args[1]) if len(e.args) > 1 else str(e)
        print(f"[contentpage] SQL error: {msg}", flush=True)
        return fail(f"SQL error: {msg}")

    print(f"[contentpage] {proc} mainpart={mainpart!r} mainserial={mainserial!r} rows={len(rows)}", flush=True)
    return ok({"rows": rows, "missingFields": missing})
