"""Create the first production administrator only when the database has no users."""

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app import models
from app.auth import hash_password
from app.config import settings
from app.database import SessionLocal


def ensure_initial_admin(
    db: Session,
    username: str,
    password: str,
    display_name: str,
) -> bool:
    if not username.strip() or len(password) < 16 or not display_name.strip():
        raise ValueError("bootstrap administrator configuration is invalid")
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:lock_name))"),
            {"lock_name": "kehuzx:first-admin"},
        )
    elif dialect == "sqlite":
        db.execute(text("BEGIN IMMEDIATE"))
    if (db.scalar(select(func.count(models.User.id))) or 0) != 0:
        db.rollback()
        return False
    db.add(models.User(
        username=username.strip(),
        password_hash=hash_password(password),
        display_name=display_name.strip(),
        role="admin",
    ))
    db.commit()
    return True


def main() -> None:
    settings.require_role("bootstrap")
    if not settings.bootstrap_admin_username or not settings.bootstrap_admin_password:
        raise RuntimeError("bootstrap administrator is not configured")
    with SessionLocal() as db:
        ensure_initial_admin(
            db,
            settings.bootstrap_admin_username,
            settings.bootstrap_admin_password,
            settings.bootstrap_admin_display_name,
        )
    print("bootstrap administrator ready")


if __name__ == "__main__":
    main()
