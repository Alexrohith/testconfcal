from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import declarative_base
from sqlalchemy.orm import sessionmaker

from app.config import load_runtime_config

RUNTIME_CONFIG = load_runtime_config()
DATABASE_URL = RUNTIME_CONFIG.get("DATABASE_URL")

if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL is not set")


def _connect_args_for_database_url(database_url: str) -> dict[str, str]:
    if make_url(database_url).get_backend_name() == "postgresql":
        return {"options": "-c timezone=UTC"}
    return {}


connect_args = _connect_args_for_database_url(DATABASE_URL)

engine = create_engine(
    DATABASE_URL,
    pool_pre_ping=True,
    connect_args=connect_args,
)


SessionLocal = sessionmaker(
    autocommit=False,
    autoflush=False,
    bind=engine,
)


Base = declarative_base()


def get_db():
    db = SessionLocal()

    try:
        yield db
    finally:
        db.close()