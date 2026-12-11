"""3/6/12-month renewals: 500 ₽ per month, only after the first month,
card or MBank (no GetCourse), and a single reminder 3 days before the end."""
import aiosqlite
import pytest
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

from config import Config
from database import queries
from database.db import init_db
from handlers.manual_payment import choose_manual_method, receive_screenshot, review_payment
from handlers.payment import cmd_pay, choose_period, show_periods, handle_plan_selection
from keyboards import payment_keyboard
from scheduler import (
    process_expired_subscriptions,
    process_grace_period_ended,
    send_expiry_reminders,
)
from services.pricing import months_label, plan_price
from services.subscription import create_subscription
from webhook_server import handle_webhook

USER = 5
REVIEWER = 1


@pytest.fixture
async def config(tmp_path):
    path = str(tmp_path / "test.db")
    await init_db(path)
    await queries.upsert_user(path, USER, "u", "U")
    return Config(
        bot_token="t", admin_ids=frozenset({REVIEWER}), channel_id=-100, db_path=path,
        mbank_card="4177", mbank_recipient="X",
        getcourse_link_first="https://gc.example/first",
    )


async def _subscriber(config, days=10, months=1):
    return await queries.create_subscription(
        config.db_path, USER, "1m", datetime.utcnow() + timedelta(days=days), months=months
    )


def _callback(data, user_id=USER):
    cb = MagicMock()
    cb.data = data
    cb.from_user = MagicMock(id=user_id, username="u", first_name="U")
    cb.answer = AsyncMock()
    cb.message = MagicMock()
    cb.message.edit_text = AsyncMock()
    cb.message.edit_caption = AsyncMock()
    cb.message.caption = "Оплата"
    return cb


def _callbacks(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row]


def test_prices_and_labels(config):
    assert [plan_price(config, n) for n in (1, 3, 6, 12)] == [500, 1500, 3000, 6000]
    assert [months_label(n) for n in (1, 3, 6, 12)] == ["1 месяц", "3 месяца", "6 месяцев", "12 месяцев"]


def test_long_plan_keyboard_has_no_getcourse(config):
    cbs = _callbacks(payment_keyboard(config, -100, months=3))
    assert cbs[:2] == ["plan:1m:-100:3", "manual:mbank:3"]
    assert "manual:getcourse" not in cbs


async def test_pay_offers_long_plans_to_subscriber_only(config):  # newcomer: no periods
    msg = MagicMock(from_user=MagicMock(id=USER, username="u", first_name="U"), answer=AsyncMock())
    await cmd_pay(msg, config)
    assert "periods" not in _callbacks(msg.answer.call_args.kwargs["reply_markup"])
    await _subscriber(config)
    await cmd_pay(msg, config)
    assert "period:3" in _callbacks(msg.answer.call_args.kwargs["reply_markup"])


async def test_newcomer_cannot_open_long_plans(config):
    cb = _callback("periods")
    await show_periods(cb, config)
    assert cb.answer.call_args.kwargs.get("show_alert")
    cb = _callback("period:6")
    await choose_period(cb, config)
    cb.message.edit_text.assert_not_called()


async def test_period_choice_shows_price_and_methods(config):
    await _subscriber(config)
    cb = _callback("periods")
    await show_periods(cb, config)
    assert {"period:3", "period:6", "period:12"} <= set(_callbacks(cb.message.edit_text.call_args.kwargs["reply_markup"]))
    cb = _callback("period:6")
    await choose_period(cb, config)
    assert "3 000 ₽" in cb.message.edit_text.call_args.args[0]
    assert "plan:1m:-100:6" in _callbacks(cb.message.edit_text.call_args.kwargs["reply_markup"])


async def test_card_payment_for_long_plan(config):
    await _subscriber(config, days=10)
    payment = AsyncMock()
    payment.create_payment.return_value = MagicMock(payment_url="https://pay", payment_id="yk1")
    await handle_plan_selection(_callback("plan:1m:-100:12"), AsyncMock(), config, payment)
    assert payment.create_payment.call_args.args[1] == 6000
    assert payment.create_payment.call_args.kwargs["months"] == 12
    # The webhook later grants 12 months on top of the 10 days left
    request = MagicMock()
    request.app = {"bot": AsyncMock(), "config": config, "payment": AsyncMock()}
    request.app["payment"].get_payment_status.return_value = "succeeded"
    request.json = AsyncMock(return_value={"event": "payment.succeeded", "object": {"id": "yk1"}})
    await handle_webhook(request)
    sub = await queries.get_active_subscription(config.db_path, USER)
    assert sub["months"] == 12
    left = datetime.fromisoformat(sub["expires_at"]) - datetime.utcnow()
    assert timedelta(days=374) < left < timedelta(days=376)


async def test_newcomer_card_long_plan_refused(config):
    payment = AsyncMock()
    await handle_plan_selection(_callback("plan:1m:-100:3"), AsyncMock(), config, payment)
    payment.create_payment.assert_not_called()


async def test_mbank_long_plan_approved_for_full_term(config):
    await _subscriber(config, days=1)
    cb = _callback("manual:mbank:3")
    await choose_manual_method(cb, config)
    assert "1 500 ₽" in cb.message.edit_text.call_args.args[0]
    msg = MagicMock(from_user=MagicMock(id=USER, username="u", first_name="U"),
                    photo=[MagicMock(file_id="f")], document=None, caption="Иванова", answer=AsyncMock())
    bot = AsyncMock()
    await receive_screenshot(msg, bot, config)
    assert "3 месяца" in bot.send_photo.call_args.kwargs["caption"]
    pay = await queries.get_open_manual_payment(config.db_path, USER)
    async with aiosqlite.connect(config.db_path) as db:
        async with db.execute("SELECT id FROM manual_payments") as cur:
            pay_id = (await cur.fetchone())[0]
    await review_payment(_callback(f"mpay:ok:{pay_id}", user_id=REVIEWER), bot, config)
    sub = await queries.get_active_subscription(config.db_path, USER)
    assert sub["months"] == 3
    left = datetime.fromisoformat(sub["expires_at"]) - datetime.utcnow()
    assert timedelta(days=90) < left < timedelta(days=92)


async def test_getcourse_refused_for_long_plan(config):
    await _subscriber(config)
    cb = _callback("manual:getcourse:3")
    await choose_manual_method(cb, config)
    assert "недоступен" in cb.message.edit_text.call_args.args[0]


async def test_long_plan_reminder_3_days_before(config):
    await _subscriber(config, days=2, months=6)
    bot = AsyncMock()
    await send_expiry_reminders(bot, config)
    bot.send_message.assert_called_once()
    assert "periods" in _callbacks(bot.send_message.call_args.kwargs["reply_markup"])


async def test_long_plan_expiry_is_silent_and_not_charged(config):
    sub_id = await queries.create_subscription(
        config.db_path, USER, "1m", datetime.utcnow() - timedelta(hours=1), months=6
    )
    await queries.save_payment_token(config.db_path, sub_id, "tok")
    bot, payment = AsyncMock(), AsyncMock()
    await process_expired_subscriptions(bot, config, payment)
    payment.charge_saved.assert_not_called()
    bot.send_message.assert_not_called()
    # Grace days still apply, then removal without a message
    await queries.start_grace_period(config.db_path, sub_id, datetime.utcnow() - timedelta(minutes=1))
    await process_grace_period_ended(bot, config)
    bot.ban_chat_member.assert_called_once_with(-100, USER)
    bot.send_message.assert_not_called()


async def test_monthly_subscriber_still_gets_messages(config):
    await queries.create_subscription(
        config.db_path, USER, "1m", datetime.utcnow() - timedelta(hours=1)
    )
    bot, payment = AsyncMock(), AsyncMock()
    payment.charge_saved.return_value = MagicMock(success=False, error="no token")
    await process_expired_subscriptions(bot, config, payment)
    bot.send_message.assert_called_once()
    assert "periods" in _callbacks(bot.send_message.call_args.kwargs["reply_markup"])


async def test_migration_keeps_old_rows_monthly(config):
    sub_id = await queries.create_subscription(
        config.db_path, USER, "1m", datetime.utcnow() + timedelta(days=5)
    )
    await init_db(config.db_path)  # running the migration twice is harmless
    sub = await queries.get_active_subscription(config.db_path, USER)
    assert sub["id"] == sub_id and sub["months"] == 1


async def test_start_shows_periods_to_subscriber(config):
    from handlers.start import cmd_start
    await _subscriber(config)
    msg = MagicMock(from_user=MagicMock(id=USER, username="u", first_name="U"), answer=AsyncMock())
    await cmd_start(msg, AsyncMock(), config, MagicMock(args=None))
    cbs = _callbacks(msg.answer.call_args.kwargs["reply_markup"])
    assert {"period:1", "period:3", "period:6", "period:12", "support"} <= set(cbs)


async def test_pay_shows_periods_to_subscriber(config):
    await _subscriber(config)
    msg = MagicMock(from_user=MagicMock(id=USER, username="u", first_name="U"), answer=AsyncMock())
    await cmd_pay(msg, config)
    assert {"period:3", "period:6", "period:12"} <= set(_callbacks(msg.answer.call_args.kwargs["reply_markup"]))


async def test_grace_subscriber_sees_periods(config):
    sub_id = await _subscriber(config, days=-1)
    await queries.start_grace_period(config.db_path, sub_id, datetime.utcnow() + timedelta(days=2))
    msg = MagicMock(from_user=MagicMock(id=USER, username="u", first_name="U"), answer=AsyncMock())
    await cmd_pay(msg, config)
    assert "period:12" in _callbacks(msg.answer.call_args.kwargs["reply_markup"])
    assert "500 ₽" in msg.answer.call_args.args[0]
