import atexit
import os
import shutil
import tempfile
from collections.abc import Generator

# Must run before anything imports `database`: its module-level engine (used by
# the real app lifespan for create_all / ALTER TABLE / startup clean-up) would
# otherwise be the developer's real pos.db. Tests that boot `main.app` were
# silently migrating that file.
_APP_DB_DIR = tempfile.mkdtemp(prefix="pos-tests-")
atexit.register(shutil.rmtree, _APP_DB_DIR, ignore_errors=True)
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(_APP_DB_DIR, 'app.db')}"
# Same for the file print backend: without this, slips printed by tests are
# appended to the developer's own *_printer_output.txt in the repo root.
_PRINT_OUTPUT_DIR = os.path.join(_APP_DB_DIR, "print-output")
os.makedirs(_PRINT_OUTPUT_DIR, exist_ok=True)
os.environ["KITCHEN_PRINT_OUTPUT_DIR"] = _PRINT_OUTPUT_DIR

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from auth import hash_password
from database import Base, get_db
from models import User
from routers import auth as auth_router
from routers import kitchen_printers as kitchen_printers_router
from routers import receipt_settings as receipt_settings_router
from routers import menu_backup as menu_backup_router
from routers import menu as menu_router
from routers import orders as orders_router
from routers import predefined_instructions as predefined_instructions_router
from routers import printers as printers_router
from routers import reports as reports_router
from routers import analytics as analytics_router
from routers import root_users as root_users_router
from routers import setup as setup_router
from routers import tables as tables_router
from routers import users as users_router
from websocket_manager import ConnectionManager

TEST_DEVICE_ID = "pytest-device"


@pytest.fixture(autouse=True)
def _reset_login_throttle():
    """Keep login lockout state isolated across individual test functions."""
    from services.login_throttle import login_throttle

    login_throttle.set_clock(None)
    login_throttle.clear()
    try:
        yield
    finally:
        login_throttle.set_clock(None)
        login_throttle.clear()


@pytest.fixture(scope="session", autouse=True)
def _isolate_print_log(tmp_path_factory):
    """Keep test runs out of logs/printing/print.log.

    That file is what an operator reads to diagnose a real printer; mocked
    "print succeeded" lines from pytest made it misleading.
    """
    from services.printing import print_log

    log_dir = tmp_path_factory.mktemp("print-log")
    original = (print_log.PRINT_LOG_DIR, print_log.PRINT_LOG_FILE)
    print_log.PRINT_LOG_DIR = log_dir
    print_log.PRINT_LOG_FILE = log_dir / "print.log"
    try:
        yield
    finally:
        print_log.PRINT_LOG_DIR, print_log.PRINT_LOG_FILE = original


@pytest.fixture(scope="session")
def test_engine():
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    return engine


@pytest.fixture()
def db_session(test_engine) -> Generator[Session, None, None]:
    TestingSessionLocal = sessionmaker(
        autocommit=False,
        autoflush=False,
        bind=test_engine,
    )
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()


def _override_get_db(db: Session):
    def _get_db_override():
        try:
            yield db
        finally:
            pass

    return _get_db_override


@pytest.fixture()
def app(db_session: Session) -> FastAPI:
    app = FastAPI()
    from services import validation_errors

    validation_errors.install(app)
    app.state.ws_manager = ConnectionManager()

    app.include_router(setup_router.router)
    app.include_router(root_users_router.router)
    app.include_router(auth_router.router)
    app.include_router(menu_router.router)
    app.include_router(orders_router.router)
    app.include_router(reports_router.router)
    app.include_router(analytics_router.router)
    app.include_router(tables_router.router)
    app.include_router(users_router.router)
    app.include_router(kitchen_printers_router.router)
    app.include_router(receipt_settings_router.router)
    app.include_router(menu_backup_router.router)
    app.include_router(printers_router.router)
    app.include_router(predefined_instructions_router.router)

    app.dependency_overrides[get_db] = _override_get_db(db_session)
    return app


@pytest.fixture()
def client(app: FastAPI) -> TestClient:
    return TestClient(app)


@pytest.fixture()
def seed_users(db_session: Session) -> dict[str, User]:
    db_session.query(User).delete()
    db_session.commit()

    root = User(
        username="root",
        role="root",
        password_hash=hash_password("root123"),
        pin_code=None,
    )
    admin = User(
        username="admin",
        role="admin",
        password_hash=hash_password("admin123"),
        pin_code=None,
    )
    account = User(
        username="account1",
        role="account",
        password_hash=hash_password("changeme"),
        pin_code="3355",
    )
    waiter = User(
        username="waiter1",
        role="waiter",
        password_hash=hash_password("changeme"),
        pin_code="1111",
    )
    cashier = User(
        username="cashier1",
        role="cashier",
        password_hash=hash_password("changeme"),
        pin_code="2222",
    )
    db_session.add_all([root, admin, account, waiter, cashier])
    db_session.commit()
    for u in (root, admin, account, waiter, cashier):
        db_session.refresh(u)
    return {
        "root": root,
        "admin": admin,
        "account": account,
        "waiter": waiter,
        "cashier": cashier,
    }


@pytest.fixture()
def auth_headers(client: TestClient, seed_users: dict[str, User]):
    def _get(role: str) -> dict[str, str]:
        role = str(role or "").strip().lower()
        if role in ("root", "admin"):
            passwords = {"root": "root123", "admin": "admin123"}
            usernames = {"root": "root", "admin": "admin"}
            res = client.post(
                "/api/auth/login",
                json={
                    "username": usernames[role],
                    "password": passwords[role],
                    "device_id": TEST_DEVICE_ID,
                },
            )
            assert res.status_code == 200, res.text
            token = res.json()["access_token"]
            return {"Authorization": f"Bearer {token}"}
        if role in ("account", "waiter", "cashier"):
            pins = {"account": "3355", "waiter": "1111", "cashier": "2222"}
            res = client.post(
                "/api/auth/login-pin",
                json={"pin_code": pins[role], "device_id": TEST_DEVICE_ID},
            )
            assert res.status_code == 200, res.text
            return {"Authorization": f"Bearer {res.json()['access_token']}"}
        raise ValueError(f"Unknown role: {role}")

    return _get
