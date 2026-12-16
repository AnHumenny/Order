from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.inventory.database import get_inventory_session
from app.inventory.models import InventoryProduct, InventoryStock


router = APIRouter(prefix="/inventory")


@router.get("/availability/{sku}")
async def get_product_availability(
    sku: str,
    db: AsyncSession = Depends(get_inventory_session),
) -> dict:
    result = await db.execute(
        select(
            InventoryStock.quantity - InventoryStock.reserved_quantity
        )
        .join(
            InventoryProduct,
            InventoryProduct.id == InventoryStock.product_id,
        )
        .where(InventoryProduct.sku == sku)
    )

    available_quantity = result.scalar_one_or_none()

    if available_quantity is None:
        raise HTTPException(
            status_code=404,
            detail="Артикул не найден",
        )

    return {"available_quantity": available_quantity}