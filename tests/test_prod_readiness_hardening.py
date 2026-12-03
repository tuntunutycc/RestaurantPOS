"""Production-readiness hardening tests (B2, B3, B4, B6, integer Kyat rounding, quick wins).

All tests use isolated tmp_path / in-memory databases and never touch the repo's pos.db.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event

from auth import hash_password
from database import APP_ROOT, resolve_database_url, resolve_sqlite_db_path
from models import Category, MenuItem, Table, User, Zone
from scripts import backup_db
from services.login_throttle import login_throttle
from services.money import percent_of_kyat, round_kyat

REPO = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# B2 — Safe Daily SQLite Backup & Restore Verification
# ---------------------------------------------------------------------------


def _seed_wal_sqlite(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("CREATE TABLE sales (id INTEGER PRIMARY KEY, item TEXT NOT NULL, total INTEGER NOT NULL)")
        conn.execute("INSERT INTO sales (item, total) VALUES ('Mohinga', 2500)")
        conn.execute("INSERT INTO sales (item, total) VALUES ('Tea', 1000)")
        conn.commit()
    finally:
        conn.close()


def test_b2_wal_online_backup_integrity_prune_and_restore(tmp_path: Path):
    source = tmp_path / "shop.db"
    backup_dir = tmp_path / "backups"
    _seed_wal_sqlite(source)

    # Keep an active writer open in WAL mode with uncheckpointed WAL frames
    # so only sqlite3.Connection.backup() captures the consistent committed state.
    live_conn = sqlite3.connect(str(source), timeout=30.0)
    try:
        live_conn.execute("PRAGMA wal_autocheckpoint=0")
        live_conn.execute("INSERT INTO sales (item, total) VALUES ('Shan Noodle', 3500)")
        live_conn.commit()

        fixed_now = datetime(2026, 12, 3, 3, 0, 0, tzinfo=timezone.utc)
        old_backup = backup_dir / "shop.backup-20261001-030000.db"
        recent_backup = backup_dir / "shop.backup-20261125-030000.db"
        unrelated_file = backup_dir / "notes.txt"
        backup_dir.mkdir(parents=True, exist_ok=True)
        old_backup.write_bytes(b"placeholder")
        recent_backup.write_bytes(b"placeholder")
        unrelated_file.write_text("keep me", encoding="utf-8")

        old_ts = (fixed_now - timedelta(days=31)).timestamp()
        recent_ts = (fixed_now - timedelta(days=8)).timestamp()
        os.utime(old_backup, (old_ts, old_ts))
        os.utime(recent_backup, (recent_ts, recent_ts))

        created, pruned = backup_db.backup_sqlite(
            source,
            backup_dir,
            keep_days=30,
            now=fixed_now,
        )
    finally:
        live_conn.close()

    assert created.is_file()
    assert created.name.startswith("shop.backup-20261203-030000")
    assert backup_db.verify_integrity(created) == ["ok"]
    assert old_backup in pruned
    assert not old_backup.exists()
    assert recent_backup.exists()
    assert unrelated_file.exists()

    # Verify backup captured the WAL-committed row
    chk = sqlite3.connect(str(created))
    try:
        rows = chk.execute("SELECT item, total FROM sales ORDER BY id").fetchall()
    finally:
        chk.close()
    assert rows == [("Mohinga", 2500), ("Tea", 1000), ("Shan Noodle", 3500)]

    # Clean restore into a fresh path (and over an existing corrupted/outdated DB)
    restored = tmp_path / "restored" / "shop_restored.db"
    backup_db.restore_sqlite(created, restored)
    assert backup_db.verify_integrity(restored) == ["ok"]
    rconn = sqlite3.connect(str(restored))
    try:
        restored_rows = rconn.execute("SELECT item, total FROM sales ORDER BY id").fetchall()
    finally:
        rconn.close()
    assert restored_rows == rows


def test_b2_corrupt_backup_fails_restore_and_cli_respects_env(tmp_path: Path, monkeypatch):
    source = tmp_path / "pos.db"
    backup_dir = tmp_path / "env_backups"
    _seed_wal_sqlite(source)

    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"not a valid sqlite database payload" * 10)
    with pytest.raises((RuntimeError, sqlite3.DatabaseError)):
        backup_db.restore_sqlite(corrupt, tmp_path / "target.db")

    monkeypatch.setenv("POS_BACKUP_DIR", str(backup_dir))
    rc = backup_db.main(["--source", str(source)])
    assert rc == 0
    created_files = list(backup_dir.glob("pos.backup-*.db"))
    assert len(created_files) == 1
    assert backup_db.verify_integrity(created_files[0]) == ["ok"]


# ---------------------------------------------------------------------------
# B3 — Absolute / App-Root DB Path Resolution (No CWD Empty-DB / /setup)
# ---------------------------------------------------------------------------


def test_b3_resolve_database_url_ignores_cwd(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    expected_default = f"sqlite:///{(APP_ROOT / 'pos.db').resolve().as_posix()}"
    assert resolve_database_url(None, pos_db_path=None) == expected_default
    assert resolve_database_url("sqlite:///./pos.db") == expected_default
    assert resolve_database_url("sqlite:///pos.db") == expected_default
    assert resolve_database_url(None, pos_db_path="data/shop.db") == (
        f"sqlite:///{(APP_ROOT / 'data' / 'shop.db').resolve().as_posix()}"
    )
    assert resolve_database_url("sqlite:///:memory:") == "sqlite:///:memory:"
    assert resolve_database_url("postgresql://user:pass@localhost/pos") == (
        "postgresql://user:pass@localhost/pos"
    )
    assert resolve_sqlite_db_path(expected_default) == (APP_ROOT / "pos.db").resolve()


def test_b3_import_and_boot_from_tmp_cwd_never_creates_empty_db_or_setup(tmp_path: Path):
    # 1. Seed an isolated DB inside tmp_path/db/seeded.db (with a root user)
    db_dir = tmp_path / "db"
    db_dir.mkdir()
    seeded_db = db_dir / "seeded.db"

    cwd_dir = tmp_path / "external_cwd"
    cwd_dir.mkdir()
    print_dir = tmp_path / "prints"
    print_dir.mkdir()

    env_seed = {
        **os.environ,
        "PYTHONPATH": str(REPO),
        "POS_DB_PATH": str(seeded_db),
        "KITCHEN_PRINT_OUTPUT_DIR": str(print_dir),
    }
    env_seed.pop("DATABASE_URL", None)

    # Create schema and root in seeded_db, then verify importing/running from external_cwd
    # with POS_DB_PATH targets seeded_db and keeps /setup closed without touching external_cwd/pos.db.
    script = (
        "import os, database\n"
        "from fastapi.testclient import TestClient\n"
        "from auth import hash_password\n"
        "from models import Base, User\n"
        "import main\n"
        "Base.metadata.create_all(bind=database.engine)\n"
        "db = database.SessionLocal()\n"
        "db.add(User(username='root', role='root', password_hash=hash_password('root123')))\n"
        "db.commit()\n"
        "db.close()\n"
        "with TestClient(main.app) as client:\n"
        "    st = client.get('/api/setup/status')\n"
        "    assert st.status_code == 200, st.text\n"
        "    assert st.json()['needs_setup'] is False, st.json()\n"
        "print(database.DATABASE_URL)\n"
    )
    res = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(cwd_dir),
        env=env_seed,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
    assert str(seeded_db.as_posix()) in res.stdout
    assert not (cwd_dir / "pos.db").exists()

    # 2. Also verify relative DATABASE_URL from external cwd resolves against REPO, never external_cwd
    env_rel = {
        **os.environ,
        "PYTHONPATH": str(REPO),
        "DATABASE_URL": "sqlite:///./pos.db",
    }
    env_rel.pop("POS_DB_PATH", None)
    rel_check = subprocess.run(
        [sys.executable, "-c", "import database; print(database.DATABASE_URL)"],
        cwd=str(cwd_dir),
        env=env_rel,
        capture_output=True,
        text=True,
        check=False,
    )
    assert rel_check.returncode == 0, rel_check.stderr
    assert rel_check.stdout.strip() == f"sqlite:///{(REPO / 'pos.db').resolve().as_posix()}"
    assert not (cwd_dir / "pos.db").exists()


# ---------------------------------------------------------------------------
# B4 — Login Lockout Policy (5 Attempts / 5 Minutes -> 429)
# ---------------------------------------------------------------------------


def test_b4_pin_login_lockout_and_reset_on_expiry_and_success(client: TestClient, seed_users):
    now = [1000.0]
    login_throttle.set_clock(lambda: now[0])

    # 5 failed PIN attempts -> 401 each
    for attempt in range(5):
        res = client.post(
            "/api/auth/login-pin",
            json={"pin_code": "9999", "device_id": f"dev-{attempt}"},
        )
        assert res.status_code == 401, (attempt, res.text)

    # 6th attempt -> 429 even with a valid PIN and spoofed device_id
    locked_wrong = client.post(
        "/api/auth/login-pin",
        json={"pin_code": "9999", "device_id": "spoofed-device"},
    )
    assert locked_wrong.status_code == 429
    assert int(locked_wrong.headers["Retry-After"]) == 300
    assert "300" in locked_wrong.json()["detail"]

    locked_valid = client.post(
        "/api/auth/login-pin",
        json={"pin_code": "1111", "device_id": "waiter-pad"},
    )
    assert locked_valid.status_code == 429
    assert "Retry-After" in locked_valid.headers

    # Advance 299s -> still locked
    now[0] += 299.0
    still_locked = client.post(
        "/api/auth/login-pin",
        json={"pin_code": "1111", "device_id": "waiter-pad"},
    )
    assert still_locked.status_code == 429
    assert int(still_locked.headers["Retry-After"]) == 1

    # Advance past 300s -> unlocked & valid PIN succeeds
    now[0] += 1.0
    ok = client.post(
        "/api/auth/login-pin",
        json={"pin_code": "1111", "device_id": "waiter-pad"},
    )
    assert ok.status_code == 200, ok.text

    # 4 failures followed by valid login resets counter cleanly
    for _ in range(4):
        assert client.post(
            "/api/auth/login-pin",
            json={"pin_code": "8888", "device_id": "waiter-pad"},
        ).status_code == 401
    assert client.post(
        "/api/auth/login-pin",
        json={"pin_code": "1111", "device_id": "waiter-pad"},
    ).status_code == 200
    for _ in range(5):
        assert client.post(
            "/api/auth/login-pin",
            json={"pin_code": "8888", "device_id": "waiter-pad"},
        ).status_code == 401
    assert client.post(
        "/api/auth/login-pin",
        json={"pin_code": "1111", "device_id": "waiter-pad"},
    ).status_code == 429


def test_b4_password_login_lockout_scoped_per_user_and_resets(client: TestClient, seed_users):
    now = [2000.0]
    login_throttle.set_clock(lambda: now[0])

    for _ in range(5):
        r = client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "wrong-password", "device_id": "pc"},
        )
        assert r.status_code == 401

    locked = client.post(
        "/api/auth/login",
        json={"username": "ADMIN", "password": "admin123", "device_id": "pc"},
    )
    assert locked.status_code == 429
    assert int(locked.headers["Retry-After"]) == 300

    # Other username (root) from same IP is NOT locked
    root_ok = client.post(
        "/api/auth/login",
        json={"username": "root", "password": "root123", "device_id": "pc"},
    )
    assert root_ok.status_code == 200

    # After 300s expiry, admin can log in again
    now[0] += 300.0
    admin_ok = client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "admin123", "device_id": "pc"},
    )
    assert admin_ok.status_code == 200


# ---------------------------------------------------------------------------
# B6 — Power-Loss Durability (PRAGMA synchronous=FULL)
# ---------------------------------------------------------------------------


def test_b6_sqlite_uses_synchronous_full_and_wal(tmp_path: Path):
    from database import _sqlite_on_connect

    db_file = tmp_path / "durability.db"
    eng = create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False, "timeout": 30.0},
    )
    event.listen(eng, "connect", _sqlite_on_connect)
    try:
        with eng.connect() as conn:
            sync_mode = conn.exec_driver_sql("PRAGMA synchronous").scalar()
            journal_mode = conn.exec_driver_sql("PRAGMA journal_mode").scalar()
            busy_timeout = conn.exec_driver_sql("PRAGMA busy_timeout").scalar()
        assert int(sync_mode) == 2  # SQLite FULL == 2 (NORMAL == 1)
        assert str(journal_mode).lower() == "wal"
        assert int(busy_timeout) == 8000
    finally:
        eng.dispose()


# ---------------------------------------------------------------------------
# Integer Kyat Rounding (ROUND_HALF_UP) & Zero-Drift Reports
# ---------------------------------------------------------------------------


def test_integer_kyat_rounding_half_up_math():
    assert round_kyat(0.4) == 0.0
    assert round_kyat(0.49) == 0.0
    assert round_kyat(0.5) == 1.0
    assert round_kyat(1.5) == 2.0
    assert round_kyat(2.5) == 3.0
    assert round_kyat(-0.0) == 0.0
    # Guard against binary float 15 * (30/100) == 4.499999999999999
    assert percent_of_kyat(15, 30) == 5.0
    assert percent_of_kyat(3333, 5) == 167.0  # 166.65 -> 167
    assert percent_of_kyat(1001, 5) == 50.0   # 50.05 -> 50
    assert percent_of_kyat(1010, 5) == 51.0   # 50.5 -> 51


def test_integer_kyat_end_to_end_order_checkout_and_reports_zero_drift(tmp_path: Path):
    from sqlalchemy.orm import sessionmaker

    from database import Base, _sqlite_on_connect, get_db
    from models import Base as ModelsBase
    import main

    db_file = tmp_path / "kyat_e2e.db"
    eng = create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False, "timeout": 30.0},
    )
    event.listen(eng, "connect", _sqlite_on_connect)
    ModelsBase.metadata.create_all(bind=eng)
    LocalSession = sessionmaker(autocommit=False, autoflush=False, bind=eng)

    def _override():
        s = LocalSession()
        try:
            yield s
        finally:
            s.close()

    test_app = main.create_app()
    test_app.dependency_overrides[get_db] = _override
    local_client = TestClient(test_app)

    db_session = LocalSession()
    try:
        admin = User(username="admin", role="admin", password_hash=hash_password("admin123"), pin_code=None)
        waiter = User(username="waiter1", role="waiter", password_hash=hash_password("changeme"), pin_code="1111")
        cashier = User(username="cashier1", role="cashier", password_hash=hash_password("changeme"), pin_code="2222")
        db_session.add_all([admin, waiter, cashier])

        zone = Zone(name="Hall")
        db_session.add(zone)
        db_session.flush()
        table = Table(name_or_number="T1", zone_id=zone.id, status="available")
        cat = Category(name="Burmese", printer_route="food")
        db_session.add_all([table, cat])
        db_session.flush()

        # 3333 Kyat, 5% tax -> Decimal(3333)*5/100 = 166.65 -> 167 unit tax; line unit = 3500; qty 2 -> 7000
        item_taxed = MenuItem(
            name="Special Curry",
            price=3333.0,
            category_id=cat.id,
            tax_type="percentage",
            tax_value=5.0,
        )
        # 15 Kyat, 30% discount -> Decimal(15)*30/100 = 4.5 -> 5 unit discount; discounted = 10; qty 3 -> 30
        item_disc = MenuItem(
            name="Snack",
            price=15.0,
            category_id=cat.id,
            discount_type="percentage",
            discount_value=30.0,
        )
        db_session.add_all([item_taxed, item_disc])
        db_session.commit()
        db_session.refresh(table)
        db_session.refresh(item_taxed)
        db_session.refresh(item_disc)

        waiter_h = {
            "Authorization": f"Bearer {local_client.post('/api/auth/login-pin', json={'pin_code': '1111', 'device_id': 'w'}).json()['access_token']}"
        }
        cashier_h = {
            "Authorization": f"Bearer {local_client.post('/api/auth/login-pin', json={'pin_code': '2222', 'device_id': 'c'}).json()['access_token']}"
        }
        admin_h = {
            "Authorization": f"Bearer {local_client.post('/api/auth/login', json={'username': 'admin', 'password': 'admin123', 'device_id': 'a'}).json()['access_token']}"
        }

        submit = local_client.post(
            "/api/orders/submit",
            headers=waiter_h,
            json={
                "table_id": table.id,
                "order_type": "dine_in",
                "items": [
                    {"menu_item_id": item_taxed.id, "quantity": 2, "selected_modifiers": []},
                    {"menu_item_id": item_disc.id, "quantity": 3, "selected_modifiers": []},
                ],
            },
        )
        assert submit.status_code == 200, submit.text
        order_id = submit.json()["id"]
        # Line 1: (3333 + 167) * 2 = 7000; Line 2: (15 - 5) * 3 = 30 -> subtotal 7030
        assert submit.json()["total_amount"] == 7030.0

        # Apply 12.5% checkout discount on 7030: 7030 * 12.5 / 100 = 878.75 -> 879
        # Final total = 7030 - 879 = 6151
        checkout = local_client.put(
            f"/api/orders/{order_id}/checkout",
            headers=cashier_h,
            json={
                "discount_type": "percentage",
                "discount_value": 12.5,
                "kpay_amount": 2000.0,
                "mmqr_amount": 1151.0,
                "cash_amount": 3500.0,
                "issue_receipt": False,
            },
        )
        assert checkout.status_code == 200, checkout.text
        co = checkout.json()
        assert co["total_amount"] == 6151.0
        assert co["cash_amount"] == 3000.0
        assert co["kpay_amount"] == 2000.0
        assert co["mmqr_amount"] == 1151.0
        assert co["mobile_money_amount"] == 3151.0
        assert co["change_amount"] == 500.0
        assert co["tax_amount"] == 334.0  # 167 * 2

        from services.myanmar_time import myanmar_calendar_date

        today_str = myanmar_calendar_date().isoformat()
        daily_hist = local_client.get(f"/api/orders/daily-history?date={today_str}", headers=admin_h)
        assert daily_hist.status_code == 200, daily_hist.text
        dh = daily_hist.json()
        assert dh["grand_total"] == 6151.0
        assert dh["orders"][0]["order_discount_value"] == 12.5
        assert dh["orders"][0]["order_discount_amount"] == 879.0
        assert dh["orders"][0]["item_discount_total"] == 15.0

        sales_rpt = local_client.get(f"/api/reports/sales?period=daily&date={today_str}", headers=admin_h)
        assert sales_rpt.status_code == 200, sales_rpt.text
        sr = sales_rpt.json()
        assert sr["grand_total_revenue"] == 6151.0
        assert sr["total_cash"] == 3000.0
        assert sr["total_kpay"] == 2000.0
        assert sr["total_mmqr"] == 1151.0
        assert sr["total_cash"] + sr["total_mobile"] == sr["grand_total_revenue"]

        breakdown = local_client.get("/api/analytics/sales-breakdown", headers=admin_h).json()["today"]
        assert breakdown["grand_total_revenue"] == 6151.0
        assert breakdown["total"] == breakdown["cash"] + breakdown["mobile_money"] == 6151.0

        item_sales = local_client.get(
            f"/api/reports/item-sales?period=daily&date={today_str}", headers=admin_h
        ).json()["items"]
        assert sum(row["revenue"] for row in item_sales) == 7030.0
        for row in item_sales:
            assert row["revenue"] == int(row["revenue"])

        cat_sales = local_client.get("/api/reports/category-sales", headers=admin_h).json()
        assert sum(row["total_sales"] for row in cat_sales) == 7030.0
    finally:
        db_session.close()
        eng.dispose()


# ---------------------------------------------------------------------------
# Audit Quick Wins — Block Unpaid `completed` + Production Docs Toggle
# ---------------------------------------------------------------------------


def test_quick_win_block_unpaid_completed_status(client: TestClient, db_session, auth_headers):
    zone = Zone(name="Main")
    db_session.add(zone)
    db_session.flush()
    table = Table(name_or_number="T2", zone_id=zone.id, status="available")
    cat = Category(name="Drinks", printer_route="drinks")
    db_session.add_all([table, cat])
    db_session.flush()
    item = MenuItem(name="Tea", price=1000.0, category_id=cat.id)
    db_session.add(item)
    db_session.commit()

    created = client.post(
        "/api/orders/",
        headers=auth_headers("waiter"),
        json={
            "table_id": table.id,
            "order_type": "dine_in",
            "items": [{"menu_item_id": item.id, "quantity": 1, "selected_modifiers": []}],
        },
    )
    assert created.status_code == 200, created.text
    order_id = created.json()["id"]

    for role in ("admin", "cashier", "waiter"):
        res = client.put(
            f"/api/orders/{order_id}/status",
            headers=auth_headers(role),
            json={"status": "completed"},
        )
        assert res.status_code == 400, (role, res.text)
        assert "checkout" in res.json()["detail"].lower()

    detail = client.get(f"/api/orders/{order_id}/details", headers=auth_headers("admin")).json()
    assert detail["status"] == "open"


def test_quick_win_disable_docs_in_production(monkeypatch):
    import main

    monkeypatch.setenv("POS_ENV", "production")
    monkeypatch.delenv("POS_DISABLE_DOCS", raising=False)
    prod_app = main.create_app()
    prod_client = TestClient(prod_app)
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert prod_client.get(path).status_code == 404, path
    assert prod_client.get("/api/health").status_code == 200

    monkeypatch.delenv("POS_ENV", raising=False)
    monkeypatch.setenv("POS_DISABLE_DOCS", "1")
    flag_client = TestClient(main.create_app())
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert flag_client.get(path).status_code == 404, path

    monkeypatch.delenv("POS_DISABLE_DOCS", raising=False)
    dev_client = TestClient(main.create_app())
    assert dev_client.get("/docs").status_code == 200
    assert dev_client.get("/redoc").status_code == 200
    assert dev_client.get("/openapi.json").status_code == 200
