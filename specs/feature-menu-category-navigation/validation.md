# Validation: Menu Category Navigation

## Automated
- `tests/test_menu_category_navigation.py`
- Existing: `tests/test_category_crud.py`

## FR-CN5 layout (`tests/test_menu_layout_e2e.py`, real browser, 1440×900)
| # | Scenario | Expected |
|---|----------|----------|
| L1 | Admin → Menu tab | Categories section is **above** Menu Items (not side by side) |
| L2 | Same | Menu Items section ≥ 1000 px wide (was ~half of a 1024 px page) and as wide as Categories |
| L3 | Same | Promote/Edit/Disable/Delete share one y-line in each row; row height ≤ 64 px |
| L4 | Switch to Dashboard / Cashier tab | Page container is narrow again (`max-w-5xl`) |
| L5 | Cashier role → Menu | Table is full width too |

## Manual — Counter
- [ ] Menu Management shows ALL pill active by default
- [ ] Clicking a category shows only items in that category
- [ ] Clicking ALL restores full list
- [ ] Active pill styling updates

## Manual — Waiter
- [ ] Category tabs above menu grid; ALL default
- [ ] Filter updates grid without reload
