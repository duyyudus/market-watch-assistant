"""Read-only queries behind the MCP tools."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from api_server.app.schemas.intelligence import (
    ArticleBrief,
    ArticleDetail,
    ArticleExcerpt,
    EventBrief,
    EventDetail,
    EventList,
    EventSegment,
    EventSort,
    InvestigationBrief,
    MarketMoveBrief,
    MarketMoveList,
    SearchResult,
    SearchResults,
    Watchlist,
    WatchlistItem,
)
from api_server.app.services.events import (
    get_event_detail,
    json_list_contains,
    report_range_subquery,
    segment_filter,
)
from api_server.app.services.query import count_for
from api_server.app.services.watchlist import list_watchlist, list_watchlist_spotlight
from common.config import Settings
from common.db.models import (
    EventCluster,
    EventClusterItem,
    MarketMove,
    NormalizedNewsItem,
    utcnow,
)
from common.discussion import max_window_days, retrieve_stories
from common.embeddings import EmbeddingConfig
from common.llm import normalize_text
from common.regions import event_regions

HIDDEN_EVENT_STATUSES = ("merged", "false_signal")
ARTICLES_PER_RESULT = 2
EXCERPT_CHARS = 700
EVENT_ARTICLE_LIMIT = 30


def _event_brief(event: EventCluster, last_activity_at: datetime | None = None) -> EventBrief:
    return EventBrief(
        event_id=event.id,
        headline=event.canonical_headline,
        summary=event.summary,
        status=event.status,
        score=event.final_score,
        market_impact_score=event.market_impact_score,
        confirmation_score=event.confirmation_score,
        regions=event_regions(event),
        asset_classes=event.asset_classes,
        tickers=event.affected_tickers,
        entities=event.affected_entities,
        source_count=event.source_count,
        first_seen_at=event.first_seen_at,
        last_activity_at=last_activity_at or event.last_updated_at,
    )


def _article_fields(item: NormalizedNewsItem) -> dict[str, object]:
    return {
        "news_id": item.id,
        "title": item.title,
        "source": item.source_name,
        "url": item.canonical_url or item.url,
        "published_at": item.published_at or item.fetched_at,
    }


def _move_brief(move: MarketMove) -> MarketMoveBrief:
    return MarketMoveBrief(
        symbol=move.asset_symbol,
        asset_class=move.asset_class,
        exchange=move.exchange,
        observed_at=move.timestamp,
        window=move.window,
        price_change_pct=move.price_change_pct,
        volume_change_pct=move.volume_change_pct,
        z_score=move.z_score,
    )


async def search_news(
    session: AsyncSession,
    *,
    settings: Settings,
    query: str,
    since: datetime,
    until: datetime | None,
    limit: int,
) -> SearchResults:
    oldest = utcnow() - timedelta(days=max_window_days(settings))
    cutoff = max(since, oldest)
    stories = await retrieve_stories(
        session,
        query=query,
        config=EmbeddingConfig.from_settings(settings),
        cutoff=cutoff,
        until=until,
        story_limit=limit,
        articles_per_story=ARTICLES_PER_RESULT,
    )
    return SearchResults(
        results=[
            SearchResult(
                event=_event_brief(story.event) if story.event else None,
                outlets_in_period=story.outlet_count,
                articles=[
                    ArticleExcerpt(
                        **_article_fields(item),
                        excerpt=normalize_text(item.raw_content or item.snippet or "")[
                            :EXCERPT_CHARS
                        ],
                    )
                    for item in story.articles
                ],
            )
            for story in stories
        ],
        since=cutoff,
        until=until,
        since_was_capped=since < oldest,
    )


async def list_events(
    session: AsyncSession,
    *,
    since: datetime,
    until: datetime | None,
    segment: EventSegment | None,
    ticker: str | None,
    min_score: int,
    sort: EventSort,
    limit: int,
) -> EventList:
    reports = report_range_subquery()
    # Archived events have no articles left, so fall back to the event's own timestamp.
    active_at = func.coalesce(reports.c.report_end_at, EventCluster.last_updated_at)
    stmt = (
        select(EventCluster, active_at)
        .outerjoin(reports, reports.c.event_cluster_id == EventCluster.id)
        .where(
            active_at >= since,
            EventCluster.final_score >= min_score,
            EventCluster.status.not_in(HIDDEN_EVENT_STATUSES),
        )
    )
    if until is not None:
        stmt = stmt.where(active_at < until)
    if ticker:
        stmt = stmt.where(
            json_list_contains(session, EventCluster.affected_tickers, ticker.strip().upper())
        )
    if segment and (predicate := segment_filter(segment)) is not None:
        stmt = stmt.where(predicate)
    total = await count_for(session, stmt)
    order = (
        (EventCluster.final_score.desc(), active_at.desc())
        if sort == "score"
        else (active_at.desc(), EventCluster.final_score.desc())
    )
    rows = (await session.execute(stmt.order_by(*order, EventCluster.id).limit(limit))).all()
    return EventList(
        events=[_event_brief(event, last_activity) for event, last_activity in rows],
        total_matching=total,
        since=since,
        until=until,
    )


async def get_event(session: AsyncSession, event_id: str) -> EventDetail | None:
    event = await session.get(EventCluster, event_id)
    if event is None:
        return None
    detail = await get_event_detail(session, event)
    timeline = sorted(
        detail["timeline"],
        key=lambda item: item["published_at"] or item["fetched_at"],
        reverse=True,
    )
    investigation = detail["latest_investigation"]
    result = (investigation or {}).get("result")
    return EventDetail(
        **_event_brief(event, detail["report_end_at"]).model_dump(),
        articles=[
            ArticleBrief(
                news_id=item["news_item_id"],
                title=item["title"],
                source=item["source_name"],
                url=item["url"],
                published_at=item["published_at"] or item["fetched_at"],
            )
            for item in timeline[:EVENT_ARTICLE_LIMIT]
        ],
        total_articles=len(timeline),
        articles_expired=not timeline and event.source_count > 0 and event.status != "merged",
        market_moves=[
            MarketMoveBrief(
                symbol=move["asset_symbol"],
                observed_at=move["timestamp"],
                **{
                    key: move[key]
                    for key in (
                        "asset_class",
                        "exchange",
                        "window",
                        "price_change_pct",
                        "volume_change_pct",
                        "z_score",
                    )
                },
            )
            for move in detail["market_moves"]
        ],
        investigation=(
            InvestigationBrief(
                summary=result["summary"],
                confidence=result.get("confidence"),
                official_confirmation=result.get("official_confirmation"),
                risk_flags=result.get("risk_flags") or [],
                caveats=result.get("caveats") or [],
                investigated_at=investigation["created_at"],
            )
            if result and result.get("summary")
            else None
        ),
    )


async def get_article(
    session: AsyncSession, news_id: str, *, offset: int, max_chars: int
) -> ArticleDetail | None:
    item = await session.get(NormalizedNewsItem, news_id)
    if item is None:
        return None
    event_ids = await session.scalars(
        select(EventClusterItem.event_cluster_id).where(EventClusterItem.news_item_id == news_id)
    )
    text = (item.raw_content or "").strip() or (item.snippet or "").strip()
    end = offset + max_chars
    return ArticleDetail(
        **_article_fields(item),
        language=item.language,
        region=item.story_region or item.region,
        is_paywalled=item.is_paywalled,
        full_text_available=item.full_text_available,
        event_ids=list(event_ids),
        text=text[offset:end],
        total_chars=len(text),
        next_offset=end if end < len(text) else None,
    )


async def get_market_moves(
    session: AsyncSession,
    *,
    symbol: str | None,
    window: str | None,
    since: datetime,
    history: bool,
    limit: int,
) -> MarketMoveList:
    filters = [MarketMove.timestamp >= since]
    if symbol:
        filters.append(MarketMove.asset_symbol == symbol.strip().upper())
    if window:
        filters.append(MarketMove.window == window)
    stmt = select(MarketMove).where(*filters)
    if history:
        order = (MarketMove.timestamp.desc(), MarketMove.id)
    else:
        ranked = (
            select(
                MarketMove.id.label("id"),
                func.row_number()
                .over(
                    partition_by=(
                        MarketMove.asset_symbol,
                        MarketMove.window,
                        MarketMove.exchange,
                    ),
                    order_by=(MarketMove.timestamp.desc(), MarketMove.created_at.desc()),
                )
                .label("snapshot_rank"),
            )
            .where(*filters)
            .subquery()
        )
        stmt = stmt.join(ranked, ranked.c.id == MarketMove.id).where(ranked.c.snapshot_rank == 1)
        order = (func.abs(MarketMove.price_change_pct).desc(), MarketMove.id)
    total = await count_for(session, stmt)
    rows = await session.scalars(stmt.order_by(*order).limit(limit))
    return MarketMoveList(
        moves=[_move_brief(move) for move in rows], total_matching=total, since=since
    )


async def get_watchlist(
    session: AsyncSession, *, include_events: bool, since_hours: int, events_per_item: int
) -> Watchlist:
    entries = [entry for entry in await list_watchlist(session) if entry.enabled]
    events_by_entry: dict[str, list[EventBrief]] = {}
    if include_events:
        for match in await list_watchlist_spotlight(
            session, per_asset_limit=events_per_item, since_hours=since_hours, all_tiers=True
        ):
            events_by_entry[match["entry"].id] = [
                EventBrief(
                    event_id=event["id"],
                    headline=event["canonical_headline"],
                    score=event["final_score"],
                    tickers=event["affected_tickers"],
                    entities=event["affected_entities"],
                    last_activity_at=event["report_end_at"] or event["last_updated_at"],
                    **{
                        key: event[key]
                        for key in (
                            "summary",
                            "status",
                            "market_impact_score",
                            "confirmation_score",
                            "regions",
                            "asset_classes",
                            "source_count",
                            "first_seen_at",
                        )
                    },
                )
                for event in match["events"]
            ]
    return Watchlist(
        items=[
            WatchlistItem(
                symbol=entry.symbol,
                name=entry.name,
                entity_type=entry.entity_type,
                tier=entry.tier,
                region=entry.region,
                asset_class=entry.asset_class,
                events=events_by_entry.get(entry.id, []) if include_events else None,
            )
            for entry in entries
        ]
    )
