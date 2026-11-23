# Requirements: Item-wise sales report

## Purpose
Admin / account need quantity sold and revenue per menu item for a day, plus day-by-day trend for one item.

## Scope
- `GET /api/reports/item-sales?date=YYYY-MM-DD`
- `GET /api/reports/item-sales/trend?menu_item_id=&from_date=&to_date=`
- Counter Reports UI: day picker + table + optional item trend

## Data rules
- Paid / completed orders only
- Cancelled lines excluded
- Aggregate `SUM(quantity)`, `SUM(subtotal)`; group by `menu_item_id` + sale-time name
- Roles: same dashboard report roles as other sales reports (`root` / `admin` / `account`)

## Non-goals
- Cost / margin
- Open unpaid orders
