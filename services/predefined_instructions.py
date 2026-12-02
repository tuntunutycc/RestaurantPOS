"""Seed and helpers for predefined instruction quick tags."""

from sqlalchemy.orm import Session

from models import PredefinedInstruction

DEFAULT_PREDEFINED_INSTRUCTIONS = (
    "အချိုမှုန့်ရှောင်",
    "အစပ်လျှော့",
    "နံနံပင်ရှောင်",
)

# Once defaults have been offered (or the table was non-empty), never auto-fill
# again — otherwise deleting every tag makes the three defaults reappear on GET.
_SEED_DONE_TEXT = "__pos_predefined_instructions_seed_done__"


def _seed_done_marker(db: Session) -> PredefinedInstruction | None:
    return (
        db.query(PredefinedInstruction)
        .filter(PredefinedInstruction.text == _SEED_DONE_TEXT)
        .first()
    )


def seed_predefined_instructions(db: Session, *, force: bool = False) -> None:
    """Insert default Myanmar quick tags once on a fresh install.

    After the first seed (or when any real tag already exists), a hidden marker
    row records that seeding is done. Intentional empty deletes stay empty.
    ``force=True`` re-inserts missing defaults (tests / recovery only).
    """
    marker = _seed_done_marker(db)
    real_rows = (
        db.query(PredefinedInstruction)
        .filter(PredefinedInstruction.text != _SEED_DONE_TEXT)
        .limit(1)
        .first()
    )
    if real_rows is not None:
        if marker is None:
            db.add(PredefinedInstruction(text=_SEED_DONE_TEXT))
            db.commit()
        return
    if marker is not None and not force:
        return

    existing_texts = {
        row.text
        for row in db.query(PredefinedInstruction)
        .filter(PredefinedInstruction.text != _SEED_DONE_TEXT)
        .all()
    }
    for text in DEFAULT_PREDEFINED_INSTRUCTIONS:
        if text not in existing_texts:
            db.add(PredefinedInstruction(text=text))
    if _seed_done_marker(db) is None:
        db.add(PredefinedInstruction(text=_SEED_DONE_TEXT))
    db.commit()


def list_visible_predefined_instructions(db: Session) -> list[PredefinedInstruction]:
    """Tags shown in admin / waiter UI (excludes the internal seed marker)."""
    return (
        db.query(PredefinedInstruction)
        .filter(PredefinedInstruction.text != _SEED_DONE_TEXT)
        .order_by(PredefinedInstruction.id.asc())
        .all()
    )
