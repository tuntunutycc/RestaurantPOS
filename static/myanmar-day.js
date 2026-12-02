/**
 * Myanmar ledger day helpers (UTC+06:30, no DST).
 *
 * Must agree with the server (`services/voucher.voucher_date_for`): a paid bill belongs
 * to the Myanmar calendar day of checkout. Never derive "today" from the device
 * timezone or `toISOString()` (UTC) — that shifts the day by up to 6.5 hours and makes
 * today's vouchers look like they belong to yesterday.
 */
(function () {
  "use strict";

  var OFFSET_MS = (6 * 60 + 30) * 60 * 1000;

  function pad(n) {
    return String(n).padStart(2, "0");
  }

  // Shifted Date whose getUTC* fields read as Myanmar wall-clock time.
  function shifted(now) {
    return new Date((now || new Date()).getTime() + OFFSET_MS);
  }

  function isoOf(d) {
    return d.getUTCFullYear() + "-" + pad(d.getUTCMonth() + 1) + "-" + pad(d.getUTCDate());
  }

  /** `YYYY-MM-DD` of the current Myanmar day. */
  function todayIso(now) {
    return isoOf(shifted(now));
  }

  /** `YYYY-MM` of the current Myanmar month. */
  function monthIso(now) {
    return todayIso(now).slice(0, 7);
  }

  /** `YYYY-MM-01` of the current Myanmar month. */
  function monthStartIso(now) {
    return monthIso(now) + "-01";
  }

  /** Numeric Myanmar year. */
  function year(now) {
    return shifted(now).getUTCFullYear();
  }

  /** Calendar-date arithmetic on a `YYYY-MM-DD` string (timezone independent). */
  function addDaysIso(iso, days) {
    var d = new Date(String(iso) + "T00:00:00Z");
    if (Number.isNaN(d.getTime())) return iso;
    d.setUTCDate(d.getUTCDate() + days);
    return isoOf(d);
  }

  var ZONE_RE = /(Z|[+-]\d{2}:?\d{2})$/i;

  /**
   * Parse an API timestamp. The server stores/sends *naive UTC* (`2026-12-02T03:00:00`,
   * no zone). `new Date()` would read that as device-local time, so treat a missing
   * zone designator as UTC.
   */
  function parseServerInstant(value) {
    if (value instanceof Date) return Number.isNaN(value.getTime()) ? null : value;
    if (value == null || value === "") return null;
    var s = String(value).trim().replace(" ", "T");
    if (!ZONE_RE.test(s)) s += "Z";
    var d = new Date(s);
    return Number.isNaN(d.getTime()) ? null : d;
  }

  /** `YYYY-MM-DD HH:mm:ss` in Myanmar wall-clock time; empty → `—`, unparseable → input. */
  function formatDateTime(value) {
    if (value == null || value === "") return "—";
    var d = parseServerInstant(value);
    if (!d) return String(value);
    var m = shifted(d);
    return (
      isoOf(m) + " " + pad(m.getUTCHours()) + ":" + pad(m.getUTCMinutes()) + ":" + pad(m.getUTCSeconds())
    );
  }

  window.myanmarDay = {
    parseServerInstant: parseServerInstant,
    formatDateTime: formatDateTime,
    todayIso: todayIso,
    monthIso: monthIso,
    monthStartIso: monthStartIso,
    year: year,
    addDaysIso: addDaysIso,
  };
})();
