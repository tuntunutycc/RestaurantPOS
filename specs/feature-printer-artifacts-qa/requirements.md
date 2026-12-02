# Requirements: Printing pipeline QA (Phase 3)

Goal: prove the whole print path works with **no physical printer**: station routing, ESC/POS bytes, Burmese raster rendering, and offline behaviour. Suite: `tests/test_03_printer_artifacts.py`.

## Rules for the suite
- **FR-P3-1 Isolation:** every test uses its own `tmp_path` SQLite file; a module guard fails the run if a repo `*.db` changes.
- **FR-P3-2 Mock only the last hop:** `socket.create_connection` (LAN / port 9100) and `win32print` are replaced by recorders. Routers, slip/receipt builders, the Myanmar shaper, Pillow rasteriser and ESC/POS generators run for real. The recorders keep the exact bytes each printer would have received.
- **FR-P3-3 Artifacts:** PNGs are decoded back from the raster bytes sent to the mock printer (what the thermal head would draw), saved with a `.txt` of the ticket text in `test_artifacts/receipt_previews/`: `01_dine_in_receipt`, `02_split_bill_receipt`, `03_kitchen_ticket` (+ `_58mm`), `04_burmese_long_name_stress` (+ `04b_..._kitchen_ticket`).

## Behaviour that is asserted
- **FR-P3-4 Routing:** food → only the kitchen printer, drinks → only the bar printer (falls back to the kitchen printer when no active bar printer exists), payment receipt → only the counter printer. Kitchen slips never contain prices.
- **FR-P3-5 Delta only:** an add-on round (dine-in = new order on the same table; takeaway = `order_id` append) prints only its own lines; cancelling a line prints nothing; a retry of a failed slip skips lines cancelled meanwhile; slips of a cancelled order are never re-sent. *(There is no separate "void ticket" in the product; this is by design and pinned.)*
- **FR-P3-6 Valid bytes:** every payload starts with `ESC @`, ends with a `GS V` cut, text payloads are strict UTF-8 (Burmese intact), raster payloads decode to an image of the paper width (384 px = 58 mm, 576 px = 80 mm).
- **FR-P3-7 No clipping:** a ticket line wider than the paper is wrapped (never cut at the right edge); a Burmese syllable is never split (no cut before a combining mark / asat / virama, none after a virama); wrapped text loses no character.
- **FR-P3-8 Offline printers:** `ConnectionRefusedError`, `socket.timeout`, `OSError(no route)` and `win32print` `OpenPrinter` / `StartDocPrinter` / `WritePrinter` errors never cause a 500. Submit and checkout return `200`, the order / payment persists, the response carries a `warning`, the slip is recorded `failed` with an `error_message`, and `retry-print` delivers it once the printer is back. `POST /api/printers/{id}/test-print` answers `502` with `{message, hint, error}`.
- **FR-P3-9 Non-blocking:** while a printer connect blocks (simulated 0.4-0.6 s) or a tall Burmese receipt is rasterised, the event loop is never stalled for more than 250 ms. Every LAN connection has a finite timeout.

## Out of scope / known characteristics (not changed)
- No service-charge concept exists in the product (receipt has Subtotal / Discount / Tax / Grand Total).
- Receipt money is printed as `1250000.00` (no thousands separators) — unchanged; a format change needs its own spec.
- Text render mode relies on the printer's own line wrapping and Myanmar support (image mode is the supported Burmese path).
