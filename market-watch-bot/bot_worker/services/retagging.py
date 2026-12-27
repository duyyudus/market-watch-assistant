"""Re-derive story regions and tickers for stored events from cached LLM classifications."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from bot_worker.db.models import (
    EventCluster,
    EventClusterItem,
    LLMAnalysisRun,
    NewsEntity,
    NormalizedNewsItem,
)
from bot_worker.services.llm import _classification_entities
from bot_worker.services.watchlists import watchlist_entries
from bot_worker.watchlist import WatchlistEntry
from common.llm import CLASSIFY_PROMPT_VERSION
from common.regions import story_region, summarize_story_regions

BATCH_SIZE = 500


@dataclass
class RetagStats:
    events_scanned: int = 0
    events_with_new_story_regions: int = 0
    events_with_new_tickers: int = 0
    articles_with_new_entities: int = 0
    regions_before: Counter[str] = field(default_factory=Counter)
    regions_after: Counter[str] = field(default_factory=Counter)
    ticker_changes: Counter[tuple[str, str | None, str | None]] = field(default_factory=Counter)

    def summary(self, *, dry_run: bool, top_changes: int = 30) -> dict[str, Any]:
        return {
            "mode": "dry_run" if dry_run else "applied",
            "events_scanned": self.events_scanned,
            "events_with_new_story_regions": self.events_with_new_story_regions,
            "events_with_new_tickers": self.events_with_new_tickers,
            "articles_with_new_entities": self.articles_with_new_entities,
            "event_regions_before": dict(self.regions_before.most_common()),
            "event_regions_after": dict(self.regions_after.most_common()),
            "top_ticker_changes": [
                {"entity": name, "from": old, "to": new, "count": count}
                for (name, old, new), count in self.ticker_changes.most_common(top_changes)
            ],
        }


async def retag_events(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    since: datetime | None = None,
    dry_run: bool = True,
    progress: Callable[[str, int, int], None] | None = None,
) -> RetagStats:
    """Fix stored regions and tickers without new LLM calls. Scores are left alone.

    Each batch commits on its own, so locks stay short and an interrupted run can simply
    be started again.
    """
    async with session_factory() as session:
        watch_entries = await watchlist_entries(session)
        stmt = select(EventCluster.id).order_by(EventCluster.last_updated_at.desc())
        if since is not None:
            stmt = stmt.where(EventCluster.last_updated_at >= since)
        cluster_ids = list(await session.scalars(stmt))
    stats = RetagStats()
    for start in range(0, len(cluster_ids), BATCH_SIZE):
        batch = cluster_ids[start : start + BATCH_SIZE]
        async with session_factory() as session, session.begin():
            await _retag_batch(session, batch, watch_entries, stats, dry_run=dry_run)
        if progress is not None:
            progress("retagging", start + len(batch), len(cluster_ids))
    return stats


async def _retag_batch(
    session: AsyncSession,
    cluster_ids: list[str],
    watch_entries: list[WatchlistEntry],
    stats: RetagStats,
    *,
    dry_run: bool,
) -> None:
    clusters = (
        await session.execute(
            select(
                EventCluster.id,
                EventCluster.regions,
                EventCluster.story_regions,
                EventCluster.affected_tickers,
                EventCluster.updated_at,
            ).where(EventCluster.id.in_(cluster_ids))
        )
    ).all()
    members: dict[str, list[str]] = {}
    for cluster_id, item_id in await session.execute(
        select(EventClusterItem.event_cluster_id, EventClusterItem.news_item_id).where(
            EventClusterItem.event_cluster_id.in_(cluster_ids)
        )
    ):
        members.setdefault(cluster_id, []).append(item_id)
    item_ids = {item_id for ids in members.values() for item_id in ids}
    results = {
        item_id: result
        for item_id, result in await session.execute(
            select(LLMAnalysisRun.target_id, LLMAnalysisRun.result)
            .where(
                LLMAnalysisRun.target_type == "news_item",
                LLMAnalysisRun.status == "succeeded",
                LLMAnalysisRun.prompt_version == CLASSIFY_PROMPT_VERSION,
                LLMAnalysisRun.target_id.in_(item_ids),
            )
            .order_by(LLMAnalysisRun.created_at)
        )
        if result
    }
    stored: dict[str, list[tuple[str, str | None, bool]]] = {}
    for item_id, name, ticker, is_primary in await session.execute(
        select(
            NewsEntity.news_item_id, NewsEntity.raw_text, NewsEntity.ticker, NewsEntity.is_primary
        ).where(NewsEntity.news_item_id.in_(item_ids))
    ):
        stored.setdefault(item_id, []).append((name, ticker, is_primary))

    regions: dict[str, str | None] = {}
    # item id -> primary tickers (before, after)
    tickers: dict[str, tuple[set[str], set[str]]] = {}
    item_updates: list[dict[str, Any]] = []
    new_entities: dict[str, list[NewsEntity]] = {}
    for item_id, source_region, current_region, updated_at in await session.execute(
        select(
            NormalizedNewsItem.id,
            NormalizedNewsItem.region,
            NormalizedNewsItem.story_region,
            NormalizedNewsItem.updated_at,
        ).where(NormalizedNewsItem.id.in_(item_ids))
    ):
        result = results.get(item_id)
        if result is None:
            regions[item_id] = current_region
            continue
        region = story_region(result, source_region=source_region)
        regions[item_id] = region
        if region != current_region:
            item_updates.append(
                {"id": item_id, "story_region": region, "updated_at": updated_at}
            )
        entities = _classification_entities(
            item_id=item_id, result=result, watch_entries=watch_entries
        )
        before = set(stored.get(item_id, []))
        after = {(entity.raw_text, entity.ticker, entity.is_primary) for entity in entities}
        if before == after:
            continue
        new_entities[item_id] = entities
        tickers[item_id] = (_primary_tickers(before), _primary_tickers(after))
        old_ticker = {name: ticker for name, ticker, _ in before}
        for entity in entities:
            old = old_ticker.get(entity.raw_text)
            if entity.raw_text in old_ticker and old != entity.ticker:
                stats.ticker_changes[(entity.raw_text, old, entity.ticker)] += 1

    cluster_updates: list[dict[str, Any]] = []
    for cluster_id, source_regions, current_regions, current_tickers, updated_at in clusters:
        ids = members.get(cluster_id, [])
        story_regions = summarize_story_regions(regions.get(item_id) for item_id in ids)
        # Keep the current value when no article is left to judge by.
        story_regions = story_regions or current_regions
        before = {t for item_id in ids for t in tickers.get(item_id, (set(), set()))[0]}
        after = {t for item_id in ids for t in tickers.get(item_id, (set(), set()))[1]}
        unchanged = {
            ticker
            for item_id in ids
            if item_id not in tickers
            for ticker in _primary_tickers(stored.get(item_id, []))
        }
        # Apply only the difference, so tickers from other sources survive.
        new_tickers = sorted(
            (set(current_tickers or []) - (before - after - unchanged)) | (after - before)
        )
        tickers_changed = new_tickers != sorted(current_tickers or [])
        regions_changed = story_regions != current_regions
        stats.events_scanned += 1
        stats.events_with_new_story_regions += regions_changed
        stats.events_with_new_tickers += tickers_changed
        stats.regions_before.update(current_regions or source_regions or [])
        stats.regions_after.update(story_regions or source_regions or [])
        if tickers_changed or regions_changed:
            cluster_updates.append(
                {
                    "id": cluster_id,
                    "story_regions": story_regions,
                    "affected_tickers": new_tickers,
                    "updated_at": updated_at,
                }
            )
    stats.articles_with_new_entities += len(new_entities)
    if dry_run:
        return
    # updated_at is passed through so a retag does not look like fresh activity.
    if item_updates:
        await session.execute(update(NormalizedNewsItem), item_updates)
    if new_entities:
        await session.execute(
            delete(NewsEntity).where(NewsEntity.news_item_id.in_(new_entities))
        )
        session.add_all(entity for entities in new_entities.values() for entity in entities)
    if cluster_updates:
        await session.execute(update(EventCluster), cluster_updates)


def _primary_tickers(rows: Any) -> set[str]:
    return {ticker for _name, ticker, is_primary in rows if is_primary and ticker}
