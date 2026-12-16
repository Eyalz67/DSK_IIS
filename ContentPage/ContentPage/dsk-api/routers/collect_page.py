"""
Collect tab – sending to NiFi and the collected files (used by Collect.html)
  POST /api/collect/send     -> forwards ONE record to NiFi and returns NiFi's answer (+ the file, if saved)
  POST /api/collect/status   -> for many cells: does the file exist (name, last-modified date)
  GET  /api/collect/file     -> opens one collected file (PDF) in the browser
  GET  /api/collect/permit   -> opens the permit PDF in connection.permits_location (newest if several)

Files (saved by NiFi, read here):
  <connection.collectRoot>\\<main_part>_<main_serial>\\<send_command>\\<send_fields values joined with _>.pdf
  The path is always built here from the config – the browser never sends a path.

Config:
  connection.nifiCollectUrl / nifiTimeout   where NiFi listens (HandleHttpRequest) – server side only
  <tab section>.fields[]                    a field with BOTH send_fields and send_command is collectable

NiFi receives:  { "send_command": "...", "main_part": "...", "main_serial": "...", "<send field>": "<value>", ... }
NiFi answers (HandleHttpResponse, JSON):
    success  HTTP 200      {"status": "success", "path": "..."}
    fail     HTTP 200/5xx  {"status": "fail", "reason": "..."}
The page always receives data = {"status": "success"|"fail", "path": "...", "reason": "..."};
NiFi down, timeout or a non-JSON answer becomes a "fail" with a clear reason.
"""
import datetime
import json
import urllib.error
import urllib.request
from pathlib import Path

from fastapi import APIRouter, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel

from .common import fail, load_config, ok, tab_section

router = APIRouter(prefix="/api/collect", tags=["Collect"])


# ---------------------------------------------------------------- helpers
def is_collect_field(f) -> bool:
    """A field of the tab section is collectable when it has BOTH send_fields and send_command."""
    return (isinstance(f, dict) and f.get("field") and isinstance(f.get("send_fields"), list)
            and len(f["send_fields"]) > 0 and str(f.get("send_command") or "").strip() != "")


def find_collect_field(section: dict, name: str):
    """The collectable entry of <section>.fields whose "field" is name (case-insensitive)."""
    return next((f for f in section.get("fields") or []
                 if is_collect_field(f) and str(f["field"]).lower() == str(name).lower()), None)


def send_values(cf: dict, record: dict):
    """The send_fields values in config order, or None if any is missing / empty."""
    lower = {str(k).lower(): k for k in record}
    out = []
    for f in cf.get("send_fields") or []:
        k = lower.get(f.lower())
        v = record.get(k) if k else None
        if v is None or str(v).strip() == "":
            return None
        out.append(str(v).strip())
    return out or None


def safe_part(text: str) -> bool:
    """One folder / file-name part must not contain a path separator or be '.' / '..'."""
    return bool(text) and not any(ch in text for ch in '\\/:') and text not in (".", "..")


def file_path(cfg: dict, cf: dict, main_part: str, main_serial: str, values: list):
    """<collectRoot>\\<main_part>_<main_serial>\\<send_command>\\<values joined with _>.pdf
    Returns (Path, error). The path is guaranteed to be inside collectRoot."""
    root = (cfg.get("connection") or {}).get("collectRoot", "")
    if not root:
        return None, "connection.collectRoot is not configured"
    folder = f"{main_part.strip()}_{main_serial.strip()}"
    command = str(cf.get("send_command", "")).strip()
    name = "_".join(values) + ".pdf"
    for part in (folder, command, name):
        if not safe_part(part):
            return None, f"Invalid name for a file path: {part!r}"
    root_path = Path(root).resolve()
    path = (root_path / folder / command / name).resolve()
    if root_path not in path.parents:
        return None, "Path is outside collectRoot"
    return path, None


def file_info(path):
    """{exists, file_name, modified} – modified as 'YYYY-MM-DD HH:MM:SS' (server time)."""
    if path is not None and path.is_file():
        ts = datetime.datetime.fromtimestamp(path.stat().st_mtime)
        return {"exists": True, "file_name": path.name, "modified": ts.strftime("%Y-%m-%d %H:%M:%S")}
    return {"exists": False, "file_name": path.name if path is not None else "", "modified": ""}


class SendRequest(BaseModel):
    section: str = "collect"   # config section of the tab (tabs[].section)
    collect_field: str         # which collect column was pressed (its "field")
    record: dict               # the row's values: { "<send field>": "<value>", ... }
    main_part: str = ""        # Main Part / Main Serial of the run (NiFi builds folders from them)
    main_serial: str = ""
    debug: bool = False        # &dbg1 / &dbg2 on the page: add a "debug" block to the answer


@router.post("/send")
def send(req: SendRequest):
    try:
        cfg = load_config()
    except Exception as e:
        return fail(f"Cannot read config: {e}")

    section = tab_section(cfg, req.section)
    if section is None:
        return fail(f"Section '{req.section}' is not a tab section in the config", 400)

    cf = find_collect_field(section, req.collect_field)
    if cf is None:
        return fail(f"'{req.collect_field}' is not a collect field (send_fields + send_command) "
                    f"in the fields of section '{req.section}'", 400)

    fields = list(cf.get("send_fields") or [])
    if not fields:
        return fail(f"send_fields of '{req.collect_field}' is not configured", 400)

    conn_cfg = cfg.get("connection", {})
    url = conn_cfg.get("nifiCollectUrl", "")
    if not url.lower().startswith(("http://", "https://")):
        return fail("connection.nifiCollectUrl is not configured", 400)

    # only the send_fields, all of them, none empty
    lower = {k.lower(): k for k in req.record}
    record = {}
    for f in fields:
        k = lower.get(f.lower())
        v = req.record.get(k) if k else None
        if v is None or str(v).strip() == "":
            return fail(f"Field '{f}' is missing or empty – record not sent", 400)
        record[f] = v

    main_part = (req.main_part or "").strip()
    main_serial = (req.main_serial or "").strip()
    if not main_part:
        return fail("Main Part is missing – record not sent", 400)
    payload = {"send_command": cf.get("send_command", ""),
               "main_part": main_part, "main_serial": main_serial, **record}
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Content-Type": "application/json; charset=utf-8"})
    timeout = int(conn_cfg.get("nifiTimeout", 30))
    code, text = None, ""
    try:
        # direct connection: ignore any Windows / environment proxy settings
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=timeout) as resp:
            code = resp.status
            text = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:               # NiFi answered 4xx / 5xx – the body may still be our JSON
        code = e.code
        text = e.read().decode("utf-8", errors="replace")
    except Exception as e:                            # not reachable / timeout
        print(f"[collect] cannot reach NiFi at {url}: {e}", flush=True)
        res = result("fail", reason=f"Cannot reach NiFi: {e}")
        if req.debug:
            res["debug"] = {"nifi_url": url, "sent_to_nifi": payload, "nifi_http_code": None, "nifi_raw_answer": str(e)}
        return ok(res)

    res = parse_nifi_answer(code, text)
    path, path_err = None, None
    if res["status"] == "success":                     # where the file should now be (exists / name / date)
        path, path_err = file_path(cfg, cf, main_part, main_serial, [str(record[f]).strip() for f in fields])
        res.update(file_info(path))
    if req.debug:
        res["debug"] = {"nifi_url": url, "sent_to_nifi": payload, "nifi_http_code": code,
                        "nifi_raw_answer": text[:2000],
                        "file_checked": str(path) if path else None, "file_path_error": path_err}
    print(f"[collect] {payload} -> HTTP {code} {res}", flush=True)
    return ok(res)


def result(status, path="", reason=""):
    """The one shape the page receives: { status: success|fail, path, reason }."""
    return {"status": status, "path": path, "reason": reason}


def parse_nifi_answer(code, text):
    """NiFi (HandleHttpResponse) answers JSON:
         success: {"status": "success", "path": "..."}
         fail:    {"status": "fail", "reason": "..."}   (HTTP 200 or 4xx/5xx)
       Anything else becomes a fail with a clear reason."""
    try:
        body = json.loads(text) if text.strip() else None
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return result("fail", reason=f"NiFi answer is not valid JSON (HTTP {code}): {text.strip()[:200]}")

    status = str(body.get("status", "")).strip().lower()
    if status == "success" and code is not None and 200 <= code < 300:
        return result("success", path=str(body.get("path") or ""))
    if status == "success":
        return result("fail", reason=f"NiFi returned HTTP {code} with status success")
    if status == "fail":
        return result("fail", reason=str(body.get("reason") or f"NiFi failed (HTTP {code}), no reason given"))
    return result("fail", reason=f"NiFi answer has no valid status (HTTP {code}): {text.strip()[:200]}")



# ---------------------------------------------------------------- existing files
class StatusItem(BaseModel):
    collect_field: str
    record: dict


class StatusRequest(BaseModel):
    section: str = "collect"
    main_part: str
    main_serial: str
    items: list[StatusItem]
    debug: bool = False        # &dbg1 / &dbg2 on the page: add the full path checked per item


@router.post("/status")
def status(req: StatusRequest):
    """For each cell: is its file already there? Same order as the request."""
    try:
        cfg = load_config()
    except Exception as e:
        return fail(f"Cannot read config: {e}")
    section = tab_section(cfg, req.section)
    if section is None:
        return fail(f"Section '{req.section}' is not a tab section in the config", 400)
    if not (cfg.get("connection") or {}).get("collectRoot"):
        return fail("connection.collectRoot is not configured", 400)

    out = []
    for it in req.items:
        cf = find_collect_field(section, it.collect_field)
        values = send_values(cf, it.record) if cf else None
        path, err = file_path(cfg, cf, req.main_part, req.main_serial, values) if values else (None, None)
        info = file_info(path)
        if req.debug:
            info["debug"] = {
                "collect_root": (cfg.get("connection") or {}).get("collectRoot", ""),
                "collect_field_found": cf is not None,
                "send_values": values,
                "path_checked": str(path) if path else None,
                "path_error": err if values else ("collect_field not in config" if cf is None
                                                  else "a send_fields value is missing or empty"),
                "folder_exists": bool(path) and path.parent.is_dir(),
            }
        out.append(info)
    found = sum(1 for r in out if r["exists"])
    print(f"[collect] status {req.main_part}_{req.main_serial}: {found}/{len(out)} files exist", flush=True)
    return ok(out)


@router.get("/file")
def get_file(section: str = "collect", collect_field: str = "", main_part: str = "",
             main_serial: str = "", v: list[str] = Query(default=[])):
    """Open one collected file. v = the send_fields values, in config order."""
    try:
        cfg = load_config()
    except Exception as e:
        return fail(f"Cannot read config: {e}")
    sec = tab_section(cfg, section)
    cf = find_collect_field(sec, collect_field) if sec else None
    if cf is None:
        return fail("Unknown section / collect_field", 400)
    if len(v) != len(cf.get("send_fields") or []) or any(not x.strip() for x in v):
        return fail("Wrong number of values for this collect_field", 400)
    path, err = file_path(cfg, cf, main_part, main_serial, [x.strip() for x in v])
    if err:
        return fail(err, 400)
    if not path.is_file():
        return fail(f"File not found: {path.name}", 404)
    # inline: the PDF opens in the browser tab instead of downloading
    return FileResponse(path, media_type="application/pdf", filename=path.name, content_disposition_type="inline")


# ---------------------------------------------------------------- permit PDF
@router.get("/permit")
def get_permit(section: str = "collect"):
    """The Permit button: opens the PDF of connection.permits_location, which is either
    the full path of a .pdf file, or a folder (its PDF is opened; the newest if there are several)."""
    try:
        cfg = load_config()
    except Exception as e:
        return fail(f"Cannot read config: {e}")
    if tab_section(cfg, section) is None:
        return fail(f"Section '{section}' is not a tab section in the config", 400)
    folder = (cfg.get("connection") or {}).get("permits_location", "")
    if not folder:
        return fail("connection.permits_location is not configured", 400)
    root = Path(folder)
    if root.suffix.lower() == ".pdf":                 # the full path of one PDF file
        if not root.is_file():
            return fail(f"Permit PDF not found: {root}", 404)
        print(f"[collect] permit: {root}", flush=True)
        return FileResponse(root, media_type="application/pdf", filename=root.name, content_disposition_type="inline")
    try:                                              # a folder: the PDF inside it (newest if several)
        pdfs = [p for p in root.iterdir() if p.is_file() and p.suffix.lower() == ".pdf"]
    except OSError as e:               # folder missing / no permission
        print(f"[collect] permit: cannot read {root}: {e}", flush=True)
        return fail(f"Cannot read permits_location: {e}", 404)
    if not pdfs:
        return fail(f"No PDF found in {root}", 404)
    newest = max(pdfs, key=lambda p: p.stat().st_mtime)
    print(f"[collect] permit: {newest} ({len(pdfs)} PDF in folder)", flush=True)
    return FileResponse(newest, media_type="application/pdf", filename=newest.name, content_disposition_type="inline")
