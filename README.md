# Warehouse Photo OCR

A local warehouse photo-counting prototype that organizes images by sales order, package, and side. Local OCR identifies product labels and part numbers, matches SKU master data, and supports human review before box-level CSV export.

## Features

- Mobile camera, photo library, and desktop file uploads organized across four package sides.
- PaddleOCR recognition, part-number normalization, master-data matching, and confidence filtering.
- Manual pallet-region selection, foreground label detection, and enlarged second-pass OCR.
- Product-label and outer-carton filtering with manual confirmation or exclusion.
- Excel master-data import, per-box CSV export, and SQLite activity auditing.
- Read-only NetSuite order-candidate queries and background synchronization, requiring your own integration setup.
- Human-review exports and YOLO label-detection dataset preparation.

## Demo with sample data

See [demo/README.md](demo/README.md): made-up part numbers, a sample order and synthetic label photos, runnable on any Windows machine. The interface is in English.

## Technology

Python HTTP server, SQLite, PaddleOCR/PaddlePaddle, and HTML/JavaScript. `requirements-ocr.txt` includes OCR, HEIF image support, and barcode decoding dependencies.

## Windows Setup

Install a working Python distribution, then run from the project root:

```powershell
.\setup-ocr.cmd
.\run.cmd
```

Open http://127.0.0.1:8080 . Initial setup downloads dependencies; model caches are not included.

For mobile access on a trusted local network, run `run-lan.cmd` and visit the computer's IP address on port 8080. LAN mode uses HTTP and the login endpoint lacks failed-attempt throttling; do not expose it directly to the internet.

Set `WAREHOUSE_OCR_DATA` to override the runtime data directory and `WAREHOUSE_OCR_HOST` to override the bind address.

## Structure

| Path | Purpose |
| --- | --- |
| `app/server.py`, `app/index.html` | Local service and browser interface |
| `app/ocr_engine.py`, `app/label_detector.py` | OCR and label detection |
| `app/core.py`, `app/master_data.py` | Tasks, counts, and SKU data |
| `app/netsuite_readonly.py` | Read-only order integration |
| `scripts/` | Regression, audit, and dataset tools |
| `tests/` | Automated tests |

Runtime photos, SKU data, databases, and audit records go under `data/` by default and are ignored by Git.

## Tests and Dataset Export

```powershell
python -m unittest discover -s tests -v
.venv\Scripts\python.exe scripts\export_training_data.py export
.venv\Scripts\python.exe scripts\export_training_data.py build
```

Dataset creation requires collected photos and human-reviewed candidates. The full test suite was not rerun during publication preparation. No real training data or model-quality measurements are supplied.

## Sanitized Release

Original photos, user databases, sessions, audit records, SKU master data, recognition results, and model caches are excluded. Account identifiers and local paths are placeholders. Configure the NetSuite environment before using integration features. Some source planning documents describe earlier development stages; consult current code for implemented behavior. See [SANITIZATION.md](SANITIZATION.md).

No license file is included; confirm authorization before reuse or redistribution.
