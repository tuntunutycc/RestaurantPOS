# Requirements: Menu Category Navigation & Filtering

## Purpose
Speed up menu browsing in **Counter → Menu Management** and the **Waiter** ordering grid with horizontal category pills and client-side filtering.

## Data sources (no new API required)
- `GET /api/menu-items/` — each item includes `category_id`
- `GET /api/categories/` — category id + name for tab labels

Filtering is **client-side** on the fully loaded menu array (fast; menu size is bounded for typical restaurant use).

## FR-CN1: Category pills
- Horizontal, scrollable row of pills/tabs above the menu list (counter) or menu grid (waiter).
- First pill is **ALL** (default active on load).
- Additional pills: one per category that has at least one menu item in the loaded set.

## FR-CN2: Filtering behavior
| Selection | Result |
|-----------|--------|
| **ALL** | Show every menu item |
| Category pill | Show only items where `menu_item.category_id === category.id` |

Active pill: solid highlight (e.g. blue background + white text). Inactive: outlined/muted.

## FR-CN3: Counter (Menu Management)
- Pills above `#menu-items-list` in `counter.html` / `counter.js`.
- `filterMenu(categoryKey)` — `'ALL'` or numeric category id; updates active pill and visibility of list rows (`hidden` class or equivalent filtered re-render).

## FR-CN5: Menu Management layout (feedback #90)
Finding one menu item must not need vertical hunting.
- **Stacked, not side by side:** **Categories** list on top, **Menu Items** table below it, each **full width** of the Menu panel.
- **Wide panel:** while the Menu tab is active the Counter page container drops its `max-w-5xl` cap (`#counter-container.counter-wide`) so the table uses the whole window; other tabs keep the narrow layout.
- **One-line rows:** the Menu Items row actions (Promote / Edit / Disable / Delete) sit on **one horizontal line** (`flex-nowrap`, no wrapping), so every item row stays single-line height. On narrow screens the table scrolls horizontally; Serial + Name stay frozen on the left and Actions stay pinned on the right (existing behaviour).
- Category rows (name · route · Edit / Delete / route select / Save) likewise fit one line at full width.
- Cashier view (no Categories section, no admin actions) also gets the full-width table.
- Pure layout change: no API / schema change.

## FR-CN4: Waiter (ordering grid)
- Already implemented: `#category-tabs` in `waiter.html`, `renderCategoryTabs()` / `getFilteredMenuItems()` in `waiter.js`.
- Same FR-CN1–CN2 behavior; grid re-renders filtered cards.

## Authorization
- Read endpoints unchanged — authenticated roles that already load menu data.

## Related
- `specs/feature-category-crud/` — category CRUD
- `specs/feature-menu-items/` — menu item list
- `specs/feature-counter-ui/` — Menu Management panel
