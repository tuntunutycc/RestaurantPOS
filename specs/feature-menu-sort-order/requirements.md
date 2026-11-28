# Requirements: Menu item sort_order (serial)

## Purpose
Admin can assign a serial `sort_order` so Waiter and Admin lists show dishes in a convenient order (not only by insert id).

## Rules
- One integer field `sort_order` per menu item (global number space).
- **All view:** `ORDER BY sort_order ASC|DESC, id ASC|DESC`.
- **Category filter:** same order among items in that category (gaps in numbers OK).
- New item without `sort_order`: `max(sort_order)+1`.
- Existing DB backfill: `sort_order = id` after column add.
- Only `root` / `admin` may set `sort_order` via create/update; all authenticated roles receive ordered lists.

## Out of scope
- Drag-and-drop; category reordering; auto densify 1..N on every edit.
