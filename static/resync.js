/**
 * Resync after missed WebSocket events (spec: feature-live-sync LS-3).
 *
 * WebSocket events are fire-and-forget: anything broadcast while a device was offline,
 * asleep (phone locked) or reconnecting is lost. A screen must therefore reload its data
 *   - when the socket RE-connects (not on the first connect), and
 *   - when the tab becomes visible again after being hidden for a while,
 * and must reconnect immediately if the socket died while the tab was in the background.
 *
 *   const sync = window.resync.create({
 *     resync: () => Promise|void,   // reload everything this screen shows
 *     isSocketOpen: () => boolean,
 *     reconnect: () => void,        // must be idempotent (no-op while CONNECTING/OPEN)
 *   });
 *   ws.onopen = () => { ...; sync.onSocketOpen(); };
 */
(function () {
  function create(options) {
    const resync = options && options.resync;
    const isSocketOpen = (options && options.isSocketOpen) || (() => true);
    const reconnect = (options && options.reconnect) || (() => {});
    const minHiddenMs = options && options.minHiddenMs != null ? options.minHiddenMs : 5000;
    const debounceMs = options && options.debounceMs != null ? options.debounceMs : 800;

    let timer = null;
    let everOpened = false;
    let hiddenAt = document.visibilityState === 'hidden' ? Date.now() : null;

    function schedule() {
      if (typeof resync !== 'function') return;
      if (timer) clearTimeout(timer);
      timer = setTimeout(async () => {
        timer = null;
        try {
          await resync();
        } catch (err) {
          console.warn('resync failed', err);
        }
      }, debounceMs);
    }

    function ensureSocket() {
      if (!isSocketOpen()) {
        try {
          reconnect();
        } catch (err) {
          console.warn('reconnect failed', err);
        }
      }
    }

    function onVisibility() {
      if (document.visibilityState === 'hidden') {
        if (hiddenAt == null) hiddenAt = Date.now();
        return;
      }
      const wasHiddenFor = hiddenAt == null ? 0 : Date.now() - hiddenAt;
      hiddenAt = null;
      ensureSocket();
      if (wasHiddenFor >= minHiddenMs) schedule();
    }

    document.addEventListener('visibilitychange', onVisibility);
    window.addEventListener('pageshow', (e) => {
      if (e.persisted) {
        ensureSocket();
        schedule();
      }
    });
    window.addEventListener('online', ensureSocket);

    return {
      /** Call from ws.onopen. The first open is a normal page load; later opens are reconnects. */
      onSocketOpen() {
        if (everOpened) schedule();
        everOpened = true;
      },
      trigger: schedule,
    };
  }

  window.resync = { create };
})();
