"""Explicit Telegram shopping lists, household tasks and local-time routines."""

import re
import uuid
from calendar import monthrange
from datetime import UTC, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from personal_agent.domain.enums import ApprovalStatus, ReminderKind, TaskStatus
from personal_agent.domain.models import ApprovalRequest, AuditLog, Reminder, Task

HOUSEHOLD_ACTION = "confirm_household"
WEEKDAYS = ("שני", "שלישי", "רביעי", "חמישי", "שישי", "שבת", "ראשון")


class HouseholdPlan(BaseModel):
    titles: list[str] = Field(min_length=1, max_length=20)
    kind: Literal["home", "shopping", "routine"]
    clock: time | None = None
    weekday: int | None = Field(default=None, ge=0, le=6)
    monthday: int | None = Field(default=None, ge=1, le=31)
    until_done: bool = False

    def next_time(self, after: datetime, zone: ZoneInfo) -> datetime:
        """Anchor to wall time, including across DST and short months."""
        if self.clock is None:
            raise ValueError("Missing clock time")
        first = after.astimezone(zone).date()
        for offset in range(63):
            day = first + timedelta(days=offset)
            if self.weekday is not None and day.weekday() != self.weekday:
                continue
            if self.monthday and day.day != min(self.monthday, monthrange(day.year, day.month)[1]):
                continue
            candidate = datetime.combine(day, self.clock, zone).astimezone(UTC)
            if candidate > after.astimezone(UTC):
                return candidate
        raise ValueError("No valid date for this routine")

    def preview(self, now: datetime, zone: ZoneInfo) -> str:
        if self.kind != "routine":
            heading = "🛒 להוסיף לקניות?" if self.kind == "shopping" else "🏠 להוסיף לבית?"
            return heading + "\n" + "\n".join(f"• {t.removeprefix('לקנות ')}" for t in self.titles)
        due = self.next_time(now, zone).astimezone(zone)
        label = "כל יום"
        if self.monthday:
            label = f"ב־{self.monthday} בכל חודש"
            if self.monthday > 28:
                label += " (בחודש קצר ביום האחרון)"
        elif self.weekday is not None:
            label = "כל יום " + WEEKDAYS[self.weekday]
        mode = (
            "עד לסימון ביצוע"
            if self.until_done
            else "אחרי ביצוע תיפתח המטלה הבאה. ביטול יעצור את הסדרה."
        )
        return (
            f"🔁 להפעיל תזכורת?\n{self.titles[0]}\n{label} ב־{self.clock:%H:%M}\n"
            f"מועד ראשון {due:%d.%m.%Y %H:%M}\n{mode}"
        )


def normalize_spoken_clock(text: str) -> str:
    """Convert Hebrew hours only when a period of day makes them explicit."""

    def replace(match: re.Match[str]) -> str:
        number, fraction, period = match.groups()
        names = (
            "אחת",
            "שתיים",
            "שלוש",
            "ארבע",
            "חמש",
            "שש",
            "שבע",
            "שמונה",
            "תשע",
            "עשר",
            "אחת עשרה",
            "שתים עשרה",
        )
        number = {"שתים": "שתיים", "שתיים עשרה": "שתים עשרה"}.get(number, number)
        if number in names:
            hour = names.index(number) + 1
        elif re.fullmatch(r"[1-9]|1[0-2]", number):
            hour = int(number)
        else:
            return match[0]
        if period in {"בצהריים", "אחר הצהריים", "בערב"}:
            hour = hour % 12 + 12
        elif period == "בלילה":
            hour = 0 if hour == 12 else hour + 12 if hour >= 6 else hour
        elif hour == 12:
            return match[0]
        minute = {" וחצי": 30, " ורבע": 15}.get(fraction or "", 0)
        return f"{hour:02}:{minute:02}"

    return re.sub(
        r"(?<!\S)(?:בשעה |ב[-־]? ?)?(אחת עשרה|שתיים עשרה|שתים עשרה|אחת|שתיים|שתים|"
        r"שלוש|ארבע|חמש|שש|שבע|שמונה|תשע|עשר|[1-9]|1[0-2])"
        r"( וחצי| ורבע)? (בבוקר|בצהריים|אחר הצהריים|בערב|בלילה)(?!\S)",
        replace,
        text,
    )


def parse_household(text: str, *, allow_missing_clock: bool = False) -> HouseholdPlan | None:
    raw = text.strip().strip(".! ")
    if not raw or len(raw) > 1600 or "?" in raw:
        return None
    shopping = re.fullmatch(
        r"(?:(?:רשימת )?קניות\s*[:\-]\s*|"
        r"(?:תוסיף|תוסיפי|הוסף|תכניס|תרשום)(?: לי)? ל(?:רשימת ה?)?קניות[ :]+|"
        r"נגמר(?:ו)? (?:לי |לנו )?)(.+)",
        raw,
        re.S,
    ) or re.fullmatch(r"(?:תוסיף|הוסף|תכניס|תרשום)(?: לי)? (.+) ל(?:רשימת ה?)?קניות", raw, re.S)
    home = re.fullmatch(r"(?:בית|מטלות לבית|משימות לבית)\s*[:\-]\s*(.+)", raw, re.S)
    if raw.startswith("נגמר") and re.search(
        r"\b(?:הזמן|לי הזמן|היום|המשחק|הסרט|השיעור|הכוח|השבוע|הכסף)\b", raw
    ):
        return None
    if found := shopping or home:
        body = found[1].strip()
        if re.search(
            r"\b(?:מחר|היום|מחרתיים|כל יום|בשעה|תזכיר|אל תוסיף|בלי|חוץ|"
            r"במקום)\b|\d:\d",
            body,
        ):
            return None
        pieces = (
            re.split(
                r"[,;\n]+|\s+ו(?=חלב\b|לחם\b|ביצים\b|מים\b|גבינה\b|קפה\b|"
                r"סוכר\b|אורז\b|פירות\b|ירקות\b|עגבניות\b|"
                r"מלפפונים\b|שמן\b|נייר\b|סבון\b)",
                body,
            )
            if shopping
            else re.split(r"[,;\n]+", body)
        )
        titles = []
        for piece in pieces:
            name = " ".join(piece.strip(" -•").split())
            if not name:
                continue
            if len(name) > 100 or name.startswith(("לא ", "אל ")):
                return None
            title = "לקנות " + name.removeprefix("לקנות ") if shopping else name
            if title not in titles:
                titles.append(title)
        if not 1 <= len(titles) <= 20:
            return None
        return HouseholdPlan(titles=titles, kind="shopping" if shopping else "home")

    # A concrete subject, cadence and an unambiguous clock time are all required.
    clean = normalize_spoken_clock(" ".join(raw.split()))
    clean = re.sub(r"^(?:תזכיר(?:י)? לי|תזכורת|הזכר לי) ", "", clean)
    until = re.search(r" עד ש(?:אסיים|אבצע|אעשה(?: את זה)?|זה יבוצע)$", clean)
    if until:
        clean = clean[: until.start()]
    cadence = r"(?:ב?כל יום(?: (?:ראשון|שני|שלישי|רביעי|חמישי|שישי|שבת))?|"
    cadence += r"ב?כל שבת|ב?כל \d{1,2} (?:ב|ל)חודש)"
    clock = r"(?:בשעה |ב[-־]? ?)?(?:[01]?\d|2[0-3]):[0-5]\d"
    match = re.fullmatch(rf"(?P<rule>{cadence}) (?P<clock>{clock}) (?P<title>.+)", clean)
    if not match:
        match = re.fullmatch(rf"(?P<title>.+?) (?P<rule>{cadence}) (?P<clock>{clock})", clean)
    if not match:
        match = re.fullmatch(rf"(?P<rule>{cadence}) (?P<title>.+?) (?P<clock>{clock})", clean)
    if not match and allow_missing_clock and re.match(r"^(?:תזכיר(?:י)? לי|תזכורת|הזכר לי) ", raw):
        match = re.fullmatch(rf"(?P<rule>{cadence}) (?P<title>ל.+)", clean)
        if not match:
            match = re.fullmatch(rf"(?P<title>ל.+?) (?P<rule>{cadence})", clean)
    if not match:
        return None
    title = match["title"]
    if "clock" not in match.groupdict() and re.search(
        r"\b(?:בבוקר|בצהריים|בערב|בלילה|בשעה)\b|\d", title
    ):
        return None
    if len(title) > 150 or re.search(
        r"\b(?:לא|בלי|זה|זאת|אותו|מחר|מהיום|עד|חוץ|אל|כל יום)\b|\d:\d", title
    ):
        return None
    day = match["rule"].split()[-1]
    monthly = re.search(r"\d+", match["rule"])
    if monthly and not 1 <= int(monthly[0]) <= 31:
        return None
    at = None
    if match.groupdict().get("clock"):
        at = datetime.strptime(re.sub(r"^[^\d]+", "", match["clock"]), "%H:%M").time()
    return HouseholdPlan(
        kind="routine",
        titles=[title],
        clock=at,
        weekday=WEEKDAYS.index(day) if day in WEEKDAYS else None,
        monthday=int(monthly[0]) if monthly else None,
        until_done=bool(until),
    )


async def add_occurrence(
    session: AsyncSession, approval: ApprovalRequest, title: str, key: str, due: datetime | None
) -> None:
    task = Task(
        id=uuid.uuid4(),
        title=title,
        source_event_id=approval.source_event_id,
        due_at=due,
        dedupe_key=key,
    )
    session.add(task)
    if due:
        await session.flush()
        session.add(
            Reminder(
                task_id=task.id, kind=ReminderKind.DUE, scheduled_for=due, dedupe_key=f"{key}:due"
            )
        )


async def resolve_household(
    session: AsyncSession,
    approval_id: uuid.UUID,
    chat_id: str,
    actor_id: str,
    accept: bool,
    now: datetime,
    zone: ZoneInfo,
) -> str | None:
    approval = await session.scalar(
        select(ApprovalRequest).where(ApprovalRequest.id == approval_id).with_for_update()
    )
    if (
        approval is None
        or approval.action_type != HOUSEHOLD_ACTION
        or approval.status != ApprovalStatus.PENDING
    ):
        return None
    data = approval.action_payload
    if data.get("chat") != chat_id or data.get("actor") != actor_id:
        return None
    if not approval.expires_at or approval.expires_at <= now:
        return None
    plan = HouseholdPlan.model_validate(data["plan"])
    approval.resolved_at = now
    approval.status = ApprovalStatus.EXECUTED if accept else ApprovalStatus.REJECTED
    added = 0
    reply = "לא הוספתי דבר."
    if accept:
        existing = set(
            await session.scalars(select(Task.title).where(Task.status == TaskStatus.PENDING))
        )
        due = plan.next_time(now, zone) if plan.clock else None
        if due and due.isoformat() != data["first_due"]:
            approval.status = ApprovalStatus.EXPIRED
            await session.commit()
            return "המועד הראשון עבר. שלח שוב כדי לבחור מועד חדש."
        for index, title in enumerate(plan.titles):
            if title in existing:
                continue
            key = f"{plan.kind}:{approval.id}:{index}"
            await add_occurrence(session, approval, title, key, due)
            added += 1
        reply = f"נוספו {added} פריטים." if added else "כבר ברשימה. לא הוספתי כפילויות."
        if due and added:
            reply = f"🔁 {plan.titles[0]} · {due.astimezone(zone):%d.%m.%Y %H:%M}"
        elif added:
            reply += "\n" + "\n".join(
                f"• {title}" for title in plan.titles if title not in existing
            )
            reply += "\nלצפייה כתוב ״קניות״." if plan.kind == "shopping" else "\nלצפייה כתוב ״בית״."
    session.add(
        AuditLog(
            actor="telegram_user",
            action=HOUSEHOLD_ACTION,
            approval_id=approval_id,
            result=approval.status.value,
            redacted_metadata={"added": added},
        )
    )
    await session.commit()
    return reply


async def routine_for(
    session: AsyncSession, task: Task
) -> tuple[ApprovalRequest, HouseholdPlan] | None:
    key = task.dedupe_key or ""
    if not key.startswith("routine:"):
        return None
    approval = await session.get(ApprovalRequest, uuid.UUID(key.split(":")[1]))
    if (
        approval is None
        or approval.action_type != HOUSEHOLD_ACTION
        or approval.status != ApprovalStatus.EXECUTED
    ):
        return None
    return approval, HouseholdPlan.model_validate(approval.action_payload["plan"])
