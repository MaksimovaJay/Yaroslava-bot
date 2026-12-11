import logging
from datetime import datetime
from aiogram import Router, Bot, F
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, Message

from config import Config
from database import queries
from keyboards import payment_keyboard, periods_keyboard
from services.pricing import (
    can_buy_long_plan, months_label, offer_text, plan_price, price_for, rub,
)
from services.subscription import create_subscription
from services.payment.base import PaymentProvider

router = Router()
logger = logging.getLogger(__name__)


@router.message(Command("pay"))
async def cmd_pay(message: Message, config: Config) -> None:
    user = message.from_user
    await queries.upsert_user(config.db_path, user.id, user.username, user.first_name)
    if await queries.is_user_banned(config.db_path, user.id):
        await message.answer("❌ Оплата недоступна.")
        return
    renewal = await renewal_offer(config, user.id)
    if renewal:
        text, markup = renewal
        await message.answer(text, reply_markup=markup)
        return
    await message.answer(
        await offer_text(config, user.id),
        reply_markup=payment_keyboard(config, config.channel_id),
    )


async def renewal_offer(config: Config, user_id: int):
    """For anyone with a current subscription (incl. grace days): the period
    choice up front, so 3/6/12 months can't be missed. None for newcomers."""
    if not await can_buy_long_plan(config, user_id):
        return None
    sub = await queries.get_active_subscription(config.db_path, user_id)
    if sub:
        expires = datetime.fromisoformat(sub["expires_at"]).strftime("%d.%m.%Y")
        status = f"Ваша подписка активна до {expires}."
    else:
        status = "Срок подписки закончился, но доступ ещё сохраняется несколько дней."
    text = (
        f"{status}\n\n"
        f"Продлить можно на 1, 3, 6 или 12 месяцев — {rub(config.RENEWAL_PRICE)} за месяц. "
        f"Новый срок добавится к текущему.\n"
        f"Выберите срок:"
    )
    return text, periods_keyboard(config)


LONG_PLANS_ONLY_RENEWAL = (
    "Оплата на 3, 6 или 12 месяцев доступна после первого месяца подписки."
)


@router.callback_query(F.data == "periods")
async def show_periods(callback: CallbackQuery, config: Config) -> None:
    if not await can_buy_long_plan(config, callback.from_user.id):
        await callback.answer(LONG_PLANS_ONLY_RENEWAL, show_alert=True)
        return
    await callback.answer()
    await callback.message.edit_text(
        "На какой срок продлить? Новый срок добавится к текущему.",
        reply_markup=periods_keyboard(config),
    )


@router.callback_query(F.data.startswith("period:"))
async def choose_period(callback: CallbackQuery, config: Config) -> None:
    months = int(callback.data.split(":")[1])
    if months not in (1,) + tuple(config.LONG_PLANS):
        await callback.answer()
        return
    if not await can_buy_long_plan(config, callback.from_user.id):
        await callback.answer(LONG_PLANS_ONLY_RENEWAL, show_alert=True)
        return
    await callback.answer()
    await callback.message.edit_text(
        f"Продление на {months_label(months)} — {rub(plan_price(config, months))}.\n"
        f"Новый срок добавится к текущему.\nВыберите способ оплаты:",
        reply_markup=payment_keyboard(
            config, config.channel_id, months=months, long_plans=months == 1
        ),
    )


@router.callback_query(F.data.startswith("plan:"))
async def handle_plan_selection(
    callback: CallbackQuery,
    bot: Bot,
    config: Config,
    payment: PaymentProvider,
) -> None:
    parts = callback.data.split(":")
    plan, channel_id_str = parts[1], parts[2]
    months = int(parts[3]) if len(parts) > 3 else 1
    if plan not in ("1m", "2m") or months not in (1,) + tuple(config.LONG_PLANS):
        await callback.answer()
        return
    # Old messages still carry the retired 2-month button — sell a month instead
    plan = "1m"
    channel_id = int(channel_id_str)
    user = callback.from_user
    if months > 1:
        if not await can_buy_long_plan(config, user.id):
            await callback.answer(LONG_PLANS_ONLY_RENEWAL, show_alert=True)
            return
        amount = plan_price(config, months)
    else:
        amount = await price_for(config.db_path, user.id, config)
    plan_label = months_label(months)

    await callback.answer()
    await callback.message.edit_text("⏳ Создаём платёж...")

    pay_rec_id = await queries.create_payment(config.db_path, user.id, amount, plan, months)
    result = await payment.create_payment(user.id, amount, plan, months=months)

    if result.payment_url:
        await queries.update_payment(config.db_path, pay_rec_id, "pending", result.payment_id)
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="💳 Оплатить", url=result.payment_url)
        ]])
        await callback.message.edit_text(
            f"Для оформления подписки «{plan_label}» перейдите по ссылке для оплаты.\n\n"
            f"После успешной оплаты вы автоматически получите доступ к группе.",
            reply_markup=kb,
        )
    elif result.success:
        await queries.update_payment(config.db_path, pay_rec_id, "success", result.payment_id)
        sub = await create_subscription(config.db_path, user.id, plan, config, months=months)
        try:
            await bot.approve_chat_join_request(channel_id, user.id)
        except Exception as e:
            logger.warning("Could not approve join request for %s: %s", user.id, e)
        expires_str = sub["expires_at"].strftime("%d.%m.%Y")
        await callback.message.edit_text(
            f"✅ Оплата прошла успешно!\n\n"
            f"Тариф: {plan_label}\n"
            f"Подписка активна до: {expires_str}\n\n"
            f"Добро пожаловать в группу! 🎉"
        )
    else:
        await queries.update_payment(config.db_path, pay_rec_id, "failed")
        await callback.message.edit_text(
            f"❌ Ошибка оплаты: {result.error or 'попробуйте позже'}.\n\n"
            f"Напишите /start чтобы попробовать снова."
        )
