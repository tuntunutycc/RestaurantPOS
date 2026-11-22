# Plan: Menu backup & replace-restore

Status: implemented.

1. **Contract** — `schemas.py`: `MenuBackupCategory`, `MenuBackupItem`, `MenuBackupPayload`, `MenuRestoreResponse`.
2. **Service** — `services/menu_backup.py`: build payload; replace-restore (open-order guard, retire live items, recreate + remap links).
3. **API** — `routers/menu_backup.py`: `GET /api/admin/menu-backup`, `POST /api/admin/menu-restore`; mount in `main.py` + `tests/conftest.py`.
4. **UI** — Counter Menu Management block + `counter.js` handlers + `i18n.js`.
5. **Docs** — `api-reference.md`, this feature folder, `CHANGELOG.md`.
6. **Tests** — `tests/test_menu_backup.py` (export shape, round-trip replace, open-order block, roles, bad file, linked remap, sales untouched).
