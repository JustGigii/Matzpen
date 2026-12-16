"""Run from the deployed application directory. Only aggregate counts leave the database."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import func, select, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import create_async_engine

from personal_agent.core.config import get_settings
from personal_agent.domain.database import Base
from personal_agent.domain.enums import ApprovalStatus, CommitmentStatus, ReminderStatus, TaskStatus
from personal_agent.domain.models import ApprovalRequest, Commitment, Reminder, Task


def checked_url(database_url: str) -> URL:
    url = make_url(database_url)
    backend = url.get_backend_name()
    if backend == "sqlite":
        path = Path(url.database or "")
        if not path.is_file():
            raise SystemExit("No existing SQLite database. Verify the application directory.")
        url = url.set(database=path.resolve().as_uri(), query={"mode": "ro", "uri": "true"})
    elif backend != "oracle":
        raise SystemExit("Only SQLite and Oracle are supported.")

    return url


async def main() -> None:
    settings = get_settings()
    url = checked_url(settings.database_url)
    backend = url.get_backend_name()
    engine = create_async_engine(url, connect_args=settings.database_connect_args())
    now = datetime.now(UTC)
    report: dict[str, object] = {}
    try:
        async with engine.connect() as conn:
            await conn.execute(
                text("PRAGMA query_only=ON" if backend == "sqlite" else "SET TRANSACTION READ ONLY")
            )
            for table in Base.metadata.sorted_tables:
                status = table.c.get("status")
                if status is None:
                    status = table.c.get("processing_status")
                if status is None:
                    report[table.name] = await conn.scalar(select(func.count()).select_from(table))
                else:
                    counts = await conn.execute(select(status, func.count()).group_by(status))
                    report[table.name] = {str(key): number for key, number in counts}
            overdue = now - timedelta(days=30)
            for label, model, condition in [
                (
                    "tasks_over_30d_late",
                    Task,
                    (Task.status == TaskStatus.PENDING) & (Task.due_at < overdue),
                ),
                (
                    "commitments_over_30d_late",
                    Commitment,
                    Commitment.status.not_in([CommitmentStatus.DONE, CommitmentStatus.CANCELLED])
                    & (Commitment.due_at < overdue),
                ),
                (
                    "expired_pending",
                    ApprovalRequest,
                    (ApprovalRequest.status == ApprovalStatus.PENDING)
                    & (ApprovalRequest.expires_at < now),
                ),
                (
                    "reminders_over_1h_late",
                    Reminder,
                    (Reminder.status == ReminderStatus.PENDING)
                    & (Reminder.scheduled_for < now - timedelta(hours=1)),
                ),
            ]:
                report[label] = await conn.scalar(
                    select(func.count()).select_from(model).where(condition)
                )
            await conn.rollback()
    finally:
        await engine.dispose()
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as error:
        raise SystemExit(f"Read-only inspection failed ({type(error).__name__}).") from None
