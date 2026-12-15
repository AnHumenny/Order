from collections import defaultdict
from collections.abc import Sequence

from sqlalchemy import select, update, func, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.inventory.database import InventorySessionLocal
from app.inventory.models import (
    InventoryProduct,
    InventoryStock,
    InventoryReservation,
)
from app.modules.orders.models import OrderItem


class InventoryError(Exception):
    """Base exception for inventory operations."""


class InsufficientStockError(InventoryError):
    """Not enough available stock for an order."""


class InventoryReservationError(InventoryError):
    """Reservation cannot be created or changed."""


async def reserve_order(
    order_id: int,
    items: Sequence[OrderItem],
) -> dict:
    """Reserve stock for all order items atomically."""

    quantities = defaultdict(int)
    product_ids = {}

    for item in items:
        if not item.sku:
            raise InventoryReservationError(
                f"Product {item.product_id} has no SKU"
            )

        if item.quantity <= 0:
            raise InventoryReservationError(
                f"Invalid quantity for SKU {item.sku}"
            )

        if (
            item.sku in product_ids
            and product_ids[item.sku] != item.product_id
        ):
            raise InventoryReservationError(
                f"SKU {item.sku} belongs to different products"
            )

        quantities[item.sku] += item.quantity
        product_ids[item.sku] = item.product_id

    if not quantities:
        raise InventoryReservationError("Order has no items")

    async with InventorySessionLocal() as db:
        async with db.begin():

            # Prevent concurrent reservation operations for the same order.
            await db.execute(
                text("SELECT pg_advisory_xact_lock(:order_id)"),
                {"order_id": order_id},
            )

            existing_result = await db.execute(
                select(InventoryReservation)
                .where(InventoryReservation.order_id == order_id)
            )
            existing = existing_result.scalars().all()

            products_result = await db.execute(
                select(InventoryProduct).where(
                    InventoryProduct.sku.in_(quantities.keys())
                )
            )
            products = products_result.scalars().all()

            products_by_sku = {
                product.sku: product
                for product in products
            }

            missing_skus = set(quantities) - set(products_by_sku)

            if missing_skus:
                raise InventoryReservationError(
                    "Products not found in inventory: "
                    + ", ".join(sorted(missing_skus))
                )

            # Verify that SKU and original product ID match.
            for sku, product in products_by_sku.items():
                if product.product_id != product_ids[sku]:
                    raise InventoryReservationError(
                        f"SKU {sku} does not match product "
                        f"{product_ids[sku]}"
                    )

            expected_quantities = {
                products_by_sku[sku].id: quantity
                for sku, quantity in quantities.items()
            }

            if existing:
                existing_quantities = {
                    reservation.product_id: reservation.quantity
                    for reservation in existing
                }

                if (
                    all(r.status == "reserved" for r in existing)
                    and existing_quantities == expected_quantities
                ):
                    return {
                        "status": "already_reserved",
                        "order_id": order_id,
                    }

                raise InventoryReservationError(
                    f"Order {order_id} already has a different reservation"
                )

            # Reserve all products. Any failure rolls back the transaction.
            for sku, quantity in quantities.items():
                product = products_by_sku[sku]

                result = await db.execute(
                    update(InventoryStock)
                    .where(
                        InventoryStock.product_id == product.id,
                        (
                            InventoryStock.quantity
                            - InventoryStock.reserved_quantity
                        ) >= quantity,
                    )
                    .values(
                        reserved_quantity=(
                            InventoryStock.reserved_quantity + quantity
                        ),
                        updated_at=func.now(),
                    )
                    .returning(InventoryStock.id)
                )

                stock_id = result.scalar_one_or_none()

                if stock_id is None:
                    raise InsufficientStockError(
                        f"Not enough stock for SKU {sku}"
                    )

                db.add(
                    InventoryReservation(
                        order_id=order_id,
                        product_id=product.id,
                        quantity=quantity,
                        status="reserved",
                    )
                )

    return {
        "status": "reserved",
        "order_id": order_id,
    }


async def confirm_reservation(order_id: int) -> dict:
    """Confirm reservations and decrease physical stock."""

    async with InventorySessionLocal() as db:
        async with db.begin():

            await db.execute(
                text("SELECT pg_advisory_xact_lock(:order_id)"),
                {"order_id": order_id},
            )

            result = await db.execute(
                select(InventoryReservation)
                .where(InventoryReservation.order_id == order_id)
            )
            reservations = result.scalars().all()

            if not reservations:
                raise InventoryReservationError(
                    f"No reservation found for order {order_id}"
                )

            if all(r.status == "confirmed" for r in reservations):
                return {
                    "status": "already_confirmed",
                    "order_id": order_id,
                }

            if any(r.status != "reserved" for r in reservations):
                raise InventoryReservationError(
                    f"Order {order_id} has reservations in an invalid state"
                )

            for reservation in reservations:
                result = await db.execute(
                    update(InventoryStock)
                    .where(
                        InventoryStock.product_id == reservation.product_id,
                        InventoryStock.quantity >= reservation.quantity,
                        InventoryStock.reserved_quantity >= reservation.quantity,
                    )
                    .values(
                        quantity=(
                            InventoryStock.quantity - reservation.quantity
                        ),
                        reserved_quantity=(
                            InventoryStock.reserved_quantity
                            - reservation.quantity
                        ),
                        updated_at=func.now(),
                    )
                    .returning(InventoryStock.id)
                )

                if result.scalar_one_or_none() is None:
                    raise InventoryReservationError(
                        "Stock consistency error for reservation "
                        f"{reservation.id}"
                    )

                reservation.status = "confirmed"

    return {
        "status": "confirmed",
        "order_id": order_id,
    }


async def release_reservation(order_id: int) -> dict:
    """Release reserved stock without decreasing physical quantity."""

    async with InventorySessionLocal() as db:
        async with db.begin():

            await db.execute(
                text("SELECT pg_advisory_xact_lock(:order_id)"),
                {"order_id": order_id},
            )

            result = await db.execute(
                select(InventoryReservation)
                .where(InventoryReservation.order_id == order_id)
            )
            reservations = result.scalars().all()

            if not reservations:
                return {
                    "status": "no_reservation",
                    "order_id": order_id,
                }

            if all(r.status == "released" for r in reservations):
                return {
                    "status": "already_released",
                    "order_id": order_id,
                }

            if any(r.status != "reserved" for r in reservations):
                raise InventoryReservationError(
                    f"Order {order_id} has reservations in an invalid state"
                )

            for reservation in reservations:
                result = await db.execute(
                    update(InventoryStock)
                    .where(
                        InventoryStock.product_id == reservation.product_id,
                        InventoryStock.reserved_quantity >= reservation.quantity,
                    )
                    .values(
                        reserved_quantity=(
                            InventoryStock.reserved_quantity
                            - reservation.quantity
                        ),
                        updated_at=func.now(),
                    )
                    .returning(InventoryStock.id)
                )

                if result.scalar_one_or_none() is None:
                    raise InventoryReservationError(
                        "Stock consistency error for reservation "
                        f"{reservation.id}"
                    )

                reservation.status = "released"

    return {
        "status": "released",
        "order_id": order_id,
    }
