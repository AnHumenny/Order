from decimal import Decimal
from sqlalchemy import select
from app.inventory.service import release_reservation, InventoryError

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.database import get_session
from app.core.dependencies import get_current_user, get_current_admin
from app.core.rate_limiter import limiter, RateLimits
from app.modules.orders.models import Order, OrderStatus
from app.modules.orders.schemas import OrderRead
from app.modules.orders.repository import OrderRepository
from app.modules.orders.service import OrderService, checkout_cart
from app.modules.cart.repository import CartRepository
from fastapi import APIRouter, Depends, HTTPException, Request

from app.modules.private_modules.auth.models import User

router = APIRouter(
    prefix="/orders",
)


@router.post("/from-cart", response_model=OrderRead)
@limiter.limit(RateLimits.WRITE)
async def create_order(
    request: Request,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> OrderRead:
    """Create a new order from the user's current cart.

    Converts the authenticated user's shopping cart into a new order.
    The order will contain all items currently in the cart, and the cart
    will typically be cleared after order creation.

    Authentication is required.
    """

    service = OrderService(
        OrderRepository(session),
        CartRepository(session),
    )

    order = await service.create_from_cart(user.id)

    total_price = sum(
        Decimal(item.price) * item.quantity for item in order.items
    )

    return OrderRead(
        id=order.id,
        status=order.status,
        created_at=order.created_at,
        items=order.items,
        total_price=total_price,
    )


@router.post("/checkout")
@limiter.limit(RateLimits.WRITE)
async def checkout(
    request: Request,
    db: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_admin),
) -> dict:
    """Process cart checkout for authenticated user.

    Returns checkout details or 400 error if cart is empty/invalid.
    """

    try:
        return await checkout_cart(db, user)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.delete("/my")
@limiter.limit(RateLimits.WRITE)
async def delete_my_pending_orders(
    request: Request,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    admin: User = Depends(get_current_admin),
) -> dict[str, str | int]:
    """Delete pending orders without active Stripe sessions."""

    result = await session.execute(
        select(Order).where(
            Order.user_id == user.id,
            Order.status == OrderStatus.PENDING,
        )
    )
    orders = result.scalars().all()

    # Не удаляем заказы с созданными Stripe-сессиями.
    active_sessions = [
        order.id for order in orders
        if order.checkout_session_id
    ]

    if active_sessions:
        raise HTTPException(
            status_code=409,
            detail=(
                "Some orders have active payment sessions. "
                f"Order IDs: {active_sessions}"
            ),
        )

    # Освобождаем резервы.
    try:
        for order in orders:
            await release_reservation(order.id)

    except InventoryError as e:
        await session.rollback()
        raise HTTPException(
            status_code=409,
            detail=f"Cannot release inventory reservation: {e}",
        ) from e

    # Удаляем заказы после освобождения резервов.
    for order in orders:
        await session.delete(order)

    await session.commit()

    return {
        "detail": "Pending orders deleted",
        "deleted": len(orders),
    }