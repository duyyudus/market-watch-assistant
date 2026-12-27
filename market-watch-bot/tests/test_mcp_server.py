from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api_server.app.db import Base
from api_server.app.main import create_app
from api_server.app.mcp_server import RateLimiter
from common.config import Settings
from common.db.models import (
    AgentInvestigation,
    EventCluster,
    EventClusterItem,
    MarketMove,
    NewsItemEmbedding,
    NewsSource,
    NormalizedNewsItem,
    WatchlistEntity,
)
from common.embeddings import EmbeddingConfig, embedding_provider

NOW = datetime.now(UTC)
TOOLS = {
    "search_market_news",
    "list_events",
    "get_event",
    "get_article",
    "get_market_moves",
    "get_watchlist",
}


def _settings(**overrides) -> Settings:
    return Settings.model_validate(
        {
            "database_url": "sqlite+aiosqlite:///:memory:",
            "api_auth_token": "write-token",
            "mcp_auth_token": "mcp-token",
            "embeddings": {"provider": "local", "model": "local-test"},
            "logging": {"log_dir": None},
            **overrides,
        }
    )


def _event(event_id: str, *, score: int, hours_ago: float, **fields) -> EventCluster:
    at = NOW - timedelta(hours=hours_ago)
    return EventCluster(
        id=event_id,
        canonical_headline=f"Headline {event_id}",
        final_score=score,
        first_seen_at=at,
        last_updated_at=at,
        **{"regions": ["us"], "asset_classes": ["us_equity"], **fields},
    )


async def _rows(settings: Settings) -> list[object]:
    config = EmbeddingConfig.from_settings(settings)
    [vector] = await embedding_provider(config).embed(["Nvidia export rules"])
    return [
        NewsSource(
            id="src",
            name="Wire",
            category="us_equity",
            region="us",
            url="https://wire.example/rss",
        ),
        NormalizedNewsItem(
            id="news",
            source_id="src",
            title="Nvidia faces new export rules",
            raw_content="0123456789" * 30,
            url="https://wire.example/nvda",
            source_name="Wire",
            source_type="rss",
            source_score=80,
            region="us",
            published_at=NOW - timedelta(hours=2),
            title_hash="t",
            normalized_text_hash="n",
            full_text_last_error="secret-error",
        ),
        NewsItemEmbedding(
            news_item_id="news",
            provider=config.provider,
            embedding_model=config.model,
            embedding_version=config.version,
            dimensions=config.dimensions,
            embedding_text_hash="h",
            vector=vector,
        ),
        _event("evt_nvda", score=70, hours_ago=3, affected_tickers=["NVDA"]),
        _event("evt_top", score=90, hours_ago=5),
        _event("evt_old", score=99, hours_ago=24 * 200),
        _event("evt_merged", score=95, hours_ago=1, status="merged"),
        EventClusterItem(
            event_cluster_id="evt_nvda", news_item_id="news", decision_metadata={"x": "secret-meta"}
        ),
        AgentInvestigation(
            id="inv",
            target_type="event_cluster",
            target_id="evt_nvda",
            trigger_reason="high_score",
            status="succeeded",
            result={"summary": "Rules confirmed", "confidence": 80, "suggested_score_modifier": 5},
        ),
        *(
            MarketMove(
                id=f"move_{symbol}_{hours}",
                asset_symbol=symbol,
                asset_class="us_equity",
                timestamp=NOW - timedelta(hours=hours),
                window="1d",
                price_change_pct=change,
            )
            for symbol, hours, change in [("NVDA", 1, -6.0), ("NVDA", 4, -2.0), ("AAPL", 1, 1.0)]
        ),
        MarketMove(
            id="move_weekly",
            asset_symbol="AAPL",
            asset_class="us_equity",
            timestamp=NOW - timedelta(hours=1),
            window="1w",
            price_change_pct=-9.0,
        ),
        WatchlistEntity(
            id="w1", symbol="NVDA", name="Nvidia", entity_type="equity", tier="C",
            region="us", asset_class="us_equity",
        ),
        WatchlistEntity(
            id="w2", symbol="OFF", name="Disabled", entity_type="equity", enabled=False,
            region="us", asset_class="us_equity",
        ),
    ]


@asynccontextmanager
async def _running_app(settings: Settings):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add_all(await _rows(settings))
        await session.commit()
    app = create_app(settings)
    app.state.session_factory = factory
    async with app.router.lifespan_context(app):
        yield app
    await engine.dispose()


def _http(app, token: str | None = "mcp-token") -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app),
        base_url="https://market.example",
        headers={"Authorization": f"Bearer {token}"} if token else {},
    )


@asynccontextmanager
async def _mcp(settings: Settings | None = None):
    async with (
        _running_app(settings or _settings()) as app,
        _http(app) as http,
        Client(streamable_http_client("https://market.example/mcp", http_client=http)) as client,
    ):
        yield client


async def _call(client: Client, name: str, **arguments):
    result = await client.call_tool(name, arguments)
    assert not result.is_error, result.content
    return result.structured_content


async def _error(client: Client, name: str, **arguments) -> str:
    result = await client.call_tool(name, arguments)
    assert result.is_error
    return result.content[0].text


async def test_exposes_only_read_only_tools() -> None:
    async with _mcp() as client:
        tools = (await client.list_tools()).tools
    assert {tool.name for tool in tools} == TOOLS
    assert all(tool.annotations.read_only_hint for tool in tools)


async def test_list_events_ranks_and_filters() -> None:
    async with _mcp() as client:
        default = await _call(client, "list_events")
        recent = await _call(client, "list_events", sort="recent")
        by_ticker = await _call(client, "list_events", ticker="nvda")
        archive = await _call(
            client, "list_events", since=(NOW - timedelta(days=300)).isoformat(), limit=1
        )
        reversed_period = await _error(
            client, "list_events", since="2026-02-01T00:00:00Z", until="2026-01-01T00:00:00Z"
        )
    assert [event["event_id"] for event in default["events"]] == ["evt_top", "evt_nvda"]
    assert [event["event_id"] for event in recent["events"]] == ["evt_nvda", "evt_top"]
    assert [event["event_id"] for event in by_ticker["events"]] == ["evt_nvda"]
    # An event whose articles have expired is still reachable by its own timestamp.
    assert archive["events"][0]["event_id"] == "evt_old"
    assert archive["total_matching"] == 3
    assert "until must be later" in reversed_period


async def test_get_event_omits_operational_data() -> None:
    async with _mcp() as client:
        event = await _call(client, "get_event", event_id="evt_nvda")
        missing = await _error(client, "get_event", event_id="nope")
    assert [article["news_id"] for article in event["articles"]] == ["news"]
    assert event["investigation"]["summary"] == "Rules confirmed"
    assert event["market_moves"][0]["price_change_pct"] == -6.0
    assert "secret" not in str(event)
    assert "suggested_score_modifier" not in str(event)
    assert "Event not found" in missing


async def test_get_article_pages_through_text() -> None:
    async with _mcp() as client:
        first = await _call(client, "get_article", news_id="news", max_chars=200)
        rest = await _call(client, "get_article", news_id="news", offset=first["next_offset"])
    assert first["text"] + rest["text"] == "0123456789" * 30
    assert rest["next_offset"] is None
    assert first["event_ids"] == ["evt_nvda"]
    assert "secret" not in str(first)


async def test_get_market_moves_returns_latest_unless_history() -> None:
    async with _mcp() as client:
        latest = await _call(client, "get_market_moves")
        history = await _call(client, "get_market_moves", symbol="nvda", history=True)
        weekly = await _call(client, "get_market_moves", window="1w")
        mixed = await _call(client, "get_market_moves", window=None)
    assert [(m["symbol"], m["price_change_pct"]) for m in latest["moves"]] == [
        ("NVDA", -6.0),
        ("AAPL", 1.0),
    ]
    assert [move["price_change_pct"] for move in history["moves"]] == [-6.0, -2.0]
    assert [move["price_change_pct"] for move in weekly["moves"]] == [-9.0]
    assert mixed["total_matching"] == 3


async def test_get_watchlist_includes_low_tiers_and_events_on_request() -> None:
    async with _mcp() as client:
        plain = await _call(client, "get_watchlist")
        with_events = await _call(client, "get_watchlist", include_events=True)
    assert [item["symbol"] for item in plain["items"]] == ["NVDA"]
    assert plain["items"][0]["events"] is None
    assert with_events["items"][0]["events"][0]["event_id"] == "evt_nvda"


async def test_search_groups_by_event_and_is_rate_limited() -> None:
    settings = _settings(mcp={"search_requests_per_minute": 1})
    async with _mcp(settings) as client:
        found = await _call(
            client,
            "search_market_news",
            query="Nvidia export rules",
            since=(NOW - timedelta(days=5000)).isoformat(),
        )
        limited = await _error(client, "search_market_news", query="again")
    assert found["results"][0]["event"]["event_id"] == "evt_nvda"
    assert found["results"][0]["articles"][0]["news_id"] == "news"
    assert found["since_was_capped"] is True
    assert "rate limit" in limited


async def test_search_hides_provider_errors(monkeypatch) -> None:
    async def fail(*_args, **_kwargs):
        raise ValueError("provider said secret-detail")

    monkeypatch.setattr("api_server.app.services.intelligence.retrieve_stories", fail)
    async with _mcp() as client:
        message = await _error(client, "search_market_news", query="anything")
    assert "unavailable" in message
    assert "secret-detail" not in message


@pytest.mark.parametrize("token", [None, "wrong", "write-token"])
@pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
async def test_mcp_requires_its_own_token(token: str | None, method: str) -> None:
    async with _running_app(_settings()) as app, _http(app, token) as http:
        response = await http.request(method, "/mcp")
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


async def test_mcp_token_cannot_write_through_rest() -> None:
    async with _running_app(_settings()) as app, _http(app) as http:
        response = await http.post("/bot/commands", json={"command_type": "market.fetch"})
    assert response.status_code == 403


INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"},
    },
}


@pytest.mark.parametrize(
    ("client_ip", "url", "headers", "allowed"),
    [
        ("127.0.0.1", "http://localhost:8000", {}, True),
        ("::1", "http://[::1]:8000", {}, True),
        ("127.0.0.1", "http://localhost:8000", {"Origin": "http://localhost:6274"}, True),
        ("192.168.1.20", "http://192.168.1.10:8000", {}, True),
        ("::ffff:10.0.0.7", "http://10.0.0.2:8000", {}, True),
        ("192.168.1.20", "http://homeserver:8000", {}, True),
        ("192.168.1.20", "http://homeserver.local:8000", {}, True),
        ("203.0.113.9", "http://192.168.1.10:8000", {}, False),
        ("192.168.1.20", "http://evil.example:8000", {}, False),
        ("192.168.1.20", "http://192.168.1.10:8000", {"Origin": "https://evil.example"}, False),
        ("127.0.0.1", "http://localhost:8000", {"Origin": "null"}, False),
        ("127.0.0.1", "http://localhost:8000", {"X-Forwarded-For": "203.0.113.9"}, False),
        ("127.0.0.1", "http://evil.example", {}, False),
        ("127.0.0.1", "http://localhost:8000", {"Origin": "https://evil.example"}, False),
    ],
)
async def test_without_token_only_direct_local_requests_are_served(
    client_ip: str, url: str, headers: dict[str, str], allowed: bool
) -> None:
    async with (
        _running_app(_settings(mcp_auth_token=None)) as app,
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app, client=(client_ip, 50000)), base_url=url
        ) as http,
    ):
        response = await http.post(
            "/mcp",
            json=INITIALIZE,
            headers={"Accept": "application/json, text/event-stream", **headers},
        )
    if allowed:
        assert response.status_code == 200
        assert response.json()["result"]["serverInfo"]["name"] == "market-watch"
    else:
        assert response.status_code == 403


def test_rate_limiter_recovers_after_a_minute() -> None:
    now = [0.0]
    limiter = RateLimiter(2, clock=lambda: now[0])
    assert [limiter.try_acquire() for _ in range(3)] == [True, True, False]
    now[0] = 60.0
    assert limiter.try_acquire()
