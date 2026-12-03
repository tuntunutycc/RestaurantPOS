(function () {
  // Cached HTML from an older deploy may not load newer helper scripts (or loads an older copy).
  // Fetch what is missing now instead of crashing and leaving every tab dead.
  (function ensureHelpers() {
    function load(path, present) {
      if (present()) return;
      try {
        const x = new XMLHttpRequest();
        x.open('GET', path + '?_=' + Date.now(), false);
        x.send();
        if (x.status === 200) (0, eval)(x.responseText);
      } catch (_) {
        /* offline: fall through, callers are null-safe where optional */
      }
    }
    load('/myanmar-day.js', () => window.myanmarDay && typeof window.myanmarDay.formatDateTime === 'function');
    load('/live-refresh.js', () => window.liveRefresh);
  })();

  const API_BASE = '';
  /** @type {Record<number, any>} */
  let ordersById = {};
  /** @type {any[]} last successful load (before Order # / voucher search filter) */
  let loadedOrders = [];
  /** @type {any[]} */
  let loadedVouchers = [];
  /** Paid order lines for the voucher detail modal. Same date / discount / cashier as the list. */
  let voucherOrdersCache = { key: '', byId: null };
  let loadedVoucherQueryKey = '';
  let detailRequestSeq = 0;
  let historyRequestSeq = 0;
  /** @type {{ order_count?: number, grand_total?: number, voucher_count?: number } | null} */
  let loadedSummary = null;

  (function guard() {
    if (!window.auth) return;
    if (!window.auth.requireAuth()) return;
    if (!window.auth.requireRole(['root', 'admin', 'cashier', 'account'])) return;
    window.auth.renderNav('pos-nav');
    window.auth.consumeUnauthorizedFlag();
  })();

  (function bindHistoryHome() {
    const btn = document.getElementById('btn-history-home');
    if (!btn) return;
    btn.addEventListener('click', () => {
      const role = String(window.auth?.getUser?.()?.role || '').toLowerCase();
      window.location.href =
        role === 'cashier' ? '/counter?tab=cashier' : role === 'account' ? '/account' : '/counter';
    });
  })();

  function escapeHtml(text) {
    const div = document.createElement('div');
    div.textContent = text == null ? '' : String(text);
    return div.innerHTML;
  }

  function formatMoney(n) {
    if (window.formatMoney) return window.formatMoney(Number(n) || 0);
    return Number(n || 0).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  // Myanmar ledger day (matches voucher_date), not the device clock.
  function todayIsoDate() {
    return window.myanmarDay.todayIso();
  }

  function formatTime(iso) {
    // API timestamps are naive UTC → show Myanmar wall-clock, not device-local time.
    return window.myanmarDay.formatDateTime(iso);
  }

  function selectedDate() {
    const el = document.getElementById('history-date');
    return (el?.value || '').trim();
  }

  function currentUserRole() {
    try {
      return String(window.auth?.getUser?.()?.role || '').toLowerCase();
    } catch (_) {
      return '';
    }
  }

  // Every history role (root/admin/cashier/account) may browse cancelled history
  // (specs/feature-history-access D1/D2); waiters never reach this page.
  function canViewCancelledHistory() {
    return true;
  }

  function selectedCashierId() {
    const el = document.getElementById('history-cashier-filter');
    return (el?.value || '').trim();
  }

  /** Fill the Cashier dropdown; keep the current pick if it still exists. */
  async function loadCashierOptions() {
    const el = document.getElementById('history-cashier-filter');
    if (!el || !window.auth?.getToken?.()) return;
    try {
      const res = await fetch(`${API_BASE}/api/orders/history-cashiers`, {
        headers: { ...window.auth.getAuthHeaders() },
      });
      if (!res.ok) return;
      const rows = await res.json().catch(() => []);
      if (!Array.isArray(rows)) return;
      const keep = el.value;
      el.innerHTML =
        '<option value="">All cashiers</option>' +
        rows
          .map((u) => `<option value="${escapeHtml(u.id)}">${escapeHtml(u.username)}</option>`)
          .join('');
      el.value = rows.some((u) => String(u.id) === keep) ? keep : '';
    } catch (_) {
      /* dropdown stays as is; history itself still works */
    }
  }

  // Account is limited to the last 90 days (same rule as its reports).
  const ACCOUNT_MAX_DAYS = 90;
  (function limitAccountDatePicker() {
    if (currentUserRole() !== 'account') return;
    const el = document.getElementById('history-date');
    if (el && window.myanmarDay?.addDaysIso) {
      el.min = window.myanmarDay.addDaysIso(todayIsoDate(), -(ACCOUNT_MAX_DAYS - 1));
    }
  })();

  function selectedDiscountFilter() {
    const el = document.getElementById('history-discount-filter');
    return (el?.value || 'all').trim() || 'all';
  }

  function selectedStatusFilter() {
    if (!canViewCancelledHistory()) return 'paid';
    const el = document.getElementById('history-status-filter');
    return (el?.value || 'paid').trim() || 'paid';
  }

  function selectedViewMode() {
    const el = document.getElementById('history-view-mode');
    return (el?.value || 'orders').trim() === 'vouchers' ? 'vouchers' : 'orders';
  }

  function syncHistoryViewChrome() {
    const vouchers = selectedViewMode() === 'vouchers';
    document.getElementById('history-orders-wrap')?.classList.toggle('hidden', vouchers);
    document.getElementById('history-vouchers-wrap')?.classList.toggle('hidden', !vouchers);
    const statusWrap = document.getElementById('history-status-wrap');
    if (statusWrap && canViewCancelledHistory()) {
      statusWrap.classList.toggle('hidden', vouchers);
    }
    const countLabel = document.getElementById('history-count-label');
    if (countLabel && !countLabel.querySelector('#history-order-count')) {
      /* keep structure */
    }
    if (countLabel) {
      const strong = document.getElementById('history-order-count');
      const n = strong ? strong.outerHTML : '<strong id="history-order-count" class="text-slate-800">0</strong>';
      countLabel.innerHTML = vouchers ? `Vouchers: ${n}` : `Orders: ${n}`;
    }
  }

  function historyQuery() {
    const params = new URLSearchParams();
    params.set('date', selectedDate());
    const status = selectedStatusFilter();
    if (status && status !== 'paid') params.set('status', status);
    const discount = selectedDiscountFilter();
    if (discount && discount !== 'all') params.set('discount', discount);
    const cashier = selectedCashierId();
    if (cashier) params.set('cashier_id', cashier);
    return params.toString();
  }

  (function showStatusFilterForAdmin() {
    const wrap = document.getElementById('history-status-wrap');
    if (wrap && canViewCancelledHistory()) wrap.classList.remove('hidden');
  })();

  function discountSummary(order) {
    const parts = [];
    const orderDisc = Number(order.order_discount_amount || 0);
    const itemDisc = Number(order.item_discount_total || 0);
    if (orderDisc > 0) parts.push(`Order ${formatMoney(orderDisc)}`);
    if (itemDisc > 0) parts.push(`Item ${formatMoney(itemDisc)}`);
    return parts.length ? parts.join(' · ') : '—';
  }

  /**
   * @param {{ silent?: boolean }} [opts] silent = live refresh: no "Loading…" flash,
   *   no toasts/error rows on failure (last good data stays on screen).
   */
  async function loadHistory(opts) {
    const silent = !!(opts && opts.silent === true);
    const seq = ++historyRequestSeq;
    if (!silent) {
      voucherOrdersCache = { key: '', byId: null };
    }
    const date = selectedDate();
    const mode = selectedViewMode();
    syncHistoryViewChrome();
    const body =
      mode === 'vouchers'
        ? document.getElementById('history-vouchers-body')
        : document.getElementById('history-orders-body');
    if (!date) {
      if (!silent && window.toast?.error) window.toast.error('Pick a date first.');
      return;
    }
    if (body && !silent) {
      const cols = mode === 'vouchers' ? 7 : 8;
      body.innerHTML = `<tr><td colspan="${cols}" class="px-4 py-6 text-slate-500 text-center">Loading…</td></tr>`;
    }
    try {
      const voucherPaidKey = mode === 'vouchers' ? paidHistoryQuery() : '';
      const path =
        mode === 'vouchers'
          ? `/api/orders/daily-vouchers?${historyQuery()}`
          : `/api/orders/daily-history?${historyQuery()}`;
      const res = await fetch(`${API_BASE}${path}`, {
        headers: { ...window.auth.getAuthHeaders() },
      });
      if (window.auth?.checkUnauthorized?.(res)) return;
      const data = await res.json().catch(() => ({}));
      // Drop stale responses if the user switched mode, filters, or triggered a newer load.
      if (seq !== historyRequestSeq || date !== selectedDate() || mode !== selectedViewMode()) return;
      if (!res.ok) {
        if (silent) return;
        const msg = data.detail || 'Failed to load order history';
        if (window.toast?.error) window.toast.error(typeof msg === 'string' ? msg : JSON.stringify(msg));
        if (body) {
          const cols = mode === 'vouchers' ? 7 : 8;
          body.innerHTML = `<tr><td colspan="${cols}" class="px-4 py-6 text-red-600 text-center">${escapeHtml(String(msg))}</td></tr>`;
        }
        return;
      }
      voucherOrdersCache = { key: '', byId: null };
      if (mode === 'vouchers') renderVoucherHistory(data, voucherPaidKey);
      else renderHistory(data);
    } catch (err) {
      if (seq !== historyRequestSeq) return;
      console.error(err);
      if (silent) return;
      if (window.toast?.error) window.toast.error('Failed to load order history');
      if (body) {
        const cols = mode === 'vouchers' ? 7 : 8;
        body.innerHTML = `<tr><td colspan="${cols}" class="px-4 py-6 text-red-600 text-center">Failed to load.</td></tr>`;
      }
    }
  }

  function statusBadge(orderOrStatus) {
    const order = orderOrStatus && typeof orderOrStatus === 'object' ? orderOrStatus : null;
    const s = String((order ? order.status : orderOrStatus) || '').toLowerCase();
    const scope = String((order && order.cancel_scope) || '').toLowerCase();
    if (scope === 'partial') {
      return '<span class="text-[11px] font-semibold px-1.5 py-0.5 rounded bg-amber-100 text-amber-800">Partial cancel</span>';
    }
    if (s === 'cancelled' || scope === 'full') {
      return '<span class="text-[11px] font-semibold px-1.5 py-0.5 rounded bg-rose-100 text-rose-700">Cancelled</span>';
    }
    if (s === 'paid' || s === 'completed') {
      return '<span class="text-[11px] font-semibold px-1.5 py-0.5 rounded bg-emerald-100 text-emerald-700">Paid</span>';
    }
    return escapeHtml(s || '—');
  }

  function searchQuery() {
    return (document.getElementById('history-order-search')?.value || '').trim().toLowerCase();
  }

  /** Match kitchen Order # (exact) or daily voucher text (client-side, current day load). */
  function orderMatchesSearch(order, q) {
    if (!q) return true;
    const idStr = String(order.id ?? '');
    const voucher = String(order.voucher_no || '').toLowerCase();
    const bare = q.replace(/^#/, '');
    if (/^\d+$/.test(bare) && idStr === bare) return true;
    if (voucher && (voucher === q || voucher.includes(q))) return true;
    return false;
  }

  function renderHistory(data) {
    loadedOrders = Array.isArray(data?.orders) ? data.orders.slice() : [];
    loadedVouchers = [];
    loadedSummary = {
      order_count: data?.order_count ?? loadedOrders.length,
      grand_total: data?.grand_total ?? 0,
    };
    ordersById = {};
    loadedOrders.forEach((o) => {
      ordersById[Number(o.id)] = o;
    });
    renderFilteredHistory();
  }

  function renderVoucherHistory(data, paidKey) {
    loadedVouchers = Array.isArray(data?.vouchers) ? data.vouchers.slice() : [];
    loadedOrders = [];
    loadedVoucherQueryKey = paidKey || paidHistoryQuery();
    loadedSummary = {
      voucher_count: data?.voucher_count ?? loadedVouchers.length,
      grand_total: data?.grand_total ?? 0,
    };
    renderFilteredVouchers();
  }

  function voucherMatchesSearch(row, q) {
    if (!q) return true;
    const voucher = String(row.voucher_no || '').toLowerCase();
    const ids = (row.order_ids || []).map((id) => String(id));
    const bare = q.replace(/^#/, '');
    if (voucher && (voucher === q || voucher.includes(q))) return true;
    if (/^\d+$/.test(bare) && ids.includes(bare)) return true;
    return false;
  }

  function renderFilteredVouchers() {
    syncHistoryViewChrome();
    const q = searchQuery();
    const rows = loadedVouchers.filter((r) => voucherMatchesSearch(r, q));
    const countEl = document.getElementById('history-order-count');
    const totalEl = document.getElementById('history-grand-total');
    if (q) {
      if (countEl) countEl.textContent = `${rows.length} / ${loadedVouchers.length}`;
      const filteredTotal = rows.reduce((sum, r) => sum + (Number(r.total_amount) || 0), 0);
      if (totalEl) totalEl.textContent = formatMoney(filteredTotal);
    } else {
      if (countEl) countEl.textContent = String(loadedSummary?.voucher_count ?? loadedVouchers.length);
      if (totalEl) totalEl.textContent = formatMoney(loadedSummary?.grand_total ?? 0);
    }
    const body = document.getElementById('history-vouchers-body');
    if (!body) return;
    if (!loadedVouchers.length) {
      body.innerHTML = '<tr><td colspan="7" class="px-4 py-6 text-slate-500 text-center">No vouchers for this day.</td></tr>';
      return;
    }
    if (!rows.length) {
      body.innerHTML = '<tr><td colspan="7" class="px-4 py-6 text-slate-500 text-center">No voucher match.</td></tr>';
      return;
    }
    body.innerHTML = rows
      .map((r) => {
        const ids = (r.order_ids || []).map((id) => `#${id}`).join(', ');
        return `
        <tr class="border-b border-slate-100 hover:bg-slate-50">
          <td class="px-4 py-2 font-medium font-mono text-xs">${escapeHtml(r.voucher_no || '—')}</td>
          <td class="px-4 py-2 font-mono text-xs">${escapeHtml(ids || '—')}</td>
          <td class="px-4 py-2">${escapeHtml(formatTime(r.created_at))}</td>
          <td class="px-4 py-2">${escapeHtml(r.cashier_name || '—')}</td>
          <td class="px-4 py-2">${escapeHtml(r.payment_method || '—')}</td>
          <td class="px-4 py-2 text-right">${escapeHtml(formatMoney(r.total_amount))}</td>
          <td class="px-4 py-2 text-right">
            <button type="button" data-view-voucher="${escapeHtml(r.voucher_no || '')}"
              class="px-3 py-1 text-xs font-medium rounded bg-slate-800 text-white hover:bg-slate-900">
              View Details
            </button>
          </td>
        </tr>`;
      })
      .join('');
    body.querySelectorAll('[data-view-voucher]').forEach((btn) => {
      btn.addEventListener('click', () => {
        openVoucherDetail(btn.getAttribute('data-view-voucher') || '');
      });
    });
  }

  function renderFilteredHistory() {
    if (selectedViewMode() === 'vouchers') {
      renderFilteredVouchers();
      return;
    }
    syncHistoryViewChrome();
    const q = searchQuery();
    const orders = loadedOrders.filter((o) => orderMatchesSearch(o, q));
    const countEl = document.getElementById('history-order-count');
    const totalEl = document.getElementById('history-grand-total');
    if (q) {
      if (countEl) countEl.textContent = `${orders.length} / ${loadedOrders.length}`;
      const useVoid = selectedStatusFilter() === 'cancelled';
      const filteredTotal = orders.reduce((sum, o) => {
        const amt = useVoid ? (o.cancelled_amount ?? o.total_amount) : o.total_amount;
        return sum + (Number(amt) || 0);
      }, 0);
      if (totalEl) totalEl.textContent = formatMoney(filteredTotal);
    } else {
      if (countEl) countEl.textContent = String(loadedSummary?.order_count ?? loadedOrders.length);
      if (totalEl) totalEl.textContent = formatMoney(loadedSummary?.grand_total ?? 0);
    }

    const body = document.getElementById('history-orders-body');
    if (!body) return;
    if (!loadedOrders.length) {
      body.innerHTML = '<tr><td colspan="8" class="px-4 py-6 text-slate-500 text-center">No orders for this day.</td></tr>';
      return;
    }
    if (!orders.length) {
      body.innerHTML = '<tr><td colspan="8" class="px-4 py-6 text-slate-500 text-center">No Order # / voucher match.</td></tr>';
      return;
    }
    body.innerHTML = orders
      .map((o) => `
        <tr class="border-b border-slate-100 hover:bg-slate-50">
          <td class="history-col-order px-4 py-2 font-mono text-xs">#${escapeHtml(o.id)}</td>
          <td class="px-4 py-2 font-medium">${escapeHtml(voucherLabel(o))}</td>
          <td class="px-4 py-2">${statusBadge(o)}</td>
          <td class="px-4 py-2">${escapeHtml(formatTime(o.created_at))}</td>
          <td class="px-4 py-2">${escapeHtml(o.cashier_name || '—')}</td>
          <td class="px-4 py-2 text-right text-xs">${escapeHtml(discountSummary(o))}</td>
          <td class="px-4 py-2 text-right">${escapeHtml(formatMoney(
            selectedStatusFilter() === 'cancelled'
              ? (o.cancelled_amount ?? o.total_amount)
              : o.total_amount
          ))}</td>
          <td class="px-4 py-2 text-right">
            <button type="button" data-view-order-id="${o.id}"
              class="px-3 py-1 text-xs font-medium rounded bg-slate-800 text-white hover:bg-slate-900">
              View Details
            </button>
          </td>
        </tr>`)
      .join('');

    body.querySelectorAll('[data-view-order-id]').forEach((btn) => {
      btn.addEventListener('click', () => {
        openDetail(Number(btn.getAttribute('data-view-order-id')));
      });
    });
  }

  // "KPay", "Split: Cash 2,000 Ks + KPay 3,000 Ks", ...
  // Daily voucher number (YYYYMMDD-NNNN); orders from before the feature show their id.
  function voucherLabel(order) {
    return order.voucher_no || `#${order.id}`;
  }

  function paymentLabel(order) {
    const names = { cash: 'Cash', kpay: 'KPay', mmqr: 'MMQR', mobile_money: 'Mobile Money', split: 'Split' };
    const method = String(order.payment_method || '').toLowerCase();
    const label = names[method] || String(order.payment_method || '');
    if (method !== 'split') return label;
    const kpay = Number(order.kpay_amount) || 0;
    const mmqr = Number(order.mmqr_amount) || 0;
    // Mobile money recorded before KPay / MMQR were separated.
    const otherMobile = (Number(order.mobile_money_amount) || 0) - kpay - mmqr;
    const parts = [
      ['Cash', Number(order.cash_amount) || 0],
      ['KPay', kpay],
      ['MMQR', mmqr],
      ['Mobile', otherMobile],
    ]
      .filter(([, amount]) => amount > 0)
      .map(([name, amount]) => `${name} ${formatMoney(amount)}`);
    return parts.length ? `${label}: ${parts.join(' + ')}` : label;
  }

  function paidHistoryQuery() {
    const params = new URLSearchParams();
    params.set('date', selectedDate());
    const discount = selectedDiscountFilter();
    if (discount && discount !== 'all') params.set('discount', discount);
    const cashier = selectedCashierId();
    if (cashier) params.set('cashier_id', cashier);
    return params.toString();
  }

  async function paidOrdersById() {
    const key = loadedVoucherQueryKey || paidHistoryQuery();
    if (voucherOrdersCache.key === key && voucherOrdersCache.byId) return voucherOrdersCache.byId;
    const res = await fetch(`${API_BASE}/api/orders/daily-history?${key}`, {
      headers: { ...window.auth.getAuthHeaders() },
    });
    if (window.auth?.checkUnauthorized?.(res)) return null;
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const msg = data.detail || 'Failed to load voucher details';
      throw new Error(typeof msg === 'string' ? msg : JSON.stringify(msg));
    }
    const byId = {};
    (Array.isArray(data.orders) ? data.orders : []).forEach((order) => {
      byId[Number(order.id)] = order;
      ordersById[Number(order.id)] = order;
    });
    voucherOrdersCache = { key, byId };
    return byId;
  }

  function orderDetailHtml(order) {
    const typeLabel = String(order.order_type || '').toLowerCase() === 'takeaway' ? 'Takeaway' : 'Dine-in';
    const meta = [
      `<p><span class="text-slate-500">Order #:</span> ${escapeHtml(order.id)} <span class="text-slate-400">(same as kitchen slip)</span></p>`,
      order.voucher_no
        ? `<p><span class="text-slate-500">Voucher:</span> ${escapeHtml(order.voucher_no)}</p>`
        : '',
      `<p><span class="text-slate-500">Status:</span> ${statusBadge(order)}</p>`,
      `<p><span class="text-slate-500">Time:</span> ${escapeHtml(formatTime(order.created_at))}</p>`,
      `<p><span class="text-slate-500">Type:</span> ${escapeHtml(typeLabel)}</p>`,
      order.customer_name ? `<p><span class="text-slate-500">Customer:</span> ${escapeHtml(order.customer_name)}</p>` : '',
      order.table_id != null ? `<p><span class="text-slate-500">Table id:</span> ${escapeHtml(order.table_id)}</p>` : '',
      `<p><span class="text-slate-500">Cashier:</span> ${escapeHtml(order.cashier_name || '—')}</p>`,
      order.payment_method ? `<p><span class="text-slate-500">Payment:</span> ${escapeHtml(paymentLabel(order))}</p>` : '',
      Number(order.order_discount_amount) > 0
        ? `<p><span class="text-slate-500">Order discount:</span> ${escapeHtml(formatMoney(order.order_discount_amount))}</p>`
        : '',
      Number(order.item_discount_total) > 0
        ? `<p><span class="text-slate-500">Item discounts:</span> ${escapeHtml(formatMoney(order.item_discount_total))}</p>`
        : '',
      Number(order.cancelled_amount) > 0
        ? `<p><span class="text-slate-500">Cancelled amount:</span> ${escapeHtml(formatMoney(order.cancelled_amount))}</p>`
        : '',
      `<p><span class="text-slate-500">Bill total:</span> <strong>${escapeHtml(formatMoney(order.total_amount))}</strong></p>`,
    ].join('');

    const items = Array.isArray(order.items) ? order.items : [];
    const itemsHtml = items.length
      ? items
          .map((item) => {
            const takeaway = item.is_takeaway
              ? '<span class="ml-2 text-[11px] font-semibold px-1.5 py-0.5 rounded bg-orange-100 text-orange-800">🛍️ ပါဆယ်</span>'
              : '';
            const mods = Array.isArray(item.selected_modifiers) ? item.selected_modifiers : [];
            const modsHtml = mods.length
              ? `<ul class="mt-1 text-xs text-slate-500 space-y-0.5">${mods
                  .map((m) => {
                    const q = Math.max(1, Math.floor(Number(m?.quantity) || 1));
                    const label = q > 1 ? `+ ${escapeHtml(m?.name || '')} ×${q}` : `+ ${escapeHtml(m?.name || '')}`;
                    const price = Number(m?.price || 0);
                    return `<li>${label}${price ? ` (${escapeHtml(formatMoney(price * q))})` : ''}</li>`;
                  })
                  .join('')}</ul>`
              : '';
            const note = item.note
              ? `<p class="mt-1 text-xs text-amber-700">Note: ${escapeHtml(item.note)}</p>`
              : '';
            const isCancelled = String(item.item_status || '').toLowerCase() === 'cancelled';
            const cancelledBadge = isCancelled
              ? '<span class="ml-2 text-[11px] font-semibold px-1.5 py-0.5 rounded bg-rose-100 text-rose-800">Cancelled</span>'
              : '';
            const cancelledMeta = isCancelled
              ? `<p class="mt-1 text-xs text-rose-700">Cancelled by: ${escapeHtml(item.cancelled_by_name || 'Unknown')}${
                  item.cancelled_at ? ` · ${escapeHtml(formatTime(item.cancelled_at))}` : ''
                }</p>`
              : '';
            const boxClass = isCancelled
              ? 'border border-rose-200 bg-rose-50/60 rounded-md p-3'
              : 'border border-slate-200 rounded-md p-3';
            return `
              <div class="${boxClass}">
                <div class="flex justify-between gap-2">
                  <div class="font-medium text-slate-800">${escapeHtml(item.menu_item_name)}${takeaway}${cancelledBadge}</div>
                  <div class="text-right shrink-0">
                    <div class="text-xs text-slate-500">Qty ${escapeHtml(item.quantity)}</div>
                    <div class="font-semibold${isCancelled ? ' line-through text-rose-700' : ''}">${escapeHtml(formatMoney(item.subtotal))}</div>
                  </div>
                </div>
                ${modsHtml}
                ${note}
                ${cancelledMeta}
              </div>`;
          })
          .join('')
      : '<p class="text-slate-500">No line items.</p>';

    return `${meta}<div class="pt-2 space-y-2">${itemsHtml}</div>`;
  }

  function showDetail(titleText, html) {
    const modal = document.getElementById('history-detail-modal');
    const title = document.getElementById('history-detail-title');
    const body = document.getElementById('history-detail-body');
    if (!modal || !body) return;
    if (title) title.textContent = titleText;
    body.innerHTML = html;
    modal.classList.remove('hidden');
  }

  function openDetail(orderId) {
    detailRequestSeq += 1;
    const order = ordersById[orderId];
    if (!order) return;
    showDetail(
      `Order #${order.id}${order.voucher_no ? ` · ${order.voucher_no}` : ''}`,
      orderDetailHtml(order)
    );
  }

  async function openVoucherDetail(voucherNo) {
    const row = loadedVouchers.find((r) => String(r.voucher_no || '') === String(voucherNo || ''));
    if (!row) return;
    const seq = ++detailRequestSeq;
    showDetail(row.voucher_no || 'Voucher', '<p class="text-slate-500">Loading…</p>');
    try {
      const byId = await paidOrdersById();
      if (!byId || seq !== detailRequestSeq) return;
      const orders = (row.order_ids || []).map((id) => byId[Number(id)]).filter(Boolean);
      if (!orders.length) {
        showDetail(row.voucher_no || 'Voucher', '<p class="text-slate-500">No line items.</p>');
        return;
      }
      if (orders.length === 1) {
        const order = orders[0];
        showDetail(
          `Order #${order.id}${order.voucher_no ? ` · ${order.voucher_no}` : ''}`,
          orderDetailHtml(order)
        );
        return;
      }
      const html = orders
        .map(
          (order) => `
            <section class="border border-slate-200 rounded-md p-3 space-y-2">
              <h3 class="font-semibold text-slate-800">Order #${escapeHtml(order.id)}</h3>
              ${orderDetailHtml(order)}
            </section>`
        )
        .join('');
      showDetail(row.voucher_no || 'Voucher', `<div class="space-y-3">${html}</div>`);
    } catch (err) {
      if (seq !== detailRequestSeq) return;
      console.error(err);
      showDetail(row.voucher_no || 'Voucher', '<p class="text-red-600">Failed to load voucher details.</p>');
      if (window.toast?.error) window.toast.error(err.message || 'Failed to load voucher details');
    }
  }

  function closeDetail() {
    detailRequestSeq += 1;
    document.getElementById('history-detail-modal')?.classList.add('hidden');
  }

  async function exportExcel() {
    const date = selectedDate();
    if (!date) {
      if (window.toast?.error) window.toast.error('Pick a date first.');
      return;
    }
    try {
      const res = await fetch(
        `${API_BASE}/api/orders/daily-history/export?${historyQuery()}`,
        { headers: { ...window.auth.getAuthHeaders() } }
      );
      if (window.auth?.checkUnauthorized?.(res)) return;
      if (!res.ok) {
        const data = await res.json().catch(() => ({}));
        const msg = data.detail || 'Export failed';
        if (window.toast?.error) window.toast.error(typeof msg === 'string' ? msg : JSON.stringify(msg));
        return;
      }
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `order-history-${date}.xlsx`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
      if (window.toast?.success) window.toast.success('Excel downloaded.');
    } catch (err) {
      console.error(err);
      if (window.toast?.error) window.toast.error('Export failed');
    }
  }

  document.getElementById('history-date').value = todayIsoDate();
  document.getElementById('btn-load-history')?.addEventListener('click', () => loadHistory());
  document.getElementById('btn-export-excel')?.addEventListener('click', exportExcel);
  document.getElementById('btn-close-history-detail')?.addEventListener('click', closeDetail);
  document.getElementById('history-detail-modal')?.addEventListener('click', (e) => {
    if (e.target === e.currentTarget) closeDetail();
  });
  document.getElementById('history-order-search')?.addEventListener('input', () => {
    if (selectedViewMode() === 'vouchers') {
      if (loadedVouchers.length) renderFilteredVouchers();
    } else if (loadedOrders.length) {
      renderFilteredHistory();
    }
  });
  document.getElementById('history-cashier-filter')?.addEventListener('change', () => loadHistory());
  document.getElementById('history-view-mode')?.addEventListener('change', () => {
    syncHistoryViewChrome();
    loadHistory();
  });
  syncHistoryViewChrome();

  if (window.auth?.getToken?.()) {
    loadCashierOptions().then(() => loadHistory());
    // FR-H-LIVE: refresh silently on paid/cancelled events, focus, reconnect, Myanmar midnight.
    window.liveRefresh?.start({
      onRefresh: () => {
        loadCashierOptions();
        return loadHistory({ silent: true });
      },
      onDayRollover: (prevDay, newDay) => {
        // Only follow the day if the picker still shows the previous "today".
        const el = document.getElementById('history-date');
        if (el && el.value === prevDay) el.value = newDay;
      },
    });
  }
})();
