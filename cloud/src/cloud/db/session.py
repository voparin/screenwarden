import os
from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import sessionmaker, Session
from typing import Generator
from cloud.db.models import Base

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./test.db")


def connect(url: str) -> Engine:
    connect_args = {"check_same_thread": False} if url.startswith("sqlite") else {}
    # Neon sleeps after a few idle minutes and drops its connections, so each one is
    # tried before use. Without this the first request after a break fails.
    return create_engine(url, connect_args=connect_args, pool_pre_ping=True)


engine = connect(DATABASE_URL)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def create_tables():
    Base.metadata.create_all(bind=engine, checkfirst=True)
