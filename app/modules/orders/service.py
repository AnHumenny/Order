# // TODO: добавить обработку при неудалённых заказах и истекшем токене
from datetime import datetime, timezone, timedelta

import stripe
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from app.modules.cart.service import CartService
from app.modules.orders.models import Order, OrderItem, OrderStatus
from app.modules.cart.repository import CartRepository
from decimal import Decimal
from fastapi import HTTPException
from app.inventory.service import release_reservation, InventoryError
from app.modules.products.models import Product


class OrderService:
    """Service layer for order business logic."""

    def __init__(self, order_repo, cart_repo):
        self.order_repo = order_repo
        self.cart_repo = cart_repo


    async def create_from_cart(self, user_id: int) -> Order:
        """Create an order from the user's shopping cart.

        Converts the user's cart into a new order by:
        1. Retrieving the user's cart with all items
        2. Validating the cart is not empty
        3. Calculating the total order amount
        4. Creating an Order with PENDING status
        5. Converting cart items to order items
        6. Persisting the order to the database
        """

        cart = await self.cart_repo.get_cart_with_items(user_id)

        if not cart or not cart.items:
            raise HTTPException(400, "Cart is empty")

        total_amount = sum(Decimal(item.product.price) * item.quantity for item in cart.items)

        order = Order(
            user_id=user_id,
            total_amount=total_amount,
            status=OrderStatus.PENDING,
        )

        order_items = []
        for item in cart.items:
            order_item = OrderItem(
                product_id=item.product_id,
                product_name=item.product.name,
                sku=item.product.sku,
                price=Decimal(item.product.price),
                quantity=item.quantity,
            )
            order_items.append(order_item)

        order.items.extend(order_items)

        await self.order_repo.create(order)

        return order


def calculate_order_total(items: list[OrderItem]) -> int:
    """Returns the order amount in minimum units (cents)."""

    total = 0
    for item in items:
        total += int(item.price * 100) * item.quantity
    return total


async def get_pending_order(db: AsyncSession, user_id: int):
    """Retrieve a pending order for a specific user.

    Queries the database for an order with PENDING status belonging to
    the given user. Returns the order if found, otherwise returns None.
    """

    result = await db.execute(
        select(Order)
        .where(Order.user_id == user_id)
        .where(Order.status == OrderStatus.PENDING)
    )
    return result.scalar_one_or_none()


async def checkout_cart(db: AsyncSession, user) -> dict:
    """
    Recalculate the cart and create a new pending order.

    Expired Stripe sessions are closed automatically.
    Active or completed Stripe sessions prevent duplicate checkout.
    """

    result = await db.execute(
        select(Order)
        .where(
            Order.user_id == user.id,
            Order.status == OrderStatus.PENDING,
        )
        .order_by(Order.created_at.desc())
        .with_for_update(of=Order)
    )

    old_orders = result.scalars().all()

    # Сохраняем обычные значения, чтобы rollback/commit
    # не вызывали повторную загрузку ORM-объектов.
    old_orders_data = [
        (order.id, order.checkout_session_id)
        for order in old_orders
    ]

    for old_order_id, checkout_session_id in old_orders_data:

        # Проверяем реальное состояние Stripe-сессии.
        if checkout_session_id:
            try:
                stripe_session = stripe.checkout.Session.retrieve(
                    checkout_session_id
                )

            except stripe.error.StripeError as exc:
                await db.rollback()

                raise HTTPException(
                    status_code=502,
                    detail=(
                        "Unable to verify previous payment session. "
                        "Please try again later."
                    ),
                ) from exc

            # Сессия ещё открыта — не разрешаем создавать второй платёж.
            if stripe_session.status == "open":
                try:
                    stripe.checkout.Session.expire(checkout_session_id)
                except stripe.error.StripeError as exc:
                    await db.rollback()
                    raise HTTPException(
                        status_code=502,
                        detail="Unable to close previous payment session. Please try again later.",
                    ) from exc

                stripe_session = stripe.checkout.Session.retrieve(checkout_session_id)

                if stripe_session.status != "expired":
                    await db.rollback()
                    raise HTTPException(
                        status_code=409,
                        detail="Previous payment session could not be closed.",
                    )

            # Сессия завершена — ждём подтверждения webhook.
            if stripe_session.status == "complete":
                if stripe_session.payment_status in {"paid", "no_payment_required"}:
                    await db.rollback()

                    from app.modules.private_modules.payment.stripe.stripe_service import (
                        reconcile_completed_checkout_session,
                    )

                    reconciliation = await reconcile_completed_checkout_session(
                        stripe_session,
                        db,
                    )

                    if reconciliation.get("status") in {"success", "already paid"}:
                        return {
                            "order_id": old_order_id,
                            "status": "paid",
                            "payment_completed": True,
                        }

                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "Payment was completed, but order reconciliation "
                            f"requires attention. Order ID: {old_order_id}"
                        ),
                    )

                await db.rollback()

                raise HTTPException(
                    status_code=409,
                    detail=(
                        "Payment session is completed, but payment is not confirmed yet. "
                        f"Order ID: {old_order_id}"
                    ),
                )

            # Неизвестный статус — ничего не меняем.
            if stripe_session.status != "expired":
                await db.rollback()

                raise HTTPException(
                    status_code=409,
                    detail=(
                        "Unexpected payment session status: "
                        f"{stripe_session.status}"
                    ),
                )

        # Сюда попадаем, если Stripe-сессия истекла
        # или у старого заказа вообще не было сессии.

        try:
            await release_reservation(old_order_id)

        except InventoryError as exc:
            await db.rollback()

            raise HTTPException(
                status_code=409,
                detail=(
                    f"Cannot release reservation for order "
                    f"{old_order_id}: {exc}"
                ),
            ) from exc

        # Сохраняем старый заказ в истории.
        await db.execute(
            update(Order)
            .where(Order.id == old_order_id)
            .values(status=OrderStatus.EXPIRED)
        )

        await db.commit()

    # Получаем актуальную корзину.
    cart_service = CartService(CartRepository(db))
    cart = await cart_service.get_cart(user.id)

    if not cart or not cart.items:
        raise HTTPException(
            status_code=400,
            detail="Cart is empty",
        )

    now = datetime.now(timezone.utc)

    new_order = Order(
        user_id=user.id,
        status=OrderStatus.PENDING,
        total_amount=Decimal("0.00"),
        expires_at=now + timedelta(minutes=10),
    )

    db.add(new_order)
    await db.flush()

    total_amount = Decimal("0.00")

    for cart_item in cart.items:
        product = await db.get(Product, cart_item.product_id)

        if not product:
            await db.rollback()

            raise HTTPException(
                status_code=400,
                detail=f"Product {cart_item.product_id} not found",
            )

        current_price = product.price
        current_quantity = cart_item.quantity

        subtotal = current_price * current_quantity

        order_item = OrderItem(
            order_id=new_order.id,
            product_id=product.id,
            product_name=product.name,
            sku=product.sku,
            price=current_price,
            quantity=current_quantity,
        )

        db.add(order_item)
        total_amount += subtotal

    new_order.total_amount = total_amount

    await db.commit()
    await db.refresh(new_order)

    return {
        "order_id": new_order.id,
        "amount": float(new_order.total_amount),
        "currency": "USD",
        "expires_at": (
            new_order.expires_at.isoformat()
            if new_order.expires_at
            else None
        ),
    }