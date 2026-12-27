from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated
from zoneinfo import ZoneInfo

import typer

from bot_worker.cli.apps import digest_app
from bot_worker.cli.common import _run, _settings, _with_session
from bot_worker.digest import digest_window_for_date
from bot_worker.services import (
    digest_display_headline,
    digest_preview,
    event_report_time_range,
    format_report_time_range,
)
from common.regions import event_regions


@digest_app.command("preview")
def digest_preview_command(limit: Annotated[int, typer.Option("--limit")] = 20) -> None:
    """Preview event clusters compiled for the current digest window."""
    async def action(session):
        rows = await digest_preview(session, limit=limit)
        if not rows:
            typer.echo("No digest events")
        for event in rows:
            section = (event_regions(event) or ["global"])[0]
            report_time = format_report_time_range(await event_report_time_range(session, event.id))
            time_part = f" | {report_time}" if report_time else ""
            typer.echo(f"[{section}] {event.final_score}{time_part} {event.canonical_headline}")

    _run(_with_session(action))
@digest_app.command("build")
def digest_build(
    date_value: Annotated[str | None, typer.Option("--date")] = None,
    since_value: Annotated[str | None, typer.Option("--since")] = None,
    until_value: Annotated[str | None, typer.Option("--until")] = None,
    limit: Annotated[int, typer.Option("--limit")] = 50,
) -> None:
    """Build and format digest for a specific day or date range."""
    settings = _settings()
    if date_value:
        since, until = digest_window_for_date(date_value, ZoneInfo(settings.bot.timezone))
    else:
        since = datetime.fromisoformat(since_value).astimezone(UTC) if since_value else None
        until = datetime.fromisoformat(until_value).astimezone(UTC) if until_value else None

    async def action(session):
        rows = await digest_preview(session, limit=limit, since=since, until=until)
        if not rows:
            typer.echo("No digest events")
        for event in rows:
            section = (event_regions(event) or ["global"])[0]
            headline = await digest_display_headline(session, event, since=since, until=until)
            report_time = format_report_time_range(await event_report_time_range(session, event.id))
            time_part = f" | {report_time}" if report_time else ""
            typer.echo(f"[{section}] {event.final_score} {event.status}{time_part} {headline}")

    _run(_with_session(action))
@digest_app.command("history")
def digest_history() -> None:
    """Browse historical digest runs (MVP placeholder)."""
    typer.echo("digest history is represented by event and alert history in MVP")
