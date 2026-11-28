# Requirements: Order-ID bills (no dine-in batches)

## Purpose
Each dine-in waiter submit creates a **new Order ID**. Cashiers settle all unpaid orders on a table in one payment; the receipt groups lines by **Order #** (not Batch #) and prints **Cashier:**.

## Behavior
- `POST /api/orders/submit` for `dine_in`: always insert a new `Order` (`batch_number=1` on lines). Do not append to an existing open order on the same table.
- Table stays occupied while any unpaid open/dining/pending order exists for that table; free when none remain after pay/cancel.
- `GET /api/orders/active-by-table/{id}` → `list[OrderResponseDetail]` (all unpaid).
- `GET /api/orders/tables` → every unpaid dine-in order (multiple rows per table allowed).
- `PUT|POST /api/orders/checkout-by-table/{table_id}`: pay all unpaid orders on that table; one shared `voucher_no`; stock applied per order; one combined receipt.
- Single-order checkout frees the table only when no other unpaid orders remain.
- Receipt: sections `--- Order #<id> ---` when multiple; always `Cashier: …` (body `cashier_name` or logged-in username).
- Takeaway append-by-`order_id` unchanged.

## Non-goals
- Removing `batch_number` column (kept, always 1 for new dine-in lines)
- Kitchen/account stock role
