from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from bot_worker.db.models import (
    Base,
    EventCluster,
    EventClusterItem,
    LLMAnalysisRun,
    NewsEntity,
    NewsSource,
    NormalizedNewsItem,
    WatchlistEntity,
)
from bot_worker.services.events import refresh_story_regions
from bot_worker.services.retagging import retag_events
from bot_worker.watchlist import WatchlistEntry, resolve_entity_ticker, symbols_for_entities
from common.llm import CLASSIFY_PROMPT_VERSION
from common.regions import event_regions, story_region, summarize_story_regions

AT = datetime(2026, 12, 1, tzinfo=UTC)
WATCHLIST = [
    WatchlistEntry(symbol="GOLD", name="Gold", entity_type="commodity", aliases=["spot gold"]),
    WatchlistEntry(symbol="FPT", name="FPT Corporation", entity_type="equity", aliases=["FPT"]),
]


@pytest.mark.parametrize(
    ("label", "assets", "source", "expected"),
    [
        ("united_states", ["equity"], "global", "us"),
        ("United States", [], "vietnam", "us"),
        ("vietnam_japan", [], "global", "vietnam"),
        ("hong_kong", [], "global", "china"),
        ("india", [], "global", "asia"),
        ("nigeria", [], "us", "global"),
        ("united_states", ["crypto"], "global", "crypto"),
        ("united_states", ["equity", "crypto"], "global", "us"),
        ("united_states", ["equity", "crypto"], "crypto", "crypto"),
        ("united_states", ["equity"], "crypto", "us"),
        ("vietnam", ["crypto"], "vietnam", "vietnam"),
        ("", ["equity"], "us", None),
    ],
)
def test_story_region(label: str, assets: list[str], source: str, expected: str | None) -> None:
    result = {"region": label, "asset_classes": assets}
    assert story_region(result, source_region=source) == expected


def test_summarize_story_regions_ignores_strays_and_unknowns() -> None:
    assert summarize_story_regions(["us", "us", "us", "global"]) == ["us"]
    assert summarize_story_regions(["us", "us", "global"]) == ["global", "us"]
    assert summarize_story_regions(["us", None]) == ["us"]
    assert summarize_story_regions([None]) is None


def test_event_regions_falls_back_to_sources() -> None:
    assert event_regions(EventCluster(regions=["global"], story_regions=["us"])) == ["us"]
    assert event_regions(EventCluster(regions=["global"])) == ["global"]


@pytest.mark.parametrize(
    ("name", "llm_ticker", "expected"),
    [
        ("FPT", "WRONG", "FPT"),
        ("FPT Retail", "FRT", "FRT"),
        ("Tập đoàn FPT", None, "FPT"),
        ("Barrick Gold", "B", "B"),
        ("World Gold Council", None, None),
        ("Spot Gold", None, "GOLD"),
    ],
)
def test_resolve_entity_ticker(name: str, llm_ticker: str | None, expected: str | None) -> None:
    assert resolve_entity_ticker(name, llm_ticker, WATCHLIST) == expected


def test_commodity_names_must_match_exactly() -> None:
    assert symbols_for_entities(["SPDR Gold Trust"], WATCHLIST) == []
    assert symbols_for_entities(["gold"], WATCHLIST) == ["GOLD"]


def _article(news_id: str, result: dict[str, object] | None) -> list[object]:
    rows: list[object] = [
        NormalizedNewsItem(
            id=news_id,
            source_id="src",
            title=news_id,
            url=f"https://example.com/{news_id}",
            source_name="Wire",
            source_type="rss",
            source_score=80,
            region="global",
            title_hash=news_id,
            normalized_text_hash=news_id,
            updated_at=AT,
        ),
        EventClusterItem(event_cluster_id="evt", news_item_id=news_id),
    ]
    if result is not None:
        rows.append(
            LLMAnalysisRun(
                target_type="news_item",
                target_id=news_id,
                provider="p",
                model="m",
                prompt_version=CLASSIFY_PROMPT_VERSION,
                prompt_hash="h",
                status="succeeded",
                result={"confidence": 90, "asset_classes": ["equity"], **result},
            )
        )
    return rows


@pytest.fixture
async def factory():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    trust = {"name": "SPDR Gold Trust", "ticker": "GLD", "is_primary": True}
    async with factory() as session:
        session.add_all(
            [
                NewsSource(id="src", name="Wire", category="c", region="global", url="u"),
                WatchlistEntity(
                    symbol="GOLD",
                    name="Gold",
                    entity_type="commodity",
                    region="global",
                    asset_class="commodity",
                ),
                EventCluster(
                    id="evt",
                    canonical_headline="Gold fund",
                    regions=["global"],
                    affected_tickers=["GOLD", "KEEP"],
                    final_score=77,
                    updated_at=AT,
                ),
                *_article("tagged", {"region": "united_states", "entities": [trust]}),
                *_article("unclassified", None),
                NewsEntity(
                    news_item_id="tagged",
                    entity_type="ticker",
                    raw_text="SPDR Gold Trust",
                    normalized_name="SPDR Gold Trust",
                    ticker="GOLD",
                    is_primary=True,
                ),
            ]
        )
        await session.commit()
    yield factory
    await engine.dispose()


async def _state(factory):
    async with factory() as session:
        event = await session.get(EventCluster, "evt")
        item = await session.get(NormalizedNewsItem, "tagged")
        tickers = list(await session.scalars(select(NewsEntity.ticker)))
    return event, item, tickers


async def test_retag_dry_run_reports_without_changing(factory) -> None:
    stats = await retag_events(factory)
    event, item, tickers = await _state(factory)
    summary = stats.summary(dry_run=True)
    assert summary["events_with_new_story_regions"] == 1
    assert summary["top_ticker_changes"] == [
        {"entity": "SPDR Gold Trust", "from": "GOLD", "to": "GLD", "count": 1}
    ]
    assert (event.story_regions, event.affected_tickers) == (None, ["GOLD", "KEEP"])
    assert (item.story_region, tickers) == (None, ["GOLD"])


async def test_retag_applies_once_and_keeps_scores_and_timestamps(factory) -> None:
    await retag_events(factory, dry_run=False)
    event, item, tickers = await _state(factory)
    assert event.story_regions == ["us"]
    assert event.affected_tickers == ["GLD", "KEEP"]
    assert event.regions == ["global"]
    assert event.final_score == 77
    assert event.updated_at.replace(tzinfo=UTC) == AT
    assert (item.story_region, tickers) == ("us", ["GLD"])

    again = await retag_events(factory, dry_run=False)
    assert again.events_with_new_story_regions == 0
    assert again.events_with_new_tickers == 0
    assert again.articles_with_new_entities == 0


async def test_retag_keeps_a_ticker_another_article_supports(factory) -> None:
    async with factory() as session:
        session.add(
            NewsEntity(
                news_item_id="unclassified",
                entity_type="ticker",
                raw_text="GOLD",
                normalized_name="GOLD",
                ticker="GOLD",
                is_primary=True,
            )
        )
        await session.commit()
    await retag_events(factory, dry_run=False)
    event, _, _ = await _state(factory)
    assert event.affected_tickers == ["GLD", "GOLD", "KEEP"]


async def test_refresh_story_regions_uses_current_articles(factory) -> None:
    async with factory() as session:
        item = await session.get(NormalizedNewsItem, "tagged")
        item.story_region = "asia"
        await refresh_story_regions(session, ["evt"])
        await session.commit()
    event, _, _ = await _state(factory)
    assert event.story_regions == ["asia"]


def test_story_region_migration_declares_columns() -> None:
    migration = Path("alembic/versions/0018_story_regions.py").read_text(encoding="utf-8")
    assert "story_region" in migration
    assert 'down_revision: str | None = "0017_news_entity_is_primary"' in migration
