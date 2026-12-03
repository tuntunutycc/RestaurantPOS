"""Wave 2: D1 Table label, D3 checkout Time, D5 cut-feed margin."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from pathlib import Path

from models import Category, KitchenPrinterSettings, MenuItem, Order, OrderItem, PrintJob, Table, Zone
from services.printing.image_renderer import render_ticket_image
from services.printing.receipt import build_receipt_text
from services.printing.settings import seed_kitchen_printer_settings
from services.printing.ticket import (
    CUT_FEED_LINES,
    CUT_MARGIN_PX,
    build_escpos_raster_payload,
    build_escpos_text_payload,
)
from services.slip_time import format_slip_datetime


def test_receipt_label_is_table_not_location():
    text = build_receipt_text(
        order_id=1,
        served_by="w",
        location_label="1",
        items=[{"name": "Tea", "quantity": 1, "subtotal": 100.0}],
        subtotal=100.0,
        discount_amount=0.0,
        tax_amount=0.0,
        grand_total=100.0,
        payment_method="cash",
        created_at="2026-12-01 15:00:00",
    )
    assert "Table: 1" in text
    assert "Location:" not in text
    assert "Time: 2026-12-01 15:00:00" in text


def test_cut_feed_and_image_margin_constants():
    """D5: feed past blade before GS V; raster pads bottom margin."""
    assert CUT_FEED_LINES >= 6
    assert CUT_MARGIN_PX >= 96
    payload = build_escpos_text_payload("hello\n\n[ --- CUT RECEIPT --- ]\n")
    assert payload.endswith(bytes([0x1B, 0x64, CUT_FEED_LINES, 0x1D, 0x56, 0x00]))
    image = render_ticket_image(
        "line\n\n\n[ --- CUT RECEIPT --- ]\n",
        paper_width_px=384,
    )
    raster = build_escpos_raster_payload(image)
    assert raster.endswith(bytes([0x1B, 0x64, CUT_FEED_LINES, 0x1D, 0x56, 0x00]))
    assert image.size[1] >= CUT_MARGIN_PX


def _seed_open_order(db_session, *, created_at: datetime, total: float = 10.0):
    suffix = uuid.uuid4().hex[:8]
    zone = Zone(name=f"W2-Zone-{suffix}")
    db_session.add(zone)
    db_session.flush()
    table = Table(name=f"W2-T-{suffix}", zone_id=zone.id, status="occupied")
    db_session.add(table)
    db_session.flush()
    category = Category(name=f"W2-Cat-{suffix}", printer_route="food")
    db_session.add(category)
    db_session.flush()
    item = MenuItem(
        name=f"W2-Item-{suffix}",
        price=total,
        category_id=category.id,
        is_available=True,
        modifiers_config=[],
    )
    db_session.add(item)
    db_session.flush()
    order = Order(
        table_id=table.id,
        table_number=table.id,
        order_type="dine_in",
        status="open",
        total_amount=total,
        created_at=created_at,
    )
    db_session.add(order)
    db_session.flush()
    db_session.add(
        OrderItem(
            order_id=order.id,
            menu_item_id=item.id,
            quantity=1,
            subtotal=total,
            batch_number=1,
            batch_status="pending",
            item_status="pending",
            selected_modifiers=[],
            unit_tax_at_sale=0.0,
        )
    )
    db_session.commit()
    db_session.refresh(order)
    return order, table


def test_checkout_receipt_time_is_pay_moment_not_created_at(
    client, db_session, auth_headers, tmp_path, monkeypatch
):
    monkeypatch.setenv("PRINTER_BACKEND", "file")
    monkeypatch.setenv("PRINTER_RENDER_MODE", "text")
    monkeypatch.setenv("KITCHEN_PRINT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.delenv("PRINTER_CASHIER_HOST", raising=False)
    seed_kitchen_printer_settings(db_session)
    settings = (
        db_session.query(KitchenPrinterSettings)
        .filter(KitchenPrinterSettings.id == 1)
        .first()
    )
    settings.backend = "file"
    settings.render_mode = "text"
    db_session.commit()

    # Order opened a day earlier — receipt Time must be checkout, not check-in.
    opened = datetime.utcnow() - timedelta(days=1)
    order, table = _seed_open_order(db_session, created_at=opened, total=15.0)
    before = format_slip_datetime(datetime.utcnow() - timedelta(seconds=5))
    try:
        res = client.put(
            f"/api/orders/{order.id}/checkout",
            headers=auth_headers("cashier"),
            json={
                "payment_method": "cash",
                "amount_tendered": 20.0,
                "discount_type": None,
                "discount_value": 0,
                "issue_receipt": True,
            },
        )
        after = format_slip_datetime(datetime.utcnow() + timedelta(seconds=5))
        assert res.status_code == 200, res.text
        db_session.refresh(order)
        assert order.paid_at is not None
        assert opened < order.paid_at < datetime.utcnow() + timedelta(seconds=5)
        out = Path(tmp_path) / "cashier_printer_output.txt"
        assert out.exists()
        text = out.read_text(encoding="utf-8")
        assert f"Table: {table.name}" in text
        assert "Location:" not in text
        time_line = [ln for ln in text.splitlines() if ln.startswith("Time:")][0]
        stamp = time_line.replace("Time: ", "", 1).strip()
        assert stamp != format_slip_datetime(opened)
        assert before <= stamp <= after
    finally:
        db_session.query(PrintJob).filter(PrintJob.order_id == order.id).delete()
        db_session.query(OrderItem).filter(OrderItem.order_id == order.id).delete()
        db_session.query(Order).filter(Order.id == order.id).delete()
        db_session.commit()


def test_grand_total_is_larger_and_bold_without_overflow_or_a_double_size_banner():
    """Image mode: +2pt and a 1px stroke, still inside 58mm and 80mm paper.

    Text mode uses ESC/POS bold only. Double width/height would run off a
    58mm roll and pull the total toward the cutter.
    """
    from services.printing.image_renderer import PADDING_X_PX, render_ticket_image
    from services.printing.ticket import (
        CUT_MARGIN_PX,
        build_escpos_raster_payload,
        build_escpos_text_payload,
        emphasis_line,
        plain_ticket_text,
    )

    label = "Grand Total:  5500.00"
    normal = render_ticket_image(label, paper_width_px=576)
    emph = render_ticket_image(emphasis_line(label), paper_width_px=576)
    assert emph.size[1] > normal.size[1]
    assert emph.size[1] - normal.size[1] < 30  # not the 44px inverted banner

    def ink_count(image) -> int:
        return sum(1 for pixel in image.getdata() if pixel == 0)

    assert ink_count(emph) > ink_count(normal)

    for width in (384, 576):
        image = render_ticket_image(
            "Subtotal:     5500.00\n" + emphasis_line(label) + "\nPayment:      Cash",
            paper_width_px=width,
        )
        assert image.size[0] == width
        pixels = image.load()
        for y in range(image.size[1]):
            for x in list(range(PADDING_X_PX)) + list(range(width - PADDING_X_PX, width)):
                assert pixels[x, y] != 0

    long_total = emphasis_line("Grand Total:  " + ("9" * 40) + ".00")
    narrow = render_ticket_image(long_total, paper_width_px=384)
    assert narrow.size[0] == 384
    assert narrow.size[1] > emph.size[1]  # wrapped onto another line instead of clipping
    pixels = narrow.load()
    for y in range(narrow.size[1]):
        for x in range(384 - PADDING_X_PX, 384):
            assert pixels[x, y] != 0

    payload = build_escpos_text_payload(emphasis_line(label))
    assert b"\x1b\x45\x01" in payload
    assert b"\x1d\x21" not in payload
    assert plain_ticket_text(emphasis_line(label)) == label

    raster = build_escpos_raster_payload(emph)
    assert raster.endswith(b"\x1d\x56\x00")
    assert CUT_MARGIN_PX == 96
