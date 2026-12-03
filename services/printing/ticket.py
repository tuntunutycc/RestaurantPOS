"""Kitchen ticket text and ESC/POS payload builders."""

from __future__ import annotations

from PIL import Image

# A ticket line starting with this marker is a banner. It is printed large and
# inverted (image mode, ESC/POS text) or as a framed block (plain text files),
# so it cannot be overlooked. Used for "COPY n / N" on kitchen slip copies.
BANNER_PREFIX = "@@BANNER@@ "
# One receipt line (Grand Total). Image mode draws it bold and 2pt larger.
# Text mode uses ESC/POS bold only — not double width/height, which overflows
# 58mm paper and pulls the last line into the cutter.
EMPHASIS_PREFIX = "@@EMPH@@ "
TICKET_TEXT_WIDTH = 33


def banner_line(text: str) -> str:
    return f"{BANNER_PREFIX}{text.strip()}"


def is_banner_line(line: str) -> bool:
    return line.startswith(BANNER_PREFIX)


def banner_text(line: str) -> str:
    return line[len(BANNER_PREFIX):].strip()


def emphasis_line(text: str) -> str:
    return f"{EMPHASIS_PREFIX}{text}"


def is_emphasis_line(line: str) -> bool:
    return line.startswith(EMPHASIS_PREFIX)


def emphasis_text(line: str) -> str:
    return line[len(EMPHASIS_PREFIX):]


def copy_banner_text(copy_number: int, copy_total: int) -> str:
    return f"COPY {copy_number} / {copy_total}"


def plain_ticket_text(text: str) -> str:
    """Ticket text for plain files: banners become a framed block; emphasis markers are dropped."""
    if BANNER_PREFIX not in text and EMPHASIS_PREFIX not in text:
        return text
    edge = "#" * TICKET_TEXT_WIDTH
    out: list[str] = []
    for line in text.split("\n"):
        if is_banner_line(line):
            out.extend([edge, f"###{banner_text(line).center(TICKET_TEXT_WIDTH - 6)}###", edge])
        elif is_emphasis_line(line):
            out.append(emphasis_text(line))
        else:
            out.append(line)
    return "\n".join(out)


def _modifier_ticket_lines(selected_modifiers) -> list[str]:
    """Pattern A: list each topping under the parent item."""
    lines: list[str] = []
    for raw in selected_modifiers or []:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or "").strip()
        if not name:
            continue
        try:
            qty = int(raw.get("quantity") or 1)
        except (TypeError, ValueError):
            qty = 1
        if qty < 1:
            qty = 1
        if qty == 1:
            lines.append(f"   + {name}")
        else:
            lines.append(f"   + {name} x{qty}")
    return lines


def _ticket_header_lines(
    *,
    route: str,
    table_number: str | int | None,
    order_id: int,
    created_at: str,
    order_type: str = "dine_in",
    customer_name: str | None = None,
    waiter_name: str | None = None,
    title: str = "=== KITCHEN TICKET ===",
) -> list[str]:
    normalized_order_type = (order_type or "dine_in").strip().lower()
    customer = (customer_name or "").strip() or "Walk-in"
    waiter = (waiter_name or "").strip() or "Unknown"

    if normalized_order_type == "takeaway":
        header_block = (
            "=================================\n"
            "  [ *** TAKEAWAY / ပါဆယ် *** ]\n"
            f"  Takeaway #{order_id}\n"
            f"  Customer: {customer}\n"
            "================================="
        )
    else:
        header_block = f"Table: {table_number or ''}"

    return [
        title,
        f"Route: {route}",
        header_block,
        f"Order: #{order_id}",
        f"Waiter: {waiter}",
        f"Time: {created_at}",
        "---------------------------------",
    ]


def _item_body_lines(
    *,
    item_name: str,
    quantity: int,
    note: str | None = None,
    selected_modifiers=None,
    is_takeaway: bool = False,
    line_no: int | None = None,
) -> list[str]:
    note_value = (note or "").strip()
    name = f"{item_name} (ပါဆယ်)" if is_takeaway else item_name
    prefix = f"#{int(line_no)} " if line_no is not None else ""
    lines = [f"{prefix}{quantity}x {name}"]
    lines.extend(_modifier_ticket_lines(selected_modifiers))
    if note_value:
        lines.append(f"   *** Note: {note_value} ***")
    return lines


def build_ticket_text(
    *,
    route: str,
    item_name: str,
    quantity: int,
    note: str | None,
    table_number: str | int | None,
    order_id: int,
    created_at: str,
    order_type: str = "dine_in",
    customer_name: str | None = None,
    waiter_name: str | None = None,
    selected_modifiers=None,
    is_takeaway: bool = False,
) -> str:
    """Single-item kitchen ticket (kept for compatibility / unit tests)."""
    lines = _ticket_header_lines(
        route=route,
        table_number=table_number,
        order_id=order_id,
        created_at=created_at,
        order_type=order_type,
        customer_name=customer_name,
        waiter_name=waiter_name,
        title="=== KITCHEN ITEM TICKET ===",
    )
    lines.extend(
        _item_body_lines(
            item_name=item_name,
            quantity=quantity,
            note=note,
            selected_modifiers=selected_modifiers,
            is_takeaway=is_takeaway,
        )
    )
    lines.extend(
        ["---------------------------------", "", "", "[ --- CUT TICKET --- ]", ""]
    )
    return "\n".join(lines)


def build_batch_ticket_text(
    *,
    route: str,
    items: list[dict],
    table_number: str | int | None,
    order_id: int,
    created_at: str,
    order_type: str = "dine_in",
    customer_name: str | None = None,
    waiter_name: str | None = None,
    batch_number: int | None = None,
    copy_number: int | None = None,
    copy_total: int | None = None,
) -> str:
    """One combined kitchen slip for a submit batch (no prices).

    ``items`` entries: item_name, quantity, note?, selected_modifiers?, is_takeaway?
    With ``copy_total`` > 1 the slip starts with a ``COPY n / N`` banner.
    """
    lines = _ticket_header_lines(
        route=route,
        table_number=table_number,
        order_id=order_id,
        created_at=created_at,
        order_type=order_type,
        customer_name=customer_name,
        waiter_name=waiter_name,
        title="=== KITCHEN TICKET ===",
    )
    if batch_number is not None:
        # Insert after Time line (Waiter is before Time; separator follows Time).
        try:
            time_idx = next(i for i, line in enumerate(lines) if line.startswith("Time:"))
            lines.insert(time_idx + 1, f"Batch: #{batch_number}")
        except StopIteration:
            lines.append(f"Batch: #{batch_number}")
    if copy_number and copy_total and int(copy_total) > 1:
        lines.insert(0, banner_line(copy_banner_text(int(copy_number), int(copy_total))))

    body_items = list(items or [])
    if not body_items:
        lines.append("(no items)")
    else:
        total_qty = 0
        for raw in body_items:
            try:
                q = int(raw.get("quantity") or 1)
            except (TypeError, ValueError):
                q = 1
            if q < 1:
                q = 1
            total_qty += q
        lines.append(f"Items: {total_qty}  (lines: {len(body_items)})")
        lines.append("---------------------------------")
        for index, raw in enumerate(body_items, start=1):
            if index > 1:
                lines.append("---------------------------------")
            try:
                qty = int(raw.get("quantity") or 1)
            except (TypeError, ValueError):
                qty = 1
            if qty < 1:
                qty = 1
            lines.extend(
                _item_body_lines(
                    item_name=str(raw.get("item_name") or ""),
                    quantity=qty,
                    note=raw.get("note"),
                    selected_modifiers=raw.get("selected_modifiers") or [],
                    is_takeaway=bool(raw.get("is_takeaway")),
                    line_no=index,
                )
            )

    lines.extend(
        ["---------------------------------", "", "", "[ --- CUT TICKET --- ]", ""]
    )
    return "\n".join(lines)


_ESC_ALIGN_CENTER = b"\x1b\x61\x01"
_ESC_ALIGN_LEFT = b"\x1b\x61\x00"
_GS_SIZE_DOUBLE = b"\x1d\x21\x11"  # double width + double height
_GS_SIZE_NORMAL = b"\x1d\x21\x00"
_GS_REVERSE_ON = b"\x1d\x42\x01"  # white on black
_GS_REVERSE_OFF = b"\x1d\x42\x00"


_ESC_BOLD_ON = b"\x1b\x45\x01"
_ESC_BOLD_OFF = b"\x1b\x45\x00"


def _escpos_text_with_banners(text: str) -> bytes:
    """Text body: banners are centred and double-size; emphasis lines are bold only."""
    body = bytearray()
    lines = text.split("\n")
    for index, line in enumerate(lines):
        if is_banner_line(line):
            body.extend(_ESC_ALIGN_CENTER + _GS_SIZE_DOUBLE + _GS_REVERSE_ON)
            body.extend(f" {banner_text(line)} ".encode("utf-8"))
            body.extend(_GS_REVERSE_OFF + _GS_SIZE_NORMAL)
            body.extend(b"\n" + _ESC_ALIGN_LEFT)
            continue
        if is_emphasis_line(line):
            body.extend(_ESC_BOLD_ON)
            body.extend(emphasis_text(line).encode("utf-8"))
            body.extend(_ESC_BOLD_OFF)
        else:
            body.extend(line.encode("utf-8"))
        if index < len(lines) - 1:
            body.extend(b"\n")
    return bytes(body)


# Print head sits below the cutter on most 58/80mm POS printers. Two LFs leave
# the last glyphs under the blade (~½ character cut off). ESC d n advances
# paper reliably before GS V; raster path also pads the bitmap.
CUT_FEED_LINES = 6
# ~3–4 body lines at the compact ~22px image density (kitchen + cashier).
CUT_MARGIN_PX = 96


def _append_feed_and_cut(payload: bytearray) -> None:
    """Feed past the cutter, then full-cut (GS V 0)."""
    n = max(0, min(int(CUT_FEED_LINES), 255))
    payload.extend(bytes([0x1B, 0x64, n]))  # ESC d n
    payload.extend(b"\x1d\x56\x00")  # GS V 0 full cut


def build_escpos_text_payload(text: str) -> bytes:
    """Minimal ESC/POS payload: initialize, UTF-8 text, feed, full cut."""
    payload = bytearray()
    payload.extend(b"\x1b\x40")  # ESC @ initialize
    if BANNER_PREFIX in text or EMPHASIS_PREFIX in text:
        payload.extend(_escpos_text_with_banners(text))
    else:
        payload.extend(text.encode("utf-8"))
    _append_feed_and_cut(payload)
    return bytes(payload)


def build_escpos_payload(text: str) -> bytes:
    """Backward-compatible alias for text payloads."""
    return build_escpos_text_payload(text)


# Tall cashier receipts share this path with kitchen slips. Many thermal printers
# draw faster (and start sooner) when GS v 0 is sent in short horizontal bands
# instead of one huge raster block.
RASTER_BAND_HEIGHT_PX = 256


_INVERT_BYTE = bytes(255 - i for i in range(256))


def _raster_band_bytes(bw: Image.Image) -> bytes:
    """One GS v 0 band (normal density) from a 1-bit image strip."""
    width, height = bw.size
    width_bytes = (width + 7) // 8
    x_l = width_bytes % 256
    x_h = width_bytes // 256
    y_l = height % 256
    y_h = height // 256

    # Pillow packs a "1" image MSB-first with rows padded to whole bytes, which is
    # exactly the GS v 0 layout, but its set bit is white; ESC/POS wants set = ink.
    # (The former per-pixel Python loop took ~0.5 s for a tall receipt and froze the
    # event loop; this is the same bytes, produced in C.)
    bw = bw.convert("1")
    raster = bytearray(bw.tobytes().translate(_INVERT_BYTE))
    pad_bits = width_bytes * 8 - width
    if pad_bits:
        # Pillow pads rows with 0 bits; inverting made them ink. Keep padding white.
        keep = (0xFF << pad_bits) & 0xFF
        raster[width_bytes - 1 :: width_bytes] = bytes(
            b & keep for b in raster[width_bytes - 1 :: width_bytes]
        )

    band = bytearray()
    band.extend(b"\x1d\x76\x30\x00")  # GS v 0, normal raster mode
    band.extend(bytes([x_l, x_h, y_l, y_h]))
    band.extend(raster)
    return bytes(band)


def build_escpos_raster_payload(image: Image.Image) -> bytes:
    """Build an ESC/POS GS v 0 raster payload from a 1-bit thermal image.

    Kitchen slips and cashier receipts both use this helper. Images taller than
    ``RASTER_BAND_HEIGHT_PX`` are split into bands so long receipts do not stall
    as one giant bitmap the way a short kitchen slip never would.
    """
    bw = image.convert("1")
    width, height = bw.size
    margin = max(0, int(CUT_MARGIN_PX))
    if margin:
        padded = Image.new("1", (width, height + margin), 1)  # white
        padded.paste(bw, (0, 0))
        bw = padded
        height = bw.size[1]

    payload = bytearray()
    payload.extend(b"\x1b\x40")  # initialize once
    y0 = 0
    while y0 < height:
        band_h = min(RASTER_BAND_HEIGHT_PX, height - y0)
        band = bw.crop((0, y0, width, y0 + band_h))
        payload.extend(_raster_band_bytes(band))
        y0 += band_h
    _append_feed_and_cut(payload)
    return bytes(payload)
