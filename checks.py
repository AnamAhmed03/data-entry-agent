"""The rules Maryam uses on a read page. Plain Python, no AI.

Each problem: level (stop / check / unsure), key (the box), say (what to look at), suggest (the right value, when we know it).
"""
import csv, re, sys, tomllib
from datetime import date
from pathlib import Path

HERE = Path(__file__).parent
SETTINGS = tomllib.loads((HERE / "settings.toml").read_text(encoding="utf-8-sig"))
CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
TAXES = ("cgst", "sgst", "igst")


def gstin_ok(g):
    """15 characters, and the 15th is the check digit of the first 14."""
    g = str(g or "").upper()
    if len(g) != 15 or any(c not in CHARS for c in g):
        return False
    total = 0
    for i, c in enumerate(g[:14]):
        p = CHARS.index(c) * (2 if i % 2 else 1)
        total += p // 36 + p % 36
    return g[14] == CHARS[(36 - total % 36) % 36]


def same(a, b):
    return " ".join(str(a or "").split()).casefold() == " ".join(str(b or "").split()).casefold()


def load(name):
    path = HERE / name
    if not path.exists():
        return []
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def rs(x):
    return f"₹{x:,.2f}"


def empty(v):
    return v is None or (isinstance(v, str) and not v.strip())


def norm_path(p):
    return str(p or "").replace("\\", "/").strip()


def parse_iso_date(v):
    s = str(v or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def run(answer, reads, vendors=None, entries=None, ignore_file=None, today=None):
    vendors = load("vendors.csv") if vendors is None else vendors
    entries = load("entries.csv") if entries is None else entries
    today = date.today() if today is None else today
    skip = norm_path(ignore_file) if ignore_file else None
    a, out = answer, []

    def add(level, key, say, suggest=None):
        out.append({"level": level, "key": key, "say": say, "suggest": suggest})

    # ---- stop: it can't be entered like this
    for k, label in (("vendor", "vendor"), ("invoice_no", "invoice number"), ("invoice_date", "date"), ("total", "total")):
        if empty(a.get(k)):
            add("stop", k, f"The {label} is empty. Read it off the page.")
    inv_date = None
    if not empty(a.get("invoice_date")):
        inv_date = parse_iso_date(a.get("invoice_date"))
        if inv_date is None:
            add("stop", "invoice_date", "Use a valid date in YYYY-MM-DD format.")
        elif inv_date > today:
            add("check", "invoice_date", "This invoice date is in the future. Check the page.")
    if any(
        (skip is None or norm_path(e.get("file")) != skip)
        and same(e.get("vendor"), a.get("vendor"))
        and same(e.get("invoice_no"), a.get("invoice_no"))
        for e in entries
    ):
        add("stop", "invoice_no", f"Already entered: {a['vendor']} invoice {a['invoice_no']} is in the entries.")

    # ---- check: a person must look
    by_name = next((v for v in vendors if same(v["name"], a.get("vendor"))), None)
    by_gstin = next((v for v in vendors if same(v["gstin"], a.get("vendor_gstin"))), None)
    if not empty(a.get("vendor")) and not by_name:
        add("check", "vendor", "This vendor is not in our vendor list. Check the name, or add them as a new vendor.",
            by_gstin["name"] if by_gstin else None)
    g = a.get("vendor_gstin")
    if by_name and not same(g, by_name["gstin"]):
        add("check", "vendor_gstin", f"This is not the GSTIN we have for {by_name['name']}.", by_name["gstin"])
    elif not gstin_ok(g):
        add("check", "vendor_gstin", "The vendor's GSTIN is not valid: a character is wrong or missing.")
    if not same(a.get("buyer_gstin"), SETTINGS["our_gstin"]):
        add("check", "buyer_gstin", "The bill-to GSTIN is not ours. Check the bill is really for us.")

    lines = a.get("lines") or []
    numbers = [(k, a.get(k)) for k in ("taxable_value", *TAXES, "total")]
    numbers += [(f"lines.{n}.{k}", line.get(k)) for n, line in enumerate(lines) for k in ("qty", "rate", "gst_pct", "amount")]
    for k, v in numbers:
        if v is None and k != "total":  # an empty total is already a stop
            add("check", k, "This number is empty. Read it off the page.")
        elif v is not None and v < 0:
            add("stop", k, "This number cannot be negative.")

    def off(x, y):
        return x is not None and y is not None and abs(x - y) > 1  # 1 rupee for rounding

    for n, line in enumerate(lines):
        if line.get("qty") is not None and line.get("rate") is not None and off(line["qty"] * line["rate"], line.get("amount")):
            add("check", f"lines.{n}.amount", f"Qty × rate is {rs(line['qty'] * line['rate'])}, but the amount says {rs(line['amount'])}.")
    amounts = [l.get("amount") for l in lines]
    if lines and None not in amounts and off(sum(amounts), a.get("taxable_value")):
        add("check", "taxable_value", f"The items add up to {rs(sum(amounts))}, but the taxable value says {rs(a['taxable_value'])}.")
    tax_vals = [a.get(k) for k in TAXES]
    tax = None if None in tax_vals else sum(tax_vals)
    tax_key = next((k for k in TAXES if a.get(k)), "igst")
    if lines and tax is not None and all(l.get("amount") is not None and l.get("gst_pct") is not None for l in lines):
        due = sum(l["amount"] * l["gst_pct"] / 100 for l in lines)
        if off(due, tax):
            add("check", tax_key, f"GST on the items comes to {rs(due)}, but the tax charged is {rs(tax)}.")
    tv = a.get("taxable_value")
    if tv is not None and tax is not None and off(tv + tax, a.get("total")):
        add("check", "total", f"Taxable value plus tax is {rs(tv + tax)}, but the total says {rs(a['total'])}.")

    if a.get("cgst") is not None and a.get("sgst") is not None and off(a["cgst"], a["sgst"]):
        add("check", "sgst", f"CGST is {rs(a['cgst'])}, but SGST is {rs(a['sgst'])}. They should match.")

    if gstin_ok(g) and gstin_ok(a.get("buyer_gstin")) and tax is not None:
        if g[:2] == a["buyer_gstin"][:2] and a["igst"]:
            add("check", "igst", "Vendor and buyer are in the same state, so the tax should be CGST and SGST, not IGST.")
        elif g[:2] != a["buyer_gstin"][:2] and (a["cgst"] or a["sgst"]):
            add("check", "cgst", "Vendor and buyer are in different states, so the tax should be IGST only, not CGST and SGST.")

    # ---- unsure: no rule broke, but the reader may be wrong
    flagged = {p["key"] for p in out}
    if by_name and same(g, by_name["gstin"]):
        flagged |= {"vendor", "vendor_gstin"}
    for r in reads:
        if r["key"] in flagged:
            continue
        if r["sure"] is not None and r["sure"] < SETTINGS["sure_above"]:
            add("unsure", r["key"], f"The reader was only {r['sure']:.0%} sure of this. Compare it with the page.")
        elif r["agrees"] is False:
            add("unsure", r["key"], "The OCR read this differently. Compare it with the page.")
    return out


def selftest():
    sharma = "29ABCPS4821K1ZB"
    ref_today = date(2026, 11, 15)
    good = {"vendor": "Sharma Traders", "vendor_gstin": sharma, "invoice_no": "ST-1", "invoice_date": "2026-11-01",
            "buyer": "Eat Good Foods Pvt Ltd", "buyer_gstin": SETTINGS["our_gstin"],
            "lines": [{"description": "Rice", "hsn": "1006", "qty": 10, "rate": 100, "gst_pct": 5, "amount": 1000},
                      {"description": "Oil", "hsn": "1512", "qty": 3, "rate": 33.33, "gst_pct": 5, "amount": 100}],
            "taxable_value": 1100, "cgst": 27.5, "sgst": 27.5, "igst": 0, "total": 1155}
    reads = [{"key": k, "sure": 1.0, "agrees": True} for k in ("vendor", "vendor_gstin", "total", "invoice_no")]
    keys = lambda a, r=reads, e=(), ignore=None: {(p["level"], p["key"]) for p in run(a, r, entries=list(e), ignore_file=ignore, today=ref_today)}

    assert keys(good) == set(), keys(good)  # 3 × 33.33 = 99.99 is within a rupee
    assert keys({**good, "total": None}) == {("stop", "total")}
    assert keys({**good, "invoice_date": "01-11-2026"}) == {("stop", "invoice_date")}
    assert keys({**good, "invoice_date": "2026-02-30"}) == {("stop", "invoice_date")}
    assert keys({**good, "invoice_date": "2026-12-01"}) == {("check", "invoice_date")}
    assert ("stop", "total") in keys({**good, "total": -10})
    assert ("stop", "lines.0.qty") in keys({**good, "lines": [{**good["lines"][0], "qty": -2}, good["lines"][1]]})
    assert ("stop", "invoice_no") in keys(good, e=[{"vendor": "sharma traders", "invoice_no": "ST-1", "file": "invoices/a.png"}])
    assert ("stop", "invoice_no") not in keys(good, e=[{"vendor": "sharma traders", "invoice_no": "ST-1", "file": "invoices/a.png"}], ignore="invoices/a.png")
    bad = run({**good, "vendor_gstin": sharma[:14] + "A"}, reads, today=ref_today)
    assert [(p["key"], p["suggest"]) for p in bad] == [("vendor_gstin", sharma)]
    assert keys({**good, "vendor": "Sharma Trader"}) == {("check", "vendor")}
    assert run({**good, "vendor": "New Co", "vendor_gstin": "29AAKFR7710M1ZL"}, reads, today=ref_today)[0]["suggest"] == "Rao Packaging Co"
    assert keys({**good, "vendor": "New Co", "vendor_gstin": "29AAKFR7710M1ZX"}) >= {("check", "vendor"), ("check", "vendor_gstin")}
    assert keys({**good, "buyer_gstin": "27AAGFK3390L1ZY"}) >= {("check", "buyer_gstin")}
    assert [p["suggest"] for p in run({**good, "buyer_gstin": "27AAGFK3390L1ZY"}, reads, today=ref_today)] == [None, None]
    two = {**good, "lines": [{**good["lines"][0], "amount": 1100}, good["lines"][1]]}
    assert keys(two) >= {("check", "lines.0.amount"), ("check", "taxable_value")}
    assert keys({**good, "cgst": 20}) == {("check", "cgst"), ("check", "sgst"), ("check", "total")}
    assert keys({**good, "cgst": 20, "sgst": 35}) == {("check", "sgst")}
    assert keys({**good, "cgst": 0, "sgst": 0, "igst": 55}) == {("check", "igst")}  # same state, IGST charged
    assert keys({**good, "lines": [{**good["lines"][0], "rate": None}, good["lines"][1]]}) == {("check", "lines.0.rate")}
    low = reads + [{"key": "invoice_date", "sure": 0.5, "agrees": True}, {"key": "lines.0.hsn", "sure": 1.0, "agrees": False}]
    assert keys(good, low) == {("unsure", "invoice_date"), ("unsure", "lines.0.hsn")}
    vend_low = [{"key": "vendor", "sure": 0.5, "agrees": False}, {"key": "total", "sure": 0.5, "agrees": True}]
    assert keys(good, vend_low) == {("unsure", "total")}  # vendor matches the list, so it is left out
    assert keys({**good, "total": 999}, vend_low) == {("check", "total")}  # already flagged by a rule


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    selftest()
    print("rule tests passed")
    if len(sys.argv) > 1:
        import reader
        for path in sys.argv[1:]:
            answer, reads, _ = reader.read(path)
            problems = run(answer, reads)
            print(f"\n{Path(path).name}: {len(problems)} flagged")
            for p in problems:
                tip = f"  -> {p['suggest']}" if p["suggest"] else ""
                print(f"  {p['level'].upper():<7}{p['key']:<20}{p['say']}{tip}")
