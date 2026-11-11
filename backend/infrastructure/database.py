"""Shared database connection configuration; no VPS tables or repository methods."""

from pathlib import Path
from sqlalchemy import create_engine, MetaData

metadata = MetaData()


def connect_database(url=None, state_dir=None):
    directory = Path(state_dir or ".local/platform")
    directory.mkdir(parents=True, exist_ok=True)
    engine = create_engine(
        url or "sqlite:///" + str(directory / "control.db"),
        pool_pre_ping=True,
    )
    return engine, directory
