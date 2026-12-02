"""Fresh-install smoke, without Docker and without touching the repo database.

Runs the same two steps as entrypoint.sh (create the tables, seed the first root
user) against an empty database, then boots the server and logs in. entrypoint.sh
itself always binds port 8000, which the dev machine may already be using, so the
boot here uses a free port with the same command.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import httpx

from test_pos_ui_e2e import REPO, _free_port

LIVE_DB = Path(REPO) / "pos.db"


def _run(args: list[str], env: dict) -> None:
    done = subprocess.run(
        args, cwd=str(REPO), env=env, capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0, f"{args}: {done.stdout}\n{done.stderr}"


def test_fresh_database_seeds_root_and_serves(tmp_path):
    before = LIVE_DB.stat().st_mtime if LIVE_DB.exists() else None
    db_path = tmp_path / "fresh.db"
    print_dir = tmp_path / "print"
    print_dir.mkdir()
    env = {
        **os.environ,
        "DATABASE_URL": f"sqlite:///{db_path}",
        "PRINTER_BACKEND": "file",
        "KITCHEN_PRINT_OUTPUT_DIR": str(print_dir),
        "PYTHONPATH": str(REPO),
    }

    _run(
        [sys.executable, "-c",
         "from database import engine; from models import Base; Base.metadata.create_all(bind=engine)"],
        env,
    )
    _run([sys.executable, "scripts/seed_root.py", "--username", "root", "--password", "fresh-pass-1"], env)

    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "main:app", "--host", "127.0.0.1",
         "--port", str(port), "--log-level", "warning"],
        cwd=str(REPO), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.time() + 40
        while time.time() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"server exited: {proc.stdout.read()}")
            try:
                if httpx.get(f"{base}/api/health", timeout=1.0).status_code == 200:
                    break
            except Exception:
                time.sleep(0.3)
        else:
            raise RuntimeError("fresh server did not become ready")

        with httpx.Client(base_url=base, timeout=15.0) as client:
            status = client.get("/api/setup/status")
            assert status.status_code == 200
            assert status.json().get("needs_setup") is False, "root seed did not register"

            login = client.post("/api/auth/login", json={"username": "root", "password": "fresh-pass-1"})
            assert login.status_code == 200, login.text
            assert login.json()["user"]["role"] == "root"

            wrong = client.post("/api/auth/login", json={"username": "root", "password": "nope"})
            assert wrong.status_code == 401
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()

    assert LIVE_DB.stat().st_mtime == before if before else not LIVE_DB.exists()
