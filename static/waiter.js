const API_BASE = '';

(function guard() {
  if (!window.auth) return;
  if (!window.auth.requireAuth()) return;
  if (!window.auth.requireRole(['waiter', 'admin', 'root', 'cashier'])) return;
  window.auth.renderNav('pos-nav');
  window.auth.consumeUnauthorizedFlag();
})();

const AUTO_LOGOUT_AFTER_SUBMIT = false;
const TOKEN_KEY = 'pos_token';
const USER_KEY = 'pos_user';
const cart = new Map();
let menuItems = [];
let categories = [];
let activeCategoryId = null;
let zones = [];
let activeZoneId = null;
let currentView = 'tables'; // 'tables' | 'takeaway'
let selectedTableId = null;
let activeOrderContext = null;
let takeawayOrders = [];
let refreshTimer = null;
let tableDetailsOpen = false;
let tableDetailsOrderId = null;
let tableDetailsTableId = null;
let tableDetailsTableName = '';
let tableDetailsOrderContext = null;
let modifierModalItem = null;
let modifierModalQty = 1;
let predefinedInstructions = [];
let takeawayPromptResolver = null;
let takeawayOrdersById = new Map();
let takeawayPollTimer = null;
let submitOrderInFlight = false;

function t(key, fallback) {
  return window.i18n?.t?.(key, fallback) || fallback || key;
}

function tableLabel(table) {
  if (window.tableDisplay?.displayTableName) {
    return window.tableDisplay.displayTableName(table);
  }
  const raw = table?.name || table?.name_or_number || `#${table?.id ?? ''}`;
  return String(raw).replace(/^table\s+/i, '').trim() || raw;
}

function tableNameById(tableId, fallback) {
  const table = zones.flatMap((z) => z.tables || []).find((t) => t.id === tableId);
  if (table) return tableLabel(table);
  if (window.tableDisplay?.displayTableName) {
    return window.tableDisplay.displayTableName(fallback, tableId);
  }
  return fallback ? String(fallback).replace(/^table\s+/i, '').trim() : `#${tableId}`;
}

function escapeHtml(text) {
  const div = document.createElement('div');
  div.textContent = text ?? '';
  return div.innerHTML;
}

/** Fallback when API omits waiter display string (spec: tech-stack deleted-user label). */
function displayOrderWaiterLine(name) {
  const s = name != null && String(name).trim() !== '' ? String(name).trim() : '';
  return s || t('deleted_user', '[Deleted User]');
}

function escapeAttr(text) {
  const div = document.createElement('div');
  div.textContent = text ?? '';
  return div.innerHTML.replace(/"/g, '&quot;');
}

function toNumber(value, fallback = 0) {
  const n = Number(value);
  return Number.isFinite(n) ? n : fallback;
}

function normalizeSelectedModifiers(raw) {
  if (!Array.isArray(raw)) return [];
  return raw
    .map((m) => {
      const quantity = Math.max(1, Math.floor(toNumber(m?.quantity, 1)));
      return {
        name: String(m?.name || '').trim(),
        price: toNumber(m?.price, 0),
        group: m?.group ? String(m.group) : null,
        quantity,
      };
    })
    .filter((m) => m.name);
}

/** Linked add-ons follow their main item's price (specs/feature-linked-addons).
 *  Re-read the price of picked add-ons from a fresh modifiers_config (matched by group + name).
 *  This is only the screen preview: the server prices linked add-ons itself when the order is sent. */
function refreshLinkedModifierPrices(selectedModifiers, modifiersConfig) {
  const keyOf = (group, name) => `${String(group || '').trim()}\u0000${String(name || '').trim()}`;
  const linkedPrices = new Map();
  (Array.isArray(modifiersConfig) ? modifiersConfig : []).forEach((group) => {
    (Array.isArray(group?.options) ? group.options : []).forEach((opt) => {
      if (opt?.linked_menu_item_id != null) {
        linkedPrices.set(keyOf(group?.group, opt?.name), toNumber(opt.price, 0));
      }
    });
  });
  if (!linkedPrices.size) return;
  (Array.isArray(selectedModifiers) ? selectedModifiers : []).forEach((m) => {
    const key = keyOf(m?.group, m?.name);
    if (linkedPrices.has(key)) m.price = linkedPrices.get(key);
  });
}

function modifiersTotal(selectedModifiers) {
  return normalizeSelectedModifiers(selectedModifiers).reduce(
    (sum, m) => sum + toNumber(m.price, 0) * Math.max(1, Math.floor(toNumber(m.quantity, 1))),
    0
  );
}

function getRawBasePrice(menuItem, isTakeaway = false) {
  if (isTakeaway && menuItem?.takeaway_price != null) {
    return toNumber(menuItem.takeaway_price, 0);
  }
  return toNumber(menuItem?.price, 0);
}

function resolveMenuDiscountConfig(menuItem, effectiveBase) {
  let discountType = String(menuItem?.discount_type || 'none').toLowerCase();
  let discountValue = toNumber(menuItem?.discount_value, 0);
  if (discountType !== 'percentage' && discountType !== 'fixed') discountType = 'none';
  if (discountType === 'none') {
    const legacySale = toNumber(menuItem?.discount_price, 0);
    if (legacySale > 0 && effectiveBase > legacySale) {
      discountType = 'fixed';
      discountValue = roundMoney(effectiveBase - legacySale);
    }
  }
  return { discountType, discountValue };
}

function computeUnitDiscount(menuItem, isTakeaway = false) {
  const base = roundMoney(getRawBasePrice(menuItem, isTakeaway));
  const { discountType, discountValue } = resolveMenuDiscountConfig(menuItem, base);
  if (discountType === 'percentage' && discountValue > 0) return Math.min(roundMoney((base * discountValue) / 100), base);
  if (discountType === 'fixed' && discountValue > 0) return Math.min(roundMoney(discountValue), base);
  return 0;
}

function getEffectiveBasePrice(menuItem, isTakeaway = false) {
  return getRawBasePrice(menuItem, isTakeaway);
}

function defaultCartLineTakeaway() {
  if (!activeOrderContext) return false;
  if (activeOrderContext.walk_in === true) return true;
  if (activeOrderContext.append_mode === true) return true;
  return activeOrderContext.type === 'takeaway';
}

function formatTakeawayOrderLabel(orderId) {
  return `🛍️ ${t('takeaway', 'Takeaway')} #${orderId}`;
}

function roundMoney(value) {
  const safe = Number.isFinite(value) ? value : 0;
  const normalized = safe < 0
    ? -Math.round(Number(Math.abs(safe).toFixed(6)))
    : Math.round(Number(safe.toFixed(6)));
  return normalized === 0 ? 0 : normalized;
}

function computeUnitTax(menuItem, isTakeaway = false) {
  const base = roundMoney(getRawBasePrice(menuItem, isTakeaway));
  const unitDiscount = computeUnitDiscount(menuItem, isTakeaway);
  const discounted = roundMoney(Math.max(base - unitDiscount, 0));
  const taxType = String(menuItem?.tax_type || 'none').toLowerCase();
  const taxValue = toNumber(menuItem?.tax_value, 0);
  if (taxType === 'percentage' && taxValue > 0) return roundMoney((discounted * taxValue) / 100);
  if (taxType === 'fixed' && taxValue > 0) return roundMoney(taxValue);
  return 0;
}

function computeLineUnitPrice(menuItem, selectedModifiers, isTakeaway = false) {
  const base = roundMoney(getRawBasePrice(menuItem, isTakeaway));
  const unitDiscount = computeUnitDiscount(menuItem, isTakeaway);
  const discounted = roundMoney(Math.max(base - unitDiscount, 0));
  const unitTax = computeUnitTax(menuItem, isTakeaway);
  return roundMoney(discounted + unitTax + modifiersTotal(selectedModifiers));
}

function computeLinePricingBreakdown(menuItem, selectedModifiers, isTakeaway = false) {
  const base = roundMoney(getRawBasePrice(menuItem, isTakeaway));
  const unitDiscount = computeUnitDiscount(menuItem, isTakeaway);
  const unitTax = computeUnitTax(menuItem, isTakeaway);
  const mods = roundMoney(modifiersTotal(selectedModifiers));
  const finalUnit = roundMoney(base - unitDiscount + unitTax + mods);
  return { base, unitDiscount, unitTax, mods, finalUnit };
}

function renderItemBreakdownHtml(breakdown) {
  const { base, unitDiscount, unitTax } = breakdown;
  if (unitDiscount <= 0 && unitTax <= 0) return '';
  const parts = [`${t('base', 'Base')}: ${formatMoney(base)}`];
  if (unitDiscount > 0) parts.push(`${t('disc', 'Disc')}: -${formatMoney(unitDiscount)}`);
  if (unitTax > 0) parts.push(`${t('tax', 'Tax')}: +${formatMoney(unitTax)}`);
  return `<div class="text-xs text-slate-500 mt-0.5">${parts.join(' | ')}</div>`;
}

function getMenuPriceHtml(menuItem) {
  const normal = toNumber(menuItem?.price, 0);
  const unitDiscount = computeUnitDiscount(menuItem, false);
  const discounted = roundMoney(normal - unitDiscount);
  if (unitDiscount > 0) {
    return `
      <div class="flex items-center gap-2 mt-0.5">
        <span class="line-through text-gray-500 text-xs">${formatMoney(normal)}</span>
        <span class="text-red-500 font-bold text-sm">${formatMoney(discounted)}</span>
      </div>
    `;
  }
  const legacySale = toNumber(menuItem?.discount_price, 0);
  if (legacySale > 0 && normal > legacySale) {
    return `
      <div class="flex items-center gap-2 mt-0.5">
        <span class="line-through text-gray-500 text-xs">${formatMoney(normal)}</span>
        <span class="text-red-500 font-bold text-sm">${formatMoney(legacySale)}</span>
      </div>
    `;
  }
  return `<span class="text-sm text-slate-600 block">${formatMoney(normal)}</span>`;
}

function buildCartLineKey(menuItemId, selectedModifiers, specialInstructions, isTakeaway = false) {
  const normalized = normalizeSelectedModifiers(selectedModifiers)
    .map((m) => ({
      name: m.name,
      price: Number(toNumber(m.price, 0).toFixed(2)),
      group: m.group || null,
      quantity: Math.max(1, Math.floor(toNumber(m.quantity, 1))),
    }))
    .sort((a, b) => `${a.group || ''}|${a.name}`.localeCompare(`${b.group || ''}|${b.name}`));
  const note = String(specialInstructions || '').trim();
  return `${menuItemId}::${JSON.stringify(normalized)}::${note}::${isTakeaway ? '1' : '0'}`;
}

function getMenuItemById(id) {
  return menuItems.find((m) => m.id === id) || null;
}

/** Linked submenu follows the main item's In Stock flag (specs/feature-linked-addons FR-L4). */
function isLinkedAddonUnavailable(opt) {
  const linkId = Number(opt?.linked_menu_item_id);
  if (!Number.isFinite(linkId) || linkId <= 0) return false;
  const target = getMenuItemById(linkId);
  if (!target) return true; // missing from live menu → treat as unavailable
  return target.is_available === false;
}

function showWarning(message) {
  if (window.toast?.warning) {
    window.toast.warning(message);
    return;
  }
  if (window.toast?.info) {
    window.toast.info(message);
    return;
  }
  console.warn(message);
}

function showError(message) {
  if (window.toast?.error) window.toast.error(message);
  else if (window.CustomDialog?.alert) window.CustomDialog.alert(t('error', 'Error'), message);
  else console.warn(message);
}

function showSuccess(message) {
  if (window.toast?.success) window.toast.success(message);
  else if (window.CustomDialog?.alert) window.CustomDialog.alert(t('success', 'Success'), message);
  else console.info(message);
}

async function showSelectContextAlert() {
  const title = t('attention', 'Attention');
  const message = t('select_context_first', 'Please select a Table or create a Takeaway order first.');
  if (window.CustomDialog?.alert) {
    await window.CustomDialog.alert(title, message);
    return;
  }
  showError(message);
}

function showNativeConfirmModal(title, message) {
  return new Promise((resolve) => {
    const backdrop = document.createElement('div');
    backdrop.className = 'fixed inset-0 bg-black/40 z-[10000] flex items-center justify-center p-4';

    const modal = document.createElement('div');
    modal.className = 'w-full max-w-md bg-white rounded-lg shadow-2xl overflow-hidden';
    modal.innerHTML = `
      <div class="px-4 py-3 border-b border-slate-200">
        <h3 class="text-lg font-semibold text-slate-800">${escapeHtml(title)}</h3>
      </div>
      <div class="px-4 py-4 text-sm text-slate-700">
        ${escapeHtml(message)}
      </div>
      <div class="px-4 py-3 border-t border-slate-200 bg-slate-50 flex items-center justify-end gap-2">
        <button type="button" data-confirm-cancel class="px-3 py-2 rounded border border-slate-300 text-slate-700 hover:bg-slate-100">${escapeHtml(t('cancel', 'Cancel'))}</button>
        <button type="button" data-confirm-ok class="px-4 py-2 rounded bg-rose-600 text-white hover:bg-rose-700">${escapeHtml(t('confirm', 'Confirm'))}</button>
      </div>
    `;

    function cleanup(result) {
      backdrop.remove();
      resolve(result);
    }

    modal.querySelector('[data-confirm-cancel]')?.addEventListener('click', () => cleanup(false));
    modal.querySelector('[data-confirm-ok]')?.addEventListener('click', () => cleanup(true));
    backdrop.addEventListener('click', (e) => {
      if (e.target === backdrop) cleanup(false);
    });
    document.addEventListener(
      'keydown',
      function onKeyDown(e) {
        if (e.key === 'Escape') {
          document.removeEventListener('keydown', onKeyDown);
          cleanup(false);
        }
      },
      { once: true }
    );

    backdrop.appendChild(modal);
    document.body.appendChild(backdrop);
  });
}

async function confirmAction(title, message) {
  if (window.CustomDialog?.confirm) {
    const result = await window.CustomDialog.confirm(title, message);
    return isConfirmAccepted(result);
  }
  return showNativeConfirmModal(title, message);
}

async function ensureActiveOrderContextSelected() {
  if (activeOrderContext) return true;
  await showSelectContextAlert();
  return false;
}

function updateCartUIContext() {
  const titleEl = document.getElementById('cart-context-title');
  const clearBtn = document.getElementById('cart-clear-context');
  const submitBtn = document.getElementById('submit-order');
  if (titleEl) {
    titleEl.textContent = activeOrderContext?.title || t('no_active_order', 'No Active Order');
  }
  if (clearBtn) {
    clearBtn.disabled = !activeOrderContext && cart.size === 0;
  }
  if (submitBtn) {
    submitBtn.disabled = !activeOrderContext || cart.size === 0;
  }
  syncMenuOrderContextBar();
}

function syncMenuOrderContextBar() {
  const labelEl = document.getElementById('menu-order-context-label');
  if (!labelEl) return;
  if (!activeOrderContext) {
    labelEl.textContent = t('none', 'None');
    return;
  }
  if (activeOrderContext.title) {
    labelEl.textContent = activeOrderContext.title;
    return;
  }
  if (activeOrderContext.type === 'takeaway') {
    labelEl.textContent = String(activeOrderContext.customer_name || '').trim()
      || t('walk_in_takeaway', 'Walk-in Takeaway');
    return;
  }
  const selected = zones.flatMap((z) => z.tables || []).find((t) => t.id === activeOrderContext.table_id);
  labelEl.textContent = selected ? tableLabel(selected) : t('none', 'None');
}

function focusTableSelectionPanel() {
  const floor = document.getElementById('waiter-pane-floor');
  if (floor) {
    floor.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }
  const walkIn = document.getElementById('btn-walk-in-takeaway');
  if (walkIn) walkIn.focus();
}

function setActiveOrderContext(nextContext) {
  activeOrderContext = nextContext ? { ...nextContext } : null;
  if (!activeOrderContext) {
    selectedTableId = null;
  } else if (activeOrderContext.type === 'dine_in') {
    selectedTableId = activeOrderContext.table_id ?? null;
  } else {
    selectedTableId = null;
  }
  updateCartUIContext();
}

function focusCartSidebar() {
  const sidebar = document.getElementById('cart-sidebar');
  if (sidebar) {
    sidebar.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  }
  const submitBtn = document.getElementById('submit-order');
  if (submitBtn) submitBtn.focus();
}

function clearCartAndContext() {
  closeDetailsSidebar();
  cart.clear();
  setActiveOrderContext(null);
  renderZoneTabs();
  updateOrderSourceView();
  renderSelectedTableLabel();
  renderCart();
  refreshMenuStockDisplay();
  if (window.toast?.info) window.toast.info(t('clear_context', 'Cancel / Clear Context'));
}

function autoLogoutToPin() {
  localStorage.removeItem(TOKEN_KEY);
  localStorage.removeItem(USER_KEY);
  localStorage.removeItem('pos_unauthorized');
  window.location.href = '/pin-login';
}

function isCashierRole() {
  return String(window.auth?.getUser?.()?.role || '').toLowerCase() === 'cashier';
}

const COUNTER_DASHBOARD_ROLES = new Set(['cashier', 'admin', 'root']);

function redirectCashierToBillingTab() {
  window.location.href = '/counter?tab=cashier';
}

function bindBackToDashboardNav() {
  const btn = document.getElementById('btn-back-to-dashboard');
  if (!btn) return;

  const role = String(window.auth?.getUser?.()?.role || '').toLowerCase();
  if (COUNTER_DASHBOARD_ROLES.has(role)) {
    btn.classList.remove('hidden');
    btn.textContent =
      role === 'cashier'
        ? t('back_to_cashier', '🔙 Back to Cashier')
        : t('back_to_dashboard', 'Dashboard');
  } else {
    btn.classList.add('hidden');
  }

  btn.addEventListener('click', () => {
    window.location.href = role === 'cashier' ? '/counter?tab=cashier' : '/counter';
  });
}

async function fetchJson(url, options = {}) {
  const res = await fetch(url, {
    ...options,
    headers: {
      ...(options.headers || {}),
      ...window.auth.getAuthHeaders(),
    },
  });
  if (window.auth && window.auth.checkUnauthorized(res)) return null;
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const msg = Array.isArray(data.detail)
      ? data.detail.map((x) => x.msg || x).join(', ')
      : (data.detail || 'Request failed');
    const error = new Error(msg);
    error.status = res.status;
    throw error;
  }
  return data;
}

async function fetchMenuItems() {
  return fetchJson(`${API_BASE}/api/menu-items/`);
}

async function fetchCategories() {
  return fetchJson(`${API_BASE}/api/categories/`);
}

async function fetchTablesStatus() {
  return fetchJson(`${API_BASE}/api/tables/status`);
}

async function fetchActiveTakeawayOrders() {
  return fetchJson(`${API_BASE}/api/orders/active-takeaways`);
}

async function fetchActiveOrdersByTable(tableId) {
  const data = await fetchJson(`${API_BASE}/api/orders/active-by-table/${tableId}`);
  if (Array.isArray(data)) return data;
  return data ? [data] : [];
}

/**
 * Open orders for a table, or [] when it has none.
 *
 * `/orders/active-by-table/{id}` answers 404 once a table is free. The details modal used to
 * call it right after the bill was paid/cancelled (here or on another device), the 404 threw,
 * and the modal stayed open showing a bill that no longer exists (stale view, Phase 2 QA).
 * The table status (always 200) is checked first so the normal "just closed" case produces no
 * failed request at all; a 404 from a race is still treated as "no open orders".
 */
async function fetchOpenOrdersForTable(tableId) {
  const grid = await fetchTablesStatus();
  if (Array.isArray(grid)) {
    const table = grid.flatMap((z) => z.tables || []).find((t) => Number(t.id) === Number(tableId));
    if (!table || String(table.status || '').toLowerCase() !== 'occupied') return [];
  }
  try {
    return await fetchActiveOrdersByTable(tableId);
  } catch (err) {
    if (err && err.status === 404) return [];
    throw err;
  }
}

/** @deprecated Prefer fetchActiveOrdersByTable — newest unpaid order only. */
async function fetchActiveOrderByTable(tableId) {
  const orders = await fetchActiveOrdersByTable(tableId);
  return orders.length ? orders[orders.length - 1] : null;
}

async function fetchOrderDetails(orderId) {
  return fetchJson(`${API_BASE}/api/orders/${orderId}/details`);
}

async function updateOrderItemStatus(orderId, itemId, status) {
  const safeOrderId = Number(orderId);
  const safeItemId = Number(itemId);
  const normalizedStatus = String(status || '').trim().toLowerCase();
  if (!Number.isFinite(safeOrderId) || safeOrderId <= 0 || !Number.isFinite(safeItemId) || safeItemId <= 0) {
    throw new Error(`Invalid order/item id. orderId=${orderId}, itemId=${itemId}`);
  }
  const url = `${API_BASE}/api/orders/${safeOrderId}/items/${safeItemId}/status`;
  try {
    return await fetchJson(url, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ status: normalizedStatus }),
    });
  } catch (err) {
    console.error('[Waiter][updateOrderItemStatus] failed', {
      url,
      orderId: safeOrderId,
      itemId: safeItemId,
      status: normalizedStatus,
      error: err,
    });
    throw err;
  }
}

function getCategoriesWithItems() {
  const ids = new Set(menuItems.map((m) => m.category_id));
  return categories.filter((c) => ids.has(c.id));
}

function setActiveCategory(categoryId) {
  activeCategoryId = categoryId;
  renderCategoryTabs();
  renderMenu();
}

function renderCategoryTabs() {
  const container = document.getElementById('category-tabs');
  if (!container) return;
  const withItems = getCategoriesWithItems();
  container.innerHTML = [
    `<button type="button" data-category-id="" class="category-tab px-3 py-2 rounded-md text-sm font-medium whitespace-nowrap ${activeCategoryId === null ? 'bg-blue-600 text-white' : 'bg-slate-200 text-slate-700 hover:bg-slate-300'}">${escapeHtml(t('all', 'All'))}</button>`,
    ...withItems.map(
      (c) =>
        `<button type="button" data-category-id="${c.id}" class="category-tab px-3 py-2 rounded-md text-sm font-medium whitespace-nowrap ${activeCategoryId === c.id ? 'bg-blue-600 text-white' : 'bg-slate-200 text-slate-700 hover:bg-slate-300'}">${escapeHtml(c.name)}</button>`
    ),
  ].join('');
  container.querySelectorAll('.category-tab').forEach((btn) => {
    btn.addEventListener('click', () => {
      const id = btn.dataset.categoryId;
      setActiveCategory(id === '' ? null : Number(id));
    });
  });
}

function sortMenuItemsBySerial(items) {
  return [...items].sort((a, b) => {
    const sa = Number(a.sort_order);
    const sb = Number(b.sort_order);
    const aOrder = Number.isFinite(sa) ? sa : Number(a.id) || 0;
    const bOrder = Number.isFinite(sb) ? sb : Number(b.id) || 0;
    if (aOrder !== bOrder) return aOrder - bOrder;
    return (Number(a.id) || 0) - (Number(b.id) || 0);
  });
}

function getFilteredMenuItems() {
  const base = activeCategoryId == null
    ? menuItems
    : menuItems.filter((m) => m.category_id === activeCategoryId);
  return sortMenuItemsBySerial(base);
}

function renderMenu() {
  const grid = document.getElementById('menu-grid');
  const filtered = getFilteredMenuItems();
  if (!menuItems.length) {
    grid.innerHTML = '<p class="col-span-full text-slate-500">No menu items found.</p>';
    return;
  }
  if (!filtered.length) {
    grid.innerHTML = '<p class="col-span-full text-slate-500">No items in this category.</p>';
    return;
  }
  grid.innerHTML = filtered.map((m) => {
    const left = displayStockLeft(m);
    const outOfStock = m.track_stock === true && left <= 0;
    const available = m.is_available !== false && !outOfStock;
    const soldOutBadge = available
      ? ''
      : `<span class="text-[11px] font-semibold px-2 py-0.5 rounded bg-red-600 text-white">${escapeHtml(outOfStock ? t('out_of_stock', 'Out of stock') : t('sold_out', 'Sold Out'))}</span>`;
    const promotedBadge = m.is_promoted === true
      ? '<span class="text-[11px] font-bold px-2 py-0.5 rounded bg-amber-500 text-white shadow">★ Promo</span>'
      : '';
    const stockBadge = m.track_stock
      ? `<span class="text-[11px] font-semibold px-2 py-0.5 rounded bg-slate-700 text-white" title="${escapeAttr(t('stock_checkout_hint', 'Cart holds stock until submit; cancel after submit does not restock.'))}">${escapeHtml(t('stock_left', 'Stock left'))}: ${escapeHtml(String(left))}</span>`
      : '';
    const cardStateClass = available ? 'hover:bg-blue-50' : 'opacity-50 grayscale pointer-events-none';
    const promoBorder = m.is_promoted === true ? 'border-amber-400 ring-1 ring-amber-200' : 'border-slate-200';
    return `
      <div data-menu-card-id="${m.id}" class="menu-item-card min-w-0 cursor-pointer text-left p-3 bg-white rounded-lg shadow border ${cardStateClass} ${promoBorder}">
        <div class="flex items-start justify-between gap-2 mb-1">
          <span class="font-medium text-slate-800 block leading-snug min-w-0 break-words" style="overflow-wrap:anywhere">${escapeHtml(m.name)}</span>
          <button
            type="button"
            data-id="${m.id}"
            class="add-to-cart-btn shrink-0 h-7 w-7 rounded-full text-sm font-bold text-white ${available ? 'bg-blue-600 hover:bg-blue-700' : 'bg-slate-400 cursor-not-allowed'}"
            ${available ? '' : 'disabled'}
            aria-label="${available ? 'Add to cart' : 'Sold out'}"
          >
            +
          </button>
        </div>
        ${(promotedBadge || soldOutBadge || stockBadge) ? `<div class="flex flex-wrap gap-1 mb-1">${promotedBadge}${soldOutBadge}${stockBadge}</div>` : ''}
        ${getMenuPriceHtml(m)}
      </div>`;
  }).join('');
  grid.querySelectorAll('[data-menu-card-id]').forEach((card) => {
    card.addEventListener('click', async () => {
      if (!(await ensureActiveOrderContextSelected())) return;
      const itemId = Number(card.getAttribute('data-menu-card-id'));
      const menuItem = getMenuItemById(itemId);
      if (!menuItem) return;
      openModifierModal(menuItem);
    });
  });
  grid.querySelectorAll('.add-to-cart-btn').forEach((btn) => {
    btn.addEventListener('click', async (e) => {
      e.stopPropagation();
      if (!(await ensureActiveOrderContextSelected())) return;
      const itemId = Number(btn.dataset.id);
      const menuItem = getMenuItemById(itemId);
      if (!menuItem) return;
      openModifierModal(menuItem);
    });
  });
}

function setActiveZone(zoneId) {
  currentView = 'tables';
  activeZoneId = zoneId;
  renderZoneTabs();
  updateOrderSourceView();
}

function renderZoneTabs() {
  const container = document.getElementById('zone-tabs');
  if (!container) return;
  const allButton = `<button type="button" data-zone-id="" class="zone-tab px-3 py-2 rounded-md text-sm font-medium whitespace-nowrap ${currentView === 'tables' && activeZoneId == null ? 'bg-indigo-600 text-white' : 'bg-slate-200 text-slate-700 hover:bg-slate-300'}">${escapeHtml(t('all', 'All'))}</button>`;
  const zoneButtons = zones.map((z) => (
    `<button type="button" data-zone-id="${z.id}" class="zone-tab px-3 py-2 rounded-md text-sm font-medium whitespace-nowrap ${currentView === 'tables' && activeZoneId === z.id ? 'bg-indigo-600 text-white' : 'bg-slate-200 text-slate-700 hover:bg-slate-300'}">${escapeHtml(z.name)}</button>`
  ));
  const takeawayButton = `<button type="button" data-zone-view="takeaway" class="zone-tab px-3 py-2 rounded-md text-sm font-medium whitespace-nowrap ${currentView === 'takeaway' ? 'bg-orange-500 text-white' : 'bg-orange-100 text-orange-800 hover:bg-orange-200'}">🛍️ ${escapeHtml(t('takeaway', 'Takeaway'))}</button>`;
  container.innerHTML = [allButton, ...zoneButtons, takeawayButton].join('');
  container.querySelectorAll('.zone-tab').forEach((btn) => {
    btn.addEventListener('click', () => {
      const view = btn.getAttribute('data-zone-view');
      if (view === 'takeaway') {
        currentView = 'takeaway';
        renderZoneTabs();
        updateOrderSourceView();
        return;
      }
      const zoneAttr = btn.getAttribute('data-zone-id');
      setActiveZone(zoneAttr === '' || zoneAttr == null ? null : Number(zoneAttr));
    });
  });
}

function updateOrderSourceView() {
  const tableCards = document.getElementById('table-cards');
  const takeawayView = document.getElementById('takeaway-view');
  const showTakeaway = currentView === 'takeaway';
  if (tableCards) tableCards.classList.toggle('hidden', showTakeaway);
  if (takeawayView) takeawayView.classList.toggle('hidden', !showTakeaway);
  if (showTakeaway) renderTakeawayOrdersList(takeawayOrders);
  else renderTableCards();
}

function getActiveZoneTables() {
  if (activeZoneId == null) {
    return zones.flatMap((z) => z.tables || []);
  }
  const zone = zones.find((z) => z.id === activeZoneId);
  return zone?.tables || [];
}

function renderSelectedTableLabel() {
  const label = document.getElementById('selected-table-label');
  if (!label) return;
  if (!activeOrderContext) {
    label.innerHTML = `${escapeHtml(t('selected', 'Selected'))}: <span class="font-medium">${escapeHtml(t('none', 'None'))}</span>`;
    syncMenuOrderContextBar();
    return;
  }
  if (activeOrderContext.type === 'takeaway') {
    if (activeOrderContext.append_mode && activeOrderContext.source_order_id) {
      const customer = String(activeOrderContext.customer_name || '').trim() || t('walk_in', 'Walk-in');
      label.innerHTML = `${escapeHtml(t('selected', 'Selected'))}: <span class="inline-flex items-center px-2 py-1 rounded bg-orange-100 text-orange-700 font-medium">${escapeHtml(t('adding_to_takeaway', 'Adding to Takeaway'))}: ${escapeHtml(customer)}</span>`;
      syncMenuOrderContextBar();
      return;
    }
    if (activeOrderContext.walk_in) {
      label.innerHTML = `${escapeHtml(t('selected', 'Selected'))}: <span class="inline-flex items-center px-2 py-1 rounded bg-orange-100 text-orange-700 font-medium">🛍️ ${escapeHtml(t('walk_in_takeaway', 'Walk-in Takeaway'))}</span>`;
      syncMenuOrderContextBar();
      return;
    }
    const customer = String(activeOrderContext.customer_name || '').trim() || t('walk_in', 'Walk-in');
    const orderId = activeOrderContext.source_order_id;
    const contextLabel = orderId
      ? formatTakeawayOrderLabel(orderId)
      : `${t('takeaway', 'Takeaway')} - ${t('customer', 'Customer')}: ${customer}`;
    label.innerHTML = `${escapeHtml(t('selected', 'Selected'))}: <span class="inline-flex items-center px-2 py-1 rounded bg-orange-100 text-orange-700 font-medium">${escapeHtml(contextLabel)}</span>`;
    syncMenuOrderContextBar();
    return;
  }
  const selected = zones.flatMap((z) => z.tables || []).find((t) => t.id === activeOrderContext.table_id);
  label.innerHTML = `${escapeHtml(t('selected', 'Selected'))}: <span class="font-medium">${selected ? escapeHtml(tableLabel(selected)) : escapeHtml(t('none', 'None'))}</span>`;
  syncMenuOrderContextBar();
}

function renderTableCards() {
  const container = document.getElementById('table-cards');
  if (!container) return;
  if (currentView !== 'tables') {
    renderSelectedTableLabel();
    renderCart();
    return;
  }
  const tables = getActiveZoneTables();
  if (!tables.length) {
    container.innerHTML = `<p class="col-span-full text-slate-500">${escapeHtml(t('no_tables_in_zone', 'No tables in this zone.'))}</p>`;
    renderSelectedTableLabel();
    renderCart();
    return;
  }
  container.innerHTML = tables.map((table) => {
    const isSelected = table.id === selectedTableId;
    const statusClass = table.status === 'occupied' ? 'bg-red-500 text-white' : 'bg-green-500 text-white';
    const ringClass = isSelected ? 'ring-2 ring-blue-700 ring-offset-2' : '';
    const statusLabel = window.tableDisplay?.displayTableStatus
      ? window.tableDisplay.displayTableStatus(table.status)
      : table.status;
    const statusTypography = window.tableDisplay?.tableStatusTypographyClassOnDark
      || 'text-[10px] font-normal leading-tight normal-case text-white/85';
    return `
      <button type="button" data-table-id="${table.id}" class="table-card rounded-md p-2 text-left transition ${statusClass} ${ringClass}">
        <div class="font-semibold">${escapeHtml(tableLabel(table))}</div>
        <div class="${statusTypography}">${escapeHtml(statusLabel)}</div>
      </button>
    `;
  }).join('');
  container.querySelectorAll('.table-card').forEach((btn) => {
    btn.addEventListener('click', () => {
      const tableId = Number(btn.dataset.tableId);
      const table = zones.flatMap((z) => z.tables || []).find((t) => t.id === tableId);
      const tableName = tableLabel(table || { id: tableId });
      const isOccupied = String(table?.status || '').toLowerCase() === 'occupied';
      currentView = 'tables';
      if (isOccupied) {
        // View existing order in modal — do not override new-order cart context.
        openTableDetailsSidebar(tableId, tableName).catch((err) => {
          console.error(err);
          showError(err.message || t('load_failed', 'Load Failed'));
        });
        return;
      }
      selectedTableId = tableId;
      renderTableCards();
      setActiveOrderContext({
        type: 'dine_in',
        table_id: tableId,
        customer_name: null,
        title: tableName,
      });
      renderSelectedTableLabel();
      renderCart();
      // Keep table grid in view after selecting (review #27) — do not jump to cart.
    });
  });
  renderSelectedTableLabel();
  renderCart();
}

async function openOrderDetails(options) {
  const {
    orderId,
    orderType = 'dine_in',
    tableId = null,
    tableName = '',
    customerName = '',
    initialOrderData = null,
  } = options || {};
  if (!orderId) return;
  const subtitle = document.getElementById('waiter-table-details-subtitle');
  const content = document.getElementById('waiter-table-details-content');
  const normalizedType = String(orderType || 'dine_in').toLowerCase();
  const customer = String(customerName || '').trim() || t('walk_in', 'Walk-in');

  if (subtitle) {
    subtitle.textContent = normalizedType === 'takeaway'
      ? `${t('takeaway', 'Takeaway')} ${t('order', 'Order')} - ${t('customer', 'Customer')}: ${customer}`
      : tableName;
  }
  if (content) content.innerHTML = `<p class="text-slate-500">${escapeHtml(t('loading_order_details', 'Loading order details...'))}</p>`;

  tableDetailsOrderId = Number(orderId);
  tableDetailsTableId = normalizedType === 'takeaway' ? null : (tableId ?? initialOrderData?.table_id ?? null);
  tableDetailsTableName = normalizedType === 'takeaway' ? `Takeaway ${customer}` : tableName;
  tableDetailsOrderContext = {
    type: normalizedType === 'takeaway' ? 'takeaway' : 'dine_in',
    table_id: normalizedType === 'takeaway' ? null : (tableId ?? initialOrderData?.table_id ?? null),
    customer_name: normalizedType === 'takeaway' ? customer : null,
    title: normalizedType === 'takeaway' ? `Takeaway: ${customer}` : tableName,
    source_order_id: Number(orderId),
  };
  updateOrderDetailsAddMoreButton();
  openDetailsSidebar();

  if (initialOrderData && Array.isArray(initialOrderData.items)) {
    renderTableDetailsOrders([initialOrderData]);
    return;
  }
  const details = await fetchOrderDetails(orderId);
  if (details) {
    const detailsType = String(details.order_type || normalizedType).toLowerCase();
    const detailCustomer = String(details.customer_name || customer).trim() || 'Guest';
    const detailsTableId = details.table_id ?? tableId ?? null;
    const detailsTableLabel = detailsType === 'takeaway'
      ? `Takeaway: ${detailCustomer}`
      : tableNameById(detailsTableId, tableName);
    tableDetailsTableId = detailsType === 'takeaway' ? null : detailsTableId;
    tableDetailsOrderContext = {
      type: detailsType === 'takeaway' ? 'takeaway' : 'dine_in',
      table_id: detailsType === 'takeaway' ? null : detailsTableId,
      customer_name: detailsType === 'takeaway' ? detailCustomer : null,
      title: detailsTableLabel,
      source_order_id: Number(orderId),
    };
    updateOrderDetailsAddMoreButton();
    renderTableDetailsOrders([details]);
  }
}

function renderTakeawayOrdersList(orders) {
  const container = document.getElementById('takeaway-orders-list');
  if (!container) return;
  const list = Array.isArray(orders) ? orders : [];
  takeawayOrdersById = new Map(list.map((order) => [Number(order.id), order]));

  Array.from(container.children).forEach((child) => {
    if (child.tagName === 'P' && !child.hasAttribute('data-takeaway-empty')) {
      child.remove();
    }
  });

  if (!container.dataset.takeawayClickBound) {
    container.dataset.takeawayClickBound = '1';
    container.addEventListener('click', (event) => {
      const newBtn = event.target.closest('[data-new-takeaway-order]');
      if (newBtn && container.contains(newBtn)) {
        startTakeawayOrder();
        return;
      }
      const orderBtn = event.target.closest('[data-takeaway-order-id]');
      if (!orderBtn || !container.contains(orderBtn)) return;
      const orderId = Number(orderBtn.getAttribute('data-takeaway-order-id'));
      const order = takeawayOrdersById.get(orderId);
      if (!order) return;
      openOrderDetails({
        orderId,
        orderType: 'takeaway',
        customerName: order.customer_name || '',
      }).catch((err) => {
        console.error(err);
        showError(err.message || t('load_failed', 'Load Failed'));
      });
    });
  }

  let newCard = container.querySelector('[data-new-takeaway-order]');
  if (!newCard) {
    newCard = document.createElement('button');
    newCard.type = 'button';
    newCard.setAttribute('data-new-takeaway-order', '1');
    newCard.className = 'rounded-md p-3 text-left transition border-2 border-dashed border-orange-400 bg-orange-50 hover:bg-orange-100';
    newCard.innerHTML = `
      <div class="font-semibold text-orange-800">+ ${escapeHtml(t('create_new_takeaway_order', 'New Takeaway Order'))}</div>
      <div class="text-xs text-orange-700 mt-1">${escapeHtml(t('create_fresh_takeaway_cart', 'Create a fresh takeaway cart'))}</div>
    `;
    container.appendChild(newCard);
  } else if (container.firstElementChild !== newCard) {
    container.prepend(newCard);
  }

  const existingCards = new Map();
  container.querySelectorAll('[data-takeaway-order-id]').forEach((el) => {
    existingCards.set(Number(el.getAttribute('data-takeaway-order-id')), el);
  });

  const nextIds = new Set();
  for (const order of list) {
    const orderId = Number(order.id);
    if (!orderId) continue;
    nextIds.add(orderId);
    const customer = String(order.customer_name || '').trim() || t('walk_in', 'Walk-in');
    const items = Array.isArray(order.items) ? order.items : [];
    const pending = items.filter((i) => String(i.item_status || '').toLowerCase() !== 'served').length;
    const served = items.filter((i) => String(i.item_status || '').toLowerCase() === 'served').length;
    const signature = `${customer}|${toNumber(order.total_amount, 0).toFixed(2)}|${pending}|${served}`;
    let card = existingCards.get(orderId);
    if (!card) {
      card = document.createElement('button');
      card.type = 'button';
      card.setAttribute('data-takeaway-order-id', String(orderId));
      card.className = 'rounded-md p-3 text-left transition border-2 bg-orange-50 border-orange-300 hover:bg-orange-100';
      container.appendChild(card);
    }
    if (card.dataset.signature !== signature) {
      card.dataset.signature = signature;
      card.innerHTML = `
        <div class="mb-1">
          <span class="inline-flex items-center px-2 py-0.5 rounded bg-orange-200 text-orange-900 text-[11px] font-semibold">${escapeHtml(formatTakeawayOrderLabel(orderId))}</span>
        </div>
        <div class="font-semibold text-slate-800">${escapeHtml(customer)}</div>
        <div class="text-xs text-orange-700 mt-1">${escapeHtml(t('tap_to_view_order', 'Tap to view order'))}</div>
        <div class="text-sm font-medium text-orange-700 mt-1">${formatMoney(toNumber(order.total_amount, 0))}</div>
        <div class="mt-2 flex gap-1 flex-wrap">
          <span class="text-[11px] px-2 py-0.5 rounded bg-amber-100 text-amber-800">${escapeHtml(t('pending', 'Pending'))}: ${pending}</span>
          <span class="text-[11px] px-2 py-0.5 rounded bg-emerald-100 text-emerald-800">${escapeHtml(t('served', 'Served'))}: ${served}</span>
        </div>
      `;
    }
  }

  for (const [orderId, el] of existingCards.entries()) {
    if (!nextIds.has(orderId)) {
      el.remove();
    }
  }

  let emptyState = container.querySelector('[data-takeaway-empty]');
  if (!list.length) {
    if (!emptyState) {
      emptyState = document.createElement('p');
      emptyState.setAttribute('data-takeaway-empty', '1');
      emptyState.className = 'text-slate-500 text-sm';
      emptyState.textContent = t('no_active_takeaway_orders', 'No active takeaway orders.');
      container.appendChild(emptyState);
    }
  } else if (emptyState) {
    emptyState.remove();
  }
}

function setTakeawayContext(customerName = 'Guest', options = {}) {
  const normalizedName = String(customerName || '').trim() || t('guest', 'Guest');
  const walkIn = options.walk_in === true;
  const displayName = walkIn
    ? (normalizedName === t('guest', 'Guest') ? t('walk_in', 'Walk-in') : normalizedName)
    : normalizedName;
  setActiveOrderContext({
    type: 'takeaway',
    table_id: null,
    walk_in: walkIn,
    customer_name: displayName,
    title: walkIn
      ? `${t('walk_in_takeaway', 'Walk-in Takeaway')}: ${displayName}`
      : `Takeaway: ${displayName}`,
  });
  currentView = walkIn ? 'tables' : 'takeaway';
  selectedTableId = null;
  renderZoneTabs();
  updateOrderSourceView();
  renderSelectedTableLabel();
  renderCart();
  focusCartSidebar();
  if (window.toast?.info) {
    window.toast.info(walkIn ? t('walk_in_takeaway_enabled', 'Walk-in takeaway mode enabled.') : t('takeaway_mode_enabled', 'Takeaway order mode enabled.'));
  }
}

function startWalkInTakeaway() {
  closeDetailsSidebar();
  (async () => {
    const name = await promptForCustomerName({
      title: t('new_takeaway_order', 'New Walk-in Takeaway'),
      message: t('enter_customer_name_optional', 'Enter customer name (optional)'),
      defaultValue: t('walk_in', 'Walk-in'),
    });
    if (name === null) return;
    setTakeawayContext(name || t('walk_in', 'Walk-in'), { walk_in: true });
  })().catch((err) => {
    console.error(err);
    showError(err.message || t('load_failed', 'Load Failed'));
  });
}

function openTakeawayModal(initialName = 'Guest') {
  const backdrop = document.getElementById('takeaway-modal-backdrop');
  const modal = document.getElementById('takeaway-modal');
  const input = document.getElementById('takeaway-customer-name');
  return new Promise((resolve) => {
    if (!backdrop || !modal || !input) {
      resolve(String(initialName || t('guest', 'Guest')));
      return;
    }
    takeawayPromptResolver = resolve;
    input.value = String(initialName || t('guest', 'Guest'));
    backdrop.classList.remove('hidden');
    modal.classList.remove('hidden');
    setTimeout(() => {
      input.focus();
      input.select();
    }, 0);
  });
}

function bindTakeawayModal() {
  const backdrop = document.getElementById('takeaway-modal-backdrop');
  const closeBtn = document.getElementById('takeaway-modal-close');
  const cancelBtn = document.getElementById('takeaway-modal-cancel');
  const confirmBtn = document.getElementById('takeaway-modal-confirm');
  const input = document.getElementById('takeaway-customer-name');

  const resolveAndClose = (value) => {
    if (takeawayPromptResolver) {
      takeawayPromptResolver(value);
      takeawayPromptResolver = null;
    }
    const modalBackdrop = document.getElementById('takeaway-modal-backdrop');
    const modalEl = document.getElementById('takeaway-modal');
    if (modalBackdrop) modalBackdrop.classList.add('hidden');
    if (modalEl) modalEl.classList.add('hidden');
  };

  const submit = () => {
    const name = String(input?.value || '').trim() || 'Guest';
    resolveAndClose(name);
  };

  if (backdrop) backdrop.addEventListener('click', () => resolveAndClose(null));
  if (closeBtn) closeBtn.addEventListener('click', () => resolveAndClose(null));
  if (cancelBtn) cancelBtn.addEventListener('click', () => resolveAndClose(null));
  if (confirmBtn) confirmBtn.addEventListener('click', submit);
  if (input) {
    input.addEventListener('keydown', (event) => {
      if (event.key === 'Enter') {
        event.preventDefault();
        submit();
      } else if (event.key === 'Escape') {
        event.preventDefault();
        resolveAndClose(null);
      }
    });
  }
}

function normalizePromptResult(result) {
  if (result === null || result === undefined || result === false) return null;
  if (typeof result === 'string') return result;
  if (typeof result === 'object') {
    if ('cancelled' in result && result.cancelled) return null;
    if ('confirmed' in result && result.confirmed === false) return null;
    if (typeof result.value === 'string') return result.value;
    if (typeof result.text === 'string') return result.text;
  }
  return String(result);
}

async function promptForCustomerName(options = {}) {
  const {
    title = t('new_takeaway_order', 'New Walk-in Takeaway'),
    message = t('enter_customer_name_optional', 'Enter customer name (optional)'),
    defaultValue = t('walk_in', 'Walk-in'),
  } = options;
  if (window.CustomDialog?.prompt) {
    const result = await window.CustomDialog.prompt(title, message, defaultValue);
    return normalizePromptResult(result);
  }
  if (document.getElementById('takeaway-modal-backdrop')) {
    return openTakeawayModal(defaultValue);
  }
  const raw = window.prompt(message, defaultValue);
  if (raw === null) return null;
  const trimmed = String(raw).trim();
  return trimmed || defaultValue;
}

async function startTakeawayOrder() {
  const defaultName = activeOrderContext?.type === 'takeaway'
    ? (activeOrderContext.customer_name || t('guest', 'Guest'))
    : t('guest', 'Guest');
  const name = await promptForCustomerName({
    title: t('new_takeaway_order', 'New Takeaway Order'),
    message: t('enter_customer_name_optional', 'Enter customer name (optional)'),
    defaultValue: defaultName,
  });
  if (name === null) return;
  setTakeawayContext(name || t('guest', 'Guest'));
}

/** Qty of this menu item already sitting in the draft cart (not yet submitted). */
function cartReservedQty(menuItemId) {
  const id = Number(menuItemId);
  if (!id) return 0;
  let n = 0;
  cart.forEach((entry) => {
    if (Number(entry?.menu_item?.id) === id) n += Math.max(0, Math.floor(Number(entry.quantity) || 0));
  });
  return n;
}

function serverStockQty(menuItem) {
  return Math.max(0, Math.floor(Number(menuItem?.stock_qty) || 0));
}

/** Remaining stock after cart reservation (display only until submit). */
function displayStockLeft(menuItem) {
  if (!menuItem || menuItem.track_stock !== true) return null;
  return Math.max(0, serverStockQty(menuItem) - cartReservedQty(menuItem.id));
}

function canAddTrackedQty(menuItem, qtyToAdd = 1) {
  if (!menuItem?.track_stock) return true;
  return displayStockLeft(menuItem) >= Math.max(1, Math.floor(Number(qtyToAdd) || 1));
}

/** Authoritative stock/availability after a submit (never a local guess). */
async function syncMenuStockFromServer() {
  try {
    const items = await fetchMenuItems();
    if (!Array.isArray(items)) return;
    items.forEach((fresh) => {
      const live = getMenuItemById(fresh.id);
      if (live) {
        live.stock_qty = fresh.stock_qty;
        live.is_available = fresh.is_available;
        live.track_stock = fresh.track_stock;
      }
    });
    refreshMenuStockDisplay();
  } catch (err) {
    console.warn('Stock sync failed', err);
  }
}

function refreshMenuStockDisplay() {
  if (typeof renderMenu === 'function') renderMenu();
}

function addToCart(menuItem, selectedModifiers = [], specialInstructions = '', isTakeaway = defaultCartLineTakeaway(), quantity = 1) {
  const id = Number(menuItem?.id);
  if (!id) return;
  const qtyToAdd = Math.max(1, Math.floor(Number(quantity) || 1));
  const live = getMenuItemById(id) || menuItem;
  if (!canAddTrackedQty(live, qtyToAdd)) {
    showError(t('out_of_stock', 'This item is out of stock.'));
    return;
  }
  const normalizedModifiers = normalizeSelectedModifiers(selectedModifiers);
  const note = String(specialInstructions || '').trim();
  const takeawayFlag = !!isTakeaway;
  const unitPrice = computeLineUnitPrice(menuItem, normalizedModifiers, takeawayFlag);
  const key = buildCartLineKey(id, normalizedModifiers, note, takeawayFlag);
  const existing = cart.get(key);
  if (existing) {
    existing.quantity += qtyToAdd;
  } else {
    cart.set(key, {
      menu_item: {
        id,
        name: menuItem.name,
        price: toNumber(menuItem.price, 0),
        discount_price: toNumber(menuItem.discount_price, 0) > 0 ? toNumber(menuItem.discount_price, 0) : null,
        discount_type: menuItem.discount_type || 'none',
        discount_value: toNumber(menuItem.discount_value, 0),
        takeaway_price: menuItem.takeaway_price != null ? toNumber(menuItem.takeaway_price, 0) : null,
        tax_type: menuItem.tax_type || 'none',
        tax_value: toNumber(menuItem.tax_value, 0),
      },
      selected_modifiers: normalizedModifiers,
      special_instructions: note || null,
      unit_price: unitPrice,
      is_takeaway: takeawayFlag,
      quantity: qtyToAdd,
    });
  }
  renderCart();
  refreshMenuStockDisplay();
}

function toggleCartLineTakeaway(lineKey, checked) {
  const item = cart.get(lineKey);
  if (!item) return;
  const nextTakeaway = !!checked;
  if (item.is_takeaway === nextTakeaway) return;
  cart.delete(lineKey);
  item.is_takeaway = nextTakeaway;
  item.unit_price = computeLineUnitPrice(item.menu_item, item.selected_modifiers, nextTakeaway);
  const newKey = buildCartLineKey(
    item.menu_item.id,
    item.selected_modifiers,
    item.special_instructions,
    nextTakeaway
  );
  const existing = cart.get(newKey);
  if (existing && newKey !== lineKey) {
    existing.quantity += item.quantity;
  } else {
    cart.set(newKey, item);
  }
  renderCart();
}

function isMenuItemOrderable(menuItem) {
  if (!menuItem) return false;
  if (menuItem.is_available === false) return false;
  if (menuItem.track_stock === true && displayStockLeft(menuItem) <= 0) {
    return false;
  }
  return true;
}

function addSimpleItem(menuItem) {
  if (!isMenuItemOrderable(menuItem)) {
    showError(
      menuItem?.track_stock && displayStockLeft(menuItem) <= 0
        ? t('out_of_stock', 'This item is out of stock.')
        : t('sold_out', 'This item is sold out.')
    );
    return;
  }
  addToCart(menuItem, [], '');
}

function updateCartQuantity(lineKey, delta) {
  const item = cart.get(lineKey);
  if (!item) return;
  const live = getMenuItemById(item.menu_item?.id);
  if (delta > 0 && live?.track_stock && !canAddTrackedQty(live, delta)) {
    showError(t('out_of_stock', 'This item is out of stock.'));
    return;
  }
  item.quantity += delta;
  if (item.quantity <= 0) cart.delete(lineKey);
  renderCart();
  refreshMenuStockDisplay();
}

/** Index into current cart entry order (New Order Cart only). */
function getCartLineKeyAt(index) {
  const entries = Array.from(cart.keys());
  const i = Number(index);
  if (!Number.isInteger(i) || i < 0 || i >= entries.length) return null;
  return entries[i];
}

function increaseCartItemQty(index) {
  const lineKey = getCartLineKeyAt(index);
  if (lineKey == null) return;
  updateCartQuantity(lineKey, 1);
}

function decreaseCartItemQty(index) {
  const lineKey = getCartLineKeyAt(index);
  if (lineKey == null) return;
  updateCartQuantity(lineKey, -1);
}

window.increaseCartItemQty = increaseCartItemQty;
window.decreaseCartItemQty = decreaseCartItemQty;

function computeCartPriceBreakdown() {
  let breakdownSubtotal = 0;
  let breakdownDiscount = 0;
  let breakdownTax = 0;
  cart.forEach(({ menu_item, quantity, selected_modifiers, is_takeaway }) => {
    const qty = Number(quantity) || 0;
    const { base, unitDiscount, unitTax, mods } = computeLinePricingBreakdown(menu_item, selected_modifiers, is_takeaway);
    breakdownSubtotal += (base + mods) * qty;
    breakdownDiscount += unitDiscount * qty;
    breakdownTax += unitTax * qty;
  });
  const breakdownGrandTotal = roundMoney(breakdownSubtotal - breakdownDiscount + breakdownTax);
  return {
    breakdownSubtotal: roundMoney(breakdownSubtotal),
    breakdownDiscountTotal: roundMoney(breakdownDiscount),
    breakdownTaxTotal: roundMoney(breakdownTax),
    breakdownGrandTotal,
  };
}

function computeOrderItemsBreakdown(orderDetails) {
  if (orderDetails?.breakdown_grand_total != null) {
    return {
      breakdownSubtotal: roundMoney(Number(orderDetails.breakdown_subtotal) || 0),
      breakdownDiscountTotal: roundMoney(Number(orderDetails.breakdown_discount_total) || 0),
      breakdownTaxTotal: roundMoney(Number(orderDetails.breakdown_tax_total) || 0),
      breakdownGrandTotal: roundMoney(Number(orderDetails.breakdown_grand_total) || 0),
    };
  }
  let breakdownSubtotal = 0;
  let breakdownDiscount = 0;
  let breakdownTax = 0;
  let breakdownGrand = 0;
  (orderDetails?.items || []).forEach((item) => {
    if (normalizeTrackingStatus(item.item_status) === 'cancelled') return;
    const qty = Number(item.quantity) || 0;
    const base = Number(item.unit_price_at_sale ?? 0);
    const unitDiscount = Number(item.unit_discount_at_sale ?? 0);
    const unitTax = Number(item.unit_tax_at_sale ?? 0);
    const mods = modifiersTotal(item.selected_modifiers);
    breakdownSubtotal += (base + mods) * qty;
    breakdownDiscount += unitDiscount * qty;
    breakdownTax += unitTax * qty;
    breakdownGrand += Number(item.subtotal) || 0;
  });
  return {
    breakdownSubtotal: roundMoney(breakdownSubtotal),
    breakdownDiscountTotal: roundMoney(breakdownDiscount),
    breakdownTaxTotal: roundMoney(breakdownTax),
    breakdownGrandTotal: roundMoney(breakdownGrand),
  };
}

function renderPriceBreakdownHtml(breakdown) {
  const subtotal = breakdown?.breakdownSubtotal ?? 0;
  const discount = breakdown?.breakdownDiscountTotal ?? 0;
  const tax = breakdown?.breakdownTaxTotal ?? 0;
  const grand = breakdown?.breakdownGrandTotal ?? 0;
  const discountRow = discount > 0
    ? `<div class="flex justify-between text-emerald-600">
        <span>${escapeHtml(t('total_discount', 'Total Discount'))}</span>
        <span>-${formatMoney(discount)}</span>
      </div>`
    : '';
  return `
    <div class="order-summary space-y-1 text-sm">
      <div class="flex justify-between text-slate-700">
        <span>${escapeHtml(t('subtotal', 'Subtotal'))}</span>
        <span>${formatMoney(subtotal)}</span>
      </div>
      ${discountRow}
      <div class="flex justify-between text-slate-500">
        <span>${escapeHtml(t('tax', 'Tax'))}</span>
        <span>+${formatMoney(tax)}</span>
      </div>
      <div class="flex justify-between text-base font-bold text-slate-800 pt-1 border-t border-slate-100">
        <span>${escapeHtml(t('grand_total', 'Grand Total'))}</span>
        <span>${formatMoney(grand)}</span>
      </div>
    </div>
  `;
}

function updateCartSummaryBreakdown() {
  const subtotalEl = document.getElementById('cart-subtotal');
  const discountRowEl = document.getElementById('cart-discount-row');
  const discountEl = document.getElementById('cart-discount-total');
  const taxEl = document.getElementById('cart-tax-total');
  const grandEl = document.getElementById('cart-grand-total');
  const breakdown = computeCartPriceBreakdown();
  if (subtotalEl) subtotalEl.textContent = formatMoney(breakdown.breakdownSubtotal);
  if (discountRowEl && discountEl) {
    if (breakdown.breakdownDiscountTotal > 0) {
      discountRowEl.classList.remove('hidden');
      discountEl.textContent = `-${formatMoney(breakdown.breakdownDiscountTotal)}`;
    } else {
      discountRowEl.classList.add('hidden');
    }
  }
  if (taxEl) taxEl.textContent = `+${formatMoney(breakdown.breakdownTaxTotal)}`;
  if (grandEl) grandEl.textContent = formatMoney(breakdown.breakdownGrandTotal);
}

function renderCart() {
  const list = document.getElementById('cart-list');

  if (cart.size === 0) {
    list.innerHTML = `<li class="text-slate-500">${escapeHtml(t('cart_empty', 'Cart is empty'))}</li>`;
    updateCartSummaryBreakdown();
    renderSelectedTableLabel();
    updateCartUIContext();
    return;
  }

  list.innerHTML = '';
  let lineIndex = 0;
  cart.forEach(({ menu_item, quantity, selected_modifiers, special_instructions, unit_price, is_takeaway }, lineKey) => {
    const index = lineIndex;
    lineIndex += 1;
    const lineBreakdown = computeLinePricingBreakdown(menu_item, selected_modifiers, is_takeaway);
    const subtotal = lineBreakdown.finalUnit * quantity;
    const takeawayPrice = menu_item?.takeaway_price != null ? toNumber(menu_item.takeaway_price, 0) : null;
    let priceHtml = '';
    if (is_takeaway && takeawayPrice != null) {
      priceHtml = `<div class="text-xs mt-0.5"><span class="text-orange-700 font-semibold">${formatMoney(takeawayPrice)}</span> <span class="text-slate-400">(${escapeHtml(t('takeaway', 'Takeaway'))})</span></div>`;
    }
    const breakdownHtml = renderItemBreakdownHtml(lineBreakdown);
    const modifiersHtml = (selected_modifiers || []).length
      ? `<div class="text-xs text-slate-500 mt-0.5">${(selected_modifiers || []).map((m) => {
          const qty = Math.max(1, Math.floor(toNumber(m.quantity, 1)));
          const lineMod = toNumber(m.price, 0) * qty;
          const qtyLabel = qty > 1 ? ` ×${qty}` : '';
          return `+ ${escapeHtml(m.name)}${qtyLabel}${lineMod ? ` (${formatMoney(lineMod)})` : ''}`;
        }).join(', ')}</div>`
      : '';
    const noteHtml = special_instructions
      ? `<div class="text-xs text-slate-500 italic mt-0.5">${escapeHtml(special_instructions)}</div>`
      : '';
    const li = document.createElement('li');
    li.className = 'flex items-center justify-between gap-2';
    li.innerHTML = `
      <div class="flex-1 min-w-0">
        <span class="truncate block font-medium text-slate-800">${escapeHtml(menu_item.name)}</span>
        ${priceHtml}
        ${breakdownHtml}
        ${modifiersHtml}
        ${noteHtml}
        <label class="flex items-center gap-1.5 text-xs text-orange-800 mt-1 cursor-pointer">
          <input type="checkbox" class="cart-takeaway-toggle rounded border-orange-300 text-orange-600 focus:ring-orange-500" data-key="${escapeAttr(lineKey)}" ${is_takeaway ? 'checked' : ''} />
          <span>🛍️ ${escapeHtml(t('takeaway', 'Takeaway'))}</span>
        </label>
      </div>
      <span class="font-medium shrink-0">${formatMoney(subtotal)}</span>
      <div class="flex items-center gap-2 shrink-0">
        <button type="button" data-cart-qty-index="${index}" data-cart-qty-delta="-1" class="cart-qty-btn px-2 py-1 bg-gray-200 rounded text-gray-700 hover:bg-gray-300" aria-label="Decrease quantity">-</button>
        <span class="w-6 text-center font-medium">${quantity}</span>
        <button type="button" data-cart-qty-index="${index}" data-cart-qty-delta="1" class="cart-qty-btn px-2 py-1 bg-gray-200 rounded text-gray-700 hover:bg-gray-300" aria-label="Increase quantity">+</button>
      </div>
    `;
    list.appendChild(li);
  });

  list.querySelectorAll('.cart-qty-btn').forEach((btn) => {
    btn.addEventListener('click', () => {
      const index = Number(btn.getAttribute('data-cart-qty-index'));
      const delta = Number(btn.getAttribute('data-cart-qty-delta'));
      if (delta > 0) increaseCartItemQty(index);
      else decreaseCartItemQty(index);
    });
  });
  list.querySelectorAll('.cart-takeaway-toggle').forEach((input) => {
    input.addEventListener('change', () => toggleCartLineTakeaway(input.dataset.key, input.checked));
  });

  updateCartSummaryBreakdown();
  renderSelectedTableLabel();
  updateCartUIContext();
}

function closeModifierModal() {
  const backdrop = document.getElementById('modifier-modal-backdrop');
  const modal = document.getElementById('modifier-modal');
  if (backdrop) backdrop.classList.add('hidden');
  if (modal) modal.classList.add('hidden');
  modifierModalItem = null;
  modifierModalQty = 1;
}

function setModifierModalQty(nextQty) {
  const qty = Math.max(1, Math.floor(Number(nextQty) || 1));
  modifierModalQty = qty;
  const display = document.getElementById('modifier-modal-qty-display');
  if (display) display.textContent = String(modifierModalQty);
  updateModifierModalAddButton();
}

async function fetchPredefinedInstructions() {
  try {
    const res = await fetch(`${API_BASE}/api/predefined-instructions`, {
      headers: { ...window.auth.getAuthHeaders() },
    });
    if (window.auth?.checkUnauthorized?.(res)) return [];
    if (!res.ok) return [];
    const data = await res.json();
    predefinedInstructions = Array.isArray(data) ? data : [];
    return predefinedInstructions;
  } catch (err) {
    console.error('Failed to load predefined instructions:', err);
    return [];
  }
}

function appendInstructionTag(tagText) {
  const noteEl = document.getElementById('modifier-special-instructions');
  if (!noteEl) return;
  const tag = String(tagText || '').trim();
  if (!tag) return;
  const current = String(noteEl.value || '').trim();
  noteEl.value = current ? `${current}, ${tag}` : tag;
  noteEl.focus();
}

function renderPredefinedInstructionChips() {
  const container = document.getElementById('predefined-instruction-chips');
  if (!container) return;
  const tags = Array.isArray(predefinedInstructions) ? predefinedInstructions : [];
  if (!tags.length) {
    container.innerHTML = '';
    container.classList.add('hidden');
    return;
  }
  container.classList.remove('hidden');
  container.innerHTML = tags.map((item) => `
    <button
      type="button"
      class="px-2.5 py-1 rounded-full text-xs font-medium bg-slate-100 text-slate-700 border border-slate-200 hover:bg-blue-50 hover:border-blue-300 hover:text-blue-800 transition"
      data-instruction-text="${escapeAttr(item.text)}"
    >${escapeHtml(item.text)}</button>
  `).join('');
}

function bindPredefinedInstructionChips() {
  const container = document.getElementById('predefined-instruction-chips');
  if (!container || container.dataset.bound === '1') return;
  container.dataset.bound = '1';
  container.addEventListener('click', (event) => {
    const btn = event.target.closest('[data-instruction-text]');
    if (!btn || !container.contains(btn)) return;
    appendInstructionTag(btn.getAttribute('data-instruction-text'));
  });
}

function getSelectedModifiersFromModal() {
  const selected = [];
  document.querySelectorAll('[data-modifier-option]').forEach((input) => {
    if (input.disabled || input.getAttribute('data-mod-sold-out') === '1') return;
    const mode = String(input.getAttribute('data-modifier-mode') || 'check');
    if (mode === 'qty') {
      const qty = Math.max(0, Math.floor(toNumber(input.value, 0)));
      if (qty < 1) return;
      selected.push({
        name: String(input.getAttribute('data-option-name') || ''),
        price: toNumber(input.getAttribute('data-option-price'), 0),
        group: String(input.getAttribute('data-group-name') || '') || null,
        quantity: qty,
      });
      return;
    }
    if (!input.checked) return;
    selected.push({
      name: String(input.getAttribute('data-option-name') || ''),
      price: toNumber(input.getAttribute('data-option-price'), 0),
      group: String(input.getAttribute('data-group-name') || '') || null,
      quantity: 1,
    });
  });
  return normalizeSelectedModifiers(selected);
}

function updateModifierModalAddButton() {
  const addBtn = document.getElementById('modifier-modal-add');
  if (!addBtn || !modifierModalItem) return;
  const unitTotal = getEffectiveBasePrice(modifierModalItem) + modifiersTotal(getSelectedModifiersFromModal());
  const lineTotal = roundMoney(unitTotal * Math.max(1, modifierModalQty));
  addBtn.textContent = `${t('add_to_cart', 'Add to Cart')} (${formatMoney(lineTotal)})`;
}

function validateRequiredModifierGroups() {
  if (!modifierModalItem) return true;
  const groups = Array.isArray(modifierModalItem.modifiers_config) ? modifierModalItem.modifiers_config : [];
  for (let i = 0; i < groups.length; i += 1) {
    const group = groups[i];
    if (!group || !group.is_required) continue;
    const picked = document.querySelector(`input[name="mod-group-${i}"]:checked`);
    if (!picked) {
      showError(`Please choose one option for "${group.group || 'Required'}".`);
      return false;
    }
  }
  return true;
}

function bindModifierQtySteppers(groupsEl) {
  if (!groupsEl || groupsEl.dataset.qtyBound === '1') return;
  groupsEl.dataset.qtyBound = '1';
  groupsEl.addEventListener('click', (event) => {
    const btn = event.target.closest('[data-mod-qty-btn]');
    if (!btn || !groupsEl.contains(btn) || btn.disabled) return;
    const wrap = btn.closest('[data-mod-qty-wrap]');
    if (wrap?.getAttribute('data-mod-sold-out') === '1') return;
    const input = wrap?.querySelector('[data-modifier-option][data-modifier-mode="qty"]');
    const display = wrap?.querySelector('[data-mod-qty-display]');
    if (!input || input.disabled) return;
    const delta = btn.getAttribute('data-mod-qty-btn') === 'plus' ? 1 : -1;
    const next = Math.max(0, Math.floor(toNumber(input.value, 0) + delta));
    input.value = String(next);
    if (display) display.textContent = String(next);
    updateModifierModalAddButton();
  });
}

function openModifierModal(menuItem) {
  if (!isMenuItemOrderable(menuItem)) {
    showError(
      menuItem?.track_stock && displayStockLeft(menuItem) <= 0
        ? t('out_of_stock', 'This item is out of stock.')
        : t('sold_out', 'This item is sold out.')
    );
    return;
  }
  modifierModalItem = menuItem;
  fetchPredefinedInstructions().then(() => {
    renderPredefinedInstructionChips();
  });
  const title = document.getElementById('modifier-modal-title');
  const base = document.getElementById('modifier-modal-base-price');
  const groupsEl = document.getElementById('modifier-modal-groups');
  const noteEl = document.getElementById('modifier-special-instructions');
  const backdrop = document.getElementById('modifier-modal-backdrop');
  const modal = document.getElementById('modifier-modal');
  if (!title || !base || !groupsEl || !noteEl || !backdrop || !modal) {
    addSimpleItem(menuItem);
    return;
  }
  title.textContent = menuItem.name || t('customize_item', 'Customize Item');
  const basePrice = getEffectiveBasePrice(menuItem);
  const normalPrice = toNumber(menuItem.price, 0);
  if (toNumber(menuItem.discount_price, 0) > 0) {
    base.innerHTML = `Base: <span class="line-through text-slate-400">${formatMoney(normalPrice)}</span> <span class="text-red-500 font-semibold">${formatMoney(basePrice)}</span>`;
  } else {
    base.textContent = `Base: ${formatMoney(basePrice)}`;
  }
  noteEl.value = '';
  setModifierModalQty(1);

  const groups = Array.isArray(menuItem.modifiers_config) ? menuItem.modifiers_config : [];
  // Flat option list for waiter: group titles are optional (often blank).
  const flatOptions = [];
  groups.forEach((group, groupIndex) => {
    const options = Array.isArray(group?.options) ? group.options : [];
    options.forEach((opt) => {
      const soldOut = isLinkedAddonUnavailable(opt);
      flatOptions.push({
        name: opt?.name || 'Option',
        price: toNumber(opt?.price, 0),
        groupName: String(group?.group || '').trim(),
        required: !!group?.is_required,
        groupIndex,
        linked_menu_item_id: opt?.linked_menu_item_id ?? null,
        soldOut,
      });
    });
  });
  if (!flatOptions.length) {
    groupsEl.innerHTML = `<p class="text-sm text-slate-500">${escapeHtml(t('none', 'None'))}</p>`;
  } else {
    const requiredBlocks = groups
      .map((group, i) => ({ group, i }))
      .filter(({ group }) => group && group.is_required);
    const optionalOptions = flatOptions.filter((o) => !o.required);
    const soldOutBadge = `<span class="text-[10px] font-semibold px-1.5 py-0.5 rounded bg-red-100 text-red-700">${escapeHtml(t('sold_out', 'Sold Out'))}</span>`;

    const requiredHtml = requiredBlocks.map(({ group, i }) => {
      const options = Array.isArray(group?.options) ? group.options : [];
      const title = String(group?.group || '').trim() || t('choose_one', 'Choose one');
      return `
        <div class="border border-slate-200 rounded-md p-3">
          <p class="text-sm font-semibold text-slate-800 mb-2">
            ${escapeHtml(title)} <span class="text-red-600">*</span>
          </p>
          <div class="space-y-1.5">
            ${options.map((opt) => {
              const soldOut = isLinkedAddonUnavailable(opt);
              return `
              <label class="flex items-center justify-between gap-2 text-sm ${soldOut ? 'opacity-60' : ''}">
                <span class="flex items-center gap-2 min-w-0">
                  <input
                    type="radio"
                    name="mod-group-${i}"
                    data-modifier-option="1"
                    data-modifier-mode="check"
                    data-group-name="${escapeAttr(group?.group || '')}"
                    data-option-name="${escapeAttr(opt?.name || '')}"
                    data-option-price="${toNumber(opt?.price, 0)}"
                    class="rounded border-slate-300"
                    ${soldOut ? 'disabled' : ''}
                  />
                  <span class="truncate">${escapeHtml(opt?.name || 'Option')}</span>
                  ${soldOut ? soldOutBadge : ''}
                </span>
                <span class="text-slate-600 shrink-0">+${formatMoney(toNumber(opt?.price, 0))}</span>
              </label>`;
            }).join('')}
          </div>
        </div>
      `;
    }).join('');

    const optionalHtml = optionalOptions.length
      ? `
        <div class="border border-slate-200 rounded-md p-3">
          <div class="space-y-1.5">
            ${optionalOptions.map((opt) => `
              <div class="flex items-center justify-between gap-2 text-sm ${opt.soldOut ? 'opacity-60' : ''}" data-mod-qty-wrap="1" ${opt.soldOut ? 'data-mod-sold-out="1"' : ''}>
                <span class="min-w-0">
                  <span class="font-medium text-slate-800">${escapeHtml(opt.name)}</span>
                  <span class="text-slate-600 ml-1">+${formatMoney(opt.price)}</span>
                  ${opt.soldOut ? `<span class="ml-1">${soldOutBadge}</span>` : ''}
                </span>
                <span class="flex items-center gap-1 shrink-0">
                  <button type="button" data-mod-qty-btn="minus" class="px-2 py-1 bg-gray-200 rounded text-gray-700 hover:bg-gray-300 font-semibold" aria-label="Decrease" ${opt.soldOut ? 'disabled' : ''}>-</button>
                  <span data-mod-qty-display class="w-6 text-center font-medium">0</span>
                  <input type="hidden" value="0"
                    data-modifier-option="1"
                    data-modifier-mode="qty"
                    data-group-name="${escapeAttr(opt.groupName)}"
                    data-option-name="${escapeAttr(opt.name)}"
                    data-option-price="${opt.price}"
                    ${opt.soldOut ? 'disabled data-mod-sold-out="1"' : ''}
                  />
                  <button type="button" data-mod-qty-btn="plus" class="px-2 py-1 bg-gray-200 rounded text-gray-700 hover:bg-gray-300 font-semibold" aria-label="Increase" ${opt.soldOut ? 'disabled' : ''}>+</button>
                </span>
              </div>
            `).join('')}
          </div>
        </div>
      `
      : '';

    groupsEl.innerHTML = `${requiredHtml}${optionalHtml}`;
    bindModifierQtySteppers(groupsEl);
  }

  groupsEl.querySelectorAll('[data-modifier-option]').forEach((input) => {
    input.addEventListener('change', updateModifierModalAddButton);
  });

  updateModifierModalAddButton();
  backdrop.classList.remove('hidden');
  modal.classList.remove('hidden');
}

function bindModifierModal() {
  const closeBtn = document.getElementById('modifier-modal-close');
  const cancelBtn = document.getElementById('modifier-modal-cancel');
  const addBtn = document.getElementById('modifier-modal-add');
  const backdrop = document.getElementById('modifier-modal-backdrop');
  const noteEl = document.getElementById('modifier-special-instructions');
  const qtyMinus = document.getElementById('modifier-modal-qty-minus');
  const qtyPlus = document.getElementById('modifier-modal-qty-plus');

  if (closeBtn) closeBtn.addEventListener('click', closeModifierModal);
  if (cancelBtn) cancelBtn.addEventListener('click', closeModifierModal);
  if (backdrop) backdrop.addEventListener('click', closeModifierModal);
  if (qtyMinus) qtyMinus.addEventListener('click', () => setModifierModalQty(modifierModalQty - 1));
  if (qtyPlus) qtyPlus.addEventListener('click', () => setModifierModalQty(modifierModalQty + 1));
  if (addBtn) {
    addBtn.addEventListener('click', () => {
      if (!modifierModalItem) return;
      if (!validateRequiredModifierGroups()) return;
      const selectedModifiers = getSelectedModifiersFromModal();
      const specialInstructions = noteEl ? noteEl.value : '';
      addToCart(
        modifierModalItem,
        selectedModifiers,
        specialInstructions,
        defaultCartLineTakeaway(),
        modifierModalQty
      );
      closeModifierModal();
    });
  }
}

function normalizeItemStatus(item) {
  const raw = String(item?.status || 'pending').toLowerCase();
  if (raw === 'ready' || raw === 'completed' || raw === 'served') return 'Ready';
  return 'Pending';
}

function normalizeTrackingStatus(raw) {
  const value = String(raw || '').toLowerCase();
  if (value === 'cancelled') return 'cancelled';
  if (value === 'served') return 'served';
  return 'pending';
}

function statusBadgeHtml(status) {
  const s = normalizeTrackingStatus(status);
  if (s === 'cancelled') {
    return `<span class="text-xs px-2 py-0.5 rounded bg-rose-100 text-rose-700">${escapeHtml(t('cancelled', 'Cancelled'))}</span>`;
  }
  if (s === 'served') {
    return `<span class="text-xs px-2 py-0.5 rounded bg-emerald-500 text-white">${escapeHtml(t('served', 'Served'))}</span>`;
  }
  return `<span class="text-xs px-2 py-0.5 rounded bg-amber-500 text-white">${escapeHtml(t('ordered', 'Ordered'))}</span>`;
}

function statusToggleButtonHtml(itemId, status) {
  const s = normalizeTrackingStatus(status);
  if (s === 'cancelled') return '';
  if (s === 'served') {
    return `<button type="button" data-toggle-served-item-id="${itemId}" data-next-status="pending" class="text-xs px-3 py-1.5 rounded bg-slate-400 text-white hover:bg-slate-500">↩ ${escapeHtml(t('undo', 'Undo'))}</button>`;
  }
  return `<button type="button" data-toggle-served-item-id="${itemId}" data-next-status="served" class="text-xs px-3 py-1.5 rounded bg-emerald-600 text-white hover:bg-emerald-700">✓ ${escapeHtml(t('mark_as_served', 'Mark as Served'))}</button>`;
}

function cancelButtonHtml(_itemId, _status) {
  // Submitted-order cancel is admin/cashier only (fraud control). Waiter may still edit cart before Submit.
  return '';
}

function isConfirmAccepted(result) {
  if (typeof result === 'boolean') return result;
  if (result && typeof result === 'object') {
    if ('confirmed' in result) return Boolean(result.confirmed);
    if ('ok' in result) return Boolean(result.ok);
    if ('value' in result && typeof result.value === 'boolean') return result.value;
  }
  return Boolean(result);
}

function openDetailsSidebar() {
  const backdrop = document.getElementById('active-order-modal-backdrop');
  const modal = document.getElementById('active-order-modal');
  if (backdrop) backdrop.classList.remove('hidden');
  if (modal) modal.classList.remove('hidden');
  tableDetailsOpen = true;
}

function updateOrderDetailsAddMoreButton() {
  const btn = document.getElementById('waiter-table-details-add-more');
  if (!btn) return;
  if (!tableDetailsOrderContext) {
    btn.disabled = true;
    btn.classList.add('hidden');
    return;
  }
  btn.classList.remove('hidden');
  btn.disabled = false;
  btn.textContent = t('add_more_items', 'Add More Items');
}

function closeDetailsSidebar() {
  const backdrop = document.getElementById('active-order-modal-backdrop');
  const modal = document.getElementById('active-order-modal');
  const content = document.getElementById('waiter-table-details-content');
  if (backdrop) backdrop.classList.add('hidden');
  if (modal) modal.classList.add('hidden');
  if (content) {
    content.innerHTML = `<p class="text-slate-500">${escapeHtml(t('select_occupied_table', 'Select an occupied table.'))}</p>`;
  }
  tableDetailsOpen = false;
  tableDetailsOrderId = null;
  tableDetailsTableId = null;
  tableDetailsTableName = '';
  tableDetailsOrderContext = null;
  updateOrderDetailsAddMoreButton();
}

async function refreshOpenTableDetails() {
  if (tableDetailsTableId) {
    const orders = await fetchOpenOrdersForTable(tableDetailsTableId);
    if (!orders.length) {
      closeDetailsSidebar();
      return;
    }
    tableDetailsOrderId = Number(orders[orders.length - 1].id);
    renderTableDetailsOrders(orders);
    return;
  }
  if (tableDetailsOrderId) {
    const details = await fetchOrderDetails(tableDetailsOrderId);
    if (!details || String(details.status || '').toLowerCase() === 'cancelled') {
      closeDetailsSidebar();
      return;
    }
    renderTableDetailsOrders([details]);
  }
}

function activateContextFromOrderDetails() {
  if (!tableDetailsOrderContext) return;
  const ctx = { ...tableDetailsOrderContext };
  if (ctx.type === 'takeaway') {
    const customer = String(ctx.customer_name || '').trim() || t('walk_in', 'Walk-in');
    ctx.append_mode = true;
    ctx.title = `${t('adding_to_takeaway', 'Adding to Takeaway')}: ${customer}`;
  } else {
    // Dine-in Add More always opens a *new* Order ID — never send order_id.
    delete ctx.append_mode;
    delete ctx.source_order_id;
  }
  setActiveOrderContext(ctx);
  currentView = activeOrderContext.type === 'takeaway' ? 'takeaway' : 'tables';
  renderZoneTabs();
  updateOrderSourceView();
  renderSelectedTableLabel();
  renderCart();
  closeDetailsSidebar();
  focusCartSidebar();
  if (window.toast?.success) window.toast.success(`Active context: ${activeOrderContext.title}`);
}

function renderOrderDetailItemCard(item, orderId) {
  const status = normalizeTrackingStatus(item.item_status);
  const isCancelled = status === 'cancelled';
  const textClass = isCancelled ? 'line-through text-gray-400' : 'text-slate-800';
  const waiterClass = isCancelled ? 'line-through text-gray-400' : 'text-slate-500';
  const base = Number(item.unit_price_at_sale ?? 0);
  const unitDiscount = Number(item.unit_discount_at_sale ?? 0);
  const unitTax = Number(item.unit_tax_at_sale ?? 0);
  const itemBreakdownHtml = (!isCancelled && (unitDiscount > 0 || unitTax > 0))
    ? renderItemBreakdownHtml({ base, unitDiscount, unitTax })
    : '';
  const mods = Array.isArray(item.selected_modifiers) ? item.selected_modifiers : [];
  const modsHtml = mods.length
    ? `<div class="text-xs ${isCancelled ? 'line-through text-gray-400' : 'text-slate-500'} mt-0.5">${mods.map((m) => {
        const q = Math.max(1, Math.floor(Number(m?.quantity) || 1));
        const label = escapeHtml(m?.name || '');
        return q > 1 ? `+ ${label} ×${q}` : `+ ${label}`;
      }).join('<br/>')}</div>`
    : '';
  const noteText = String(item.note || item.special_instructions || '').trim();
  const noteHtml = noteText
    ? `<p class="text-xs ${isCancelled ? 'line-through text-gray-400' : 'text-amber-700'} mt-0.5">📝 ${escapeHtml(noteText)}</p>`
    : '';
  const takeawayHtml = item.is_takeaway
    ? `<span class="inline-block mt-0.5 text-[11px] font-semibold px-1.5 py-0.5 rounded bg-orange-100 text-orange-800">🛍️ ${escapeHtml(t('takeaway', 'Takeaway'))} / ပါဆယ်</span>`
    : '';
  const lineFinal = Number(item.subtotal) || 0;
  const owningOrderId = Number(item.order_id || orderId) || 0;
  return `
    <div class="border border-slate-200 rounded-md p-3" data-order-item-id="${item.id}" data-order-id="${owningOrderId}">
      <div class="flex items-center justify-between gap-2 mb-2">
        <div>
          <p class="font-medium ${textClass}">${escapeHtml(item.menu_item_name)} x ${item.quantity}</p>
          ${takeawayHtml}
          ${modsHtml}
          ${noteHtml}
          ${itemBreakdownHtml}
          <p class="text-xs ${waiterClass}">${escapeHtml(t('waiter', 'Waiter'))}: ${escapeHtml(displayOrderWaiterLine(item.waiter_name))}</p>
        </div>
        <div class="text-right">
          <span class="font-medium ${textClass}">${formatMoney(lineFinal)}</span>
          <span data-item-status-badge class="block mt-1">${statusBadgeHtml(status)}</span>
        </div>
      </div>
      <div data-item-status-action class="flex flex-wrap gap-2">
        ${statusToggleButtonHtml(item.id, status)}
        ${cancelButtonHtml(item.id, status)}
      </div>
    </div>
  `;
}

/** Show every unpaid Order ID on the table (Order-ID bills), not only the newest. */
function renderTableDetailsOrders(orders) {
  const content = document.getElementById('waiter-table-details-content');
  if (!content) return;
  const list = (orders || []).filter(Boolean);
  const allItems = list.flatMap((order) =>
    (order.items || []).map((item) => ({ ...item, order_id: Number(item.order_id || order.id) || order.id }))
  );
  if (!allItems.length) {
    content.innerHTML = `<p class="text-slate-500">${escapeHtml(t('no_ordered_items_found', 'No ordered items found.'))}</p>`;
    return;
  }

  const combinedBreakdown = computeOrderItemsBreakdown({ items: allItems });
  const multi = list.length > 1;
  const sections = list.map((order) => {
    const orderId = Number(order.id) || 0;
    const items = order.items || [];
    const orderBreakdown = computeOrderItemsBreakdown(order);
    const header = multi
      ? `<div class="flex items-center justify-between gap-2 mb-2">
          <h4 class="text-sm font-semibold text-slate-700">${escapeHtml(t('order', 'Order'))} #${orderId}</h4>
          <span class="text-sm font-medium text-slate-800">${formatMoney(orderBreakdown.breakdownGrandTotal)}</span>
        </div>`
      : '';
    return `
      <section class="space-y-2 ${multi ? 'border border-slate-200 rounded-lg p-3 bg-white' : ''}" data-order-section-id="${orderId}">
        ${header}
        ${items.map((item) => renderOrderDetailItemCard(item, orderId)).join('')}
      </section>
    `;
  }).join('');

  content.innerHTML = `
    <div class="rounded-md border border-slate-200 bg-slate-50 p-3 mb-2">
      ${multi ? `<p class="text-xs text-slate-500 mb-1">${escapeHtml(t('open_orders', 'Open orders'))}: ${list.length}</p>` : ''}
      ${renderPriceBreakdownHtml(combinedBreakdown)}
    </div>
    <div class="space-y-3">${sections}</div>
  `;

  content.onclick = async (event) => {
    const statusBtn = event.target.closest('[data-toggle-served-item-id]');
    const cancelBtn = event.target.closest('[data-cancel-order-item-id]');

    if (statusBtn && content.contains(statusBtn)) {
      const itemId = Number(statusBtn.getAttribute('data-toggle-served-item-id'));
      const nextStatus = normalizeTrackingStatus(statusBtn.getAttribute('data-next-status'));
      const orderIdForUpdate = Number(
        statusBtn.closest('[data-order-id]')?.getAttribute('data-order-id') || tableDetailsOrderId || 0
      );
      if (!orderIdForUpdate || !itemId) {
        console.warn('[Waiter][status-toggle] missing identifiers', {
          tableDetailsOrderId,
          orderIdForUpdate,
          itemId,
          nextStatus,
        });
        showError(t('load_failed', 'Load Failed'));
        return;
      }
      statusBtn.disabled = true;
      try {
        await updateOrderItemStatus(orderIdForUpdate, itemId, nextStatus);
        await refreshOpenTableDetails();
        if (nextStatus === 'served') showSuccess(`${t('item', 'Item')} ${t('served', 'Served')}.`);
        else showSuccess(`${t('item', 'Item')} ${t('pending', 'Pending')}.`);
        queueRefresh();
      } catch (err) {
        console.error(err);
        showError(err.message || t('load_failed', 'Load Failed'));
        statusBtn.disabled = false;
      }
      return;
    }

    if (cancelBtn && content.contains(cancelBtn)) {
      const itemId = Number(cancelBtn.getAttribute('data-cancel-order-item-id'));
      const orderIdForUpdate = Number(
        cancelBtn.closest('[data-order-id]')?.getAttribute('data-order-id') || tableDetailsOrderId || 0
      );
      if (!orderIdForUpdate || !itemId) {
        console.warn('[Waiter][cancel-item] missing identifiers', {
          tableDetailsOrderId,
          orderIdForUpdate,
          itemId,
        });
        showError(t('load_failed', 'Load Failed'));
        return;
      }
      const confirmTitle = 'Cancel Item';
      const confirmMessage = 'Did you check with the kitchen? Are you sure you want to cancel this item?';
      const isConfirmed = await confirmAction(confirmTitle, confirmMessage);
      if (!isConfirmed) return;
      cancelBtn.disabled = true;
      try {
        const updatedOrder = await updateOrderItemStatus(orderIdForUpdate, itemId, 'cancelled');
        const tableStillOpen = tableDetailsTableId
          ? (await fetchOpenOrdersForTable(tableDetailsTableId)).length > 0
          : String(updatedOrder?.status || '').toLowerCase() !== 'cancelled';
        if (!tableStillOpen) {
          closeDetailsSidebar();
          cart.clear();
          setActiveOrderContext(null);
          selectedTableId = null;
          renderCart();
          refreshMenuStockDisplay();
          updateOrderSourceView();
          renderSelectedTableLabel();
        } else {
          await refreshOpenTableDetails();
        }
        showSuccess(t('cancelled', 'Cancelled'));
        queueRefresh();
      } catch (err) {
        console.error(err);
        showError(err.message || t('load_failed', 'Load Failed'));
        cancelBtn.disabled = false;
      }
    }
  };
}

/** @deprecated Use renderTableDetailsOrders */
function renderTableDetailsItems(orderDetails) {
  renderTableDetailsOrders(orderDetails ? [orderDetails] : []);
}

async function openTableDetailsSidebar(tableId, tableName) {
  const content = document.getElementById('waiter-table-details-content');
  const orders = await fetchOpenOrdersForTable(tableId);
  if (!orders.length) {
    if (content) {
      content.innerHTML = `<p class="text-slate-500">${escapeHtml(t('no_active_order_for_table', 'No active order found for this table.'))}</p>`;
    }
    return;
  }
  const newest = orders[orders.length - 1];
  tableDetailsTableId = Number(tableId);
  tableDetailsOrderId = Number(newest.id);
  tableDetailsTableName = tableName;
  tableDetailsOrderContext = {
    type: 'dine_in',
    table_id: Number(tableId),
    customer_name: null,
    title: tableName,
  };
  const subtitle = document.getElementById('waiter-table-details-subtitle');
  if (subtitle) subtitle.textContent = tableName;
  updateOrderDetailsAddMoreButton();
  openDetailsSidebar();
  if (content) content.innerHTML = `<p class="text-slate-500">${escapeHtml(t('loading_order_details', 'Loading order details...'))}</p>`;
  renderTableDetailsOrders(orders);
}

async function submitOrder(payload) {
  return fetchJson(`${API_BASE}/api/orders/submit`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
}

async function fetchPrinterHealth() {
  try {
    const res = await fetch(`${API_BASE}/api/printers/health`, {
      headers: { ...window.auth.getAuthHeaders() },
    });
    if (window.auth?.checkUnauthorized?.(res)) return null;
    if (!res.ok) return null;
    return res.json();
  } catch (err) {
    console.error('Printer health check failed:', err);
    return null;
  }
}

function renderPrinterHealthBadge(data) {
  const btn = document.getElementById('btn-printer-health');
  if (!btn) return;
  if (!data) {
    btn.textContent = 'Printer: ?';
    btn.className = 'px-2.5 py-1.5 text-xs font-medium rounded border border-slate-300 bg-white text-slate-600';
    btn.title = 'Could not check printer status';
    return;
  }
  const offline = (data.printers || []).filter((p) => p.status === 'offline');
  if (offline.length) {
    const detail = offline.map((p) => `${p.route}${p.host ? ` ${p.host}:${p.port}` : ''}`).join(', ');
    btn.textContent = `Printer OFFLINE (${offline.map((p) => p.route).join(', ')})`;
    btn.className = 'px-2.5 py-1.5 text-xs font-medium rounded border border-red-300 bg-red-50 text-red-800';
    btn.title = data.warning || detail;
    return;
  }
  const skipped = (data.printers || []).every((p) => p.status === 'skipped');
  if (skipped) {
    btn.textContent = `Printer OK (${data.backend || 'file'})`;
    btn.className = 'px-2.5 py-1.5 text-xs font-medium rounded border border-emerald-300 bg-emerald-50 text-emerald-800';
    btn.title = (data.printers || []).map((p) => `${p.route}: ${p.message}`).join('\n');
    return;
  }
  btn.textContent = 'Printer online';
  btn.className = 'px-2.5 py-1.5 text-xs font-medium rounded border border-emerald-300 bg-emerald-50 text-emerald-800';
  btn.title = (data.printers || []).map((p) => `${p.route}: ${p.status} ${p.host || ''}`).join('\n');
}

async function refreshPrinterHealth() {
  const data = await fetchPrinterHealth();
  renderPrinterHealthBadge(data);
  return data;
}

function bindPrinterHealth() {
  const btn = document.getElementById('btn-printer-health');
  if (btn && btn.dataset.bound !== '1') {
    btn.dataset.bound = '1';
    btn.addEventListener('click', () => {
      refreshPrinterHealth().then((data) => {
        if (data?.warning) showWarning(data.warning);
        else if (data?.all_online) showSuccess(t('printer_online', 'Kitchen printers look OK.'));
      });
    });
  }
  refreshPrinterHealth();
  setInterval(refreshPrinterHealth, 30000);
}

// One retry key per distinct cart. If the response of a submit is lost (Wi-Fi drop) and the
// waiter taps Submit again, the same key makes the server return the first order instead of
// saving a second one. Cleared once a submit succeeds.
let pendingSubmit = null;

function newClientRequestId() {
  if (window.crypto && typeof window.crypto.randomUUID === 'function') return window.crypto.randomUUID();
  return `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 12)}`;
}

function bindSubmitOrder() {
  const submitBtn = document.getElementById('submit-order');

  if (!submitBtn) return;
  submitBtn.addEventListener('click', async () => {
    if (submitOrderInFlight || submitBtn.disabled) return;
    if (!activeOrderContext) {
      showError('Please select a table first, or choose New Takeaway Order.');
      return;
    }
    if (cart.size === 0) {
      showError('Cart is empty.');
      return;
    }
    const items = [];
    cart.forEach(({ menu_item, quantity, selected_modifiers, special_instructions, is_takeaway }) => {
      items.push({
        menu_item_id: menu_item.id,
        quantity,
        is_takeaway: !!is_takeaway,
        selected_modifiers: selected_modifiers || [],
        special_instructions: special_instructions || null,
      });
    });
    const payload = {
      table_id: activeOrderContext.table_id ?? null,
      order_type: activeOrderContext.type === 'takeaway' ? 'takeaway' : 'dine_in',
      customer_name: activeOrderContext.customer_name || null,
      items,
    };
    if (activeOrderContext.append_mode && activeOrderContext.source_order_id) {
      payload.order_id = Number(activeOrderContext.source_order_id);
    }
    const signature = JSON.stringify(payload);
    if (!pendingSubmit || pendingSubmit.signature !== signature) {
      pendingSubmit = { signature, key: newClientRequestId() };
    }
    payload.client_request_id = pendingSubmit.key;
    submitOrderInFlight = true;
    submitBtn.disabled = true;
    try {
      const data = await submitOrder(payload);
      if (!data) return;
      pendingSubmit = null;
      // The server already decremented stock and broadcast it. That broadcast usually arrives
      // BEFORE this HTTP response, so decrementing locally again double-counted the order
      // (stock 3 - 2 ordered showed 0 / "Out of stock"). Never mirror: ask the server instead.
      cart.clear();
      setActiveOrderContext(null);
      renderCart();
      refreshMenuStockDisplay();
      syncMenuStockFromServer();
      showSuccess(data.message || t('order_submitted', 'Order submitted.'));
      if (data.warning) {
        showWarning(data.warning);
      }
      refreshPrinterHealth();
      if (AUTO_LOGOUT_AFTER_SUBMIT) {
        setTimeout(() => autoLogoutToPin(), 650);
      } else if (isCashierRole()) {
        setTimeout(() => redirectCashierToBillingTab(), 500);
      } else {
        submitBtn.disabled = false;
      }
    } catch (err) {
      console.error(err);
      showError(err.message || t('failed_to_submit_order', 'Failed to submit order'));
      submitBtn.disabled = false;
    } finally {
      submitOrderInFlight = false;
    }
  });
}

async function refreshTableStatus() {
  const data = await fetchTablesStatus();
  if (!data) return;
  zones = data;
  if (!zones.length) {
    activeZoneId = null;
    selectedTableId = null;
    if (activeOrderContext?.type === 'dine_in') setActiveOrderContext(null);
  } else {
    if (activeZoneId != null && !zones.some((z) => z.id === activeZoneId)) activeZoneId = null;
    const allTableIds = zones.flatMap((z) => z.tables || []).map((t) => t.id);
    if (selectedTableId && !allTableIds.includes(selectedTableId)) selectedTableId = null;
    if (
      activeOrderContext?.type === 'dine_in' &&
      activeOrderContext.table_id &&
      !allTableIds.includes(activeOrderContext.table_id)
    ) {
      setActiveOrderContext(null);
    }
  }
  renderZoneTabs();
  updateOrderSourceView();

  // Optional preselect via /waiter?table_id=123 (used by Table Dashboard redirect).
  const paramTableId = Number(new URLSearchParams(window.location.search).get('table_id') || 0);
  if (paramTableId && zones.flatMap((z) => z.tables || []).some((t) => t.id === paramTableId)) {
    currentView = 'tables';
    selectedTableId = paramTableId;
    const paramTable = zones.flatMap((z) => z.tables || []).find((t) => t.id === paramTableId);
    const paramTableName = tableLabel(paramTable || { id: paramTableId });
    setActiveOrderContext({
      type: 'dine_in',
      table_id: paramTableId,
      customer_name: null,
      title: paramTableName,
    });
    const selectedZone = zones.find((z) => (z.tables || []).some((t) => t.id === paramTableId));
    if (selectedZone) activeZoneId = selectedZone.id;
    renderZoneTabs();
    updateOrderSourceView();
  }
}

async function loadTakeawayOrders() {
  const data = await fetchActiveTakeawayOrders();
  if (!data) return;
  takeawayOrders = data;
  renderTakeawayOrdersList(takeawayOrders);
}

function startTakeawayPolling() {
  if (takeawayPollTimer) return;
  takeawayPollTimer = setInterval(() => {
    if (currentView !== 'takeaway') return;
    loadTakeawayOrders().catch((err) => {
      console.error('Takeaway polling error:', err);
    });
  }, 5000);
}

function queueRefresh() {
  if (refreshTimer) clearTimeout(refreshTimer);
  refreshTimer = setTimeout(async () => {
    try {
      await Promise.all([refreshTableStatus(), loadTakeawayOrders()]);
    } catch (err) {
      console.error('Refresh error:', err);
    }
  }, 200);
}

function dismissClosedOrderUi(data) {
  const orderId = Number(data?.order_id ?? data?.id ?? 0);
  if (!orderId) return;
  const status = String(data?.status || '').toLowerCase();
  if (status !== 'cancelled' && status !== 'paid') return;

  if (tableDetailsOpen) {
    if (tableDetailsTableId) {
      refreshOpenTableDetails().catch((err) => console.error(err));
    } else if (Number(tableDetailsOrderId) === orderId) {
      closeDetailsSidebar();
    }
  }
  const contextOrderId = Number(activeOrderContext?.source_order_id ?? 0);
  if (activeOrderContext && contextOrderId === orderId) {
    cart.clear();
    setActiveOrderContext(null);
    selectedTableId = null;
    renderCart();
    refreshMenuStockDisplay();
    renderSelectedTableLabel();
    updateOrderSourceView();
  }
}

function handleRemoteOrderClosed(data) {
  if (!data) return;
  dismissClosedOrderUi(data);
  loadTakeawayOrders().catch((err) => {
    console.error('Takeaway live refresh error:', err);
  });
  queueRefresh();
}

function setWsConnectionBanner(connected) {
  let el = document.getElementById('ws-connection-banner');
  if (!el) {
    el = document.createElement('div');
    el.id = 'ws-connection-banner';
    el.setAttribute('role', 'status');
    el.className =
      'hidden fixed bottom-2 left-2 right-2 z-[9998] rounded-md px-3 py-2 text-sm font-medium text-center shadow-lg bg-amber-500 text-slate-900';
    document.body.appendChild(el);
  }
  if (connected) {
    el.classList.add('hidden');
    el.textContent = '';
    el.dataset.state = 'connected';
  } else {
    el.classList.remove('hidden');
    el.textContent = t('ws_reconnecting', 'Connection lost — reconnecting…');
    el.dataset.state = 'reconnecting';
  }
}

function bindNetworkStatusToasts() {
  if (window.__posNetworkStatusBound) return;
  window.__posNetworkStatusBound = true;
  window.addEventListener('offline', () => {
    setWsConnectionBanner(false);
    showError(t('network_offline', 'Network offline. Check Wi-Fi and try again.'));
  });
  window.addEventListener('online', () => {
    // A short Wi-Fi blip often leaves the socket open: no `onopen` will ever fire to clear the
    // "reconnecting" banner. If the socket is still up, the connection is fine again — hide the
    // banner and reload what may have been missed. (If it is down, resync.js reconnects and
    // `onopen` clears the banner.)
    if (waiterWs && waiterWs.readyState === 1) {
      setWsConnectionBanner(true);
      waiterResync?.trigger();
    }
    if (window.toast?.info) {
      window.toast.info(t('network_online', 'Network restored. Reconnecting…'));
    }
  });
}

let waiterWs = null;
let waiterResync = null;

// Events broadcast while this phone was offline/asleep are lost — reload tables, takeaways, menu.
async function resyncWaiterData() {
  const [items, cats] = await Promise.all([fetchMenuItems(), fetchCategories()]);
  if (Array.isArray(items)) {
    menuItems = items;
    categories = cats || categories;
    const liveIds = new Set(menuItems.map((m) => Number(m.id)));
    let changed = false;
    for (const [key, value] of cart.entries()) {
      if (!liveIds.has(Number(value?.menu_item?.id))) {
        cart.delete(key);
        changed = true;
      }
    }
    if (changed) renderCart();
    if (activeCategoryId != null && !categories.some((c) => Number(c.id) === Number(activeCategoryId))) {
      activeCategoryId = null;
    }
    renderCategoryTabs();
    renderMenu();
  }
  await Promise.all([refreshTableStatus(), loadTakeawayOrders()]);
  if (tableDetailsOpen && (tableDetailsTableId || tableDetailsOrderId)) {
    await refreshOpenTableDetails().catch(() => {});
  }
}

function connectWebSocket() {
  if (waiterWs && waiterWs.readyState <= 1) return; // already CONNECTING / OPEN
  const protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
  const ws = new WebSocket(`${protocol}//${location.host}/ws`);
  waiterWs = ws;
  if (!waiterResync && window.resync) {
    waiterResync = window.resync.create({
      resync: resyncWaiterData,
      isSocketOpen: () => !!waiterWs && waiterWs.readyState === 1,
      reconnect: connectWebSocket,
    });
  }
  ws.onopen = () => {
    setWsConnectionBanner(true);
    waiterResync?.onSocketOpen();
  };
  ws.onmessage = (event) => {
    try {
      const msg = JSON.parse(event.data);
      if (msg.event === 'menu_item_added' && msg.data) {
        const item = msg.data;
        if (!menuItems.some((m) => m.id === item.id)) {
          menuItems.push({
            id: item.id,
            name: item.name,
            price: item.price,
            discount_price: item.discount_price ?? null,
            discount_type: item.discount_type || 'none',
            discount_value: item.discount_value ?? 0,
            takeaway_price: item.takeaway_price ?? null,
            tax_type: item.tax_type || 'none',
            tax_value: item.tax_value ?? 0,
            category_id: item.category_id,
            description: item.description ?? null,
            image_url: item.image_url ?? null,
            is_available: item.is_available !== false,
            is_promoted: item.is_promoted === true,
            sort_order: item.sort_order != null ? Number(item.sort_order) : item.id,
            modifiers_config: Array.isArray(item.modifiers_config) ? item.modifiers_config : [],
          });
          renderCategoryTabs();
          renderMenu();
        }
        return;
      }
      if (msg.event === 'menu_item_updated' && msg.data) {
        const item = msg.data;
        const idx = menuItems.findIndex((m) => m.id === item.id);
        if (idx >= 0) {
          menuItems[idx] = {
            ...menuItems[idx],
            ...item,
            discount_price: item.discount_price ?? null,
            discount_type: item.discount_type || 'none',
            discount_value: item.discount_value ?? 0,
            takeaway_price: item.takeaway_price ?? null,
            tax_type: item.tax_type || 'none',
            tax_value: item.tax_value ?? 0,
          };
          cart.forEach((entry, key) => {
            if (Number(entry?.menu_item?.id) !== Number(item.id)) return;
            entry.menu_item.discount_price = item.discount_price ?? null;
            entry.menu_item.discount_type = item.discount_type || 'none';
            entry.menu_item.discount_value = item.discount_value ?? 0;
            entry.menu_item.takeaway_price = item.takeaway_price ?? null;
            entry.menu_item.tax_type = item.tax_type || 'none';
            entry.menu_item.tax_value = item.tax_value ?? 0;
            refreshLinkedModifierPrices(entry.selected_modifiers, item.modifiers_config);
            entry.unit_price = computeLineUnitPrice(entry.menu_item, entry.selected_modifiers, entry.is_takeaway);
          });
          renderMenu();
          renderCart();
        }
        return;
      }
      if (msg.event === 'menu_item_availability_toggled' && msg.data) {
        const item = msg.data;
        const idx = menuItems.findIndex((m) => m.id === item.id);
        if (idx >= 0) {
          menuItems[idx] = {
            ...menuItems[idx],
            is_available: item.is_available !== false,
          };
          renderMenu();
        }
        return;
      }
      if (msg.event === 'menu_item_deleted' && msg.data) {
        const itemId = Number(msg.data.id);
        if (!itemId) return;
        menuItems = menuItems.filter((m) => m.id !== itemId);
        let changed = false;
        for (const [key, value] of cart.entries()) {
          if (Number(value?.menu_item?.id) === itemId) {
            cart.delete(key);
            changed = true;
          }
        }
        if (changed) {
          renderCart();
        }
        renderCategoryTabs();
        renderMenu();
        return;
      }
      if (msg.event === 'menu_restored') {
        // Full menu replace: reload catalogue and drop cart lines whose items vanished.
        Promise.all([fetchMenuItems(), fetchCategories()]).then(([items, cats]) => {
          menuItems = items || [];
          categories = cats || [];
          const liveIds = new Set(menuItems.map((m) => Number(m.id)));
          let changed = false;
          for (const [key, value] of cart.entries()) {
            if (!liveIds.has(Number(value?.menu_item?.id))) {
              cart.delete(key);
              changed = true;
            }
          }
          if (changed) renderCart();
          activeCategoryId = null;
          renderCategoryTabs();
          renderMenu();
        }).catch((err) => console.error(err));
        return;
      }
      if (
        msg.event === 'new_order_batch' ||
        msg.event === 'order_updated' ||
        msg.event === 'table_status_changed' ||
        msg.event === 'table_grid_updated'
      ) {
        if (msg.event === 'order_updated' && msg.data) {
          const status = String(msg.data.status || '').toLowerCase();
          if (status === 'cancelled' || status === 'paid') {
            handleRemoteOrderClosed(msg.data);
            return;
          }
        }
        queueRefresh();
        if (tableDetailsOpen && (tableDetailsTableId || tableDetailsOrderId)) {
          refreshOpenTableDetails().catch(() => {});
        }
        return;
      }
      if (msg.event === 'order_cancelled' && msg.data) {
        handleRemoteOrderClosed(msg.data);
        return;
      }
      if (msg.event === 'print_job_updated') {
        window.printJobs?.onEvent(msg.data);
        return;
      }
      if (
        msg.event === 'takeaways_updated' ||
        (msg.event === 'order_completed' && String(msg?.data?.order_type || '').toLowerCase() === 'takeaway')
      ) {
        const status = String(msg?.data?.status || '').toLowerCase();
        if (status === 'cancelled' || status === 'paid') {
          handleRemoteOrderClosed(msg.data);
        } else {
          loadTakeawayOrders().catch((err) => {
            console.error('Takeaway live refresh error:', err);
          });
        }
      }
    } catch (err) {
      console.error('WebSocket message error:', err);
    }
  };
  ws.onclose = () => {
    setWsConnectionBanner(false);
    setTimeout(connectWebSocket, 3000);
  };
  ws.onerror = () => setWsConnectionBanner(false);
}

if (
  window.auth &&
  window.auth.getToken() &&
  ['waiter', 'cashier', 'admin', 'root'].includes(String(window.auth.getUser?.()?.role || '').toLowerCase())
) {
  (async function init() {
    bindBackToDashboardNav();
    bindNetworkStatusToasts();
    bindSubmitOrder();
    bindPrinterHealth();
    bindModifierModal();
    bindPredefinedInstructionChips();
    bindTakeawayModal();
    const walkInBtn = document.getElementById('btn-walk-in-takeaway');
    if (walkInBtn) walkInBtn.addEventListener('click', startWalkInTakeaway);
    document.getElementById('btn-change-table')?.addEventListener('click', focusTableSelectionPanel);
    const closeBtn = document.getElementById('waiter-table-details-close');
    const closeBtnHeader = document.getElementById('active-order-modal-close');
    const addMoreBtn = document.getElementById('waiter-table-details-add-more');
    const clearContextBtn = document.getElementById('cart-clear-context');
    const backdrop = document.getElementById('active-order-modal-backdrop');
    if (closeBtn) closeBtn.addEventListener('click', closeDetailsSidebar);
    if (closeBtnHeader) closeBtnHeader.addEventListener('click', closeDetailsSidebar);
    if (addMoreBtn) addMoreBtn.addEventListener('click', activateContextFromOrderDetails);
    if (clearContextBtn) clearContextBtn.addEventListener('click', clearCartAndContext);
    if (backdrop) backdrop.addEventListener('click', closeDetailsSidebar);
    document.querySelectorAll('.close-modal-btn').forEach((btn) => {
      if (btn === closeBtn || btn === closeBtnHeader) return;
      btn.addEventListener('click', closeDetailsSidebar);
    });
    // Prevent clicks inside the modal panel from closing via backdrop bubbling.
    const modalPanel = document.querySelector('#active-order-modal > div');
    if (modalPanel) {
      modalPanel.addEventListener('click', (event) => event.stopPropagation());
    }
    const modalRoot = document.getElementById('active-order-modal');
    if (modalRoot) {
      modalRoot.addEventListener('click', (event) => {
        if (event.target === modalRoot) closeDetailsSidebar();
      });
    }
    updateOrderDetailsAddMoreButton();
    updateCartUIContext();
    connectWebSocket();
    startTakeawayPolling();
    try {
      const [items, cats] = await Promise.all([fetchMenuItems(), fetchCategories()]);
      await fetchPredefinedInstructions();
      menuItems = items || [];
      categories = cats || [];
      renderPredefinedInstructionChips();
      activeCategoryId = null;
      renderCategoryTabs();
      renderMenu();
      await Promise.all([refreshTableStatus(), loadTakeawayOrders()]);
    } catch (err) {
      console.error(err);
      document.getElementById('menu-grid').innerHTML = '<p class="col-span-full text-red-600">Error loading waiter screen.</p>';
    }
  })();
}
