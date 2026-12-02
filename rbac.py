"""Role constants and permission sets for RBAC."""

ROLE_ROOT = "root"
ROLE_ADMIN = "admin"
ROLE_ACCOUNT = "account"
ROLE_CASHIER = "cashier"
ROLE_WAITER = "waiter"

ALL_ROLES = frozenset({ROLE_ROOT, ROLE_ADMIN, ROLE_ACCOUNT, ROLE_CASHIER, ROLE_WAITER})
PASSWORD_ROLES = frozenset({ROLE_ROOT, ROLE_ADMIN})
PIN_ROLES = frozenset({ROLE_CASHIER, ROLE_WAITER, ROLE_ACCOUNT})
# Below admin: one active session per user (new login revokes prior jti).
SINGLE_DEVICE_ROLES = frozenset({ROLE_ACCOUNT, ROLE_CASHIER, ROLE_WAITER})
# root and admin may stay logged in on multiple devices concurrently.
MULTI_DEVICE_ROLES = frozenset({ROLE_ROOT, ROLE_ADMIN})


def uses_single_device_sessions(role: str) -> bool:
    """True when a new login must revoke all other active sessions for this user."""
    return str(role or "").strip().lower() in SINGLE_DEVICE_ROLES


def uses_multi_device_sessions(role: str) -> bool:
    """True when concurrent logins from different devices are allowed."""
    return str(role or "").strip().lower() in MULTI_DEVICE_ROLES

# Admin panel: menu, tables, printers, staff (with restrictions inside handlers)
ADMIN_PANEL_ROLES = [ROLE_ROOT, ROLE_ADMIN]

# Menu item availability toggle (sold out / in stock) — floor + admin
MENU_AVAILABILITY_ROLES = [ROLE_ROOT, ROLE_ADMIN, ROLE_CASHIER]

# Adjust remaining stock_qty (track_stock must already be on; toggle stays admin-only)
MENU_STOCK_QTY_ROLES = [ROLE_ROOT, ROLE_ADMIN, ROLE_CASHIER]

# POS order read/write (not checkout)
POS_ORDER_ROLES = [ROLE_ROOT, ROLE_ADMIN, ROLE_CASHIER, ROLE_WAITER]

# Checkout / payment
CHECKOUT_ROLES = [ROLE_ROOT, ROLE_ADMIN, ROLE_CASHIER]

# Cancel submitted order lines / whole unpaid orders (waiter cannot)
ORDER_CANCEL_ROLES = [ROLE_ROOT, ROLE_ADMIN, ROLE_CASHIER]

# Order / voucher / cancelled history list + Excel export (read-only).
# Account is bounded to ACCOUNT_MAX_REPORT_DAYS inside the handlers.
ORDER_HISTORY_ROLES = [ROLE_ROOT, ROLE_ADMIN, ROLE_CASHIER, ROLE_ACCOUNT]

# Full store reports
FULL_REPORT_ROLES = [ROLE_ROOT, ROLE_ADMIN, ROLE_ACCOUNT]

# Roles an admin may create/edit/delete
ADMIN_MANAGEABLE_ROLES = frozenset({ROLE_CASHIER, ROLE_WAITER, ROLE_ACCOUNT})

# Roles root may create/edit/delete via root admin API
ROOT_MANAGEABLE_ROLES = frozenset({ROLE_ADMIN})

# Max report lookback for account role (days) — strict 3 calendar months
ACCOUNT_MAX_REPORT_DAYS = 90
