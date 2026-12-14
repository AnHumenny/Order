import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine
from dotenv import load_dotenv

load_dotenv()

from app.core.config import settings
from app.inventory.database import InventoryBase
from app.inventory.models import (
    InventoryProduct,
    InventoryStock,
    InventoryReservation,
)

config = context.config

if config.config_file_name:
    fileConfig(config.config_file_name)

DATABASE_URL = settings.INVENTORY_DATABASE_URL

if not DATABASE_URL:
    raise RuntimeError("INVENTORY_DATABASE_URL is not set")

DATABASE_URL = DATABASE_URL.replace(
    "postgresql+asyncpg",
    "postgresql+psycopg2",
)

target_metadata = InventoryBase.metadata


def run_migrations_online():
    engine = create_engine(DATABASE_URL)

    with engine.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    context.configure(
        url=DATABASE_URL,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()
else:
    run_migrations_online()