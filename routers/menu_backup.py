"""Admin API: download a menu backup and replace-restore from a backup file.

Spec: specs/feature-menu-backup
"""

from datetime import datetime

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from auth import require_roles
from database import get_db
from models import User
from rbac import ADMIN_PANEL_ROLES
from schemas import MenuBackupPayload, MenuRestoreResponse
from services.menu_backup import build_menu_backup, restore_menu_replace

router = APIRouter(prefix="/api/admin")


@router.get("/menu-backup")
def download_menu_backup(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_PANEL_ROLES)),
):
    """Download the live menu as a versioned JSON file. Read-only."""
    payload = build_menu_backup(db)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return JSONResponse(
        content=payload.model_dump(mode="json"),
        headers={
            "Content-Disposition": f'attachment; filename="menu-backup-{stamp}.json"'
        },
    )


@router.post("/menu-restore", response_model=MenuRestoreResponse)
async def restore_menu_from_backup(
    request: Request,
    body: MenuBackupPayload,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_PANEL_ROLES)),
):
    """Replace the live menu with the uploaded backup. Refused while orders are open."""
    result = restore_menu_replace(db, body)
    manager = getattr(request.app.state, "ws_manager", None)
    if manager:
        await manager.broadcast(
            "menu_restored",
            {
                "categories_created": result.categories_created,
                "items_created": result.items_created,
                "items_retired": result.items_retired,
            },
        )
    return result
