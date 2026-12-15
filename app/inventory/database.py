from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.ext.asyncio import (
    create_async_engine,
    AsyncSession,
    async_sessionmaker,
)

from app.core.config import settings


if not settings.INVENTORY_DATABASE_URL:
    raise RuntimeError("INVENTORY_DATABASE_URL is not configured")


inventory_engine = create_async_engine(
    settings.INVENTORY_DATABASE_URL,
    echo=settings.DEBUG,
)

InventorySessionLocal = async_sessionmaker(
    inventory_engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


class InventoryBase(DeclarativeBase):
    pass


async def get_inventory_session():
    async with InventorySessionLocal() as session:
        yield session