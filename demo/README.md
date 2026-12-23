# Demo with made-up data

Everything here is invented: 22 sample part numbers (many deliberately one
character apart), one sample order `900001`, and three synthetic label photos.
No company data is included.

## Run it (Windows)

1. Install Python 3.9–3.13.
2. Double-click `setup_demo.cmd` once (downloads PaddleOCR; takes a while).
3. Double-click `start_demo.cmd`, then open http://127.0.0.1:8080
4. First visit: create an admin account (local only).

The first OCR call loads the models (about 10 seconds); later photos take a few seconds each.

## Walkthrough

1. Enter order `900001` → **Open / create order**. Order lines load from `demo_orders.json`
   (stands in for the read-only ERP lookup).
2. Side 1 → **Library / file** → `photos/side1_front.jpg`
3. Side 2 → `photos/side2_right.jpg`
4. Side 3 → `photos/side3_misread_demo.jpg`

Expected: five boxes auto-confirmed. The third photo shows `445512`, a valid part
number that is *not* on the order and is exactly what a dropped repeated digit in
`4445512` looks like. It is not auto-confirmed: it goes to **Needs review** with
`4445512` suggested, and it is not counted until a person confirms it.

To start over: stop the server, run `.venv\Scripts\python.exe reset_demo.py`, start again.
