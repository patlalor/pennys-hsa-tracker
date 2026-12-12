import os
from pathlib import Path

from sqlalchemy import create_engine, inspect
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.config import DATABASE_URL, ROOT_DIR


class Base(DeclarativeBase):
    pass


def _chmod_if_owned(path: Path, mode: int) -> None:
    if path.stat().st_uid == os.geteuid():
        path.chmod(mode)


SQLITE_DATABASE_PATH: Path | None = None
if DATABASE_URL in {"sqlite://", "sqlite:///:memory:"}:
    connect_args = {"check_same_thread": False}
elif DATABASE_URL.startswith("sqlite:///"):
    database_path = DATABASE_URL.removeprefix("sqlite:///")
    if not Path(database_path).is_absolute():
        database_path = str(ROOT_DIR / database_path)
    SQLITE_DATABASE_PATH = Path(database_path)
    SQLITE_DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _chmod_if_owned(SQLITE_DATABASE_PATH.parent, 0o700)
    DATABASE_URL = f"sqlite:///{SQLITE_DATABASE_PATH.as_posix()}"
    connect_args = {"check_same_thread": False}
else:
    connect_args = {}

engine = create_engine(DATABASE_URL, connect_args=connect_args)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def initialize_schema(bind: Engine = engine) -> None:
    Base.metadata.create_all(bind=bind)
    additions = {
        "users": {
            "full_name": "VARCHAR(160)",
            "nickname": "VARCHAR(80)",
            "hsa_established_date": "DATE",
        },
        "expenses": {
            "family_member_id": (
                "INTEGER REFERENCES family_members (id) ON DELETE RESTRICT"
            ),
        },
    }
    with bind.begin() as connection:
        for table, columns in additions.items():
            existing = {
                column["name"] for column in inspect(connection).get_columns(table)
            }
            for name, definition in columns.items():
                if name not in existing:
                    connection.exec_driver_sql(
                        f"ALTER TABLE {table} ADD COLUMN {name} {definition}"
                    )
                    existing.add(name)


def get_db():
    with SessionLocal() as db:
        yield db
