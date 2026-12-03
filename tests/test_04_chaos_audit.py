"""Phase 4 - chaos, security and end-of-day accounting audit.

Three independent parts (every test uses its own fresh temporary SQLite file; no repo
``*.db`` is ever opened - a module guard fails the run if one changes):

1. **Full-shift simulation** (``TestFullShift``): 50 orders mixing dine-in, takeaway, add-ons /
   linked add-ons, incremental rounds, partial voids, full cancellations, percentage / fixed
   discounts, cash / KPay / MMQR / split payments and mid-shift menu price / name edits. An
   *independent* ``Decimal`` model computes what every bill must be; the database, the paid
   orders, the payment columns and every sales report must agree to the cent, and SQLite's own
   ``integrity_check`` / ``foreign_key_check`` must be clean.
2. **Adversarial API fuzzing** (``TestApiFuzz`` / ``TestSecurity``): hostile payloads are
   generated from the app's own OpenAPI schema for *every* registered route.
3. **Impatient-waiter UI chaos** (``TestImpatientWaiter``): real headless Chromium (mobile 390x844
   and desktop 1440x900) against an ephemeral server with mocked printers - rage clicks, reload /
   back mid-flow, Wi-Fi drop and recovery, stored-XSS rendering.

Physical printers are mocked everywhere: ``win32print`` and ``socket.create_connection`` (port
9100) are replaced (``hw`` fixture / launcher), so nothing can hang on missing hardware.
"""

from __future__ import annotations

import json
import random
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from urllib.parse import quote

import httpx  # noqa: F401  (used by the UI part)
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from auth import hash_password
from database import Base, get_db
from models import MenuItem, Order, OrderItem, PrintJob, User
from services.printing import print_jobs

# Re-used building blocks (fixtures are imported so they apply to this module too).
from test_03_printer_artifacts import (  # noqa: F401
    ADMIN_PASSWORD,
    PINS,
    Shop,
    _build_app,
    hw,
    repo_databases_are_never_touched,
    shop,
)

REPO = Path(__file__).resolve().parents[1]
ARTIFACT_DIR = REPO / "test_artifacts"

D = Decimal


def r2(value) -> Decimal:
    return D(value).quantize(D("1"), rounding=ROUND_HALF_UP)


def cents(value) -> int:
    return int((r2(D(str(value))) * 100).to_integral_value())


# ======================================================================================
# 1. FULL-SHIFT SIMULATION + ACCOUNTING RECONCILIATION
# ======================================================================================


@dataclass
class ItemState:
    """What the menu item looks like *right now* (the model of the live menu)."""

    id: int
    name: str
    price: Decimal
    takeaway_price: Decimal | None = None
    disc: tuple[str, Decimal] | None = None  # ("percentage"|"fixed", value)
    tax: tuple[str, Decimal] | None = None


@dataclass
class Line:
    key: str
    qty: int
    takeaway: bool
    mods: list[tuple[str, Decimal]]
    sold_name: str
    sold_base: Decimal
    unit_tax: Decimal
    total: Decimal  # what the bill line must be, from the model
    line_id: int | None = None
    voided: bool = False


@dataclass
class Ord:
    id: int
    kind: str  # dine | take
    table_id: int | None = None
    lines: list[Line] = field(default_factory=list)
    cancelled: bool = False
    paid_total: Decimal | None = None
    pre_discount: Decimal | None = None
    discount: Decimal = D("0")

    def live_lines(self) -> list[Line]:
        return [ln for ln in self.lines if not ln.voided]

    def subtotal(self) -> Decimal:
        return sum((ln.total for ln in self.live_lines()), D("0"))

    def tax(self) -> Decimal:
        return sum((ln.unit_tax * ln.qty for ln in self.live_lines()), D("0"))


def _unit_price(state: ItemState, takeaway: bool) -> Decimal:
    if takeaway and state.takeaway_price is not None:
        return state.takeaway_price
    return state.price


def model_line(key: str, state: ItemState, qty: int, takeaway: bool,
               mods: list[tuple[str, Decimal]]) -> Line:
    base = _unit_price(state, takeaway)
    disc = D("0")
    if state.disc:
        kind, val = state.disc
        disc = r2(min(base * val / 100, base)) if kind == "percentage" else r2(min(val, base))
    discounted = r2(base - disc)
    tax = D("0")
    if state.tax:
        kind, val = state.tax
        tax = r2(discounted * val / 100) if kind == "percentage" else r2(val)
    total = r2((discounted + tax + sum((p for _, p in mods), D("0"))) * qty)
    return Line(key, qty, takeaway, list(mods), state.name, base, tax, total)


class Shift:
    """Drives the chaotic shift through the real API and keeps the independent model."""

    def __init__(self, shop: Shop, rng: random.Random):
        self.shop = shop
        self.rng = rng
        self.menu: dict[str, ItemState] = {}
        self.items: dict[str, dict] = {}
        self.orders: dict[int, Ord] = {}
        self.tables = 0
        self.stock_initial: dict[str, int] = {}
        self.stock_sold: dict[str, int] = {}
        self.rejected: list[str] = []
        self.paid_checks: list[str] = []

    # -- menu ---------------------------------------------------------------------
    def build_menu(self) -> None:
        s = self.shop

        def add(key, name, price, route, *, tax=None, disc=None, take=None, stock=None, mods=None):
            body: dict = {}
            if tax:
                body.update(tax_type=tax[0], tax_value=float(tax[1]))
            if disc:
                body.update(discount_type=disc[0], discount_value=float(disc[1]))
            if take is not None:
                body["takeaway_price"] = float(take)
            if stock is not None:
                body.update(track_stock=True, stock_qty=stock)
                self.stock_initial[key] = stock
                self.stock_sold[key] = 0
            if mods:
                body["modifiers_config"] = mods
            item = s.item(name, float(price), route, **body)
            self.items[key] = item
            self.menu[key] = ItemState(
                item["id"], name, D(price),
                D(take) if take is not None else None,
                (disc[0], D(disc[1])) if disc else None,
                (tax[0], D(tax[1])) if tax else None,
            )

        add("coffee", "Iced Coffee", 1800, "drinks")
        add("tea", "Milk Tea", 1200, "drinks", tax=("fixed", 50))
        add("juice", "Lime Juice", 1500, "drinks")
        add("noodle", "Shan Noodle", 2500, "food", disc=("percentage", 10))
        add("curry", "Chicken Curry", 4200, "food", take=4000)
        add("cake", "Cheese Cake", 2000, "food", disc=("fixed", 200), stock=30)
        add("rare", "Chef Special", 9000, "food", stock=5)
        add(
            "rice", "Fried Rice", 3500, "food", tax=("percentage", 5),
            mods=[{
                "group": "Extra", "is_required": False,
                "options": [
                    {"name": "Egg", "price": 500.0},
                    {"name": "Extra Spicy", "price": 0.0},
                    {"name": "Add Iced Coffee", "price": 1800.0,
                     "linked_menu_item_id": self.items["coffee"]["id"]},
                ],
            }],
        )

    def edit(self, key: str, **fields) -> None:
        body = {}
        st = self.menu[key]
        if "name" in fields:
            body["name"] = fields["name"]
            st.name = fields["name"]
        if "price" in fields:
            body["price"] = float(fields["price"])
            st.price = D(fields["price"])
        if "tax" in fields:
            body.update(tax_type=fields["tax"][0], tax_value=float(fields["tax"][1]))
            st.tax = (fields["tax"][0], D(fields["tax"][1]))
        if "disc" in fields:
            body.update(discount_type=fields["disc"][0], discount_value=float(fields["disc"][1]))
            st.disc = (fields["disc"][0], D(fields["disc"][1]))
        res = self.shop.api("PUT", f"/menu-items/{st.id}", json=body)
        assert res.status_code == 200, res.text

    # -- orders -------------------------------------------------------------------
    def table(self) -> int:
        self.tables += 1
        return self.shop.table(f"S{self.tables:02d}")

    def _mods(self, key: str, wanted: list[str]) -> tuple[list[dict], list[tuple[str, Decimal]]]:
        api, model = [], []
        for name in wanted:
            if name == "Egg":
                api.append({"name": "Egg", "price": 500.0, "group": "Extra"})
                model.append((name, D("500")))
            elif name == "Extra Spicy":
                api.append({"name": "Extra Spicy", "price": 0.0, "group": "Extra"})
                model.append((name, D("0")))
            elif name == "Add Iced Coffee":
                # a stale client price on purpose: the server must price linked add-ons itself
                api.append({"name": name, "price": 1.0, "group": "Extra"})
                model.append((name, self.menu["coffee"].price))
        return api, model

    def _line_ids(self, order_id: int) -> list[int]:
        with self.shop.Session() as db:
            return [r.id for r in db.query(OrderItem).filter(OrderItem.order_id == order_id)
                    .order_by(OrderItem.id)]

    def place(self, spec: list[tuple], *, kind="dine", table_id=None, order_id=None,
              customer=None) -> Ord | None:
        """spec: [(item_key, qty, [modifier names], is_takeaway)]"""
        api_lines, model_lines = [], []
        for key, qty, mod_names, take in spec:
            mods_api, mods_model = self._mods(key, mod_names)
            api_lines.append(self.shop.line(self.items[key], qty, mods=mods_api, takeaway=take))
            model_lines.append(model_line(key, self.menu[key], qty, take, mods_model))
        body: dict = {"order_type": "takeaway" if kind == "take" else "dine_in"}
        if table_id is not None:
            body["table_id"] = table_id
        if order_id is not None:
            body["order_id"] = order_id
        if customer:
            body["customer_name"] = customer
        before = set(self._line_ids(order_id)) if order_id else set()
        res = self.shop.submit(api_lines, **body)
        if res.status_code != 200:
            self.rejected.append(f"{res.status_code} {res.text[:80]}")
            return None
        data = res.json()
        order = self.orders.get(data["id"]) or Ord(data["id"], kind, table_id)
        self.orders[order.id] = order
        new_ids = [i for i in self._line_ids(order.id) if i not in before]
        assert len(new_ids) == len(model_lines)
        for ln, lid in zip(model_lines, new_ids):
            ln.line_id = lid
            order.lines.append(ln)
            if ln.key in self.stock_initial:
                self.stock_sold[ln.key] += ln.qty
        return order

    def void_line(self, order: Ord, idx: int) -> None:
        ln = order.lines[idx]
        res = self.shop.api("PUT", f"/orders/{order.id}/items/{ln.line_id}/status",
                            role="cashier", json={"status": "cancelled"})
        assert res.status_code == 200, res.text
        ln.voided = True
        if not order.live_lines():
            order.cancelled = True  # server auto-cancels an order with no lines left

    def cancel(self, order: Ord) -> None:
        res = self.shop.api("POST", f"/orders/{order.id}/cancel", role="cashier")
        assert res.status_code == 200, res.text
        order.cancelled = True

    # -- payment ------------------------------------------------------------------
    @staticmethod
    def discount_amount(subtotal: Decimal, discount: tuple[str, Decimal] | None) -> Decimal:
        if not discount:
            return D("0")
        kind, val = discount
        return r2(subtotal * val / 100) if kind == "percentage" else r2(val)

    def pay_plan(self, total: Decimal, method: str) -> dict:
        """Request body fragment that settles ``total`` with ``method``."""
        if method == "cash":
            tender = (total / 500).to_integral_value(rounding="ROUND_CEILING") * 500
            if total == 0:
                tender = D("0")
            return {"payment_method": "cash", "amount_tendered": float(tender)}
        if method in ("kpay", "mmqr"):
            return {"payment_method": method, "amount_tendered": float(total)}
        # split: ~25% KPay, ~25% MMQR (cent-rounded), cash covers the rest and may over-tender
        kpay = r2(total * D("0.25"))
        mmqr = r2(total * D("0.25"))
        rest = total - kpay - mmqr
        cash = (rest / 100).to_integral_value(rounding="ROUND_CEILING") * 100
        return {"payment_method": "split", "cash_amount": float(cash),
                "kpay_amount": float(kpay), "mmqr_amount": float(mmqr)}

    def pay(self, order: Ord, method: str, discount: tuple[str, Decimal] | None = None,
            *, receipt: bool = False) -> None:
        subtotal = order.subtotal()
        disc = self.discount_amount(subtotal, discount)
        expected = max(subtotal - disc, D("0"))
        body = self.pay_plan(expected, method)
        body["issue_receipt"] = receipt
        if discount:
            body["discount_type"] = "percentage" if discount[0] == "percentage" else "amount"
            body["discount_value"] = float(discount[1])
        res = self.shop.api("PUT", f"/orders/{order.id}/checkout", role="cashier", json=body)
        assert res.status_code == 200, f"order {order.id}: {res.status_code} {res.text}"
        got = res.json()
        assert cents(got["total_amount"]) == cents(expected), (order.id, got["total_amount"], expected)
        order.paid_total, order.pre_discount, order.discount = expected, subtotal, min(disc, subtotal)

    def pay_table(self, orders: list[Ord], method: str,
                  discount: tuple[str, Decimal] | None = None) -> None:
        subtotal = sum((o.subtotal() for o in orders), D("0"))
        disc = self.discount_amount(subtotal, discount)
        expected = max(subtotal - disc, D("0"))
        body = self.pay_plan(expected, method)
        body["issue_receipt"] = False
        if discount:
            body["discount_type"] = "percentage" if discount[0] == "percentage" else "amount"
            body["discount_value"] = float(discount[1])
        res = self.shop.api("PUT", f"/orders/checkout-by-table/{orders[0].table_id}",
                            role="cashier", json=body)
        assert res.status_code == 200, f"table {orders[0].table_id}: {res.status_code} {res.text}"
        got = res.json()
        assert cents(got["total_amount"]) == cents(expected), (got["total_amount"], expected)
        assert sum(cents(o["total_amount"]) for o in got["orders"]) == cents(expected)
        for o in orders:
            o.paid_total = None  # per-order split of a shared bill is checked in aggregate
        orders[0].paid_total = expected
        orders[0].pre_discount, orders[0].discount = subtotal, min(disc, subtotal)


def run_chaotic_shift(shop: Shop) -> Shift:
    rng = random.Random(20261202)
    sh = Shift(shop, rng)
    sh.build_menu()
    keys = ["coffee", "tea", "juice", "noodle", "curry", "cake", "rice"]

    def spec(n_lines: int, takeaway=False):
        out, picked = [], rng.sample(keys, n_lines)
        for k in picked:
            mods = rng.sample(["Egg", "Extra Spicy", "Add Iced Coffee"], rng.randint(0, 3)) \
                if k == "rice" else []
            out.append((k, rng.randint(1, 3), mods, takeaway and k == "curry"))
        return out

    singles: list[Ord] = []  # A: dine-in, one round, order checkout
    rounds: list[list[Ord]] = []  # B: dine-in, two rounds on one table, table checkout
    takeaways: list[Ord] = []  # C
    doomed: list[Ord] = []  # D: cancelled one way or another

    # ---- first half of the shift (menu as opened) -------------------------------
    for _ in range(10):
        o = sh.place(spec(rng.randint(1, 3)), table_id=sh.table())
        singles.append(o)
    round_tables = [sh.table() for _ in range(6)]
    for t in round_tables:
        rounds.append([sh.place(spec(2), table_id=t)])
    for i in range(5):
        o = sh.place(spec(rng.randint(1, 3), takeaway=True), kind="take",
                     customer=f"ဒေါ်မြ {i}")
        takeaways.append(o)
    # incremental addition on an open takeaway: appended lines join the same order
    for o in takeaways[:4]:
        sh.place([("tea", 1, [], False), ("juice", 2, [], False)], kind="take",
                 order_id=o.id, customer="append")

    # ---- MID-SHIFT MENU EDITS (open bills must keep the sale-time name/price) ----
    sh.edit("rice", name="Fried Rice Deluxe", price=3800)
    sh.edit("coffee", price=2000)  # linked add-on "Add Iced Coffee" follows this
    sh.edit("tea", tax=("fixed", 60))

    # ---- second half (new prices) ---------------------------------------------------
    for _ in range(10):
        o = sh.place(spec(rng.randint(1, 3)), table_id=sh.table())
        singles.append(o)
    for pair, t in zip(rounds, round_tables):
        pair.append(sh.place(spec(2), table_id=t))
    for i in range(5, 10):
        takeaways.append(sh.place(spec(rng.randint(1, 3), takeaway=True), kind="take",
                                  customer=f"Ko Aung {i}"))
    sh.edit("noodle", disc=("percentage", 20))

    # ---- doomed orders: 3 cancelled outright (one after a partial void), 2 voided to nothing
    for i in range(3):
        o = sh.place(spec(2), table_id=sh.table())
        if i == 0:
            sh.void_line(o, 0)
        sh.cancel(o)
        doomed.append(o)
    for i in range(2):
        o = sh.place([("juice", 1, [], False), ("tea", 1, [], False)], kind="take",
                     customer=f"void-all {i}")
        sh.void_line(o, 0)
        sh.void_line(o, 1)
        doomed.append(o)
    assert len(sh.orders) == 47, len(sh.orders)

    # last orders of the night drain a 5-unit item (2 + 2 + [2 refused] + 1) -> 50 orders in total
    for qty in (2, 2, 2, 1):
        sh.place([("rare", qty, [], False)], table_id=sh.table())
    assert len(sh.orders) == 50, len(sh.orders)
    # oversell / sold-out attempts must be refused, never push stock below zero
    over = sh.shop.submit([sh.shop.line(sh.items["rare"], 99)], table_id=sh.table())
    assert over.status_code == 400, over.text
    sold_out = sh.shop.submit([sh.shop.line(sh.items["rare"], 1)], table_id=sh.table())
    assert sold_out.status_code == 400, sold_out.text
    return finish_shift(sh, singles, rounds, takeaways, doomed)


def finish_shift(sh: Shift, singles, rounds, takeaways, doomed) -> Shift:
    rng = sh.rng
    # the "rare" (limited stock) orders are plain single-round dine-in bills
    extras = [o for o in sh.orders.values()
              if o not in singles and o not in takeaways and o not in doomed
              and all(o not in pair for pair in rounds)]
    # partial voids on 8 open multi-line orders (before payment)
    candidates = [o for o in singles + takeaways if len(o.lines) >= 2 and not o.cancelled]
    for o in candidates[:8]:
        sh.void_line(o, 0)

    methods = ["cash", "kpay", "mmqr", "split"]
    discounts = [None, ("percentage", D("10")), None, ("amount", D("500")), None,
                 ("percentage", D("25")), ("amount", D("250.5")), None, ("percentage", D("5")),
                 ("amount", D("1000")), ("percentage", D("50"))]
    payables = [o for o in singles + takeaways + extras if not o.cancelled]
    rng.shuffle(payables)
    # a comped bill: fixed discount bigger than the bill -> total 0.00 (must never go negative)
    comped = payables[0]
    for i, o in enumerate(payables):
        if i == len(payables) // 2:
            sh.edit("curry", name="Chicken Curry v2", price=4400)  # edit in the middle of payments
        if o is comped:
            sh.pay(o, "cash", ("amount", o.subtotal() + D("5000")))
            continue
        sh.pay(o, methods[i % 4], discounts[i % len(discounts)], receipt=(i % 9 == 0))
    for i, pair in enumerate(rounds):
        sh.pay_table(pair, methods[(i + 1) % 4], discounts[(i * 2) % len(discounts)])
    return sh


def _sqlite_rows(db, sql: str, **params):
    return db.execute(text(sql), params).all()


def audit_shift(shop: Shop, sh: Shift) -> tuple[list[str], dict]:
    """Return (violations, numbers). Collect everything so one run reports every defect."""
    bad: list[str] = []
    nums: dict = {}
    with shop.Session() as db:
        orders = db.query(Order).order_by(Order.id).all()
        paid = [o for o in orders if o.status == "paid"]
        cancelled = [o for o in orders if o.status == "cancelled"]
        other = [o for o in orders if o.status not in ("paid", "cancelled")]
        if other:
            bad.append(f"orders left open at close of shift: {[o.id for o in other]}")

        model_paid_ids = {o.id for o in sh.orders.values() if not o.cancelled}
        model_cancel_ids = {o.id for o in sh.orders.values() if o.cancelled}
        if {o.id for o in paid} != model_paid_ids:
            bad.append(f"paid set differs: db-only={ {o.id for o in paid} - model_paid_ids } "
                       f"model-only={ model_paid_ids - {o.id for o in paid} }")
        if {o.id for o in cancelled} != model_cancel_ids:
            bad.append("cancelled set differs from the model")

        # ---- money, in integer cents -------------------------------------------------
        paid_total = sum(cents(o.total_amount) for o in paid)
        applied = sum(cents(o.cash_amount or 0) + cents(o.kpay_amount or 0) + cents(o.mmqr_amount or 0)
                      for o in paid)
        received = 0
        change = 0
        for o in paid:
            cash_handed = cents(o.amount_tendered or 0) if o.payment_method in ("cash", "split") else 0
            received += cash_handed + cents(o.kpay_amount or 0) + cents(o.mmqr_amount or 0)
            change += cents(o.change_amount or 0)
            if cents(o.cash_amount or 0) + cents(o.kpay_amount or 0) + cents(o.mmqr_amount or 0) \
                    != cents(o.total_amount) and o.payment_method:
                # shared table bills keep the payment on the first order only
                pass
        model_total = sum(cents(o.paid_total) for o in sh.orders.values()
                          if o.paid_total is not None)
        expected_total = model_total
        nums.update(
            orders=len(orders), paid=len(paid), cancelled=len(cancelled),
            expected_total=expected_total / 100, db_paid_total=paid_total / 100,
            payments_applied=applied / 100, received_minus_change=(received - change) / 100,
        )
        if paid_total != expected_total:
            bad.append(f"SUM(paid totals) {paid_total/100} != independent model {expected_total/100}")
        if applied != paid_total:
            bad.append(f"SUM(cash+kpay+mmqr) {applied/100} != SUM(paid totals) {paid_total/100}")
        if received - change != paid_total:
            bad.append(f"SUM(received - change) {(received-change)/100} != SUM(paid totals) {paid_total/100}")
        for o in paid:
            if o.total_amount is None or float(o.total_amount) < 0:
                bad.append(f"order {o.id} has a negative/NULL total {o.total_amount}")
            if not o.payment_method or not o.voucher_date or o.voucher_seq is None:
                bad.append(f"paid order {o.id} lacks payment method / voucher")
            if o.change_amount is not None and float(o.change_amount) < 0:
                bad.append(f"order {o.id} negative change {o.change_amount}")
        for o in cancelled:
            if o.voucher_date or o.voucher_seq is not None:
                bad.append(f"cancelled order {o.id} consumed a voucher number")

        # vouchers: unique and gap-free per day (table bills share one number)
        by_day: dict[str, set[int]] = {}
        for o in paid:
            by_day.setdefault(o.voucher_date, set()).add(int(o.voucher_seq))
        for day, seqs in by_day.items():
            if seqs != set(range(1, len(seqs) + 1)):
                bad.append(f"voucher numbers for {day} are not 1..N: {sorted(seqs)}")

        # tax column == sum of unit taxes of live lines (order-level discounts never touch it)
        expected_tax = sum(cents(o.tax()) for o in sh.orders.values() if not o.cancelled)
        db_tax = sum(cents(o.tax_amount or 0) for o in paid)
        nums.update(expected_tax=expected_tax / 100, db_tax=db_tax / 100)
        if expected_tax != db_tax:
            bad.append(f"tax mismatch: db {db_tax/100} vs model {expected_tax/100}")

        # ---- lines: snapshot integrity -----------------------------------------------
        rows = db.query(OrderItem).all()
        by_line = {r.id: r for r in rows}
        for order in sh.orders.values():
            for ln in order.lines:
                r = by_line.get(ln.line_id)
                if r is None:
                    bad.append(f"line {ln.line_id} vanished")
                    continue
                if r.menu_item_name_at_sale != ln.sold_name:
                    bad.append(f"line {ln.line_id}: name '{r.menu_item_name_at_sale}' != sold '{ln.sold_name}'")
                if cents(r.unit_price_at_sale) != cents(ln.sold_base):
                    bad.append(f"line {ln.line_id}: unit price {r.unit_price_at_sale} != sold {ln.sold_base}")
                if cents(r.subtotal) != cents(ln.total):
                    bad.append(f"line {ln.line_id}: subtotal {r.subtotal} != model {ln.total}")
                voided = (r.item_status or "").lower() == "cancelled"
                if voided != (ln.voided or order.cancelled):
                    bad.append(f"line {ln.line_id}: void flag {voided} differs from model")
        # discount arithmetic: line subtotals minus order discounts == what was paid
        live_sum = 0
        for o in paid:
            live_sum += sum(cents(r.subtotal) for r in rows
                            if r.order_id == o.id and (r.item_status or "").lower() != "cancelled")
        discount_sum = sum(cents(o.discount) for o in sh.orders.values() if o.paid_total is not None)
        nums.update(line_subtotals=live_sum / 100, order_discounts=discount_sum / 100)
        if live_sum - discount_sum != paid_total:
            bad.append(f"lines {live_sum/100} - discounts {discount_sum/100} != paid {paid_total/100}")

        # ---- referential integrity ---------------------------------------------------
        orphans = _sqlite_rows(db, "SELECT oi.id FROM order_items oi LEFT JOIN orders o ON o.id = oi.order_id WHERE o.id IS NULL")
        if orphans:
            bad.append(f"orphaned order_items: {[r[0] for r in orphans]}")
        orphans = _sqlite_rows(db, "SELECT oi.id FROM order_items oi LEFT JOIN menu_items m ON m.id = oi.menu_item_id WHERE m.id IS NULL")
        if orphans:
            bad.append(f"order_items pointing at missing menu items: {[r[0] for r in orphans]}")
        orphans = _sqlite_rows(db, "SELECT pj.id FROM print_jobs pj LEFT JOIN orders o ON o.id = pj.order_id WHERE o.id IS NULL")
        if orphans:
            bad.append(f"orphaned print jobs: {[r[0] for r in orphans]}")
        orphans = _sqlite_rows(db, "SELECT o.id FROM orders o WHERE o.status='paid' AND NOT EXISTS (SELECT 1 FROM order_items i WHERE i.order_id=o.id AND i.status!='cancelled')")
        if orphans:
            bad.append(f"paid orders without any live line: {[r[0] for r in orphans]}")
        stuck = db.query(PrintJob).filter(PrintJob.print_status == "pending").count()
        if stuck:
            bad.append(f"{stuck} print jobs still pending")

        # ---- stock -------------------------------------------------------------------
        for key, initial in sh.stock_initial.items():
            item = db.query(MenuItem).filter(MenuItem.id == sh.items[key]["id"]).one()
            expect = max(initial - sh.stock_sold[key], 0)
            if item.stock_qty < 0:
                bad.append(f"NEGATIVE stock {key}={item.stock_qty}")
            if item.stock_qty != expect:
                bad.append(f"stock {key}: {item.stock_qty} != {initial} - sold {sh.stock_sold[key]}")
            if item.stock_qty == 0 and item.is_available:
                bad.append(f"{key} has no stock but is still available")
        neg = _sqlite_rows(db, "SELECT id FROM menu_items WHERE track_stock=1 AND stock_qty < 0")
        if neg:
            bad.append(f"negative stock rows: {neg}")

        # ---- SQLite itself -----------------------------------------------------------
        integrity = [r[0] for r in db.execute(text("PRAGMA integrity_check")).all()]
        if integrity != ["ok"]:
            bad.append(f"PRAGMA integrity_check: {integrity}")
        fk = db.execute(text("PRAGMA foreign_key_check")).all()
        if fk:
            bad.append(f"PRAGMA foreign_key_check: {fk[:5]}")
        nums["integrity_check"] = integrity[0] if len(integrity) == 1 else integrity
        nums["foreign_key_violations"] = len(fk)

        days = sorted({o.voucher_date for o in paid})

    # ---- every report against the same ledger ---------------------------------------
    grand = cash = kpay = mmqr = orders_n = tax_rep = daily = monthly = by_cashier = 0
    item_rev = 0
    names_seen: set[str] = set()
    for day in days:
        iso = f"{day[:4]}-{day[4:6]}-{day[6:]}"
        rep = shop.api("GET", f"/reports/sales?period=daily&date={iso}").json()
        grand += cents(rep["grand_total_revenue"])
        cash += cents(rep["total_cash"])
        kpay += cents(rep["total_kpay"])
        mmqr += cents(rep["total_mmqr"])
        tax_rep += cents(rep["total_tax"])
        orders_n += rep["total_orders"]
        if cents(rep["total_cash"]) + cents(rep["total_mobile"]) != cents(rep["grand_total_revenue"]):
            bad.append(f"{iso}: cash + mobile != grand total in /reports/sales")
        if cents(rep["subtotal_revenue"]) + cents(rep["total_tax"]) != cents(rep["grand_total_revenue"]):
            bad.append(f"{iso}: subtotal + tax != grand total in /reports/sales")
        items = shop.api("GET", f"/reports/item-sales?period=daily&date={iso}").json()["items"]
        item_rev += sum(cents(i["revenue"]) for i in items)
        names_seen |= {i["item_name"] for i in items}
    first, last = f"{days[0][:4]}-{days[0][4:6]}-{days[0][6:]}", f"{days[-1][:4]}-{days[-1][4:6]}-{days[-1][6:]}"
    daily = sum(cents(p["total"]) for p in
                shop.api("GET", f"/reports/daily-sales?start_date={first}&end_date={last}").json())
    monthly = sum(cents(p["total"]) for p in shop.api("GET", "/reports/monthly-sales").json())
    by_cashier = sum(cents(p["total_sales"]) for p in
                     shop.api("GET", f"/reports/sales/by-cashier?start_date={first}&end_date={last}").json())
    today = shop.api("GET", "/reports/summary/today").json()
    nums.update(
        report_sales_total=grand / 100, report_daily_sales=daily / 100,
        report_monthly_sales=monthly / 100, report_by_cashier=by_cashier / 100,
        report_cash=cash / 100, report_kpay=kpay / 100, report_mmqr=mmqr / 100,
        report_tax=tax_rep / 100, report_item_revenue=item_rev / 100,
    )
    for label, value in (("/reports/sales", grand), ("/reports/daily-sales", daily),
                         ("/reports/by-cashier", by_cashier), ("/reports/monthly-sales", monthly)):
        if value != expected_total:
            bad.append(f"{label} total {value/100} != ledger {expected_total/100}")
    if len(days) == 1 and cents(today["total_sales"]) != expected_total:
        bad.append(f"/reports/summary/today {today['total_sales']} != ledger {expected_total/100}")
    if orders_n != len(paid):
        bad.append(f"/reports/sales counts {orders_n} orders, DB has {len(paid)} paid")
    if (cash, kpay, mmqr) != (
        sum(cents(o.cash_amount or 0) for o in paid),
        sum(cents(o.kpay_amount or 0) for o in paid),
        sum(cents(o.mmqr_amount or 0) for o in paid),
    ):
        bad.append("per-method report totals differ from the stored payment columns")
    if tax_rep != expected_tax:
        bad.append(f"/reports/sales tax {tax_rep/100} != model {expected_tax/100}")
    if item_rev != live_sum:
        bad.append(f"item-sales revenue {item_rev/100} != paid line subtotals {live_sum/100}")
    # history stayed intact: bills sold before a rename keep the old name (never rewritten),
    # bills sold after it carry the new one
    if "Fried Rice" not in names_seen or "Fried Rice Deluxe" not in names_seen:
        bad.append("item-sales lost the 'Fried Rice' / 'Fried Rice Deluxe' split after the mid-shift rename")
    if "Chicken Curry v2" in names_seen or "Chicken Curry" not in names_seen:
        bad.append("a rename during payments rewrote the name on bills sold before it")
    canc = shop.api("GET", "/reports/cancellations").json()
    lost = sum(cents(ln.total) for o in sh.orders.values() for ln in o.lines
               if ln.voided or o.cancelled)
    qty = sum(ln.qty for o in sh.orders.values() for ln in o.lines if ln.voided or o.cancelled)
    nums.update(cancelled_lost_revenue=lost / 100, report_cancelled_lost=canc["total_lost_revenue"])
    if cents(canc["total_lost_revenue"]) != lost or canc["total_cancelled_items"] != qty:
        bad.append(f"/reports/cancellations ({canc['total_cancelled_items']} / {canc['total_lost_revenue']})"
                   f" != model ({qty} / {lost/100})")
    return bad, nums


class TestFullShift:
    def test_50_order_chaotic_shift_reconciles_to_the_cent(self, shop, hw):
        sh = run_chaotic_shift(shop)
        bad, nums = audit_shift(shop, sh)
        ARTIFACT_DIR.mkdir(exist_ok=True)
        (ARTIFACT_DIR / "phase4_shift_reconciliation.json").write_text(
            json.dumps({"numbers": nums, "violations": bad, "rejected_oversell": sh.rejected},
                       indent=2, ensure_ascii=False), encoding="utf-8")
        print("\nPHASE 4 SHIFT RECONCILIATION\n" + json.dumps(nums, indent=2))
        assert not bad, "accounting / integrity violations:\n  - " + "\n  - ".join(bad)

    def test_the_shift_really_covers_every_scenario(self, shop, hw):
        """Guard against a silently shrunken simulation (the audit is only as good as its input)."""
        sh = run_chaotic_shift(shop)
        orders = list(sh.orders.values())
        assert sum(1 for o in orders if o.kind == "dine") >= 30
        assert sum(1 for o in orders if o.kind == "take") >= 12
        assert sum(1 for o in orders if o.cancelled) >= 5
        assert sum(1 for o in orders for ln in o.lines if ln.voided) >= 10
        assert sum(1 for o in orders if o.discount > 0) >= 8
        assert any(any(m for m, _ in ln.mods) for o in orders for ln in o.lines)
        with shop.Session() as db:
            methods = {o.payment_method for o in db.query(Order).filter(Order.status == "paid")}
            multi_round = db.execute(text(
                "SELECT COUNT(*) FROM (SELECT table_id FROM orders WHERE order_type='dine_in' "
                "GROUP BY table_id HAVING COUNT(*) > 1)")).scalar()
        assert {"cash", "kpay", "mmqr", "split"} <= methods
        assert multi_round >= 6
        assert any(any(lname == "Add Iced Coffee" for lname, _ in ln.mods)
                   for o in orders for ln in o.lines), "no linked add-on was sold"

    def test_there_is_no_table_transfer_route_to_corrupt_a_bill(self):
        """Table transfer does not exist in the product (pinned: adding it needs a spec)."""
        import main

        paths = [r.path for r in main.app.routes if hasattr(r, "path")]
        assert not [p for p in paths if re.search(r"transfer|move|swap|merge|split-bill", p)], paths


# ======================================================================================
# 3. ADVERSARIAL API FUZZING + SECURITY PROBING
# ======================================================================================

BIG_BURMESE = "ကြက်သားနှင့်ဘဲဥကြော်ထမင်းကြော်အထူးအစာ" * 30 + "😀🍜🔥👨‍👩‍👧‍👦" * 20
XSS = "<script>alert(1)</script>"
HOSTILE: list = [
    None, True, False, "", " ", "0", "-1", 0, -1, -999999, 10**12, 10**30, 1e308, -1e308, 0.5,
    "__NAN__", "__INF__", "__NINF__",
    XSS, '"><img src=x onerror=alert(1)>', "javascript:alert(1)", "' OR 1=1 --",
    "'; DROP TABLE orders;--", "1; SELECT sleep(5)", "\u0000", "\ud800", "../../etc/passwd",
    "%s%s%s%n", "{{7*7}}", "${7*7}", BIG_BURMESE, "A" * 70000, [], {}, [[]], {"a": {"b": None}},
    [XSS], "e\u0301" * 500,
]
HOSTILE_SMALL = [None, "", -999999, 0, 10**12, XSS, "' OR 1=1 --", BIG_BURMESE, [], {}, "\ud800"]
RAW_LITERALS = {'"__NAN__"': "NaN", '"__INF__"': "Infinity", '"__NINF__"': "-Infinity"}
LEAKS = re.compile(
    r"Traceback \(most recent call last\)|File \"[^\"]+\.py\", line \d+|sqlalchemy\.exc|sqlite3\."
    r"|OperationalError|IntegrityError|ProgrammingError|UnicodeEncodeError|RecursionError"
    r"|pydantic_core|site-packages",
)
# routes that are public by design (everything else must refuse an anonymous caller)
PUBLIC = {
    ("GET", "/api/health"), ("GET", "/api/setup/status"), ("POST", "/api/setup/root"),
    ("POST", "/api/auth/login"), ("POST", "/api/auth/login-pin"),
}


def _resolve(schema: dict, spec: dict) -> dict:
    while isinstance(schema, dict) and "$ref" in schema:
        node = spec
        for part in schema["$ref"].lstrip("#/").split("/"):
            node = node[part]
        schema = node
    return schema


def sample(schema: dict, spec: dict, depth: int = 0):
    """A plausible value for an OpenAPI schema (the fuzzer's *valid* baseline)."""
    schema = _resolve(schema, spec)
    for key in ("anyOf", "oneOf"):
        if key in schema:
            options = [o for o in schema[key] if _resolve(o, spec).get("type") != "null"]
            return sample(options[0], spec, depth) if options else None
    if "allOf" in schema:
        return sample(schema["allOf"][0], spec, depth)
    if "enum" in schema:
        return schema["enum"][0]
    if schema.get("default") is not None:
        return schema["default"]
    kind = schema.get("type")
    if kind == "string":
        fmt = schema.get("format")
        if fmt == "date-time":
            return "2026-12-02T10:00:00"
        if fmt == "date":
            return "2026-12-02"
        return "x" * max(int(schema.get("minLength") or 1), 1)
    if kind == "integer":
        return max(int(schema.get("minimum", 1)), 1)
    if kind == "number":
        return max(float(schema.get("minimum", 1.0)), 1.0)
    if kind == "boolean":
        return False
    if kind == "array":
        return [sample(schema.get("items", {}), spec, depth + 1)] if depth < 3 else []
    if kind == "object" or "properties" in schema:
        if depth > 4:
            return {}
        return {k: sample(v, spec, depth + 1) for k, v in (schema.get("properties") or {}).items()}
    return "x"


def _raw(body) -> bytes:
    text_ = json.dumps(body, ensure_ascii=True)
    for marker, literal in RAW_LITERALS.items():
        text_ = text_.replace(marker, literal)
    return text_.encode()


@dataclass
class RouteCase:
    method: str
    path: str  # template, e.g. /api/orders/{order_id}/checkout
    params: list[dict]
    body_schema: dict | None
    body_kind: str | None  # json | multipart | None

    @property
    def id(self) -> str:
        return f"{self.method} {self.path}"


def discover_routes(app) -> list[RouteCase]:
    spec = app.openapi()
    cases: list[RouteCase] = []
    for path, ops in sorted(spec["paths"].items()):
        for method, op in ops.items():
            if method.upper() not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
                continue
            body, kind = None, None
            content = (op.get("requestBody") or {}).get("content") or {}
            if "application/json" in content:
                body, kind = _resolve(content["application/json"]["schema"], spec), "json"
            elif "multipart/form-data" in content:
                body, kind = _resolve(content["multipart/form-data"]["schema"], spec), "multipart"
            params = [_resolve(p, spec) for p in op.get("parameters", [])]
            cases.append(RouteCase(method.upper(), path, params, body, kind))
    return cases


class FuzzRig:
    """main.app (all real routers) on a fresh temp DB + one token per principal."""

    def __init__(self, tmp_path):
        import main

        self.main = main
        self.engine = create_engine(
            f"sqlite:///{tmp_path / 'fuzz.db'}", connect_args={"check_same_thread": False, "timeout": 30.0})
        Base.metadata.create_all(bind=self.engine)
        self.Session = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        with self.Session() as db:
            db.add_all([
                User(username="root", role="root", password_hash=hash_password("root-pass-1")),
                User(username="admin", role="admin", password_hash=hash_password(ADMIN_PASSWORD)),
                User(username="waiter1", role="waiter", password_hash=hash_password("x"), pin_code=PINS["waiter"]),
                User(username="cashier1", role="cashier", password_hash=hash_password("x"), pin_code=PINS["cashier"]),
            ])
            db.commit()

        def _get_db():
            db = self.Session()
            try:
                yield db
            finally:
                db.close()

        self._previous = dict(main.app.dependency_overrides)
        main.app.dependency_overrides[get_db] = _get_db
        if not hasattr(main.app.state, "ws_manager"):
            from websocket_manager import ConnectionManager

            main.app.state.ws_manager = ConnectionManager()
        print_jobs.configure(session_factory=self.Session)
        self.client = TestClient(main.app, raise_server_exceptions=False)
        self.tokens = {
            "root": self._login("/api/auth/login", {"username": "root", "password": "root-pass-1", "device_id": "f-root"}),
            "admin": self._login("/api/auth/login", {"username": "admin", "password": ADMIN_PASSWORD, "device_id": "f-admin"}),
            "waiter": self._login("/api/auth/login-pin", {"pin_code": PINS["waiter"], "device_id": "f-waiter"}),
            "cashier": self._login("/api/auth/login-pin", {"pin_code": PINS["cashier"], "device_id": "f-cashier"}),
        }
        self.seed()

    def _login(self, path, body) -> str:
        res = self.client.post(path, json=body)
        assert res.status_code == 200, res.text
        return res.json()["access_token"]

    def h(self, who: str | None) -> dict:
        return {"Authorization": f"Bearer {self.tokens[who]}"} if who else {}

    def seed(self) -> None:
        """One of everything, so id 1 in a path points at a real object."""
        a = self.h("admin")
        zone = self.client.post("/api/zones", headers=a, json={"name": "Zone"}).json()
        self.client.post("/api/tables", headers=a, json={"name": "T1", "zone_id": zone["id"]})
        cat = self.client.post("/api/categories/", headers=a, json={"name": "Food", "printer_route": "food"}).json()
        item = self.client.post("/api/menu-items/", headers=a, json={
            "name": "Rice", "price": 3000, "category_id": cat["id"], "track_stock": True, "stock_qty": 50}).json()
        self.client.post("/api/orders/submit", headers=self.h("waiter"), json={
            "table_id": 1, "items": [{"menu_item_id": item["id"], "quantity": 1}]})
        self.client.post("/api/predefined-instructions", headers=a, json={"text": "No onion"})

    def close(self) -> None:
        self.main.app.dependency_overrides.clear()
        self.main.app.dependency_overrides.update(self._previous)
        print_jobs.configure()
        self.client.close()
        self.engine.dispose()


@pytest.fixture()
def rig(tmp_path, hw):
    r = FuzzRig(tmp_path)
    try:
        yield r
    finally:
        r.close()


def _fill_path(template: str, value: str) -> str:
    return re.sub(r"\{[^}]+\}", lambda _m: value, template)


def _baseline(case: RouteCase, spec: dict) -> tuple[dict, dict, object]:
    query = {p["name"]: sample(p["schema"], spec) for p in case.params
             if p["in"] == "query" and p.get("required")}
    body = sample(case.body_schema, spec) if case.body_schema else None
    return query, {}, body


def _check(res, label: str, failures: list[str]) -> None:
    snippet = res.text[:160].replace("\n", " ")
    if res.status_code >= 500:
        failures.append(f"{res.status_code} {label} -> {snippet}")
    elif LEAKS.search(res.text):
        failures.append(f"LEAK {res.status_code} {label} -> {LEAKS.search(res.text).group(0)}")


def _send(rig: FuzzRig, case: RouteCase, who: str | None, *, path=None, query=None, body=None,
          raw: bytes | None = None, files=None, data=None, headers=None):
    url = path or _fill_path(case.path, "1")
    hdrs = {**rig.h(who), **(headers or {})}
    if raw is not None:
        hdrs.setdefault("Content-Type", "application/json")
        return rig.client.request(case.method, url, params=query, content=raw, headers=hdrs)
    if files is not None or data is not None:
        return rig.client.request(case.method, url, params=query, data=data, files=files, headers=hdrs)
    if body is not None:
        return rig.client.request(case.method, url, params=query, content=_raw(body),
                                  headers={**hdrs, "Content-Type": "application/json"})
    return rig.client.request(case.method, url, params=query, headers=hdrs)


def fuzz_route(rig: FuzzRig, case: RouteCase, who: str | None) -> tuple[list[str], int]:
    spec = rig.main.app.openapi()
    failures: list[str] = []
    sent = 0
    query, _, body = _baseline(case, spec)

    def go(label, **kw):
        nonlocal sent
        sent += 1
        try:
            res = _send(rig, case, who, **kw)
        except Exception as exc:  # the client itself could not even send it -> not a server fault
            if "surrogate" in str(exc) or "NaN" in str(exc) or "Out of range" in str(exc):
                return
            failures.append(f"CLIENT-SIDE {label}: {exc!r}")
            return
        _check(res, f"{who or 'anon'} {case.id} [{label}]", failures)

    # baseline (valid-ish) + path hostile values
    go("baseline", query=query, body=body)
    for hv in ("0", "-1", "999999999999999999999", "abc", "' OR 1=1 --", XSS, "%00", BIG_BURMESE[:200],
               "../../etc/passwd", "1.5", "1e309"):
        if "{" in case.path:
            go(f"path={hv[:30]!r}", path=_fill_path(case.path, quote(hv, safe="")), query=query, body=body)

    # query-string hostility
    for p in case.params:
        if p["in"] != "query":
            continue
        for hv in HOSTILE_SMALL + ["abc", "1.5", "2026-13-45", "9999-99", "-1", "x" * 3000]:
            if isinstance(hv, (dict, list)):
                hv = json.dumps(hv)
            go(f"query {p['name']}={str(hv)[:24]!r}", query={**query, p["name"]: "" if hv is None else hv}, body=body)
        go(f"query {p['name']} missing", query={k: v for k, v in query.items() if k != p["name"]}, body=body)

    # whole-body hostility
    if case.body_kind == "json":
        for label, raw in (
            ("empty-object", b"{}"), ("array", b"[]"), ("null", b"null"), ("string", b'"x"'), ("number", b"123"),
            ("garbage", b"{not json"), ("empty", b""), ("deep-nesting", b"[" * 5000 + b"]" * 5000),
            ("deep-object", b'{"a":' * 3000 + b"1" + b"}" * 3000), ("bom", b"\xef\xbb\xbf{}"),
            ("invalid-utf8", b'{"name": "\xff\xfe"}'),
            ("huge", b'{"name": "' + b"A" * 2_000_000 + b'"}'),
        ):
            go(f"body {label}", query=query, raw=raw)
        go("form-encoded", query=query, data={"name": "x"})
        base = body if isinstance(body, dict) else {}
        for key in list(base):
            go(f"body missing {key}", query=query, body={k: v for k, v in base.items() if k != key})
            for hv in HOSTILE:
                go(f"body {key}={str(hv)[:24]!r}", query=query, body={**base, key: hv})
            nested = base[key]
            if isinstance(nested, list) and nested and isinstance(nested[0], dict):
                for sub in nested[0]:
                    for hv in HOSTILE_SMALL:
                        mutated = [{**nested[0], sub: hv}]
                        go(f"body {key}[0].{sub}={str(hv)[:20]!r}", query=query, body={**base, key: mutated})
    elif case.body_kind == "multipart":
        props = case.body_schema.get("properties", {}) if case.body_schema else {}
        file_fields = [k for k, v in props.items() if _resolve(v, spec).get("format") == "binary"
                       or any(_resolve(a, spec).get("format") == "binary" for a in _resolve(v, spec).get("anyOf", []))]
        form = {k: str(sample(v, spec)) for k, v in props.items() if k not in file_fields}
        # never a *valid* image extension: those are written into static/images of the repo
        evil_files = [("evil.exe", b"MZ\x90\x00"), ("../../x.svg", b"<svg onload=alert(1)>"), ("", b""), ("noext", b"x")]
        for field_name in file_fields or ["file"]:
            for fname, content in evil_files:
                go(f"multipart {field_name}={fname!r}", query=query, data=form, files={field_name: (fname, content, "image/png")})
        for key in form:
            for hv in HOSTILE_SMALL:
                if isinstance(hv, (dict, list)) or hv is None:
                    continue
                go(f"multipart {key}={str(hv)[:20]!r}", query=query, data={**form, key: hv})
        go("multipart empty", query=query, data={})
    return failures, sent


_SPEC_CASES: list[RouteCase] = []


def _cases() -> list[RouteCase]:
    if not _SPEC_CASES:
        import main

        _SPEC_CASES.extend(discover_routes(main.app))
    return _SPEC_CASES


def _route_ids() -> list:
    return [pytest.param(c, id=c.id) for c in _cases()]


class TestApiFuzz:
    def test_route_discovery_is_not_empty(self):
        ids = {c.id for c in _cases()}
        assert len(ids) >= 85, f"only {len(ids)} routes discovered"
        for must in ("POST /api/orders/submit", "PUT /api/orders/{order_id}/checkout",
                     "POST /api/menu-items/", "PUT /api/menu-items/{item_id}"):
            assert must in ids, must

    @pytest.mark.parametrize("case", _route_ids())
    def test_route_survives_hostile_input(self, rig, case):
        failures: list[str] = []
        total = 0
        for who in ("root", "waiter"):
            got, sent = fuzz_route(rig, case, who)
            failures += got
            total += sent
        got, sent = fuzz_route(rig, case, None)  # anonymous: must be refused, never crash
        failures += got
        total += sent
        unique = list(dict.fromkeys(failures))
        assert not unique, f"{case.id}: {len(unique)} failing probes of {total}:\n  - " + "\n  - ".join(unique[:12])


class TestSecurity:
    LOGIN_ATTACKS = ["' OR 1=1 --", "admin'--", "\" OR \"\"=\"", "'; DROP TABLE users;--", XSS, "*", "%", BIG_BURMESE]

    def test_sql_injection_cannot_log_in(self, rig):
        for attack in self.LOGIN_ATTACKS:
            for body in ({"username": attack, "password": attack, "device_id": "d"},
                         {"username": "admin", "password": attack, "device_id": "d"}):
                res = rig.client.post("/api/auth/login", json=body)
                assert res.status_code in (401, 422, 429), (attack, res.status_code, res.text[:100])
            res = rig.client.post("/api/auth/login-pin", json={"pin_code": attack, "device_id": "d"})
            assert res.status_code in (401, 422, 429), (attack, res.status_code, res.text[:100])
        # the users table survived
        assert rig.client.get("/api/admin/users", headers=rig.h("admin")).status_code == 200

    def test_tampered_tokens_are_rejected(self, rig):
        import base64
        import jwt as pyjwt

        good = rig.tokens["waiter"]
        head, payload, sig = good.split(".")

        def b64(obj) -> str:
            return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        forged = {
            "role-escalated, original signature": f"{head}.{b64({**claims, 'role': 'admin'})}.{sig}",
            "alg none": f"{b64({'alg': 'none', 'typ': 'JWT'})}.{b64({**claims, 'role': 'root'})}.",
            "wrong secret": pyjwt.encode({**claims, "role": "root"}, "not-the-secret-not-the-secret-123", algorithm="HS256"),
            "truncated": good[:-5],
            "garbage": "a.b.c",
            "empty": "",
            "sql": "' OR 1=1 --",
            "expired": pyjwt.encode({**claims, "exp": 1}, "not-the-secret-not-the-secret-123", algorithm="HS256"),
        }
        for label, token in forged.items():
            res = rig.client.get("/api/admin/users", headers={"Authorization": f"Bearer {token}"})
            assert res.status_code in (401, 403), f"{label}: {res.status_code} {res.text[:80]}"
        # a *waiter* token can never use admin routes, even untampered
        assert rig.client.get("/api/admin/users", headers=rig.h("waiter")).status_code == 403

    def test_anonymous_callers_are_refused_everywhere_except_public_routes(self, rig):
        spec = rig.main.app.openapi()
        open_routes = []
        for case in _cases():
            if (case.method, case.path) in PUBLIC or not case.path.startswith("/api"):
                continue  # HTML shells are public by design: they hold no data
            query, _, body = _baseline(case, spec)
            res = _send(rig, case, None, query=query, body=body) if body is not None \
                else _send(rig, case, None, query=query)
            if res.status_code not in (401, 403, 404, 405, 422):
                open_routes.append(f"{case.id} -> {res.status_code}")
            if res.status_code == 422 and case.body_kind:
                open_routes.append(f"{case.id} -> 422 before auth (validation ran for an anonymous caller)")
        assert not open_routes, "routes reachable without a token:\n  - " + "\n  - ".join(open_routes)

    def test_waiter_cannot_reach_admin_money_or_user_routes(self, rig):
        forbidden = [
            ("GET", "/api/admin/users"), ("DELETE", "/api/admin/users/2"), ("GET", "/api/reports/sales"),
            ("GET", "/api/reports/summary/today"), ("GET", "/api/reports/cancellations"),
            ("PUT", "/api/admin/receipt-settings"), ("POST", "/api/printers"), ("POST", "/api/menu-items/"),
            ("PUT", "/api/orders/1/checkout"), ("POST", "/api/root/admins"),
        ]
        for method, path in forbidden:
            res = rig.client.request(method, path, headers=rig.h("waiter"), json={})
            assert res.status_code in (403, 404, 405), f"waiter {method} {path} -> {res.status_code}"

    def test_static_and_image_routes_do_not_leak_files(self, rig):
        probes = [
            "/images/..%2f..%2f..%2fmain.py", "/images/%2e%2e/%2e%2e/main.py", "/images/....//....//main.py",
            "/static/../main.py", "/static/..%2fmain.py", "/static/%2e%2e/%2e%2e/main.py",
            "/static/..%5cmain.py", "/images/%00", "/images/..%5c..%5cmain.py", "/%2e%2e/main.py",
            "/static/../.env", "/static/../pos.db", "/static/../restaurant.db",
        ]
        for url in probes:
            res = rig.client.get(url)
            assert res.status_code in (400, 404, 405, 307, 308, 422), (url, res.status_code)
            assert "FastAPI(" not in res.text and "SECRET" not in res.text, url
            assert not res.content.startswith(b"SQLite format"), url

    def test_uploads_only_accept_image_extensions(self, rig):
        for name in ("shell.php", "x.html", "x.svg", "x.exe", "x", "x.png.php", "../../evil.py", ".png.exe"):
            res = rig.client.post("/api/upload", headers=rig.h("admin"),
                                  files={"file": (name, b"<script>alert(1)</script>", "image/png")})
            assert res.status_code in (400, 422), (name, res.status_code, res.text[:80])

    def test_errors_never_leak_internals(self, rig):
        for method, url in (("GET", "/api/nope"), ("POST", "/api/orders/submit"), ("PUT", "/api/orders/abc/checkout"),
                            ("GET", "/api/orders/1/../../etc/passwd"), ("TRACE", "/api/health"), ("GET", "/%ff")):
            res = rig.client.request(method, url, headers=rig.h("admin"))
            assert res.status_code < 500, (method, url, res.status_code)
            assert not LEAKS.search(res.text), (method, url, res.text[:120])

    def test_stored_hostile_strings_round_trip_as_inert_data(self, rig):
        a = rig.h("admin")
        payloads = [XSS, '"><img src=x onerror=alert(1)>', "' OR 1=1 --", BIG_BURMESE[:200], "'; DROP TABLE orders;--"]
        for i, bad in enumerate(payloads):
            cat = rig.client.post("/api/categories/", headers=a, json={"name": f"C{i}{bad}"[:80], "printer_route": "food"})
            assert cat.status_code in (200, 201, 422), cat.text[:100]
            item = rig.client.post("/api/menu-items/", headers=a, json={
                "name": bad, "price": 100, "category_id": 1, "description": bad})
            assert item.status_code in (200, 201), item.text[:100]
            assert item.headers["content-type"].startswith("application/json")
            assert item.json()["name"] == bad.strip()  # stored verbatim (escaping is the renderer's job) ...
            assert rig.client.get("/api/menu-items/", headers=a).status_code == 200
        # ... and the data layer is intact
        with rig.Session() as db:
            assert db.execute(text("SELECT COUNT(*) FROM orders")).scalar() >= 1
            assert db.execute(text("PRAGMA integrity_check")).scalar() == "ok"

    def test_a_poisoned_surrogate_can_no_longer_be_stored(self, rig):
        a = rig.h("admin")
        before = rig.client.get("/api/menu-items/", headers=a)
        assert before.status_code == 200
        bad = rig.client.post("/api/menu-items/", headers=a, content=b'{"name":"x\\ud800","price":1,"category_id":1}',
                              )
        assert bad.status_code == 422
        bad = rig.client.post("/api/menu-items/", headers={**a, "Content-Type": "application/json"},
                              content=b'{"name":"x\\ud800","price":1,"category_id":1}')
        assert bad.status_code == 422, bad.text
        ok = rig.client.post("/api/menu-items/", headers={**a, "Content-Type": "application/json"},
                             content='{"name":"emoji \\ud83d\\ude00 ok","price":1,"category_id":1}'.encode())
        assert ok.status_code in (200, 201), ok.text
        assert rig.client.get("/api/menu-items/", headers=a).status_code == 200  # reads still healthy

    def test_validation_errors_never_echo_a_500_for_nan_surrogates_or_depth(self, rig):
        h = {**rig.h("waiter"), "Content-Type": "application/json"}
        for raw in (b'{"table_id": NaN}', b'{"items": [{"quantity": Infinity}]}', b"[" * 4000 + b"]" * 4000,
                    b'{"order_id": "\\ud800"}'):
            res = rig.client.post("/api/orders/submit", content=raw, headers=h)
            assert res.status_code == 422, (raw[:30], res.status_code)


# ======================================================================================
# IDEMPOTENT SUBMIT (backend) -- the server half of "impatient waiter"
# ======================================================================================


class TestIdempotentSubmit:
    @staticmethod
    def _kitchen_jobs(shop, order_id) -> int:
        return sum(1 for j in shop.jobs(order_id) if j["kind"] == "kitchen")

    def _setup(self, shop):
        shop.configure()
        item = shop.item("Limited Rice", 3000, "food", track_stock=True, stock_qty=10)
        return item, shop.table("T1")

    def _stock(self, shop, item_id) -> int:
        with shop.Session() as db:
            return db.query(MenuItem).filter(MenuItem.id == item_id).one().stock_qty

    def test_a_retry_with_the_same_key_returns_the_first_order_and_does_nothing_else(self, shop):
        item, table = self._setup(shop)
        body = dict(table_id=table, client_request_id="key-1")
        first = shop.submit([shop.line(item, 2)], **body)
        assert first.status_code == 200, first.text
        jobs_after_first = self._kitchen_jobs(shop, first.json()["id"])
        assert jobs_after_first >= 1
        for _ in range(3):
            again = shop.submit([shop.line(item, 2)], **body)
            assert again.status_code == 200, again.text
            assert again.json()["id"] == first.json()["id"]
            assert again.json()["total_amount"] == first.json()["total_amount"]
        assert self._kitchen_jobs(shop, first.json()["id"]) == jobs_after_first, "duplicate kitchen tickets"
        assert self._stock(shop, item["id"]) == 8, "stock was used more than once"
        with shop.Session() as db:
            assert db.query(Order).count() == 1
            assert db.query(OrderItem).count() == 1
            assert float(db.query(Order).one().total_amount) == 6000.0

    def test_the_same_key_with_a_different_cart_is_refused(self, shop):
        item, table = self._setup(shop)
        ok = shop.submit([shop.line(item, 1)], table_id=table, client_request_id="key-2")
        assert ok.status_code == 200
        clash = shop.submit([shop.line(item, 5)], table_id=table, client_request_id="key-2")
        assert clash.status_code == 409, clash.text
        assert self._stock(shop, item["id"]) == 9

    def test_without_a_key_nothing_changes_for_old_clients(self, shop):
        item, table = self._setup(shop)
        a = shop.submit([shop.line(item, 1)], table_id=table)
        b = shop.submit([shop.line(item, 1)], table_id=table)
        assert a.status_code == b.status_code == 200
        assert a.json()["id"] != b.json()["id"]

    def test_keys_are_per_user_and_validated(self, shop):
        item, table = self._setup(shop)
        a = shop.submit([shop.line(item, 1)], table_id=table, client_request_id="shared", role="waiter")
        b = shop.submit([shop.line(item, 1)], table_id=table, client_request_id="shared", role="cashier")
        assert a.json()["id"] != b.json()["id"]
        for bad in ("", "x" * 65, 123, ["k"], {"k": 1}):
            res = shop.submit([shop.line(item, 1)], table_id=table, client_request_id=bad)
            assert res.status_code == 422, (bad, res.status_code)

    def test_a_failed_submit_does_not_burn_the_key(self, shop):
        item, table = self._setup(shop)
        too_many = shop.submit([shop.line(item, 99)], table_id=table, client_request_id="key-3")
        assert too_many.status_code == 400
        retry = shop.submit([shop.line(item, 1)], table_id=table, client_request_id="key-3")
        assert retry.status_code == 200, retry.text  # nothing was recorded for the refused attempt

    def test_takeaway_append_retry_adds_the_items_once(self, shop):
        item, _ = self._setup(shop)
        first = shop.submit([shop.line(item, 1)], order_type="takeaway", customer_name="Walk-in")
        oid = first.json()["id"]
        for _ in range(3):
            res = shop.submit([shop.line(item, 2)], order_type="takeaway", order_id=oid, client_request_id="append-1")
            assert res.status_code == 200, res.text
            assert res.json()["id"] == oid
        with shop.Session() as db:
            assert db.query(OrderItem).filter(OrderItem.order_id == oid).count() == 2
        assert self._stock(shop, item["id"]) == 7

    def test_simultaneous_identical_submits_create_exactly_one_order(self, shop):
        item, table = self._setup(shop)
        shop.headers("waiter")  # log in once up-front (a login inside a thread would revoke the others)
        results = []

        def fire(_):
            return shop.submit([shop.line(item, 1)], table_id=table, client_request_id="race-1")

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(fire, range(6)))
        codes = sorted(r.status_code for r in results)
        assert codes == [200] * 6, codes
        assert len({r.json()["id"] for r in results}) == 1
        assert self._stock(shop, item["id"]) == 9
        with shop.Session() as db:
            assert db.query(Order).count() == 1

    def test_simultaneous_checkouts_charge_once(self, shop):
        item, table = self._setup(shop)
        oid = shop.submit([shop.line(item, 1)], table_id=table).json()["id"]
        shop.headers("cashier")

        def pay(_):
            return shop.checkout(oid, payment_method="cash", amount_tendered=5000, issue_receipt=False)

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(pay, range(6)))
        codes = sorted(r.status_code for r in results)
        assert codes.count(200) == 1 and all(c == 400 for c in codes if c != 200), codes
        assert shop.order_row(oid)["status"] == "paid"
        with shop.Session() as db:
            assert db.execute(text("SELECT COUNT(*) FROM orders WHERE voucher_seq IS NOT NULL")).scalar() == 1


# ======================================================================================
# 2. "IMPATIENT WAITER" -- UI CHAOS + NETWORK FAULT INJECTION (Playwright)
# ======================================================================================

from playwright.sync_api import expect  # noqa: E402

from test_02_ui_click_sync import (  # noqa: E402,F401
    FAULT_NOISE, VIEWPORTS, VP, Gate, assert_no_overlay, browser_module, click, expect_table_free,
    expect_table_occupied, money, open_cashier_bill, select_table, session, ui_server,
    wait_cashier_ready, wait_menu_rows, wait_waiter_ready, waiter_add_item,
)

OFFLINE_NOISE = FAULT_NOISE + (r"net::ERR_INTERNET_DISCONNECTED", r"WebSocket", r"ERR_")
SUBMIT_URL = "**/api/orders/submit"


def active(srv, table_id: int) -> list:
    """Unpaid orders on a table ([] when there are none; the API answers 404 then)."""
    res = srv.api("GET", f"/api/orders/active-by-table/{table_id}")
    if res.status_code == 404:
        return []
    assert res.status_code == 200, res.text
    data = res.json()
    return data if isinstance(data, list) else ([data] if data else [])


def kitchen_jobs(srv, order_id: int) -> int:
    res = srv.api("GET", f"/api/orders/{order_id}/print-jobs")
    assert res.status_code == 200, res.text
    return sum(1 for j in res.json() if j["kind"] == "kitchen")


def receipt_jobs(srv, order_id: int) -> int:
    res = srv.api("GET", f"/api/orders/{order_id}/print-jobs")
    return sum(1 for j in res.json() if j["kind"] == "receipt")


def rage(page, selector: str, times: int = 3, gap_ms: int = 50, *, defeat_disabled: bool = False) -> float:
    """`times` real DOM clicks, `gap_ms` apart (3 x 50 ms = 100 ms < 150 ms). Returns elapsed ms.

    `defeat_disabled` also strips the `disabled` attribute before every click, so only the
    script's own in-flight guard (not the button state) stands between the user and a duplicate.
    """
    return page.evaluate(
        """async ([sel, times, gap, defeat]) => {
          const t0 = performance.now();
          for (let i = 0; i < times; i++) {
            const el = document.querySelector(sel);
            if (defeat && el) el.disabled = false;
            if (el) el.click();
            if (i < times - 1) await new Promise(r => setTimeout(r, gap));
          }
          return performance.now() - t0;
        }""",
        [selector, times, gap_ms, defeat_disabled],
    )


def stage_cart(page, gate, srv, tbl, item_id, *, extra_plus: int = 0):
    wait_waiter_ready(page)
    select_table(page, gate, tbl["id"])
    waiter_add_item(page, gate, item_id, extra_plus=extra_plus)
    expect(page.locator("#submit-order")).to_be_enabled()


class TestImpatientWaiter:
    @pytest.fixture(autouse=True)
    def hw(self):
        """Override the in-process printer mock: the UI server is a *separate* process with its
        own mocks (see LAUNCHER), and patching `socket` here would break the HTTP client."""
        yield

    # ---- rage clicks ---------------------------------------------------------------

    @VP
    @pytest.mark.parametrize("defeat_disabled", [False, True], ids=["button-state", "script-guard-only"])
    def test_triple_tap_submit_creates_one_order_one_ticket(self, browser_module, ui_server, vp, defeat_disabled):
        srv = ui_server
        item = srv.fresh_item(srv.uid("Rage"), 700, stock=20)
        control = srv.fresh_table()
        control_order = srv.submit(control["id"], [(item["id"], 2)])
        control_jobs = kitchen_jobs(srv, control_order["id"])
        tbl = srv.fresh_table()

        with session(browser_module, srv, vp, "waiter", "/waiter", allow=FAULT_NOISE) as (page, gate):
            requests: list[str] = []
            page.on("request", lambda r: requests.append(r.url) if r.method == "POST" and r.url.endswith("/api/orders/submit") else None)
            stage_cart(page, gate, srv, tbl, item["id"], extra_plus=1)  # quantity 2

            def slow(route):  # a sluggish server: the clicks all land while the first call is in flight
                page.wait_for_timeout(500)
                route.continue_()

            page.route(SUBMIT_URL, slow)
            elapsed = rage(page, "#submit-order", 3, 50, defeat_disabled=defeat_disabled)
            assert elapsed < 400, f"clicks were not rapid enough to be a rage-click test: {elapsed:.0f} ms"
            expect_table_occupied(page, tbl["id"], timeout=5000)
            page.unroute(SUBMIT_URL)
            gate.check("after rage submit")

            assert len(requests) == 1, f"{len(requests)} submit requests left the browser"
            orders = active(srv, tbl["id"])
            assert len(orders) == 1, f"{len(orders)} orders created by 3 taps"
            assert kitchen_jobs(srv, orders[0]["id"]) == control_jobs, "duplicate kitchen tickets"
            assert srv.item(item["id"])["stock_qty"] == 20 - 2 - 2, "stock used more than once"  # control + this one
            assert srv.order_details(orders[0]["id"])["breakdown_grand_total"] == 1400
            expect(page.locator("#cart-list")).to_contain_text("empty", ignore_case=True)
            assert_no_overlay(page, "after rage submit")

    @VP
    def test_triple_tap_confirm_payment_charges_once(self, browser_module, ui_server, vp):
        srv = ui_server
        seed = srv.seed
        control = srv.fresh_table()
        c_order = srv.submit(control["id"], [(seed["items"]["dish"], 1)])
        c_pay = srv.api("PUT", f"/api/orders/checkout-by-table/{control['id']}", json={
            "payment_method": "cash", "amount_tendered": 5000, "issue_receipt": True})
        assert c_pay.status_code == 200, c_pay.text
        control_receipts = receipt_jobs(srv, c_order["id"])

        tbl = srv.fresh_table()
        first = srv.submit(tbl["id"], [(seed["items"]["dish"], 1)])
        second = srv.submit(tbl["id"], [(seed["items"]["drink"], 2)])
        total = 1000 + 2 * 500
        with session(browser_module, srv, vp, "cashier", "/counter?tab=cashier", allow=FAULT_NOISE) as (page, gate):
            requests: list[str] = []
            page.on("request", lambda r: requests.append(r.url) if r.method == "PUT" and "/checkout" in r.url else None)
            wait_cashier_ready(page)
            open_cashier_bill(page, gate, tbl["id"])
            page.fill("#amount-tendered", "5000")

            def slow(route):
                page.wait_for_timeout(500)
                route.continue_()

            page.route("**/api/orders/checkout-by-table/**", slow)
            rage(page, "#btn-process-payment", 3, 50, defeat_disabled=True)
            expect_table_free(page, tbl["id"], cashier=True, timeout=6000)
            page.unroute("**/api/orders/checkout-by-table/**")
            gate.check("after rage payment")

            assert len(requests) == 1, f"{len(requests)} checkout requests left the browser"
            paid = [srv.order_details(o["id"] if "id" in o else o["order_id"]) for o in (first, second)]
            assert {p["status"] for p in paid} == {"paid"}
            assert len({p["voucher_no"] for p in paid}) == 1
            assert sum(p["breakdown_grand_total"] for p in paid) == total, "charged more or less than the bill"
            assert receipt_jobs(srv, first["id"]) + receipt_jobs(srv, second["id"]) <= max(control_receipts, 1) * 1
            assert_no_overlay(page, "after rage payment")

    def test_two_cashiers_confirming_the_same_bill_charge_it_once(self, browser_module, ui_server):
        srv = ui_server
        tbl = srv.fresh_table()
        order = srv.submit(tbl["id"], [(srv.seed["items"]["dish"], 1)])
        a = browser_module.new_context(**VIEWPORTS["desktop"])
        b = browser_module.new_context(**VIEWPORTS["mobile"])
        try:
            pages = []
            for ctx in (a, b):
                ctx.set_default_timeout(8000)
                token, user = srv.login("cashier")
                ctx.add_init_script(
                    f"localStorage.setItem('pos_token', {json.dumps(token)});"
                    f"localStorage.setItem('pos_user', {json.dumps(json.dumps(user))});"
                )
                pg = ctx.new_page()
                g = Gate(pg, FAULT_NOISE)
                pg.goto(f"{srv.base}/counter?tab=cashier", wait_until="domcontentloaded")
                wait_cashier_ready(pg)
                open_cashier_bill(pg, g, tbl["id"])
                pg.fill("#amount-tendered", "5000")
                pages.append(pg)
            # the second login revoked the first device's token only if device ids matched; both are separate
            for pg in pages:
                pg.evaluate("document.getElementById('btn-process-payment').click()")
            for pg in pages:
                pg.wait_for_timeout(1200)
            d = srv.order_details(order["id"])
            assert d["status"] == "paid"
            assert srv.table_status(tbl["id"]) == "available"
            assert d["breakdown_grand_total"] == 1000
            assert d["voucher_no"]
        finally:
            a.close()
            b.close()

    # ---- reload / back ---------------------------------------------------------------

    @VP
    def test_reload_mid_cart_recovers_cleanly_and_submits_once(self, browser_module, ui_server, vp):
        srv = ui_server
        item = srv.fresh_item(srv.uid("Reload"), 400, stock=9)
        tbl = srv.fresh_table()
        with session(browser_module, srv, vp, "waiter", "/waiter", allow=FAULT_NOISE) as (page, gate):
            stage_cart(page, gate, srv, tbl, item["id"])
            page.reload(wait_until="domcontentloaded")
            wait_waiter_ready(page)
            gate.check("after reload")
            assert_no_overlay(page, "after reload")
            assert active(srv, tbl["id"]) == [], "a half-built cart must never become an order"
            expect(page.locator("#submit-order")).to_be_disabled()
            expect(page.locator("#cart-list")).to_contain_text("empty", ignore_case=True)
            assert srv.item(item["id"])["stock_qty"] == 9
            # start again and finish: exactly one order
            stage_cart(page, gate, srv, tbl, item["id"])
            click(gate, page.locator("#submit-order"), "Submit after reload")
            expect_table_occupied(page, tbl["id"])
            assert len(active(srv, tbl["id"])) == 1
            assert srv.item(item["id"])["stock_qty"] == 8

    @VP
    def test_reload_racing_a_submit_never_duplicates(self, browser_module, ui_server, vp):
        srv = ui_server
        item = srv.fresh_item(srv.uid("Race"), 450, stock=9)
        tbl = srv.fresh_table()
        with session(browser_module, srv, vp, "waiter", "/waiter", allow=FAULT_NOISE + OFFLINE_NOISE) as (page, gate):
            stage_cart(page, gate, srv, tbl, item["id"])

            def slow(route):
                page.wait_for_timeout(300)
                try:
                    route.continue_()
                except Exception:  # noqa: BLE001  (page already navigated away)
                    pass

            page.route(SUBMIT_URL, slow)
            page.evaluate("document.getElementById('submit-order').click()")
            page.reload(wait_until="domcontentloaded")  # the request may or may not have reached the server
            page.unroute(SUBMIT_URL)
            wait_waiter_ready(page)
            page.wait_for_timeout(800)
            orders = active(srv, tbl["id"])
            assert len(orders) <= 1, f"{len(orders)} orders after reload racing a submit"
            if orders:  # saved: UI must say so, with one ticket and one unit of stock used
                expect_table_occupied(page, tbl["id"])
                assert srv.item(item["id"])["stock_qty"] == 8
            else:       # never saved: table is free and stock untouched
                expect_table_free(page, tbl["id"])
                assert srv.item(item["id"])["stock_qty"] == 9
            assert_no_overlay(page, "after reload race")
            expect(page.locator("#submit-order")).to_be_disabled()

    def test_back_button_after_payment_resubmits_nothing(self, browser_module, ui_server):
        srv = ui_server
        tbl = srv.fresh_table()
        order = srv.submit(tbl["id"], [(srv.seed["items"]["dish"], 1)])
        with session(browser_module, srv, "desktop", "cashier", "/waiter", allow=FAULT_NOISE) as (page, gate):
            wait_waiter_ready(page)
            page.goto(f"{srv.base}/counter?tab=cashier", wait_until="domcontentloaded")
            wait_cashier_ready(page)
            open_cashier_bill(page, gate, tbl["id"])
            page.fill("#amount-tendered", "5000")
            with page.expect_response(lambda r: "/checkout" in r.url) as resp:
                click(gate, page.locator("#btn-process-payment"), "Confirm Payment")
            assert resp.value.status == 200
            expect_table_free(page, tbl["id"], cashier=True, timeout=5000)
            before = srv.order_details(order["id"])

            page.go_back(wait_until="domcontentloaded")          # Back right after paying
            assert "/waiter" in page.url
            wait_waiter_ready(page)
            page.go_forward(wait_until="domcontentloaded")       # and Forward again
            click(gate, page.locator("#tab-cashier"), "cashier tab after forward")  # ?tab= is consumed on load
            wait_cashier_ready(page)
            page.go_back(wait_until="domcontentloaded")
            page.reload(wait_until="domcontentloaded")
            wait_waiter_ready(page)
            gate.check("after back/forward/reload")

            after = srv.order_details(order["id"])
            assert after == before, "paying twice changed the order"
            assert after["status"] == "paid"
            assert srv.table_status(tbl["id"]) == "available"
            assert active(srv, tbl["id"]) == []
            expect(page.locator("#submit-order")).to_be_disabled()
            assert_no_overlay(page, "after back button")
            assert receipt_jobs(srv, order["id"]) <= 1

    # ---- Wi-Fi drop & recovery --------------------------------------------------------

    @VP
    def test_wifi_drop_during_submit_shows_error_keeps_cart_and_recovers(self, browser_module, ui_server, vp):
        srv = ui_server
        item = srv.fresh_item(srv.uid("Wifi"), 520, stock=9)
        tbl = srv.fresh_table()
        other = srv.fresh_table()
        with session(browser_module, srv, vp, "waiter", "/waiter", allow=FAULT_NOISE + OFFLINE_NOISE) as (page, gate):
            ctx = page.context
            stage_cart(page, gate, srv, tbl, item["id"])
            banner = page.locator("#ws-connection-banner")

            ctx.set_offline(True)
            expect(banner).to_be_visible(timeout=5000)                       # clear, persistent indicator
            expect(banner).to_contain_text("reconnecting", ignore_case=True)
            click(gate, page.locator("#submit-order"), "Submit while offline")
            expect(page.locator("#toast-container")).to_contain_text(re.compile("fetch|offline|network|failed", re.I), timeout=5000)
            expect(page.locator("#submit-order")).to_be_enabled(timeout=3000)  # not frozen
            assert page.locator("#cart-list li").count() == 1, "cart must survive an offline submit"
            assert active(srv, tbl["id"]) == [], "nothing may be saved while offline"

            ctx.set_offline(False)
            expect(banner).to_be_hidden(timeout=15000)                        # reconnect indicator clears
            click(gate, page.locator("#submit-order"), "Submit after Wi-Fi is back")
            expect_table_occupied(page, tbl["id"], timeout=5000)
            assert len(active(srv, tbl["id"])) == 1
            assert srv.item(item["id"])["stock_qty"] == 8

            # live updates resumed: another device's order appears here without a reload
            srv.submit(other["id"], [(item["id"], 1)])
            expect_table_occupied(page, other["id"], timeout=8000)

    @VP
    def test_lost_response_then_retap_does_not_duplicate_the_order(self, browser_module, ui_server, vp):
        """The request reaches the server, the Wi-Fi dies before the answer comes back."""
        srv = ui_server
        item = srv.fresh_item(srv.uid("Lost"), 610, stock=9)
        control = srv.fresh_table()
        control_order = srv.submit(control["id"], [(item["id"], 1)])
        control_jobs = kitchen_jobs(srv, control_order["id"])
        tbl = srv.fresh_table()
        with session(browser_module, srv, vp, "waiter", "/waiter", allow=FAULT_NOISE + OFFLINE_NOISE) as (page, gate):
            stage_cart(page, gate, srv, tbl, item["id"])

            def lose_response(route):
                route.fetch()      # server really processes it ...
                route.abort()      # ... but the answer never arrives

            page.route(SUBMIT_URL, lose_response)
            click(gate, page.locator("#submit-order"), "Submit (response lost)")
            expect(page.locator("#toast-container")).to_contain_text(re.compile("fetch|failed|network", re.I), timeout=5000)
            expect(page.locator("#submit-order")).to_be_enabled(timeout=3000)
            assert page.locator("#cart-list li").count() == 1, "waiter still sees the cart and will tap again"
            assert len(active(srv, tbl["id"])) == 1, "the first request was saved server-side"
            page.unroute(SUBMIT_URL)

            click(gate, page.locator("#submit-order"), "Submit again")
            expect(page.locator("#cart-list")).to_contain_text("empty", ignore_case=True, timeout=5000)
            orders = active(srv, tbl["id"])
            assert len(orders) == 1, f"{len(orders)} orders after a retry of a lost response"
            assert kitchen_jobs(srv, orders[0]["id"]) == control_jobs, "duplicate kitchen tickets"
            assert srv.item(item["id"])["stock_qty"] == 9 - 1 - 1, "stock used twice"
            assert srv.order_details(orders[0]["id"])["breakdown_grand_total"] == 610

    @VP
    def test_websocket_drop_shows_reconnecting_then_resumes_live_updates(self, browser_module, ui_server, vp):
        srv = ui_server
        item = srv.fresh_item(srv.uid("Ws"), 330)
        t_during, t_after = srv.fresh_table(), srv.fresh_table()
        with session(browser_module, srv, vp, "waiter", "/waiter", allow=FAULT_NOISE + OFFLINE_NOISE) as (page, gate):
            ctx = page.context
            wait_waiter_ready(page)
            page.wait_for_timeout(500)  # WebSocket is up
            banner = page.locator("#ws-connection-banner")
            assert banner.count() == 0 or banner.get_attribute("data-state") != "reconnecting"

            ctx.set_offline(True)
            # a real Wi-Fi drop also kills the established socket; Chromium keeps it open under
            # emulation, so close it the way the OS would
            page.evaluate("() => { try { if (typeof waiterWs !== 'undefined' && waiterWs) waiterWs.close(); } catch (e) {} }")
            expect(banner).to_be_visible(timeout=6000)
            expect(banner).to_contain_text("reconnecting", ignore_case=True)
            srv.submit(t_during["id"], [(item["id"], 1)])        # happens while this phone is offline
            page.wait_for_timeout(1200)

            ctx.set_offline(False)
            expect(banner).to_be_hidden(timeout=15000)
            expect_table_occupied(page, t_during["id"], timeout=10000)   # missed event recovered by resync
            srv.submit(t_after["id"], [(item["id"], 1)])                  # live push works again
            expect_table_occupied(page, t_after["id"], timeout=6000)
            gate.check("after reconnect")
            assert_no_overlay(page, "after reconnect")

    @VP
    def test_wifi_drop_during_payment_keeps_bill_open_and_recovers(self, browser_module, ui_server, vp):
        srv = ui_server
        tbl = srv.fresh_table()
        order = srv.submit(tbl["id"], [(srv.seed["items"]["dish"], 1)])
        with session(browser_module, srv, vp, "cashier", "/counter?tab=cashier", allow=FAULT_NOISE + OFFLINE_NOISE) as (page, gate):
            ctx = page.context
            wait_cashier_ready(page)
            open_cashier_bill(page, gate, tbl["id"])
            page.fill("#amount-tendered", "5000")
            ctx.set_offline(True)
            click(gate, page.locator("#btn-process-payment"), "Confirm Payment (offline)")
            expect(page.locator("#toast-container")).to_contain_text(re.compile("fail|network|fetch", re.I), timeout=5000)
            expect(page.locator("#btn-process-payment")).to_be_enabled(timeout=5000)
            expect(page.locator("#btn-process-payment")).not_to_have_text(re.compile("Processing"))
            assert srv.order_details(order["id"])["status"] != "paid"
            ctx.set_offline(False)
            page.wait_for_timeout(500)
            if page.locator("#receipt-container").is_hidden():
                open_cashier_bill(page, gate, tbl["id"])
                page.fill("#amount-tendered", "5000")
            click(gate, page.locator("#btn-process-payment"), "Confirm Payment (online)")
            expect_table_free(page, tbl["id"], cashier=True, timeout=6000)
            assert srv.order_details(order["id"])["status"] == "paid"


# ======================================================================================
# STORED XSS -- hostile text saved through the API must render as inert text in every screen
# ======================================================================================

XSS_IMG = '<img src=x onerror="window.__xss=(window.__xss||0)+1">'
XSS_SVG = '<svg onload="window.__xss=(window.__xss||0)+1">'
XSS_TAG = "<script>window.__xss=(window.__xss||0)+1</script>"
XSS_QUOTE = "\"'><b onmouseover=window.__xss=1>x</b>"


class TestStoredXss:
    @pytest.fixture(autouse=True)
    def hw(self):  # see TestImpatientWaiter.hw
        yield

    @staticmethod
    def _plant(srv) -> dict:
        """Hostile text in every user-editable field; returns what the screens should show."""
        zone = srv.api("POST", "/api/zones", json={"name": f"Z{XSS_IMG}"[:80]})
        zid = zone.json()["id"] if zone.status_code == 200 else srv.seed["zones"]["main"]
        table = srv.api("POST", "/api/tables", json={"name": f"T{XSS_SVG}"[:60], "zone_id": zid})
        cat = srv.api("POST", "/api/categories/", json={"name": f"C{XSS_IMG}"[:80], "printer_route": "food"})
        cid = cat.json()["id"] if cat.status_code == 200 else srv.seed["categories"]["mains"]
        item = srv.api("POST", "/api/menu-items/", json={
            "name": f"I{XSS_IMG}", "price": 900, "category_id": cid, "description": XSS_TAG + XSS_SVG,
            "modifiers_config": [{"group": f"G{XSS_SVG}", "is_required": False,
                                  "options": [{"name": f"O{XSS_IMG}", "price": 100}]}]})
        assert item.status_code == 200, item.text
        srv.api("POST", "/api/predefined-instructions", json={"text": f"P{XSS_IMG}"})
        out = {"item_id": item.json()["id"], "table_id": table.json()["id"] if table.status_code == 200 else None}
        # orders carrying hostile customer / note text
        if out["table_id"]:
            sub = srv.api("POST", "/api/orders/submit", json={
                "table_id": out["table_id"], "items": [{
                    "menu_item_id": out["item_id"], "quantity": 1, "note": XSS_IMG + XSS_QUOTE}]})
            assert sub.status_code == 200, sub.text
            out["order_id"] = sub.json()["id"]
        take = srv.api("POST", "/api/orders/submit", json={
            "order_type": "takeaway", "customer_name": XSS_IMG, "items": [{
                "menu_item_id": srv.seed["items"]["drink"], "quantity": 1, "note": XSS_SVG}]})
        assert take.status_code == 200, take.text
        out["takeaway_id"] = take.json()["id"]
        pay = srv.api("PUT", f"/api/orders/{out['takeaway_id']}/checkout", json={
            "payment_method": "cash", "amount_tendered": 5000, "issue_receipt": False})
        assert pay.status_code == 200, pay.text
        out["takeaway_voucher"] = pay.json()["voucher_no"]
        return out

    @staticmethod
    def _assert_inert(page, where: str) -> None:
        page.wait_for_timeout(300)
        fired = page.evaluate("window.__xss || 0")
        assert fired == 0, f"[{where}] stored XSS EXECUTED ({fired}x)"
        live = page.evaluate(
            """() => ({
              imgs: document.querySelectorAll('img[src="x"]').length,
              svgs: document.querySelectorAll('svg[onload]').length,
              handlers: document.querySelectorAll('[onerror],[onmouseover],[onload]').length,
              injected: Array.from(document.querySelectorAll('script')).filter(s => s.textContent.includes('__xss')).length,
            })"""
        )
        assert not any(live.values()), f"[{where}] hostile markup became real DOM: {live}"

    @VP
    def test_hostile_text_is_displayed_literally_and_never_runs(self, browser_module, ui_server, vp):
        srv = ui_server
        planted = self._plant(srv)
        guard = "window.__xss = 0; window.alert = () => { window.__xss++; };"
        allow = FAULT_NOISE + (r"onerror", r"Refused", r"ERR_")

        # waiter: menu grid, categories, zones/tables, cart, notes, table details
        token, user = srv.login("waiter")
        ctx = browser_module.new_context(**VIEWPORTS[vp])
        ctx.set_default_timeout(8000)
        ctx.add_init_script(guard + f"localStorage.setItem('pos_token', {json.dumps(token)});"
                            f"localStorage.setItem('pos_user', {json.dumps(json.dumps(user))});")
        try:
            page = ctx.new_page()
            gate = Gate(page, allow)
            page.goto(f"{srv.base}/waiter", wait_until="domcontentloaded")
            wait_waiter_ready(page)
            page.wait_for_timeout(500)
            body = page.locator("body").inner_text()
            assert "<img src=x" in body or "<svg onload" in body, "hostile text was not rendered at all (vacuous test)"
            self._assert_inert(page, "waiter menu/tables")
            if planted.get("table_id"):
                card = page.locator(f'#table-cards .table-card[data-table-id="{planted["table_id"]}"]')
                if card.count():
                    click(gate, card, "hostile table")
                    page.wait_for_timeout(500)
                    self._assert_inert(page, "waiter table details")
            close = page.locator("#active-order-modal-close")
            if close.count() and close.is_visible():
                click(gate, close, "close table details")
            fresh = srv.fresh_table()
            page.wait_for_timeout(1500)  # live update brings the new table in
            add = page.locator(f'#menu-grid .add-to-cart-btn[data-id="{planted["item_id"]}"]')
            if add.count():
                select_table(page, gate, fresh["id"])
                add.scroll_into_view_if_needed()
                escaped = page.evaluate(
                    """() => Array.from(document.querySelectorAll('#menu-grid [data-menu-card-id]')).filter(card => {
                      const c = card.getBoundingClientRect();
                      const b = card.querySelector('.add-to-cart-btn').getBoundingClientRect();
                      return b.left < c.left - 1 || b.right > c.right + 1 || b.bottom > c.bottom + 1;
                    }).map(card => card.dataset.menuCardId)"""
                )
                assert not escaped, f"a long unbroken name pushed the + button out of its card: {escaped}"
                click(gate, add, "add hostile item")
                page.wait_for_timeout(300)
                self._assert_inert(page, "waiter modifier modal")
            gate.errors = [e for e in gate.errors if "onerror" not in e]
        finally:
            ctx.close()

        # counter (admin): every tab, plus the order-history and table-dashboard pages
        token, user = srv.login("admin")
        ctx = browser_module.new_context(**VIEWPORTS[vp])
        ctx.set_default_timeout(8000)
        ctx.add_init_script(guard + f"localStorage.setItem('pos_token', {json.dumps(token)});"
                            f"localStorage.setItem('pos_user', {json.dumps(json.dumps(user))});")
        try:
            page = ctx.new_page()
            gate = Gate(page, allow)
            page.goto(f"{srv.base}/counter", wait_until="domcontentloaded")
            page.wait_for_selector("#tab-menu")
            for tab in page.locator("button.tab-btn[id^='tab-']").all():
                tab_id = tab.get_attribute("id")
                if tab.is_visible():
                    click(gate, tab, tab_id)
                    page.wait_for_timeout(500)
                    self._assert_inert(page, f"counter {tab_id}")
            # cashier bill with the hostile table
            if planted.get("table_id"):
                click(gate, page.locator("#tab-cashier"), "cashier tab")
                wait_cashier_ready(page)
                card = page.locator(f'#cashier-tables-grid .cashier-table-card[data-cashier-table-id="{planted["table_id"]}"]')
                if card.count():
                    click(gate, card, "hostile cashier table")
                    page.wait_for_timeout(500)
                    self._assert_inert(page, "cashier bill")
            for path in ("/order-history", "/table-dashboard", "/cashier/history"):
                page.goto(f"{srv.base}{path}", wait_until="domcontentloaded")
                page.wait_for_timeout(1200)
                self._assert_inert(page, path)
                if path == "/order-history":
                    page.select_option("#history-view-mode", "vouchers")
                    btn = page.locator(
                        f'#history-vouchers-body [data-view-voucher="{planted["takeaway_voucher"]}"]'
                    )
                    btn.wait_for(state="visible", timeout=8000)
                    click(gate, btn, "voucher view details")
                    page.wait_for_function(
                        "() => { const b = document.getElementById('history-detail-body');"
                        " const m = document.getElementById('history-detail-modal');"
                        " return m && !m.classList.contains('hidden') && b && !b.innerText.includes('Loading'); }",
                        timeout=8000,
                    )
                    modal_text = page.locator("#history-detail-body").inner_text()
                    assert "<img src=x" in modal_text or "<svg onload" in modal_text
                    self._assert_inert(page, "order-history voucher details")
            gate.errors = [e for e in gate.errors if "onerror" not in e]
        finally:
            ctx.close()
