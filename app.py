"""Maryam's review screen for the whole folder, local only.

Run: .\\.venv\\Scripts\\python.exe app.py
Folder comes from settings.toml -> folder.
"""
import csv
import io
import json
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import checks
import reader

PORT = 8000
ALLOWED_HOSTS = {f"localhost:{PORT}", f"127.0.0.1:{PORT}"}
ALLOWED_ORIGINS = {f"http://localhost:{PORT}", f"http://127.0.0.1:{PORT}"}
EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff", ".pdf"}
MAX_UPLOAD = 50 * 1024 * 1024
SET_ASIDE_FILE = HERE / "set_aside.json"

LOCK = threading.RLock()
COND = threading.Condition(LOCK)
PAGES = {}
ORDER = []
CURRENT = None
FOLDER_DISPLAY = "invoices"
FOLDER_PATH = None


def leaf_keys(answer):
    keys = []
    for b in reader.DOC["blocks"]:
        if b.get("table"):
            rows = answer.get(b["key"]) or []
            for n in range(len(rows)):
                for f in b["fields"]:
                    keys.append(f"{b['key']}.{n}.{f['key']}")
        else:
            for f in b["fields"]:
                keys.append(f["key"])
    return keys


def get_leaf(answer, key):
    cur = answer
    for part in key.split("."):
        if cur is None:
            return None
        if isinstance(cur, list):
            try:
                cur = cur[int(part)]
            except (ValueError, IndexError):
                return None
        elif isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return None
    return cur


def diff(original, answer, keys):
    changed = {}
    for k in keys:
        old, new = get_leaf(original, k), get_leaf(answer, k)
        if old != new:
            changed[k] = {"from": old, "to": new}
    return changed


def append_vendor(name, gstin):
    path = HERE / "vendors.csv"
    clean_name = " ".join(str(name or "").split())
    clean_gstin = str(gstin or "").strip().upper()
    if not clean_name:
        raise ValueError("Vendor name is empty.")
    if not checks.gstin_ok(clean_gstin):
        raise ValueError("The vendor's GSTIN is not valid: check all 15 characters.")
    existing = checks.load("vendors.csv")
    if any(checks.same(v.get("name"), clean_name) for v in existing):
        raise FileExistsError(f"{clean_name} is already in vendors.csv.")
    dup_g = next((v for v in existing if checks.same(v.get("gstin"), clean_gstin)), None)
    if dup_g:
        raise FileExistsError(f"That GSTIN is already saved for {dup_g['name']}.")
    need_header = not path.exists() or path.stat().st_size == 0
    with open(path, "a", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["name", "gstin"])
        if need_header:
            w.writeheader()
        w.writerow({"name": clean_name, "gstin": clean_gstin})
    return {"name": clean_name, "gstin": clean_gstin}


def _read_entries_table():
    path = HERE / "entries.csv"
    if not path.exists() or path.stat().st_size == 0:
        return [], []
    with open(path, "r", encoding="utf-8", newline="") as f:
        rd = csv.DictReader(f)
        return list(rd.fieldnames or []), list(rd)


def _write_entries_table(header, rows):
    path = HERE / "entries.csv"
    tmp = path.with_name("entries.csv.tmp")
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=header, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)
    tmp.replace(path)


def _build_entry_header(header, keys):
    wanted = ["time", "file"] + keys + ["changed"]
    final = list(header)
    for col in wanted:
        if col not in final:
            if "changed" in final and col != "changed":
                final.insert(final.index("changed"), col)
            else:
                final.append(col)
    return final or wanted


def _make_entry_row(final, answer, keys, changed, file):
    row = {c: "" for c in final}
    row["time"] = datetime.now().astimezone().isoformat(timespec="seconds")
    row["file"] = file
    row["changed"] = json.dumps(changed, ensure_ascii=False)
    for k in keys:
        v = get_leaf(answer, k)
        row[k] = "" if v is None else v
    return row


def append_entry(answer, keys, changed, file):
    header, rows = _read_entries_table()
    final = _build_entry_header(header, keys)
    rows.append(_make_entry_row(final, answer, keys, changed, file))
    _write_entries_table(final, rows)


def replace_entry(answer, keys, changed, file):
    header, rows = _read_entries_table()
    final = _build_entry_header(header, keys)
    target = norm_path(file)
    new_row = _make_entry_row(final, answer, keys, changed, file)
    kept = [r for r in rows if norm_path(r.get("file")) != target]
    kept.append(new_row)
    _write_entries_table(final, kept)


def remove_entry(file):
    header, rows = _read_entries_table()
    if not header:
        return False
    target = norm_path(file)
    kept = [r for r in rows if norm_path(r.get("file")) != target]
    if len(kept) == len(rows):
        return False
    _write_entries_table(header, kept)
    return True


def _parse_csv_field(f, raw):
    if raw is None or raw == "":
        return None if f["type"] == "number" else ""
    if f["type"] == "number":
        try:
            n = float(str(raw).replace(",", "").strip())
            return int(n) if n.is_integer() and "." not in str(raw) else n
        except ValueError:
            return None
    return str(raw)


def _extract_line_indices(row, prefix="lines."):
    idxs = set()
    for k in row:
        if k and k.startswith(prefix):
            parts = k.split(".")
            if len(parts) == 3 and parts[1].isdigit():
                idxs.add(int(parts[1]))
    return sorted(idxs)


ZOHO_COLUMNS = [
    "Bill Date",
    "Bill Number",
    "Vendor Name",
    "Vendor GSTIN",
    "Bill Status",
    "Item Name",
    "HSN/SAC",
    "Quantity",
    "Rate",
    "Tax Percentage",
    "Item Total",
    "SubTotal",
    "CGST",
    "SGST",
    "IGST",
    "Total",
    "Source File",
]
_ZOHO_LINE_KEYS = ("description", "hsn", "qty", "rate", "gst_pct", "amount")


def build_zoho_csv(rows=None):
    """Convert approved entries.csv rows to Zoho Books bill-import CSV (one row per line item)."""
    if rows is None:
        _, rows = _read_entries_table()
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=ZOHO_COLUMNS, lineterminator="\n")
    w.writeheader()
    count = 0
    for row in rows:
        lines = []
        for n in _extract_line_indices(row, "lines."):
            item = {k: str(row.get(f"lines.{n}.{k}", "") or "").strip() for k in _ZOHO_LINE_KEYS}
            if any(item.values()):
                lines.append(item)
        if not lines:
            lines = [{k: "" for k in _ZOHO_LINE_KEYS}]
        for item in lines:
            w.writerow({
                "Bill Date": row.get("invoice_date", "") or "",
                "Bill Number": row.get("invoice_no", "") or "",
                "Vendor Name": row.get("vendor", "") or "",
                "Vendor GSTIN": row.get("vendor_gstin", "") or "",
                "Bill Status": "Open",
                "Item Name": item["description"],
                "HSN/SAC": item["hsn"],
                "Quantity": item["qty"],
                "Rate": item["rate"],
                "Tax Percentage": item["gst_pct"],
                "Item Total": item["amount"],
                "SubTotal": row.get("taxable_value", "") or "",
                "CGST": row.get("cgst", "") or "",
                "SGST": row.get("sgst", "") or "",
                "IGST": row.get("igst", "") or "",
                "Total": row.get("total", "") or "",
                "Source File": row.get("file", "") or "",
            })
            count += 1
    return buf.getvalue(), count


def entry_answer_from_csv(file):
    _, rows = _read_entries_table()
    target = norm_path(file)
    row = None
    for r in rows:
        if norm_path(r.get("file")) == target:
            row = r
    if row is None:
        return None
    answer = {}
    for b in reader.DOC["blocks"]:
        if b.get("table"):
            items = []
            for n in _extract_line_indices(row, f"{b['key']}."):
                item = {}
                any_val = False
                for f in b["fields"]:
                    val = _parse_csv_field(f, row.get(f"{b['key']}.{n}.{f['key']}"))
                    if val not in ("", None):
                        any_val = True
                    item[f["key"]] = val
                if any_val:
                    items.append(item)
            answer[b["key"]] = items
        else:
            for f in b["fields"]:
                answer[f["key"]] = _parse_csv_field(f, row.get(f["key"]))
    return answer


def ensure_entered_loaded_locked(file):
    p = PAGES.get(file)
    if not p or p["state"] != "entered":
        return
    if p.get("answer") is None:
        ans = entry_answer_from_csv(file)
        if ans is not None:
            p["answer"] = ans
            if p.get("original") is None:
                p["original"] = json.loads(json.dumps(ans))
            if p.get("reads") is None:
                p["reads"] = []
            p["problems"] = checks.run(p["answer"], p["reads"], ignore_file=file)
    if p.get("img") is None and p.get("path"):
        try:
            img = reader.load_page(Path(p["path"]))
            buf = io.BytesIO()
            img.save(buf, "PNG")
            p["img"] = buf.getvalue()
        except Exception:
            pass


def norm_path(p):
    return str(p or "").replace("\\", "/").strip()


def label_kind(p):
    st = p["state"]
    if st == "read":
        n = len({pr["key"] for pr in p["problems"]})
        return ("check", f"{n} to check") if n else ("ready", "ready")
    if st == "set_aside":
        return "set_aside", "set aside"
    if st == "error":
        return "error", "could not read"
    return st, st


def files_locked():
    out = []
    for f in ORDER:
        p = PAGES[f]
        kind, label = label_kind(p)
        out.append({"file": f, "name": p["name"], "kind": kind, "state": label})
    return out


def page_details_locked(file):
    if not file or file not in PAGES:
        return None
    p = PAGES[file]
    kind, label = label_kind(p)
    d = {
        "file": file,
        "name": p["name"],
        "kind": kind,
        "state": label,
        "image_url": f"/page.png?file={quote(file, safe='')}" if p.get("img") else None,
    }
    if p["state"] == "read":
        d.update({"answer": p["answer"], "reads": p["reads"], "problems": p["problems"]})
    elif p["state"] == "entered":
        d.update({
            "entered": True,
            "answer": p["answer"],
            "reads": p["reads"] or [],
            "problems": p["problems"],
        })
    elif p["state"] == "error":
        d["error"] = p.get("error")
    return d


def recompute_waiting_locked():
    for f in ORDER:
        p = PAGES[f]
        if p["state"] == "read":
            p["problems"] = checks.run(p["answer"], p["reads"])
        elif p["state"] == "entered" and p.get("answer") is not None:
            p["problems"] = checks.run(p["answer"], p["reads"] or [], ignore_file=f)


def next_current_locked(prev):
    pending = [f for f in ORDER if PAGES[f]["state"] not in ("entered", "set_aside")]
    if not pending:
        return None
    if prev in ORDER:
        for f in ORDER[ORDER.index(prev) + 1:]:
            if f in pending:
                return f
    return pending[0]


def pick_to_read_locked():
    if CURRENT in PAGES and PAGES[CURRENT]["state"] == "waiting":
        return CURRENT
    pending = [f for f in ORDER if PAGES[f]["state"] not in ("entered", "set_aside")]
    for f in pending[:2]:
        if PAGES[f]["state"] == "waiting":
            return f
    return None


def worker():
    while True:
        with COND:
            while True:
                f = pick_to_read_locked()
                if f:
                    break
                COND.wait()
            p = PAGES[f]
            p["state"] = "reading"
        try:
            answer, reads, img = reader.read(Path(p["path"]))
            buf = io.BytesIO()
            img.save(buf, "PNG")
            img_bytes = buf.getvalue()
            with COND:
                if p["state"] == "reading":
                    p["original"] = answer
                    p["answer"] = answer
                    p["reads"] = reads
                    p["img"] = img_bytes
                    p["problems"] = checks.run(answer, reads)
                    p["state"] = "read"
                COND.notify_all()
        except Exception as e:
            with COND:
                if p["state"] == "reading":
                    p["error"] = f"{type(e).__name__}: {e}"
                    p["state"] = "error"
                COND.notify_all()


def is_ignored_name(name):
    low = name.lower()
    return name.startswith(".") or name.startswith("~$") or low.endswith((".tmp", ".part", ".crdownload"))


def page_rel(name):
    return f"{FOLDER_DISPLAY}/{name}" if FOLDER_DISPLAY not in ("", ".") else name


def entered_files():
    return {norm_path(row.get("file")) for row in checks.load("entries.csv")}


def load_set_aside():
    try:
        data = json.loads(SET_ASIDE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return {norm_path(x) for x in data if isinstance(x, str)}
    except (OSError, ValueError):
        pass
    return set()


def save_set_aside_locked():
    files = [f for f in ORDER if PAGES[f]["state"] == "set_aside"]
    tmp = SET_ASIDE_FILE.with_name("set_aside.json.tmp")
    tmp.write_text(json.dumps(files, indent=2), encoding="utf-8")
    tmp.replace(SET_ASIDE_FILE)


def add_page_locked(rel, path, name, entered=None, aside=None):
    global CURRENT
    if rel in PAGES:
        return False
    if entered is None:
        entered = entered_files()
    if rel in entered:
        state = "entered"
    elif aside and rel in aside:
        state = "set_aside"
    else:
        state = "waiting"
    PAGES[rel] = {
        "file": rel,
        "name": name,
        "path": path,
        "state": state,
        "original": None,
        "answer": None,
        "reads": None,
        "problems": [],
        "img": None,
        "error": None,
    }
    ORDER.append(rel)
    if state != "entered" and CURRENT is None:
        CURRENT = rel
    return True


def setup_pages():
    global CURRENT, FOLDER_DISPLAY, FOLDER_PATH
    folder = reader.SETTINGS.get("folder", "invoices")
    FOLDER_PATH = HERE / folder
    FOLDER_PATH.mkdir(parents=True, exist_ok=True)
    FOLDER_DISPLAY = norm_path(Path(folder).as_posix())
    entered = entered_files()
    aside = load_set_aside()
    names = sorted(
        (p.name for p in FOLDER_PATH.iterdir()
         if p.is_file() and p.suffix.lower() in EXTS and not is_ignored_name(p.name)),
        key=str.casefold,
    )
    for name in names:
        add_page_locked(page_rel(name), FOLDER_PATH / name, name, entered, aside)
    CURRENT = next((f for f in ORDER if PAGES[f]["state"] not in ("entered", "set_aside")), None)


def watch_folder():
    seen = {}
    while True:
        time.sleep(1.0)
        folder = FOLDER_PATH
        if folder is None:
            continue
        try:
            on_disk = {}
            for p in folder.iterdir():
                if p.is_file() and p.suffix.lower() in EXTS and not is_ignored_name(p.name):
                    on_disk[page_rel(p.name)] = p
        except OSError:
            continue
        with LOCK:
            known = set(PAGES)
        for rel in list(seen):
            if rel not in on_disk or rel in known:
                seen.pop(rel, None)
        ready = []
        for rel, p in on_disk.items():
            if rel in known:
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_size <= 0:
                seen.pop(rel, None)
                continue
            sig = (st.st_size, st.st_mtime_ns)
            if seen.get(rel) == sig:
                ready.append((rel, p))
            else:
                seen[rel] = sig
        if not ready:
            continue
        with COND:
            entered = entered_files()
            added = False
            for rel, p in ready:
                if add_page_locked(rel, p, p.name, entered):
                    added = True
                    seen.pop(rel, None)
            if added:
                COND.notify_all()


class Handler(BaseHTTPRequestHandler):
    server_version = "MaryamReview/2.0"

    def log_message(self, fmt, *args):
        pass

    def allowed(self):
        host = (self.headers.get("Host") or "").strip().lower()
        if host not in ALLOWED_HOSTS:
            return False
        origin = self.headers.get("Origin")
        if origin is not None and origin.rstrip("/").lower() not in ALLOWED_ORIGINS:
            return False
        referer = self.headers.get("Referer")
        if referer:
            u = urlsplit(referer)
            if f"{u.scheme}://{u.netloc}".lower() not in ALLOWED_ORIGINS:
                return False
        site = self.headers.get("Sec-Fetch-Site")
        if site and site.lower() not in ("same-origin", "none"):
            return False
        return True

    def send_bytes(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, code, obj):
        self.send_bytes(code, json.dumps(obj).encode("utf-8"), "application/json; charset=utf-8")

    def do_GET(self):
        global CURRENT
        if not self.allowed():
            return self.send_bytes(403, b"Forbidden\n", "text/plain; charset=utf-8")
        u = urlsplit(self.path)
        path = u.path
        if path in ("/", "/review.html"):
            return self.send_bytes(200, (HERE / "review.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/data":
            with LOCK:
                if CURRENT:
                    ensure_entered_loaded_locked(CURRENT)
                obj = {
                    "folder": FOLDER_DISPLAY,
                    "files": files_locked(),
                    "current": CURRENT,
                    "page": page_details_locked(CURRENT),
                    "document": reader.DOC,
                    "settings": {
                        "our_gstin": reader.SETTINGS["our_gstin"],
                        "sure_above": reader.SETTINGS["sure_above"],
                        "ocr": reader.SETTINGS["ocr"],
                    },
                }
            return self.send_json(200, obj)
        if path == "/list":
            with LOCK:
                obj = {"current": CURRENT, "files": files_locked()}
            return self.send_json(200, obj)
        if path == "/page":
            file = (parse_qs(u.query).get("file") or [None])[0]
            with LOCK:
                if file in PAGES:
                    ensure_entered_loaded_locked(file)
                obj = page_details_locked(file)
            if obj is None:
                return self.send_bytes(404, b"Not found\n", "text/plain; charset=utf-8")
            return self.send_json(200, obj)
        if path == "/page.png":
            file = (parse_qs(u.query).get("file") or [None])[0]
            with LOCK:
                if file in PAGES:
                    ensure_entered_loaded_locked(file)
                p = PAGES.get(file)
                img = p.get("img") if p else None
            if not img:
                return self.send_bytes(404, b"Not found\n", "text/plain; charset=utf-8")
            return self.send_bytes(200, img, "image/png")
        if path == "/export-zoho":
            with LOCK:
                _, rows = _read_entries_table()
                csv_text, count = build_zoho_csv(rows)
            body = csv_text.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", 'attachment; filename="zoho_bills.csv"')
            self.send_header("X-Export-Rows", str(count))
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)
            return
        return self.send_bytes(404, b"Not found\n", "text/plain; charset=utf-8")

    def read_json(self):
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            raise ValueError("expected application/json")
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > 2_000_000:
            raise ValueError("bad body")
        data = json.loads(self.rfile.read(n).decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("body must be an object")
        return data

    def upload(self, u):
        name = (parse_qs(u.query).get("name") or [""])[0]
        raw = str(name or "").replace("\\", "/").split("/")[-1].strip()
        if not raw or raw in (".", "..") or is_ignored_name(raw):
            return self.send_json(400, {"ok": False, "error": "bad file name"})
        ext = Path(raw).suffix
        if ext.lower() not in EXTS:
            return self.send_json(400, {"ok": False, "error": "unsupported file type"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0:
            return self.send_json(400, {"ok": False, "error": "empty file"})
        if n > MAX_UPLOAD:
            return self.send_json(413, {"ok": False, "error": "file too large"})
        data = self.rfile.read(n)
        if len(data) != n:
            return self.send_json(400, {"ok": False, "error": "incomplete upload"})
        with COND:
            folder = FOLDER_PATH
            if folder is None:
                return self.send_json(500, {"ok": False, "error": "folder not ready"})
            try:
                folder.mkdir(parents=True, exist_ok=True)
            except OSError as e:
                return self.send_json(500, {"ok": False, "error": f"cannot create folder: {e}"})
            stem = Path(raw).stem
            safe_name = raw
            target = folder / safe_name
            count = 1
            while target.exists() or page_rel(safe_name) in PAGES:
                count += 1
                safe_name = f"{stem} ({count}){ext}"
                target = folder / safe_name
            try:
                with open(target, "xb") as f:
                    f.write(data)
            except OSError as e:
                return self.send_json(500, {"ok": False, "error": f"could not save file: {e}"})
            rel = page_rel(safe_name)
            add_page_locked(rel, target, safe_name, entered_files())
            COND.notify_all()
            return self.send_json(200, {
                "ok": True, "file": rel, "current": CURRENT,
                "files": files_locked(), "page": page_details_locked(CURRENT),
            })

    def do_POST(self):
        global CURRENT
        if not self.allowed():
            return self.send_bytes(403, b"Forbidden\n", "text/plain; charset=utf-8")
        u = urlsplit(self.path)
        path = u.path
        if path == "/upload":
            return self.upload(u)
        if path == "/add-vendor":
            try:
                data = self.read_json()
            except Exception as e:
                return self.send_json(400, {"ok": False, "error": str(e)})
            with LOCK:
                try:
                    vendor = append_vendor(data.get("name"), data.get("gstin"))
                except FileExistsError as e:
                    return self.send_json(409, {"ok": False, "error": str(e)})
                except ValueError as e:
                    return self.send_json(400, {"ok": False, "error": str(e)})
                except OSError as e:
                    return self.send_json(500, {"ok": False, "error": f"could not write vendors.csv: {e}"})
                recompute_waiting_locked()
                return self.send_json(200, {"ok": True, "vendor": vendor, "files": files_locked()})
        if path not in ("/check", "/approve", "/set-aside", "/reopen", "/select", "/update-entry", "/undo-entry"):
            return self.send_bytes(404, b"Not found\n", "text/plain; charset=utf-8")
        try:
            data = self.read_json()
        except Exception as e:
            return self.send_json(400, {"ok": False, "error": str(e)})
        file = data.get("file")
        if not isinstance(file, str) or file not in PAGES:
            return self.send_json(404, {"ok": False, "error": "unknown page"})

        if path == "/select":
            with COND:
                ensure_entered_loaded_locked(file)
                CURRENT = file
                if PAGES[file]["state"] == "waiting":
                    COND.notify_all()
                return self.send_json(200, {
                    "ok": True, "file": file, "current": CURRENT,
                    "files": files_locked(), "page": page_details_locked(CURRENT),
                })

        if path == "/check":
            answer = data.get("answer")
            if not isinstance(answer, dict):
                return self.send_json(400, {"ok": False, "error": "answer must be an object"})
            with LOCK:
                p = PAGES[file]
                if p["state"] not in ("read", "entered"):
                    return self.send_json(409, {"ok": False, "error": "page is not ready"})
                ignore = file if p["state"] == "entered" else None
                try:
                    problems = checks.run(answer, p["reads"] or [], ignore_file=ignore)
                except Exception as e:
                    return self.send_json(400, {"ok": False, "error": f"bad answer: {e}"})
                p["answer"] = answer
                p["problems"] = problems
                return self.send_json(200, {"ok": True, "problems": problems, "files": files_locked()})

        if path == "/undo-entry":
            with COND:
                p = PAGES[file]
                if p["state"] != "entered":
                    return self.send_json(409, {"ok": False, "error": "page is not entered"})
                ensure_entered_loaded_locked(file)
                try:
                    remove_entry(file)
                except Exception as e:
                    return self.send_json(500, {"ok": False, "error": f"could not update entries.csv: {e}"})
                if p.get("answer") is not None:
                    p["state"] = "read"
                    if p.get("reads") is None:
                        p["reads"] = []
                    p["problems"] = checks.run(p["answer"], p["reads"])
                else:
                    p["state"] = "waiting"
                recompute_waiting_locked()
                CURRENT = file
                if p["state"] == "waiting":
                    COND.notify_all()
                return self.send_json(200, {
                    "ok": True, "file": file, "current": CURRENT,
                    "files": files_locked(), "page": page_details_locked(CURRENT),
                })

        if path == "/update-entry":
            answer = data.get("answer")
            if not isinstance(answer, dict):
                return self.send_json(400, {"ok": False, "error": "answer must be an object"})
            with LOCK:
                p = PAGES[file]
                if p["state"] != "entered":
                    return self.send_json(409, {"ok": False, "error": "page is not entered"})
                try:
                    problems = checks.run(answer, p["reads"] or [], ignore_file=file)
                except Exception as e:
                    return self.send_json(400, {"ok": False, "error": f"bad answer: {e}"})
                if any(pr["level"] == "stop" for pr in problems):
                    p["answer"] = answer
                    p["problems"] = problems
                    return self.send_json(409, {"ok": False, "problems": problems, "files": files_locked()})
                base = p.get("original") or answer
                keys = list(dict.fromkeys(leaf_keys(base) + leaf_keys(answer)))
                changed = diff(base, answer, keys)
                try:
                    replace_entry(answer, keys, changed, file)
                except Exception as e:
                    return self.send_json(500, {"ok": False, "error": f"could not write entries.csv: {e}"})
                p["answer"] = answer
                p["problems"] = problems
                recompute_waiting_locked()
                CURRENT = file
                return self.send_json(200, {
                    "ok": True, "file": file, "changed": changed, "current": CURRENT,
                    "files": files_locked(), "page": page_details_locked(CURRENT),
                })

        if path == "/reopen":
            with COND:
                p = PAGES[file]
                if p["state"] == "entered":
                    return self.send_json(409, {"ok": False, "error": "already entered"})
                if p["state"] != "set_aside":
                    return self.send_json(409, {"ok": False, "error": "page is not set aside"})
                if p.get("original") is not None:
                    p["state"] = "read"
                    recompute_waiting_locked()
                elif p.get("error"):
                    p["state"] = "error"
                else:
                    p["state"] = "waiting"
                try:
                    save_set_aside_locked()
                except OSError:
                    pass
                CURRENT = file
                if p["state"] == "waiting":
                    COND.notify_all()
                return self.send_json(200, {
                    "ok": True, "file": file, "current": CURRENT,
                    "files": files_locked(), "page": page_details_locked(CURRENT),
                })

        if path == "/set-aside":
            with LOCK:
                p = PAGES[file]
                if p["state"] == "entered":
                    return self.send_json(409, {"ok": False, "error": "already entered"})
                if p["state"] == "set_aside":
                    return self.send_json(200, {
                        "ok": True, "already": True, "file": file, "current": CURRENT,
                        "files": files_locked(), "page": page_details_locked(CURRENT),
                    })
                if p["state"] == "reading":
                    return self.send_json(409, {"ok": False, "error": "still reading"})
                p["state"] = "set_aside"
                try:
                    save_set_aside_locked()
                except OSError:
                    pass
                CURRENT = next_current_locked(file)
                COND.notify_all()
                return self.send_json(200, {
                    "ok": True, "file": file, "current": CURRENT,
                    "files": files_locked(), "page": page_details_locked(CURRENT),
                })

        # /approve
        answer = data.get("answer")
        if not isinstance(answer, dict):
            return self.send_json(400, {"ok": False, "error": "answer must be an object"})
        with LOCK:
            p = PAGES[file]
            if p["state"] == "entered":
                return self.send_json(200, {
                    "ok": True, "already": True, "file": file, "current": CURRENT,
                    "files": files_locked(), "page": page_details_locked(CURRENT),
                })
            if p["state"] != "read":
                return self.send_json(409, {"ok": False, "error": "page is not ready"})
            try:
                problems = checks.run(answer, p["reads"])
            except Exception as e:
                return self.send_json(400, {"ok": False, "error": f"bad answer: {e}"})
            if any(pr["level"] == "stop" for pr in problems):
                p["answer"] = answer
                p["problems"] = problems
                return self.send_json(409, {"ok": False, "problems": problems, "files": files_locked()})
            keys = list(dict.fromkeys(leaf_keys(p["original"]) + leaf_keys(answer)))
            changed = diff(p["original"], answer, keys)
            try:
                append_entry(answer, keys, changed, file)
            except Exception as e:
                return self.send_json(500, {"ok": False, "error": f"could not write entries.csv: {e}"})
            p["state"] = "entered"
            p["answer"] = answer
            p["problems"] = problems
            recompute_waiting_locked()
            CURRENT = next_current_locked(file)
            COND.notify_all()
            return self.send_json(200, {
                "ok": True, "file": file, "changed": changed, "current": CURRENT,
                "files": files_locked(), "page": page_details_locked(CURRENT),
            })


class LocalServer(ThreadingHTTPServer):
    allow_reuse_address = False


def main():
    setup_pages()
    try:
        server = LocalServer(("127.0.0.1", PORT), Handler)
    except OSError as e:
        print(
            f"Port {PORT} is already in use ({e}). Stop the older app.py window and run uv run app.py again.",
            file=sys.stderr,
            flush=True,
        )
        raise SystemExit(1)
    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=watch_folder, daemon=True).start()
    print(f"Maryam review: http://localhost:{PORT}  ({FOLDER_DISPLAY})", flush=True)
    print(f"Zoho CSV export: http://localhost:{PORT}/export-zoho", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
