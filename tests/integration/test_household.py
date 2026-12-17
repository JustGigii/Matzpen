from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from personal_agent.domain.enums import ReminderStatus, TaskStatus
from personal_agent.domain.models import ApprovalRequest, Reminder, Task
from personal_agent.integrations.telegram.runtime import TelegramRuntime
from personal_agent.services.household import parse_household

ZONE = ZoneInfo("Asia/Jerusalem")


def incoming(text: str, mid: int = 5, chat: int = 1):
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=1),
        effective_chat=SimpleNamespace(id=chat),
        message=SimpleNamespace(text=text, message_id=mid, reply_text=AsyncMock()),
        callback_query=None,
    )


async def approve(runtime, update, index=0, chat=1):
    callback = incoming("", chat=chat)
    button = update.message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard[0][index]
    query = SimpleNamespace(
        data=button.callback_data, answer=AsyncMock(), edit_message_text=AsyncMock()
    )
    callback.callback_query = query
    await runtime._callback(callback, None)
    return query


@pytest.fixture
async def runtime(app_factory, client_for_app, monkeypatch, fixed_now):
    app = app_factory()
    monkeypatch.setattr("personal_agent.integrations.telegram.runtime.utc_now", lambda: fixed_now)
    async for _ in client_for_app(app):
        bot = object.__new__(TelegramRuntime)
        bot._session_factory = app.state.session_factory
        bot._allowed_user_ids = frozenset({1})
        bot._timezone = ZONE
        bot._control = app.state.control
        bot._reminder_service = app.state.reminder_service
        yield bot


async def test_one_tap_list_is_bound_to_chat_and_idempotent(runtime):
    request = incoming("קניות: חלב, לחם וביצים, חלב")
    assert await runtime._handle_spoken_request(request)
    await runtime._handle_spoken_request(request)
    request.message.reply_text.assert_awaited_once()
    foreign = await approve(runtime, request, chat=2)
    foreign.edit_message_text.assert_not_awaited()
    async with runtime._session_factory() as session:
        assert await session.scalar(select(Task)) is None
    await approve(runtime, request)
    again = await approve(runtime, request)
    again.edit_message_text.assert_not_awaited()
    second = incoming("תוסיף לי חלב ולחם לרשימת הקניות", 6)
    await runtime._handle_spoken_request(second)
    await approve(runtime, second)
    assert await runtime._handle_spoken_request(incoming("קניתי חלב", 7))
    async with runtime._session_factory() as session:
        tasks = (await session.scalars(select(Task))).all()
        assert len(tasks) == 3
        assert {t.title for t in tasks if t.status == TaskStatus.PENDING} == {
            "לקנות לחם",
            "לקנות ביצים",
        }
    show = incoming("קניות")
    await runtime._handle_spoken_request(show)
    markup = show.message.reply_text.await_args.kwargs["reply_markup"]
    query = SimpleNamespace(
        data=markup.inline_keyboard[0][0].callback_data,
        answer=AsyncMock(),
        edit_message_reply_markup=AsyncMock(),
        message=SimpleNamespace(
            message_id=51, text=show.message.reply_text.await_args.args[0], reply_markup=markup
        ),
    )
    show.callback_query = query
    await runtime._callback(show, None)
    remaining = query.edit_message_reply_markup.await_args.kwargs["reply_markup"]
    assert remaining.inline_keyboard == markup.inline_keyboard[1:]


async def test_unlisted_home_task_survives_approval_and_can_be_declined(runtime):
    request = incoming("בית: להחליף נורה, להזמין מנעולן")
    await runtime._handle_spoken_request(request)
    saved = incoming("אישורים")
    await runtime._handle_spoken_request(saved)
    await approve(runtime, saved)
    rejected = incoming("בית: להחליף צילינדר", 6)
    await runtime._handle_spoken_request(rejected)
    await approve(runtime, rejected, index=1)
    show = incoming("בית")
    await runtime._handle_spoken_request(show)
    result = show.message.reply_text.await_args.args[0]
    assert "להחליף נורה" in result and "להזמין מנעולן" in result
    assert "להחליף צילינדר" not in result


@pytest.mark.parametrize("until", [True, False])
async def test_routine_repeats_without_spam_and_stops_when_requested(runtime, fixed_now, until):
    request = incoming("כל יום ב־14:00 להשקות עציצים" + (" עד שאסיים" if until else ""))
    await runtime._handle_spoken_request(request)
    await approve(runtime, request)
    service = runtime._reminder_service
    factory = runtime._session_factory
    due = fixed_now + timedelta(hours=1)
    async with factory() as session:
        task = (await session.scalars(select(Task))).one()
        assert task.due_at == due
    assert await service.dispatch_due_reminders(due) == 1
    assert await service.dispatch_due_reminders(due + timedelta(minutes=20)) == 0
    assert await service.dispatch_due_reminders(due + timedelta(days=1)) == 1
    now = due + timedelta(days=1, minutes=5)
    assert await service.mark_done(task.id, now)
    assert not await service.mark_done(task.id, now)
    async with factory() as session:
        active = (
            await session.scalars(select(Task).where(Task.status == TaskStatus.PENDING))
        ).all()
        remaining = (
            await session.scalars(select(Reminder).where(Reminder.status == ReminderStatus.PENDING))
        ).all()
        assert len(remaining) == len(active) == (0 if until else 1)
        if not until:
            assert remaining[0].scheduled_for == active[0].due_at == due + timedelta(days=2)
    if not until:
        assert await service.cancel_commitment(active[0].id, now)
    assert await service.dispatch_due_reminders(now + timedelta(days=3)) == 0


def test_month_end_and_local_weekday_across_dst():
    monthly = parse_household("בכל 31 בחודש ב-08:30 לבדוק חשבון")
    assert monthly is not None
    jan = datetime(2027, 1, 31, 10, tzinfo=UTC)
    feb = monthly.next_time(jan, ZONE)
    assert feb.astimezone(ZONE).date().isoformat() == "2027-02-28"
    assert monthly.next_time(feb, ZONE).astimezone(ZONE).date().isoformat() == "2027-03-31"
    weekly = parse_household("כל יום ראשון ב־19:00 להשקות עציצים")
    assert weekly is not None
    date = datetime(2026, 10, 18, 19, tzinfo=ZONE)
    assert weekly.next_time(date, ZONE).astimezone(ZONE) == datetime(2026, 10, 25, 19, tzinfo=ZONE)


@pytest.mark.parametrize(
    "text",
    [
        "מה לקנות?",
        "כל יום ב-09:00 תזכיר לי את זה",
        "קניות: חלב מחר",
        "אל תוסיף לקניות חלב",
        "לא כל יום ב-12:00 להשקות",
        "כל יום ב-25:00 לעשות כביסה",
    ],
)
def test_ambiguous_inputs_are_not_household_commands(text):
    assert parse_household(text) is None


async def test_approval_expiry_and_pause(runtime, fixed_now):
    request = incoming("קניות: חלב")
    runtime._control.pause()
    await runtime._handle_spoken_request(request)
    async with runtime._session_factory() as session:
        assert await session.scalar(select(ApprovalRequest)) is None
    runtime._control.resume()
    await runtime._handle_spoken_request(request)
    async with runtime._session_factory() as session:
        plan = await session.scalar(select(ApprovalRequest))
        plan.expires_at = fixed_now - timedelta(minutes=1)
        await session.commit()
    await approve(runtime, request)
    async with runtime._session_factory() as session:
        assert await session.scalar(select(Task)) is None


async def test_snoozed_routine_keeps_one_next_reminder(runtime, fixed_now):
    request = incoming("תזכיר לי להשקות כל יום בשתיים בצהריים")
    await runtime._handle_spoken_request(request)
    await approve(runtime, request)
    due = fixed_now + timedelta(hours=1)
    service = runtime._reminder_service
    assert await service.dispatch_due_reminders(due) == 1
    async with runtime._session_factory() as session:
        reminder = await session.scalar(
            select(Reminder).where(Reminder.status == ReminderStatus.SENT)
        )
    assert await service.snooze_for(reminder.id, 10, due)
    assert await service.dispatch_due_reminders(due + timedelta(minutes=10)) == 1
    async with runtime._session_factory() as session:
        tomorrow = (
            await session.scalars(select(Reminder).where(Reminder.status == ReminderStatus.PENDING))
        ).one()
        assert tomorrow.scheduled_for == due + timedelta(days=1)
    assert await service.dispatch_due_reminders(due + timedelta(days=1)) == 1


async def test_forwarded_purchase_is_not_a_command(runtime):
    request = incoming("קניות: חלב")
    await runtime._handle_spoken_request(request)
    await approve(runtime, request)
    forwarded = incoming("קניתי חלב", 7)
    forwarded.message.forward_origin = object()
    assert not await runtime._handle_spoken_request(forwarded)
    show = incoming("קניות", 8)
    await runtime._handle_spoken_request(show)
    answer = show.message.reply_text.await_args.args[0]
    assert "1. לקנות חלב" in answer and "ללא מועד" not in answer


def test_hebrew_routine_clock_and_unrelated_sentences():
    plan = parse_household("תזכיר לי כל יום ראשון בשבע וחצי בערב לבדוק דואר")
    assert plan and plan.weekday == 6 and plan.clock.isoformat() == "19:30:00"
    assert parse_household("נגמר לנו הזמן") is None
    assert parse_household("בית: להחליף מסנן ומים").titles == ["להחליף מסנן ומים"]


async def test_missing_time_reply_needs_explicit_confirmation(runtime):
    runtime._application = SimpleNamespace(bot=SimpleNamespace(id=123))
    request = incoming("תזכיר לי כל יום ראשון להשקות")
    assert await runtime._handle_spoken_request(request)
    question = request.message.reply_text.await_args.args[0]
    assert "באיזו שעה" in question
    prompt = SimpleNamespace(from_user=SimpleNamespace(id=123), text=question)
    invalid = incoming("מתישהו", 6)
    invalid.message.reply_to_message = prompt
    assert await runtime._handle_spoken_request(invalid)
    assert invalid.message.reply_text.await_args.args[0] == question
    clock = incoming("בשבע בערב", 7)
    clock.message.reply_to_message = prompt
    assert await runtime._handle_spoken_request(clock)
    assert "19:00" in clock.message.reply_text.await_args.args[0]
    async with runtime._session_factory() as session:
        assert await session.scalar(select(Task)) is None
    await approve(runtime, clock)
    async with runtime._session_factory() as session:
        task = (await session.scalars(select(Task))).one()
        assert task.title == "להשקות"
        assert task.due_at.astimezone(ZONE).hour == 19
        assert task.due_at.astimezone(ZONE).weekday() == 6
