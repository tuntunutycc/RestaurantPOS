"""Differential test: browser helper `static/myanmar-day.js` == server `voucher_date_for`.

If the two ever disagree, a screen shows one day while the ledger files vouchers under
another ("added to yesterday"). Runs the real JS under several device timezones.
"""

from __future__ import annotations

import json
import random
import shutil
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from services.voucher import voucher_date_for

REPO = Path(__file__).resolve().parents[1]
JS_FILE = REPO / "static" / "myanmar-day.js"
NODE = shutil.which("node") or "node"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")

DEVICE_TIMEZONES = [
    "UTC",
    "Asia/Yangon",
    "Asia/Bangkok",
    "America/New_York",
    "Pacific/Kiritimati",  # UTC+14
    "Pacific/Pago_Pago",  # UTC-11
]

_NODE_SCRIPT = r"""
const fs = require('fs'), vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const ctx = { window: {} };
vm.createContext(ctx);
vm.runInContext(src, ctx);
const md = ctx.window.myanmarDay;
const instants = JSON.parse(fs.readFileSync(0, 'utf8'));
const out = instants.map((ms) => {
  const d = new Date(ms);
  return [md.todayIso(d), md.monthIso(d), md.monthStartIso(d), md.year(d)];
});
process.stdout.write(JSON.stringify(out));
"""


def _run_js(instants_ms: list[int], tz: str) -> list[list]:
    proc = subprocess.run(
        [NODE, "-e", _NODE_SCRIPT, str(JS_FILE)],
        input=json.dumps(instants_ms),
        capture_output=True,
        text=True,
        env={"TZ": tz, "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"},
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _to_ms(dt: datetime) -> int:
    return int((dt - datetime(1970, 1, 1)).total_seconds() * 1000)


def _expected(dt: datetime) -> list:
    vd = voucher_date_for(dt)  # YYYYMMDD (Myanmar)
    iso = f"{vd[:4]}-{vd[4:6]}-{vd[6:]}"
    return [iso, iso[:7], iso[:7] + "-01", int(vd[:4])]


def _boundary_instants() -> list[datetime]:
    """Every minute around Myanmar midnight (UTC 17:30) for tricky calendar days."""
    out: list[datetime] = []
    # month end, year end, leap day, month start, DST-transition days of other zones
    for y, m, d in [
        (2026, 12, 1), (2026, 12, 31), (2027, 1, 1), (2028, 2, 28), (2028, 2, 29),
        (2026, 3, 8), (2026, 11, 1), (2026, 6, 30), (2037, 6, 10),
    ]:
        mid = datetime(y, m, d, 17, 30)  # Myanmar midnight of the NEXT Myanmar day
        for minutes in range(-120, 121):
            out.append(mid + timedelta(minutes=minutes))
    return out


@pytest.mark.parametrize("tz", DEVICE_TIMEZONES)
def test_js_matches_server_around_every_midnight(tz):
    instants = _boundary_instants()
    got = _run_js([_to_ms(i) for i in instants], tz)
    for dt, js in zip(instants, got):
        assert js == _expected(dt), f"tz={tz} utc={dt} js={js} server={_expected(dt)}"


@pytest.mark.parametrize("tz", DEVICE_TIMEZONES)
def test_js_matches_server_for_random_instants(tz):
    rng = random.Random(20261202)
    start = datetime(2020, 1, 1)
    span = int((datetime(2040, 1, 1) - start).total_seconds())
    instants = [start + timedelta(seconds=rng.randrange(span)) for _ in range(3000)]
    got = _run_js([_to_ms(i) for i in instants], tz)
    bad = [(i, j, _expected(i)) for i, j in zip(instants, got) if j != _expected(i)]
    assert not bad, f"tz={tz} first mismatches: {bad[:3]}"


def test_add_days_is_pure_calendar_math_in_any_timezone():
    script = r"""
const fs = require('fs'), vm = require('vm');
const ctx = { window: {} }; vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), ctx);
const md = ctx.window.myanmarDay;
const cases = [['2026-12-02',-6],['2026-12-02',-29],['2026-03-01',-1],['2028-03-01',-1],['2026-12-31',1],['2026-01-01',-1],['2026-12-02',0]];
process.stdout.write(JSON.stringify(cases.map(([d,n]) => md.addDaysIso(d,n))));
"""
    expected = ["2026-11-26", "2026-11-03", "2026-02-28", "2028-02-29", "2027-01-01", "2025-12-31", "2026-12-02"]
    for tz in DEVICE_TIMEZONES:
        proc = subprocess.run(
            [NODE, "-e", script, str(JS_FILE)],
            capture_output=True,
            text=True,
            env={"TZ": tz, "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"},
            timeout=30,
        )
        assert proc.returncode == 0, proc.stderr
        assert json.loads(proc.stdout) == expected, tz


_FORMAT_SCRIPT = r"""
const fs = require('fs'), vm = require('vm');
const ctx = { window: {} }; vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), ctx);
const md = ctx.window.myanmarDay;
const inputs = JSON.parse(fs.readFileSync(0, 'utf8'));
process.stdout.write(JSON.stringify(inputs.map((s) => md.formatDateTime(s))));
"""


def _run_format(inputs: list, tz: str) -> list:
    proc = subprocess.run(
        [NODE, "-e", _FORMAT_SCRIPT, str(JS_FILE)],
        input=json.dumps(inputs),
        capture_output=True,
        text=True,
        env={"TZ": tz, "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"},
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@pytest.mark.parametrize("tz", DEVICE_TIMEZONES)
def test_format_datetime_naive_utc_is_myanmar_wall_clock_on_any_device(tz):
    """The exact value the API returns for a 09:30 Myanmar checkout (03:00 UTC)."""
    assert _run_format(["2026-12-02T03:00:00"], tz) == ["2026-12-02 09:30:00"]


@pytest.mark.parametrize("tz", DEVICE_TIMEZONES)
def test_format_datetime_honours_explicit_zone_and_edge_inputs(tz):
    got = _run_format(
        [
            "2026-12-02T03:00:00Z",
            "2026-12-02T09:30:00+06:30",
            "2026-12-02T03:00:00.123456",  # microseconds from Python isoformat()
            "2026-12-01T17:30:00",  # Myanmar midnight → next day 00:00
            "",
            None,
            "not-a-date",
        ],
        tz,
    )
    assert got == [
        "2026-12-02 09:30:00",
        "2026-12-02 09:30:00",
        "2026-12-02 09:30:00",
        "2026-12-02 00:00:00",
        "—",
        "—",
        "not-a-date",
    ]


@pytest.mark.parametrize("tz", ["UTC", "Asia/Yangon", "America/New_York"])
def test_format_datetime_matches_server_conversion_for_random_instants(tz):
    from services.voucher import VOUCHER_UTC_OFFSET

    rng = random.Random(7)
    start = datetime(2020, 1, 1)
    span = int((datetime(2040, 1, 1) - start).total_seconds())
    instants = [start + timedelta(seconds=rng.randrange(span)) for _ in range(1500)]
    got = _run_format([i.isoformat() for i in instants], tz)
    want = [(i + VOUCHER_UTC_OFFSET).strftime("%Y-%m-%d %H:%M:%S") for i in instants]
    bad = [(i, g, w) for i, g, w in zip(instants, got, want) if g != w]
    assert not bad, f"tz={tz} {bad[:3]}"
