/**
 * Shared "refresh when money data changes" helper for read-only report screens
 * (Order History, Account). Spec: feature-daily-order-history FR-H-LIVE,
 * feature-account-reports FR-A5b.
 *
 *   window.liveRefresh.start({
 *     onRefresh: () => Promise|void,        // silent reload of current view
 *     onDayRollover: (prevDay, newDay) => void, // Myanmar midnight passed (called before onRefresh)
 *   });
 *
 * Triggers: money-affecting WebSocket events, tab visible/focus, WS reconnect,
 * Myanmar midnight (30 s watch). Bursts are debounced.
 */
(function () {
  const DEBOUNCE_MS = 800;
  const DAY_WATCH_MS = 30000;
  const RECONNECT_MS = 3000;

  /** Events that can change paid totals / vouchers (see routers/orders.py). */
  function isMoneyEvent(msg) {
    const event = msg && msg.event;
    const status = String((msg && msg.data && msg.data.status) || '').toLowerCase();
    if (event === 'order_completed' || event === 'order_cancelled') return true;
    if (event === 'order_updated' || event === 'takeaways_updated') {
      return ['paid', 'completed', 'cancelled'].includes(status);
    }
    return false;
  }

  function start(options) {
    const onRefresh = options && options.onRefresh;
    const onDayRollover = options && options.onDayRollover;
    if (typeof onRefresh !== 'function') return { stop() {}, trigger() {} };

    let stopped = false;
    let timer = null;
    let inFlight = false;
    let pending = false;
    let ws = null;
    let hadOpened = false;
    let lastDay = window.myanmarDay.todayIso();

    async function run() {
      if (stopped) return;
      if (inFlight) {
        pending = true;
        return;
      }
      inFlight = true;
      try {
        await onRefresh();
      } catch (err) {
        console.warn('live refresh failed', err);
      } finally {
        inFlight = false;
        if (pending) {
          pending = false;
          schedule();
        }
      }
    }

    function schedule() {
      if (stopped) return;
      if (timer) clearTimeout(timer);
      timer = setTimeout(() => {
        timer = null;
        run();
      }, DEBOUNCE_MS);
    }

    function checkDayRollover() {
      const today = window.myanmarDay.todayIso();
      if (today === lastDay) return false;
      const prev = lastDay;
      lastDay = today;
      if (typeof onDayRollover === 'function') {
        try {
          onDayRollover(prev, today);
        } catch (err) {
          console.warn('live refresh rollover failed', err);
        }
      }
      return true;
    }

    function onVisible() {
      if (document.visibilityState === 'hidden') return;
      checkDayRollover();
      schedule();
    }

    function connect() {
      if (stopped) return;
      const protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
      ws = new WebSocket(`${protocol}//${location.host}/ws`);
      ws.onopen = () => {
        // After a reconnect, events may have been missed while offline.
        if (hadOpened) schedule();
        hadOpened = true;
      };
      ws.onmessage = (event) => {
        try {
          if (isMoneyEvent(JSON.parse(event.data))) {
            checkDayRollover();
            schedule();
          }
        } catch (_) {
          /* ignore malformed frames */
        }
      };
      ws.onclose = () => {
        if (!stopped) setTimeout(connect, RECONNECT_MS);
      };
      ws.onerror = () => {};
    }

    const dayWatch = setInterval(() => {
      if (checkDayRollover()) schedule();
    }, DAY_WATCH_MS);
    document.addEventListener('visibilitychange', onVisible);
    window.addEventListener('focus', onVisible);
    connect();

    return {
      trigger: schedule,
      stop() {
        stopped = true;
        clearInterval(dayWatch);
        if (timer) clearTimeout(timer);
        document.removeEventListener('visibilitychange', onVisible);
        window.removeEventListener('focus', onVisible);
        try {
          ws && ws.close();
        } catch (_) {
          /* noop */
        }
      },
    };
  }

  window.liveRefresh = { start, isMoneyEvent };
})();
