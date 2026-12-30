# Invoice Reader: Maryam's Review Desk

A local invoice review app for a small accounts desk. RapidOCR finds text on each invoice page, a local Ollama vision model extracts the fields, plain-Python rules decide what needs a human look, and a browser form lets the reviewer correct and approve each page. Approved pages are written to local `entries.csv` only.

![Invoice review screen](screenshot.png)

All people, companies, GSTINs and invoices in this repo are made up for practice. Every sample page is stamped SAMPLE.

## Quick start

```powershell
uv sync
ollama pull qwen3-vl:2b-instruct
uv run checks.py
uv run app.py
```

Then open `http://localhost:8000`.

## What it does

- Reads a whole folder of invoice images and PDFs, one page at a time, with one page of lookahead.
- Watches the folder for new invoices dropped in while the app is running, and lets the reviewer add files from the **Add invoices** button.
- Shows each page next to an editable form and highlights where each value came from on the page.
- Runs deterministic checks for missing values, duplicate invoices, vendor GSTINs, arithmetic, tax split and low-confidence reads.
- Lets the reviewer fix a value, add or remove line-item rows, add new vendors to `vendors.csv`, accept a warning, approve the page, or set a page aside.
- Lets the reviewer click any sidebar row, including `entered` rows to edit and save changes or undo the entry.
- Appends every approved page to `entries.csv` with all field values and a JSON record of any edits.
- Exports approved `entries.csv` rows to a one-click Zoho Books bill-import CSV (`zoho_bills.csv`), flattened to one row per line item.
- Keeps invoice images and extracted data on this machine.

## How it works

1. **Read**: `reader.py` runs RapidOCR over the page, sends the image and OCR text to the local Ollama model, and records each value with a confidence score and source box.
2. **Check**: `checks.py` applies plain-Python rules and returns problems at three levels: `stop`, `check` and `unsure`.
3. **Review**: `app.py` serves the local UI. The reviewer sees only the flagged boxes, accepts or fixes them, and approves.

### Page states

| State | Meaning |
|---|---|
| `waiting` | Not read yet |
| `reading` | The local worker is reading it now |
| `N to check` | Read, with N boxes to look at |
| `ready` | Read with no warnings |
| `entered` | Approved and saved to `entries.csv`; click its sidebar row to edit or undo |
| `set aside` | Skipped; click its sidebar row to reopen |
| `could not read` | The reader failed; the page can be set aside |

## Requirements

- Windows (the pinned `onnxruntime`, `numpy` and `opencv` wheels are for Windows; the Python code itself is portable)
- Python 3.12 or newer (tested on 3.14)
- Ollama running locally, with a vision model that supports image input, JSON-schema output and logprobs
- About 8 GB RAM is enough with `qwen3-vl:2b-instruct`; the model uses about 1.7 GB when loaded

Pull the model once:

```powershell
ollama pull qwen3-vl:2b-instruct
ollama ps
```

Use the `-instruct` tag, not the plain thinking tag. The thinking model can spend its token budget on reasoning and return empty JSON content.

## Setup

From the project folder, with [uv](https://docs.astral.sh/uv/) (recommended — uses `pyproject.toml`):

```powershell
uv sync
```

This creates `.venv` and installs all dependencies without trying to install the app itself as a package (`[tool.uv] package = false`).

If you prefer standard `venv` + `pip` instead of `uv`:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## Run the app

```powershell
uv run app.py
```

Open `http://localhost:8000` in a browser. The app reads the folder set in `settings.toml` -> `folder` (default `invoices`). Keep Ollama running. The first page can take a minute or two while the model loads; later pages are quicker. New image or PDF files dropped into that folder appear in the sidebar automatically after a short stability check.

### Using the review screen

- The left sidebar lists every page and its state. The bar shows how many pages are done.
- **Add invoices** copies files into the watched folder (the same place as a manual drop) and adds them to the list. Duplicate names get a numbered suffix instead of overwriting. Hidden files and `.tmp`, `.part`, `.crdownload` files are ignored.
- **Export Zoho CSV** appears in both the dark top bar and the left sidebar directly below **Add invoices**. Both stay visible and disabled as `Export Zoho CSV (0)` until at least one invoice is approved, then turn green with the approved count (for example, `Export Zoho CSV (3)`). Clicking either downloads `zoho_bills.csv` from `/export-zoho`, converting approved rows in `entries.csv` into Zoho Books bill-import format (one row per line item).
- Click any row in the sidebar to open it. For an `entered` invoice, you can edit fields and click **Save changes** or click **Undo entry** to remove it from `entries.csv` and return it to review.
- The middle pane shows the page image. The box on the page follows the field you are editing.
- The right pane contains the form. Confidence percentages sit inside each box; flagged boxes are amber or red.
- Use **+ Add item** in the line-items header to add a row, and **×** at the end of a row to remove it.
- **Enter** in a field re-checks the form, accepts non-STOP warnings and moves to the next box. At the end it moves focus to **Approve**; Enter again approves.
- A **`Use ...`** button appears when a rule knows the right value, such as the vendor GSTIN from `vendors.csv`.
- An **`Add vendor`** button appears on unknown-vendor warnings to save the vendor name and valid 15-character GSTIN straight to `vendors.csv` and re-check open pages.
- **STOP** means the page cannot be approved as-is. Enter on a STOP box focuses **Set aside**; Enter on that button skips the page and moves on.
- **Set aside** is available on every readable or failed page. Click a set-aside row in the sidebar to reopen it; set-aside choices are saved in local `set_aside.json` across restarts.
- After approval, the page becomes `entered` and the next page opens automatically.

## Configuration

`settings.toml` holds the local settings:

| Key | Purpose |
|---|---|
| `reader.url` | Local Ollama OpenAI-compatible endpoint |
| `reader.model` | Vision model name |
| `reader.thinking` | Reasoning setting for the model |
| `folder` | Folder to read, relative to the project |
| `ocr` | Run RapidOCR before asking the model |
| `sure_above` | Confidence threshold below which the reader warns |
| `our_gstin` | Buyer GSTIN used by the tax rules (made up sample value) |

Form fields and layout are defined in `document.json`. Known vendors and GSTINs live in `vendors.csv`.

## Check levels

| Level | Meaning | Examples |
|---|---|---|
| `stop` | Cannot be entered | Empty vendor, invoice number, date or total; invalid date format (must be `YYYY-MM-DD`); negative numbers; same vendor and invoice number already in `entries.csv` |
| `check` | A person must look | Future invoice date; vendor not in the vendor list; wrong or invalid GSTIN; buyer GSTIN not ours; empty number; line or tax arithmetic mismatch; CGST not equal to SGST; wrong CGST/SGST vs IGST split |
| `unsure` | No rule broke, but the reader may be wrong | Confidence below `sure_above`; OCR disagrees with the model |

Approved rows append to `entries.csv` with `time`, `file`, every leaf field as its own column, and a `changed` JSON object showing edits from the original read.

## Zoho Books CSV export

Clicking **Export Zoho CSV** (or visiting `http://localhost:8000/export-zoho`) builds `zoho_bills.csv` directly from local `entries.csv` with no API keys or internet access.

Multi-item bills stored as dynamic `lines.0.*`, `lines.1.*` columns in `entries.csv` are flattened into one row per line item, repeating the bill-level fields on each row. Invoices with no line items still export as a single row.

Exported columns: `Bill Date`, `Bill Number`, `Vendor Name`, `Vendor GSTIN`, `Bill Status` (always `Open`), `Item Name`, `HSN/SAC`, `Quantity`, `Rate`, `Tax Percentage`, `Item Total`, `SubTotal`, `CGST`, `SGST`, `IGST`, `Total`, `Source File`.

## Standalone commands

```powershell
# rule selftest only (no model)
uv run checks.py

# rules + reader on selected pages
uv run checks.py invoices\inv_09.png invoices\inv_12.png

# read one page and show the extracted fields
uv run reader.py invoices\inv_03.png
```

## Project layout

| Path | Purpose |
|---|---|
| `app.py` | Local HTTP server, background reader worker, folder watcher, upload handler, vendor writer, edit/undo entries, Zoho Books CSV export (`/export-zoho`) |
| `review.html` | Review UI: refined desktop-style layout with queue filters (`All`/`Pending`/`Done`), PDF/IMG tags, zoom toolbar, `?` shortcuts popover, pinned action footer, editable line items, Add vendor, Export Zoho CSV, and Set aside |
| `reader.py` | RapidOCR + Ollama extraction with confidence and source boxes |
| `checks.py` | Plain-Python rules and `selftest()` |
| `document.json` | Form schema and layout |
| `settings.toml` | Model, folder, GSTIN and confidence settings |
| `pyproject.toml` | Project metadata, Python dependencies, and `uv` config (`[tool.uv] package = false`) |
| `vendors.csv` | Known vendors and GSTINs |
| `invoices/` | Five sample invoices |
| `more-invoices/` | Fifteen extra samples, including PDFs and a phone photo |
| `company_brief.md` | The practice scenario |
| `screenshot.png` | Screenshot of the review screen |
| `requirements.txt` | Python dependencies |
| `notes.md` | Local build log; ignored by git |
| `entries.csv` | Local approved rows; ignored by git |
| `set_aside.json` | Local skipped-page list; ignored by git |

## Data, privacy and current limits

- The server binds to `127.0.0.1:8000` and checks `Host`, `Origin`, `Referer` and `Sec-Fetch-Site`. It is not reachable from other machines.
- Invoice images are read locally by RapidOCR and sent only to the local Ollama endpoint on this machine.
- `entries.csv` is created on the first approval. A missing or empty file is treated as no entries yet.
- `entries.csv`, `set_aside.json` and `notes.md` are ignored by git and stay local.
- Zoho Books CSV export runs locally in memory from `entries.csv` and makes no external API calls.
- Set-aside choices are persisted in `set_aside.json`; click a set-aside row in the sidebar to bring that invoice back into the review queue.
- Files added through the browser are saved into the configured folder on this machine; uploads are capped at 50 MB per file and must be a supported image or PDF type.
- The folder watcher waits for a new file's size to stop changing before adding it, so a file that is still being copied or written is not read too early.
- The settings contain only local URLs and made-up sample values. Do not commit real credentials or real invoice data.

## Troubleshooting

- **Model returns empty or invalid JSON**: confirm the model tag is `qwen3-vl:2b-instruct`, not the thinking variant.
- **Python package install fails on `numpy`**: use `uv sync` (or Python 3.12+ in `.venv`).
- **First page takes a long time**: Ollama is loading the model. Check `ollama ps` and keep Ollama running.
- **Port 8000 is in use**: stop the process listening on port 8000, then start `app.py` again.
- **Page stays waiting or reading**: check that the Ollama service is up and reachable at the URL in `settings.toml`.
