from collections.abc import Iterator

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app import audit
from app.config import get_settings

engine = create_engine(get_settings().database_url, pool_pre_ping=True)
SessionLocal = sessionmaker(engine, expire_on_commit=False)
audit.register(SessionLocal)


def get_session() -> Iterator[Session]:
    with SessionLocal() as session:
        yield session
