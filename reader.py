"""Read one page with two local readers: RapidOCR (text and where it sits) and the model in settings.toml.

Everything about the paper comes from document.json, so nothing here knows what kind of page it reads.
"""
import base64, calendar, io, json, math, re, sys, tomllib, urllib.request
from pathlib import Path
from statistics import median

import numpy as np
from PIL import Image, ImageOps

HERE = Path(__file__).parent
SETTINGS = tomllib.loads((HERE / "settings.toml").read_text(encoding="utf-8-sig"))
DOC = json.loads((HERE / "document.json").read_text(encoding="utf-8-sig"))
_engine = None


# ---------- the page ----------

def load_page(path):
    path = Path(path)
    if path.suffix.lower() == ".pdf":
        import pypdfium2 as pdfium
        return pdfium.PdfDocument(path)[0].render(scale=2).to_pil().convert("RGB")
    return ImageOps.exif_transpose(Image.open(path)).convert("RGB")  # phone photos carry their turn in EXIF


def ocr(img):
    global _engine
    if _engine is None:
        from rapidocr import RapidOCR
        _engine = RapidOCR(params={"Global.log_level": "critical"})
    res = _engine(np.ascontiguousarray(np.array(img)[:, :, ::-1]))  # RGB to BGR
    if res.boxes is None:
        return [], 0.0
    return [{"text": t, "quad": b} for t, b in zip(res.txts, res.boxes)], float(np.mean(res.scores))


def upright(img):
    """Turn a page that lies on its side (most text boxes taller than wide)."""
    pieces, _ = ocr(img)
    tall = sum(np.ptp(p["quad"][:, 1]) > 1.5 * np.ptp(p["quad"][:, 0]) for p in pieces)
    if tall <= len(pieces) / 2:
        return img, pieces
    # shortcut: an upside-down page (180) is not detected, add a check if such photos turn up
    turns = [img.rotate(a, expand=True) for a in (90, 270)]
    (pieces, _), img = max(((ocr(t), t) for t in turns), key=lambda x: x[0][1])
    return img, pieces


def rows_of(pieces):
    """Join pieces into printed rows, measured along the page's tilt."""
    if not pieces:
        return []
    angle = median(math.atan2(*(p["quad"][1] - p["quad"][0])[::-1]) for p in pieces)
    c, s = math.cos(angle), math.sin(angle)
    for p in pieces:
        x, y = p["quad"].mean(axis=0)
        p["x"], p["y"] = c * x + s * y, -s * x + c * y
    gap = 0.5 * median(float(np.linalg.norm(p["quad"][3] - p["quad"][0])) for p in pieces)
    rows = []
    for p in sorted(pieces, key=lambda p: p["y"]):
        if rows and abs(p["y"] - sum(q["y"] for q in rows[-1]) / len(rows[-1])) <= gap:
            rows[-1].append(p)
        else:
            rows.append([p])
    return [sorted(r, key=lambda p: p["x"]) for r in rows]


# ---------- the model ----------

def schema():
    def obj(fs):
        props = {f["key"]: {"type": "string"} if f["type"] == "string" else {"type": ["number", "null"]} for f in fs}
        return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}
    props = {}
    for b in DOC["blocks"]:
        if b.get("table"):
            props[b["key"]] = {"type": "array", "items": obj(b["fields"])}
        else:
            props.update(obj(b["fields"])["properties"])
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


def question(rows):
    out = [f"The picture is one page: {DOC['name']}. Read it and answer in JSON with these fields:"]
    for b in DOC["blocks"]:
        if b.get("table"):
            out.append(f"- {b['key']}: one entry per row of the {b['label']} table, each with:")
            out += [f"  - {f['key']}: {f['hint']}" for f in b["fields"]]
        else:
            out += [f"- {f['key']}: {f['hint']}" for f in b["fields"]]
    out += ["Follow each field's hint. Copy everything else exactly as printed.",
            "When a hint says what to give for a value that is not on the page, give exactly that.",
            'Leave a value empty ("" or null) only when it is printed but cannot be read. Never guess.',
            "", "Text rows an OCR found on the page, pieces separated by ' | ':"]
    out += [" | ".join(p["text"] for p in r) for r in rows]
    return "\n".join(out)


def ask(img, rows):
    buf = io.BytesIO()
    img.save(buf, "PNG")
    r = SETTINGS["reader"]
    body = {
        "model": r["model"], "temperature": 0, "logprobs": True, "reasoning_effort": r["thinking"],
        "response_format": {"type": "json_schema", "json_schema": {"name": "page", "strict": True, "schema": schema()}},
        "messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()}},
            {"type": "text", "text": question(rows)}]}],
    }
    req = urllib.request.Request(r["url"].rstrip("/") + "/chat/completions", json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=600) as resp:
        choice = json.load(resp)["choices"][0]
    return choice["message"]["content"], (choice.get("logprobs") or {}).get("content")


# ---------- how sure ----------

def spans(s):
    """Parse JSON text; return {path: (start, end)} of every leaf value in it."""
    out, dec, ws = {}, json.JSONDecoder(), re.compile(r"\s*")

    def val(i, path):
        i = ws.match(s, i).end()
        if s[i] in "{[":
            close, n, i = "}" if s[i] == "{" else "]", 0, i + 1
            while True:
                i = ws.match(s, i).end()
                if s[i] == close:
                    return i + 1
                if close == "}":
                    key, i = dec.raw_decode(s, i)
                    i = ws.match(s, i).end() + 1  # the ':'
                else:
                    key, n = n, n + 1
                i = ws.match(s, val(i, path + (key,))).end()
                i += s[i] == ","
        _, j = dec.raw_decode(s, i)
        out[path] = (i, j)
        return j

    val(0, ())
    return out


def own(s, i, j):
    """The characters that make the value: no quotes, and no trailing dot or zeros (31270.00 is 31270)."""
    v = s[i:j]
    if v.startswith('"') and len(v) > 2:
        return i + 1, j - 1
    if re.fullmatch(r"-?\d+\.\d*", v):
        return i, i + len(v.rstrip("0").rstrip("."))
    return i, j


def sure_of(s, tokens, i, j):
    """Chance of the value's own characters: the logprobs of the tokens that touch them, multiplied."""
    start, end, pos, logp = len(s[:i].encode()), len(s[:j].encode()), 0, 0.0
    for t in tokens:
        n = len(bytes(t["bytes"])) if t.get("bytes") else len(t["token"].encode())
        if pos < end and pos + n > start:
            logp += t["logprob"]
        pos += n
    return math.exp(logp)


# ---------- does the OCR agree ----------

def flat(s):
    return re.sub(r"[,\s]", "", str(s)).casefold()


def date_forms(v):
    y, m, d = v.split("-")
    months = {m, m.lstrip("0"), calendar.month_abbr[int(m)].casefold(), calendar.month_name[int(m)].casefold()}
    return {sep.join(order) for D in {d, d.lstrip("0")} for M in months for Y in {y, y[2:]}
            for sep in ("/", "-", ".", "") for order in ((D, M, Y), (Y, M, D), (M, D, Y))}


def hit(x, t):
    if re.fullmatch(r"[\d\W]+", x):  # codes and numbers must not match inside a longer number
        return re.search(rf"(?<!\d){re.escape(x)}(?!\d)", t) is not None
    return x in t


def find(value, kind, rows):
    """The OCR pieces that show this value, or None."""
    if value in ("", None):
        return None
    if kind == "number":
        for r in rows:
            for p in r:
                nums = re.findall(r"\d+(?:\.\d+)?", p["text"].replace(",", "")) + re.findall(r"\d+(?:\.\d+)?", flat(p["text"]))
                if any(abs(float(n) - abs(value)) < 0.005 for n in nums):
                    return [p]
        return None
    targets = date_forms(value) if re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])-\d{2}", value) else {flat(value)}
    best = None
    for r in rows:
        for a in range(len(r)):
            for b in range(a, len(r)):
                if any(hit(x, flat("".join(p["text"] for p in r[a:b + 1]))) for x in targets):
                    if best is None or b + 1 - a < len(best):
                        best = r[a:b + 1]
                    break
    return best


def check(answer, content, tokens, rows, size):
    sp, (w, h), out = spans(content), size, []
    if tokens and sum(len(bytes(t["bytes"])) if t.get("bytes") else len(t["token"].encode()) for t in tokens) != len(content.encode()):
        tokens = None  # logprobs don't line up with the answer text

    def one(path, f, value, where):
        found = find(value, f["type"], where)
        box = None
        if found:
            q = np.concatenate([p["quad"] for p in found])
            box = [round(float(v), 4) for v in (q[:, 0].min() / w, q[:, 1].min() / h, q[:, 0].max() / w, q[:, 1].max() / h)]
        out.append({"key": ".".join(map(str, path)), "value": value, "box": box,
                    "sure": sure_of(content, tokens, *own(content, *sp[path])) if tokens else None,
                    "agrees": None if not SETTINGS["ocr"] else bool(found) or (f["type"] == "number" and value == 0)})

    for b in DOC["blocks"]:
        if not b.get("table"):
            for f in b["fields"]:
                one((f["key"],), f, answer[f["key"]], rows)
            continue
        for n, line in enumerate(answer[b["key"]]):
            # the item's own row: the printed row that shows most of its values
            score = lambda r: sum(bool(find(line[f["key"]], f["type"], [r])) for f in b["fields"])
            row = max(rows, key=score, default=None)
            where = [row] if row and score(row) else []
            for f in b["fields"]:
                one((b["key"], n, f["key"]), f, line[f["key"]], where)
    return out


def read(path):
    img = load_page(path)
    img, pieces = upright(img) if SETTINGS["ocr"] else (img, [])
    rows = rows_of(pieces)
    content, tokens = ask(img, rows)
    answer = json.loads(content)
    return answer, check(answer, content, tokens, rows, img.size), img  # img: upright, so boxes match it


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    s = '{"a": "x", "b": [{"c": 31270.00}, {"c": 0.50}]}'
    sp = spans(s)
    assert s[slice(*own(s, *sp[("b", 0, "c")]))] == "31270" and s[slice(*own(s, *sp[("b", 1, "c")]))] == "0.5"
    assert s[slice(*own(s, *sp[("a",)]))] == "x"
    assert find("2026-11-03", "string", [[{"text": "Date: 03-Nov-2026"}]])
    assert find(31270, "number", [[{"text": "31,270.00"}]]) and not find("12", "string", [[{"text": "4120"}]])
    assert find("2026-26-11", "string", [[{"text": "26/11/2026"}]]) is None  # impossible month: no crash

    _, checks, _ = read(sys.argv[1])
    for c in checks:
        sure = "   n/a" if c["sure"] is None else f"{c['sure'] * 100:6.2f}%"
        print(f"{c['key']:<20} {str(c['value']):<34} {sure}  { {True: 'agrees', False: 'OCR differs', None: 'no OCR'}[c['agrees']] }")
