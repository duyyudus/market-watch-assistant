from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import api_server.app.services.events as event_service
import api_server.app.services.watchlist as watchlist_service
import common.discussion as discussion_service
from api_server.app.db import Base, get_session
from api_server.app.main import app, create_app
from common.config import Settings
from common.db.models import (
    AgentInvestigation,
    AlertChannel,
    AlertSuppressionRule,
    AppSetting,
    BotCommand,
    DigestRecord,
    EventCluster,
    EventClusterEmbedding,
    EventClusterItem,
    EventScoreHistory,
    JobRun,
    LLMAnalysisRun,
    MarketMove,
    MarketSymbolResolution,
    MissedCatalystReview,
    NewsEntity,
    NewsItemEmbedding,
    NewsSource,
    NormalizedNewsItem,
    RetentionJob,
    SourceFetchLog,
    WatchlistEntity,
)
from common.db.models import (
    AlertDecisionRecord as AlertDecision,
)
from common.external_providers import ProviderRetryPolicy
from common.llm import LLMDiscussionAnswer, LLMDiscussionTimeframe, LLMRelatedNewsSummary
from common.source_preview import ArticlePreviewResult, SourcePreviewResult

AUTH_HEADERS = {"Authorization": "Bearer test-token"}
RECENT_AT = datetime.now(UTC).replace(microsecond=0) - timedelta(days=1)
RECENT_DAY = RECENT_AT.date().isoformat()


@pytest.fixture()
async def client():
    app.state.settings = Settings(
        database_url="sqlite+aiosqlite:///:memory:",
        api_auth_token="test-token",
    )
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        source = NewsSource(
            id="src_1",
            name="Federal Reserve",
            source_type="official",
            category="global_macro",
            region="us",
            asset_classes=["global_macro"],
            url="https://example.com/rss",
            language="en",
            enabled=True,
            polling_interval_seconds=900,
            source_score=100,
        )
        event = EventCluster(
            id="evt_1",
            canonical_headline="Fed signals a slower rate path",
            summary="Policy makers leaned less hawkish.",
            status="reported",
            regions=["us"],
            asset_classes=["global_macro"],
            affected_entities=["Federal Reserve"],
            affected_tickers=["SPY"],
            source_count=2,
            top_source_score=100,
            confirmation_score=88,
            novelty_score=85,
            urgency_score=80,
            market_impact_score=72,
            relevance_score=100,
            final_score=84,
            alert_level="immediate_alert",
            first_seen_at=datetime(2026, 5, 29, 13, 0, tzinfo=UTC),
            last_updated_at=datetime(2026, 5, 29, 13, 10, tzinfo=UTC),
            created_at=datetime(2026, 5, 29, 13, 0, tzinfo=UTC),
            updated_at=datetime(2026, 5, 29, 13, 10, tzinfo=UTC),
        )
        newer_report_event = EventCluster(
            id="evt_newer_report",
            canonical_headline="Oil supply shock hits global markets",
            summary="Fresh report with lower score than the Fed event.",
            status="reported",
            regions=["global"],
            asset_classes=["commodity"],
            affected_entities=["Oil"],
            affected_tickers=["CL"],
            source_count=1,
            top_source_score=70,
            confirmation_score=70,
            novelty_score=70,
            urgency_score=70,
            market_impact_score=70,
            relevance_score=70,
            final_score=70,
            first_seen_at=datetime(2026, 5, 31, 8, 0, tzinfo=UTC),
            last_updated_at=datetime(2026, 5, 31, 8, 5, tzinfo=UTC),
            created_at=datetime(2026, 5, 28, 8, 0, tzinfo=UTC),
            updated_at=datetime(2026, 5, 31, 8, 5, tzinfo=UTC),
        )
        older_high_score_event = EventCluster(
            id="evt_older_high_score",
            canonical_headline="Older high score inflation analysis",
            summary="Higher score but older report range.",
            status="reported",
            regions=["us", "asia", ""],
            asset_classes=["global_macro"],
            affected_entities=["Inflation"],
            affected_tickers=["TIP"],
            source_count=1,
            top_source_score=95,
            confirmation_score=90,
            novelty_score=90,
            urgency_score=85,
            market_impact_score=92,
            relevance_score=90,
            final_score=95,
            first_seen_at=datetime(2026, 5, 26, 8, 0, tzinfo=UTC),
            last_updated_at=datetime(2026, 6, 1, 8, 5, tzinfo=UTC),
            created_at=datetime(2026, 6, 1, 8, 0, tzinfo=UTC),
            updated_at=datetime(2026, 6, 1, 8, 5, tzinfo=UTC),
        )
        entity_only_spy_event = EventCluster(
            id="evt_spy_entity_only",
            canonical_headline="S&P 500 ETF mentioned without ticker",
            summary="Entity-only event should not appear on a ticker card.",
            status="reported",
            regions=["us"],
            asset_classes=["equity"],
            affected_entities=["S&P 500 ETF"],
            affected_tickers=[],
            source_count=1,
            top_source_score=80,
            confirmation_score=80,
            novelty_score=80,
            urgency_score=80,
            market_impact_score=80,
            relevance_score=80,
            final_score=80,
            first_seen_at=datetime(2026, 5, 26, 7, 0, tzinfo=UTC),
            last_updated_at=datetime(2026, 5, 26, 7, 5, tzinfo=UTC),
            created_at=datetime(2026, 5, 26, 7, 0, tzinfo=UTC),
            updated_at=datetime(2026, 5, 26, 7, 5, tzinfo=UTC),
        )
        news = NormalizedNewsItem(
            id="news_1",
            source_id="src_1",
            title="Fed signals a slower rate path",
            snippet="Policy makers leaned less hawkish in the latest statement.",
            raw_content="Full article text about the Federal Reserve policy path.",
            url="https://example.com/news",
            canonical_url="https://www.example.com/news",
            source_name="Federal Reserve",
            source_type="official",
            source_score=100,
            language="en",
            region="us",
            asset_classes=["global_macro"],
            is_paywalled=False,
            full_text_available=True,
            full_text_extraction_status="extracted",
            processing_status="clustered",
            published_at=datetime(2026, 5, 29, 13, 0, tzinfo=UTC),
            fetched_at=datetime(2026, 5, 29, 13, 1, tzinfo=UTC),
            title_hash="mock_title_hash",
            canonical_url_hash="mock_url_hash",
            normalized_text_hash="mock_text_hash",
            created_at=datetime(2026, 5, 29, 13, 1, tzinfo=UTC),
            updated_at=datetime(2026, 5, 29, 13, 2, tzinfo=UTC),
        )
        other_news = NormalizedNewsItem(
            id="news_2",
            source_id="src_1",
            title="Treasury yields fall after jobs report",
            snippet="Labor data eased rates pressure.",
            url="https://markets.example.net/jobs",
            canonical_url=None,
            source_name="Federal Reserve",
            source_type="official",
            source_score=100,
            language="en",
            region="us",
            asset_classes=["rates"],
            is_paywalled=False,
            full_text_available=False,
            processing_status="new",
            published_at=None,
            fetched_at=datetime(2026, 5, 30, 9, 0, tzinfo=UTC),
            title_hash="mock_title_hash_2",
            normalized_text_hash="mock_text_hash_2",
            created_at=datetime(2026, 5, 29, 12, 30, tzinfo=UTC),
            updated_at=datetime(2026, 5, 29, 12, 31, tzinfo=UTC),
        )
        older_news = NormalizedNewsItem(
            id="news_3",
            source_id="src_2",
            title="Older oil supply analysis",
            snippet="Older article from another publisher.",
            url="https://oil.example.org/supply",
            canonical_url=None,
            source_name="Oil Wire",
            source_type="rss",
            source_score=70,
            language="en",
            region="global",
            asset_classes=["commodity"],
            is_paywalled=False,
            full_text_available=False,
            processing_status="new",
            published_at=datetime(2026, 5, 27, 8, 30, tzinfo=UTC),
            fetched_at=datetime(2026, 5, 28, 12, 35, tzinfo=UTC),
            title_hash="mock_title_hash_3",
            normalized_text_hash="mock_text_hash_3",
            created_at=datetime(2026, 5, 28, 12, 30, tzinfo=UTC),
            updated_at=datetime(2026, 5, 28, 12, 31, tzinfo=UTC),
        )
        newer_report_news = NormalizedNewsItem(
            id="news_newer_report",
            source_id="src_1",
            title="Oil supply shock hits global markets",
            snippet="A fresh oil supply report moved markets.",
            url="https://markets.example.net/oil-newer",
            canonical_url=None,
            source_name="Federal Reserve",
            source_type="official",
            source_score=70,
            language="en",
            region="global",
            asset_classes=["commodity"],
            is_paywalled=False,
            full_text_available=False,
            processing_status="clustered",
            published_at=datetime(2026, 6, 2, 8, 0, tzinfo=UTC),
            fetched_at=datetime(2026, 6, 2, 8, 5, tzinfo=UTC),
            title_hash="mock_title_hash_newer_report",
            normalized_text_hash="mock_text_hash_newer_report",
            created_at=datetime(2026, 6, 2, 8, 5, tzinfo=UTC),
            updated_at=datetime(2026, 6, 2, 8, 6, tzinfo=UTC),
        )
        older_high_score_news = NormalizedNewsItem(
            id="news_older_high_score",
            source_id="src_1",
            title="Older high score inflation analysis",
            snippet="A high scoring but older report.",
            url="https://oil.example.org/inflation-older",
            canonical_url=None,
            source_name="Federal Reserve",
            source_type="official",
            source_score=95,
            language="en",
            region="us",
            asset_classes=["global_macro"],
            is_paywalled=False,
            full_text_available=False,
            processing_status="clustered",
            published_at=datetime(2026, 5, 26, 8, 0, tzinfo=UTC),
            fetched_at=datetime(2026, 5, 26, 8, 5, tzinfo=UTC),
            title_hash="mock_title_hash_older_high_score",
            normalized_text_hash="mock_text_hash_older_high_score",
            created_at=datetime(2026, 5, 26, 8, 5, tzinfo=UTC),
            updated_at=datetime(2026, 5, 26, 8, 6, tzinfo=UTC),
        )
        entity_only_spy_news = NormalizedNewsItem(
            id="news_spy_entity_only",
            source_id="src_1",
            title="S&P 500 ETF mentioned without ticker",
            snippet="A report names the entity but omits SPY.",
            url="https://markets.example.net/spy-entity-only",
            canonical_url=None,
            source_name="Federal Reserve",
            source_type="official",
            source_score=80,
            language="en",
            region="us",
            asset_classes=["equity"],
            is_paywalled=False,
            full_text_available=False,
            processing_status="clustered",
            published_at=datetime(2026, 5, 26, 7, 0, tzinfo=UTC),
            fetched_at=datetime(2026, 5, 26, 7, 5, tzinfo=UTC),
            title_hash="mock_title_hash_spy_entity_only",
            normalized_text_hash="mock_text_hash_spy_entity_only",
            created_at=datetime(2026, 5, 26, 7, 5, tzinfo=UTC),
            updated_at=datetime(2026, 5, 26, 7, 6, tzinfo=UTC),
        )
        alert = AlertDecision(
            id="alert_1",
            event_cluster_id="evt_1",
            decision="immediate_alert",
            reason="score_above_immediate_threshold",
            score_breakdown={"final_score": 84},
            channel="telegram",
            created_at=datetime(2026, 5, 29, 13, 5, tzinfo=UTC),
        )
        newer_report_alert = AlertDecision(
            id="alert_newer_report",
            event_cluster_id="evt_newer_report",
            decision="digest_only",
            reason="score_above_digest_threshold",
            score_breakdown={"final_score": 70},
            channel="log",
            created_at=datetime(2026, 5, 28, 8, 5, tzinfo=UTC),
        )
        older_report_alert = AlertDecision(
            id="alert_older_high_score",
            event_cluster_id="evt_older_high_score",
            decision="watchlist_batch",
            reason="score_above_watchlist_threshold",
            score_breakdown={"final_score": 95},
            channel="log",
            created_at=datetime(2026, 6, 1, 8, 5, tzinfo=UTC),
        )
        archive_alert = AlertDecision(
            id="alert_archive",
            event_cluster_id="evt_newer_report",
            decision="archive_only",
            reason="score_below_digest_threshold",
            score_breakdown={"final_score": 40},
            channel="log",
            created_at=datetime(2026, 6, 2, 9, 5, tzinfo=UTC),
        )
        channel = AlertChannel(
            id="chan_1",
            name="Primary Telegram",
            channel_type="telegram",
            config={"chat_id": "chat_1"},
            enabled=True,
            is_default=True,
        )
        suppression_rule = AlertSuppressionRule(
            id="rule_1",
            name="Quiet hours",
            rule_type="quiet_hours",
            config={"start_hour": 23, "end_hour": 7, "timezone": "Asia/Ho_Chi_Minh"},
            enabled=True,
        )
        job = JobRun(
            id="jobrun_1",
            job_name="pipeline",
            status="success",
            result={
                "clusters": 1,
                "pipeline_metrics": {
                    "status": "success",
                    "started_at": "2026-05-29T13:00:00+00:00",
                    "completed_at": "2026-05-29T13:00:02+00:00",
                    "duration_ms": 2000,
                    "stages": [
                        {
                            "stage_name": "poll_sources",
                            "start_time": "2026-05-29T13:00:00+00:00",
                            "end_time": "2026-05-29T13:00:01+00:00",
                            "duration_ms": 1000,
                            "items_in": 1,
                            "items_out": 5,
                            "status": "success",
                        }
                    ],
                    "slow_stages": [],
                },
            },
            started_at=datetime(2026, 5, 29, tzinfo=UTC),
            completed_at=datetime(2026, 5, 29, tzinfo=UTC),
        )
        command = BotCommand(
            id="cmd_1",
            command_type="source.quality.refresh",
            status="succeeded",
            payload={},
            result={"event_clusters": 1},
            created_at=datetime(2026, 5, 29, 13, 2, tzinfo=UTC),
            completed_at=datetime(2026, 5, 29, 13, 3, tzinfo=UTC),
        )
        watch = WatchlistEntity(
            id="watch_1",
            symbol="SPY",
            name="S&P 500 ETF",
            entity_type="etf",
            tier="S",
            region="us",
            asset_class="equity",
            aliases=["SPDR S&P 500"],
            enabled=True,
        )
        presets = AppSetting(
            key="configuration_presets",
            value={
                "sources": {
                    "source_types": ["rss"],
                    "regions": ["global", "asia", "us", "vietnam", "china", "crypto", "other"],
                    "categories": [
                        "global_macro",
                        "us_equity",
                        "vietnam_equity",
                        "crypto",
                        "commodity",
                        "fx",
                        "rates",
                        "geopolitics",
                        "company_disclosure",
                        "exchange_announcement",
                    ],
                    "languages": ["en", "vi", "zh", "ja", "multi"],
                },
                "watchlist": {
                    "entity_types": [
                        "equity",
                        "etf",
                        "crypto",
                        "macro_theme",
                        "commodity",
                        "currency",
                        "sector",
                        "company",
                        "index",
                    ],
                    "tiers": ["S", "A", "B", "C", "D"],
                    "regions": ["global", "asia", "us", "vietnam", "china", "crypto", "other"],
                    "asset_classes": [
                        "equity",
                        "crypto",
                        "global_macro",
                        "vietnam_equity",
                        "us_equity",
                        "commodity",
                        "fx",
                        "rates",
                        "credit",
                    ],
                },
            },
        )
        worker_heartbeat = AppSetting(
            key="worker.heartbeat",
            value={
                "last_seen_at": datetime.now(UTC).isoformat(),
                "process": "worker",
                "jobs": ["pipeline", "commands"],
            },
        )
        fetch_log = SourceFetchLog(
            id="fetch_1",
            source_id="src_1",
            status="success",
            duration_ms=120,
            item_count=5,
            fetched_at=RECENT_AT,
        )
        cluster_item = EventClusterItem(
            event_cluster_id="evt_1",
            news_item_id="news_1",
            relation_type="seed",
            similarity_score=91,
            added_at=datetime(2026, 5, 29, 13, 1, tzinfo=UTC),
        )
        fallback_report_cluster_item = EventClusterItem(
            event_cluster_id="evt_1",
            news_item_id="news_2",
            relation_type="related",
            similarity_score=84,
            added_at=datetime(2026, 5, 29, 13, 2, tzinfo=UTC),
        )
        older_report_cluster_item = EventClusterItem(
            event_cluster_id="evt_1",
            news_item_id="news_3",
            relation_type="related",
            similarity_score=78,
            added_at=datetime(2026, 5, 29, 13, 3, tzinfo=UTC),
        )
        newer_report_cluster_item = EventClusterItem(
            event_cluster_id="evt_newer_report",
            news_item_id="news_newer_report",
            relation_type="seed",
            similarity_score=90,
            added_at=datetime(2026, 6, 2, 8, 6, tzinfo=UTC),
        )
        older_high_score_cluster_item = EventClusterItem(
            event_cluster_id="evt_older_high_score",
            news_item_id="news_older_high_score",
            relation_type="seed",
            similarity_score=90,
            added_at=datetime(2026, 5, 26, 8, 6, tzinfo=UTC),
        )
        entity_only_spy_cluster_item = EventClusterItem(
            event_cluster_id="evt_spy_entity_only",
            news_item_id="news_spy_entity_only",
            relation_type="seed",
            similarity_score=90,
            added_at=datetime(2026, 5, 26, 7, 6, tzinfo=UTC),
        )
        entity = NewsEntity(
            id="ent_1",
            news_item_id="news_1",
            entity_type="organization",
            raw_text="Federal Reserve",
            normalized_name="Federal Reserve",
            ticker=None,
            exchange=None,
            country="US",
            confidence=96,
        )
        score_history = EventScoreHistory(
            id="score_1",
            event_cluster_id="evt_1",
            score_breakdown={
                "source_score": 100,
                "impact_score": 75,
                "relevance_score": 100,
                "novelty_score": 85,
                "urgency_score": 80,
                "market_move_score": 72,
                "confidence_score": 88,
                "duplicate_penalty": 0,
                "noise_penalty": 0,
                "stale_penalty": 0,
                "final_score": 84,
            },
            final_score=84,
            created_at=datetime(2026, 5, 29, 13, 4, tzinfo=UTC),
        )
        catalyst = MissedCatalystReview(
            id="review_1",
            asset_symbol="SPY",
            asset_class="equity",
            move_window="1h",
            price_change_pct=5.5,
            status="pending",
        )
        news_embedding = NewsItemEmbedding(
            news_item_id="news_1",
            provider="openai",
            embedding_model="text-embedding-3-small",
            embedding_version="1",
            dimensions=1536,
            embedding_text_hash="hash_1",
            vector=[0.1] * 1536,
        )
        other_news_embedding = NewsItemEmbedding(
            news_item_id="news_2",
            provider="openai",
            embedding_model="text-embedding-3-small",
            embedding_version="1",
            dimensions=1536,
            embedding_text_hash="hash_3",
            vector=[0.3] * 1536,
        )
        older_news_embedding = NewsItemEmbedding(
            news_item_id="news_3",
            provider="openai",
            embedding_model="text-embedding-3-small",
            embedding_version="1",
            dimensions=1536,
            embedding_text_hash="hash_4",
            vector=[0.4] * 1536,
        )
        newer_report_news_embedding = NewsItemEmbedding(
            news_item_id="news_newer_report",
            provider="openai",
            embedding_model="text-embedding-3-small",
            embedding_version="1",
            dimensions=1536,
            embedding_text_hash="hash_5",
            vector=[0.5] * 1536,
        )
        older_high_score_news_embedding = NewsItemEmbedding(
            news_item_id="news_older_high_score",
            provider="openai",
            embedding_model="text-embedding-3-small",
            embedding_version="1",
            dimensions=1536,
            embedding_text_hash="hash_6",
            vector=[0.6] * 1536,
        )
        entity_only_spy_news_embedding = NewsItemEmbedding(
            news_item_id="news_spy_entity_only",
            provider="openai",
            embedding_model="text-embedding-3-small",
            embedding_version="1",
            dimensions=1536,
            embedding_text_hash="hash_spy_entity_only",
            vector=[0.9] * 1536,
        )
        event_embedding = EventClusterEmbedding(
            event_cluster_id="evt_1",
            provider="openai",
            embedding_model="text-embedding-3-small",
            embedding_version="1",
            dimensions=1536,
            embedding_text_hash="hash_2",
            vector=[0.2]*1536,
        )
        newer_report_event_embedding = EventClusterEmbedding(
            event_cluster_id="evt_newer_report",
            provider="openai",
            embedding_model="text-embedding-3-small",
            embedding_version="1",
            dimensions=1536,
            embedding_text_hash="hash_7",
            vector=[0.7] * 1536,
        )
        older_high_score_event_embedding = EventClusterEmbedding(
            event_cluster_id="evt_older_high_score",
            provider="openai",
            embedding_model="text-embedding-3-small",
            embedding_version="1",
            dimensions=1536,
            embedding_text_hash="hash_8",
            vector=[0.8] * 1536,
        )
        entity_only_spy_event_embedding = EventClusterEmbedding(
            event_cluster_id="evt_spy_entity_only",
            provider="openai",
            embedding_model="text-embedding-3-small",
            embedding_version="1",
            dimensions=1536,
            embedding_text_hash="hash_spy_entity_only_event",
            vector=[0.9] * 1536,
        )
        llm_run = LLMAnalysisRun(
            id="llm_1",
            target_type="event_cluster",
            target_id="evt_1",
            provider="openai",
            model="gpt-4o",
            prompt_version="1",
            prompt_hash="phash",
            status="succeeded",
            result={"summary": "Less hawkish Fed path.", "risk_flags": ["rates"]},
            usage={"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
            created_at=RECENT_AT,
        )
        investigation = AgentInvestigation(
            id="inv_1",
            target_type="event_cluster",
            target_id="evt_1",
            trigger_reason="dashboard_test",
            status="succeeded",
            evidence=[{"source": "official", "title": "Fed statement"}],
            result={"suggested_action": "monitor duration exposure"},
            created_at=datetime(2026, 5, 29, 13, 6, tzinfo=UTC),
        )
        market_move = MarketMove(
            id="move_1",
            asset_symbol="SPY",
            asset_class="equity",
            exchange="NYSE",
            timestamp=datetime(2026, 5, 29, 13, 10, tzinfo=UTC),
            window="1h",
            price_change_pct=1.7,
            volume_change_pct=22.5,
        )
        older_market_move = MarketMove(
            id="move_older",
            asset_symbol="SPY",
            asset_class="equity",
            exchange="NYSE",
            timestamp=datetime(2026, 5, 29, 13, 5, tzinfo=UTC),
            window="1h",
            price_change_pct=1.1,
            volume_change_pct=18.0,
        )
        alternate_exchange_market_move = MarketMove(
            id="move_alt_exchange",
            asset_symbol="SPY",
            asset_class="equity",
            exchange="ARCA",
            timestamp=datetime(2026, 5, 29, 13, 7, tzinfo=UTC),
            window="1h",
            price_change_pct=1.4,
            volume_change_pct=20.0,
        )
        unrelated_market_move = MarketMove(
            id="move_unrelated",
            asset_symbol="QQQ",
            asset_class="equity",
            exchange="NASDAQ",
            timestamp=datetime(2026, 5, 29, 13, 10, tzinfo=UTC),
            window="1h",
            price_change_pct=2.2,
            volume_change_pct=30.0,
        )
        retention = RetentionJob(
            id="retention_1",
            status="completed",
            deleted_counts={"news": 10},
        )
        digest = DigestRecord(
            id="digest_1",
            digest_type="daily",
            window_start=datetime(2026, 5, 28, 13, 0, tzinfo=UTC),
            window_end=datetime(2026, 5, 29, 13, 0, tzinfo=UTC),
            content="[Daily Market Digest]\n\nUS / global_macro\n- 84 reported: Fed (2 sources)",
            status="built",
            event_count=1,
            created_at=datetime(2026, 5, 29, 13, 5, tzinfo=UTC),
        )
        session.add_all(
            [
                source,
                event,
                newer_report_event,
                older_high_score_event,
                entity_only_spy_event,
                news,
                other_news,
                older_news,
                newer_report_news,
                older_high_score_news,
                entity_only_spy_news,
                alert,
                newer_report_alert,
                older_report_alert,
                archive_alert,
                channel,
                suppression_rule,
                job,
                command,
                watch,
                presets,
                worker_heartbeat,
                fetch_log,
                cluster_item,
                fallback_report_cluster_item,
                older_report_cluster_item,
                newer_report_cluster_item,
                older_high_score_cluster_item,
                entity_only_spy_cluster_item,
                entity,
                score_history,
                catalyst,
                news_embedding,
                other_news_embedding,
                older_news_embedding,
                newer_report_news_embedding,
                older_high_score_news_embedding,
                entity_only_spy_news_embedding,
                event_embedding,
                newer_report_event_embedding,
                older_high_score_event_embedding,
                entity_only_spy_event_embedding,
                llm_run,
                investigation,
                market_move,
                older_market_move,
                alternate_exchange_market_move,
                unrelated_market_move,
                retention,
                digest,
            ]
        )
        await session.commit()

    async def override_session():
        async with factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    app.dependency_overrides[get_session] = override_session
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as test_client:
        yield test_client
    app.dependency_overrides.clear()
    await engine.dispose()


@pytest.fixture()
async def multilingual_client():
    app.state.settings = Settings(
        database_url="sqlite+aiosqlite:///:memory:",
        api_auth_token="test-token",
    )
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(engine, expire_on_commit=False)
    observed_at = datetime(2026, 5, 30, 1, 0, tzinfo=UTC)
    async with factory() as session:
        source = NewsSource(
            id="src_multilingual",
            name="Multilingual Markets",
            source_type="rss",
            category="vietnam_equity",
            region="vietnam",
            asset_classes=["vietnam_equity"],
            url="https://example.vn/rss",
            language="multi",
            enabled=True,
            polling_interval_seconds=900,
            source_score=95,
        )
        event = EventCluster(
            id="evt_multilingual",
            canonical_headline="Ngân hàng Nhà nước điều chỉnh chính sách tiền tệ",
            summary="Các nguồn tin thảo luận tác động của chính sách mới.",
            status="reported",
            regions=["vietnam"],
            asset_classes=["vietnam_equity"],
            affected_entities=["Ngân hàng Nhà nước Việt Nam"],
            affected_tickers=["VNINDEX"],
            source_count=3,
            top_source_score=95,
            confirmation_score=90,
            novelty_score=80,
            urgency_score=75,
            market_impact_score=85,
            relevance_score=90,
            final_score=86,
            first_seen_at=observed_at,
            last_updated_at=observed_at,
            created_at=observed_at,
            updated_at=observed_at,
        )
        article_specs = [
            (
                "news_vi_primary",
                "Ngân hàng Nhà nước công bố định hướng mới",
                "Ngân hàng Nhà nước công bố định hướng điều hành tiền tệ mới.",
                "vi",
                95,
            ),
            (
                "news_vi_secondary",
                "Thị trường phản ứng với chính sách tiền tệ",
                "Cổ phiếu ngân hàng tăng khi nhà đầu tư đánh giá thông báo mới.",
                "vi",
                80,
            ),
            (
                "news_en_multilingual",
                "Vietnam central bank updates policy guidance",
                "Vietnamese bank shares rose after the central bank policy update.",
                "en",
                90,
            ),
        ]
        articles = [
            NormalizedNewsItem(
                id=news_id,
                source_id=source.id,
                title=title,
                snippet=title,
                raw_content=content,
                url=f"https://example.vn/{news_id}",
                source_name=source.name,
                source_type=source.source_type,
                source_score=source_score,
                language=language,
                region="vietnam",
                asset_classes=["vietnam_equity"],
                is_paywalled=False,
                full_text_available=True,
                full_text_extraction_status="extracted",
                processing_status="clustered",
                fetched_at=observed_at,
                title_hash=f"title_hash_{news_id}",
                normalized_text_hash=f"text_hash_{news_id}",
            )
            for news_id, title, content, language, source_score in article_specs
        ]
        cluster_items = [
            EventClusterItem(
                event_cluster_id=event.id,
                news_item_id=article.id,
                relation_type="seed" if index == 0 else "related",
                similarity_score=94 - index * 5,
                added_at=observed_at + timedelta(minutes=index),
            )
            for index, article in enumerate(articles)
        ]
        session.add_all([source, event, *articles, *cluster_items])
        await session.commit()

    async def override_session():
        async with factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    app.dependency_overrides[get_session] = override_session
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as test_client:
        yield test_client
    app.dependency_overrides.clear()
    await engine.dispose()


@pytest.mark.asyncio
async def test_monitoring_endpoints_return_existing_bot_data(client: AsyncClient) -> None:
    health = await client.get("/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"

    ready = await client.get("/ready")
    assert ready.status_code == 200
    assert ready.json()["status"] == "ready"
    assert set(ready.json()["pool"]) == {"pool_size", "checked_out", "overflow"}

    status = await client.get("/bot/status")
    assert status.status_code == 200
    assert status.json()["latest_job"]["id"] == "jobrun_1"
    assert status.json()["worker_heartbeat_available"] is True
    assert status.json()["worker_running"] is True
    assert status.json()["worker_last_seen_at"] is not None

    sources = await client.get("/sources")
    assert sources.status_code == 200
    assert sources.json()["items"][0]["name"] == "Federal Reserve"

    events = await client.get("/events")
    assert events.status_code == 200
    event_item = next(item for item in events.json()["items"] if item["id"] == "evt_1")
    assert event_item["final_score"] == 84
    assert event_item["report_start_at"] == "2026-05-27T08:30:00"
    assert event_item["report_end_at"] == "2026-05-30T09:00:00"

    event = await client.get("/events/evt_1")
    assert event.status_code == 200
    event_payload = event.json()
    assert event_payload["latest_alert"]["id"] == "alert_1"
    assert event_payload["report_start_at"] == "2026-05-27T08:30:00"
    assert event_payload["report_end_at"] == "2026-05-30T09:00:00"

    news = await client.get("/news")
    assert news.status_code == 200
    assert news.json()["items"][0]["processing_status"] == "clustered"

    alerts = await client.get("/alerts")
    assert alerts.status_code == 200
    alert_item = next(item for item in alerts.json()["items"] if item["id"] == "alert_1")
    assert alert_item["event"]["id"] == "evt_1"
    assert alert_item["event"]["report_start_at"] == "2026-05-27T08:30:00"
    assert alert_item["event"]["report_end_at"] == "2026-05-30T09:00:00"
    assert alert_item["acknowledged_at"] is None

    alert_detail = await client.get("/alerts/alert_1")
    assert alert_detail.status_code == 200
    assert alert_detail.json()["event"]["report_start_at"] == "2026-05-27T08:30:00"
    assert alert_detail.json()["event"]["report_end_at"] == "2026-05-30T09:00:00"

    channels = await client.get("/alert-channels")
    assert channels.status_code == 200
    assert channels.json()["items"][0]["name"] == "Primary Telegram"

    rules = await client.get("/alert-suppression-rules")
    assert rules.status_code == 200
    assert rules.json()["items"][0]["rule_type"] == "quiet_hours"


@pytest.mark.asyncio
async def test_events_endpoint_orders_filters_and_caps_by_report_range(
    client: AsyncClient,
) -> None:
    events = await client.get("/events?limit=100")
    assert events.status_code == 200
    payload = events.json()
    assert [item["id"] for item in payload["items"][:3]] == [
        "evt_newer_report",
        "evt_1",
        "evt_older_high_score",
    ]

    filtered = await client.get("/events?limit=100&min_score=75")
    assert filtered.status_code == 200
    filtered_payload = filtered.json()
    assert filtered_payload["total"] == 3
    assert [item["id"] for item in filtered_payload["items"]] == [
        "evt_1",
        "evt_older_high_score",
        "evt_spy_entity_only",
    ]

    region_filtered = await client.get(
        "/events?limit=100&region=asia&min_score=90&max_items=1"
    )
    assert region_filtered.status_code == 200
    assert region_filtered.json()["total"] == 1
    assert [item["id"] for item in region_filtered.json()["items"]] == [
        "evt_older_high_score"
    ]

    exact_region = await client.get("/events?limit=100&region=as")
    assert exact_region.status_code == 200
    assert exact_region.json() == {"items": [], "total": 0}

    capped_exhausted = await client.get("/events?limit=100&offset=2&max_items=2")
    assert capped_exhausted.status_code == 200
    assert capped_exhausted.json()["total"] == 2
    assert capped_exhausted.json()["items"] == []

    uncapped = await client.get("/events?limit=1&offset=1")
    assert uncapped.status_code == 200
    assert uncapped.json()["total"] >= 3
    assert [item["id"] for item in uncapped.json()["items"]] == ["evt_1"]

    recent = await client.get("/events?limit=100&report_end_after=2026-05-30T00:00:00Z")
    assert recent.status_code == 200
    recent_ids = [item["id"] for item in recent.json()["items"]]
    assert "evt_newer_report" in recent_ids
    assert "evt_1" in recent_ids
    assert "evt_older_high_score" not in recent_ids


@pytest.mark.asyncio
async def test_event_filter_options_list_distinct_non_empty_regions(
    client: AsyncClient,
) -> None:
    response = await client.get("/events/filter-options")

    assert response.status_code == 200
    assert response.json() == {"regions": ["asia", "global", "us"]}


def _pin_spotlight_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    # Fixture events end on 2026-05-30; pin "now" so the 720h window includes them
    # while the 48h default window does not, independent of the wall clock.
    monkeypatch.setattr(
        watchlist_service,
        "utcnow",
        lambda: datetime(2026, 6, 15, 12, 0, tzinfo=UTC),
    )


@pytest.mark.asyncio
async def test_watchlist_spotlight_returns_recent_events_per_watchlist_asset(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pin_spotlight_clock(monkeypatch)
    response = await client.get("/watchlist/spotlight?per_asset_limit=2&since_hours=720")
    assert response.status_code == 200
    payload = response.json()

    assert payload["total"] == 1
    item = payload["items"][0]
    assert item["entry"]["id"] == "watch_1"
    assert item["entry"]["symbol"] == "SPY"
    assert item["total"] == 1
    assert [event["id"] for event in item["events"]] == ["evt_1"]
    assert item["events"][0]["report_end_at"] == "2026-05-30T09:00:00"


@pytest.mark.asyncio
async def test_watchlist_spotlight_defaults_to_recent_report_window(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pin_spotlight_clock(monkeypatch)
    response = await client.get("/watchlist/spotlight?per_asset_limit=2")
    assert response.status_code == 200
    assert response.json() == {"items": [], "total": 0}


@pytest.mark.asyncio
async def test_latest_digest_endpoint_returns_most_recent_record(
    client: AsyncClient,
) -> None:
    response = await client.get("/digests/latest")
    assert response.status_code == 200
    payload = response.json()
    assert payload["id"] == "digest_1"
    assert payload["digest_type"] == "daily"
    assert payload["event_count"] == 1
    assert "Daily Market Digest" in payload["content"]


@pytest.mark.asyncio
async def test_alerts_endpoint_orders_filters_and_caps_by_report_range(
    client: AsyncClient,
) -> None:
    alerts = await client.get("/alerts?limit=100")
    assert alerts.status_code == 200
    payload = alerts.json()
    assert payload["total"] == 3
    assert [item["id"] for item in payload["items"]] == [
        "alert_newer_report",
        "alert_1",
        "alert_older_high_score",
    ]
    assert all(item["decision"] != "archive_only" for item in payload["items"])

    immediate = await client.get("/alerts?limit=100&decision=immediate_alert")
    assert immediate.status_code == 200
    immediate_payload = immediate.json()
    assert immediate_payload["total"] == 1
    assert [item["id"] for item in immediate_payload["items"]] == ["alert_1"]

    archive = await client.get("/alerts?limit=100&decision=archive_only")
    assert archive.status_code == 200
    archive_payload = archive.json()
    assert archive_payload["total"] == 1
    assert [item["id"] for item in archive_payload["items"]] == ["alert_archive"]

    capped = await client.get("/alerts?limit=100&max_items=2")
    assert capped.status_code == 200
    assert capped.json()["total"] == 2
    assert [item["id"] for item in capped.json()["items"]] == [
        "alert_newer_report",
        "alert_1",
    ]

    second_page = await client.get("/alerts?limit=1&offset=1")
    assert second_page.status_code == 200
    assert second_page.json()["total"] == 3
    assert [item["id"] for item in second_page.json()["items"]] == ["alert_1"]


@pytest.mark.asyncio
async def test_news_list_supports_limit_and_article_domain_filter(client: AsyncClient) -> None:
    limited = await client.get("/news?limit=1")
    assert limited.status_code == 200
    assert len(limited.json()["items"]) == 1
    assert limited.json()["total"] == 6

    response = await client.get("/news?domain=www.example.com")
    assert response.status_code == 200
    payload = response.json()
    assert payload["total"] == 1
    assert payload["items"][0]["id"] == "news_1"
    assert payload["items"][0]["canonical_url"] == "https://www.example.com/news"


@pytest.mark.asyncio
async def test_news_list_supports_source_status_and_region_filters(
    client: AsyncClient,
) -> None:
    source_response = await client.get("/news?source_id=src_2")
    assert source_response.status_code == 200
    source_payload = source_response.json()
    assert source_payload["total"] == 1
    assert source_payload["items"][0]["id"] == "news_3"
    assert source_payload["items"][0]["source_id"] == "src_2"

    status_region_response = await client.get("/news?status=new&region=global")
    assert status_region_response.status_code == 200
    status_region_payload = status_region_response.json()
    assert status_region_payload["total"] == 1
    assert status_region_payload["items"][0]["processing_status"] == "new"
    assert status_region_payload["items"][0]["region"] == "global"


@pytest.mark.asyncio
async def test_news_filter_options_list_distinct_statuses_and_regions(
    client: AsyncClient,
) -> None:
    response = await client.get("/news/filter-options")

    assert response.status_code == 200
    assert response.json() == {
        "statuses": ["clustered", "new"],
        "regions": ["global", "us"],
    }


@pytest.mark.asyncio
async def test_news_domains_lists_distinct_article_domains_from_all_news(
    client: AsyncClient,
) -> None:
    response = await client.get("/news/domains")

    assert response.status_code == 200
    assert response.json()["items"] == [
        "markets.example.net",
        "oil.example.org",
        "www.example.com",
    ]


@pytest.mark.asyncio
async def test_news_detail_includes_article_text_metadata_entities_and_clusters(
    client: AsyncClient,
) -> None:
    response = await client.get("/news/news_1")

    assert response.status_code == 200
    payload = response.json()
    assert payload["id"] == "news_1"
    assert payload["snippet"] == "Policy makers leaned less hawkish in the latest statement."
    assert payload["raw_content"] == "Full article text about the Federal Reserve policy path."
    assert payload["full_text_available"] is True
    assert payload["full_text_extraction_status"] == "extracted"
    assert payload["entities"][0]["normalized_name"] == "Federal Reserve"
    assert payload["clusters"][0]["event_cluster_id"] == "evt_1"


@pytest.mark.asyncio
async def test_event_detail_includes_timeline_analysis_investigation_and_market_moves(
    client: AsyncClient,
) -> None:
    response = await client.get("/events/evt_1")

    assert response.status_code == 200
    payload = response.json()
    assert payload["id"] == "evt_1"
    assert payload["timeline"][0]["news_item_id"] == "news_1"
    assert payload["timeline"][0]["title"] == "Fed signals a slower rate path"
    assert payload["timeline"][0]["source_name"] == "Federal Reserve"
    assert payload["score_history"][0]["score_breakdown"]["market_move_score"] == 72
    assert payload["llm_runs"][0]["id"] == "llm_1"
    assert payload["llm_runs"][0]["result"]["summary"] == "Less hawkish Fed path."
    assert payload["latest_investigation"]["id"] == "inv_1"
    assert payload["latest_investigation"]["result"]["suggested_action"] == (
        "monitor duration exposure"
    )
    assert [
        (
            move["id"],
            move["asset_symbol"],
            move["exchange"],
            move["timestamp"],
            move["price_change_pct"],
        )
        for move in payload["market_moves"]
    ] == [
        ("move_1", "SPY", "NYSE", "2026-05-29T13:10:00", 1.7),
        ("move_alt_exchange", "SPY", "ARCA", "2026-05-29T13:07:00", 1.4),
    ]


@pytest.mark.asyncio
async def test_related_news_summary_reports_missing_full_text(client: AsyncClient) -> None:
    response = await client.post(
        "/events/evt_newer_report/related-news-summary",
        headers=AUTH_HEADERS,
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "no_full_text"
    assert payload["event_id"] == "evt_newer_report"
    assert payload["language"] is None
    assert payload["summary"] is None
    assert payload["news_item_count"] == 1
    assert payload["full_text_item_count"] == 0
    assert "full article text" in payload["message"]


@pytest.mark.asyncio
async def test_related_news_summary_uses_llm_and_persists_run(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeProvider:
        async def summarize_related_news(self, prompt: str):
            assert "Full article text about the Federal Reserve policy path." in prompt
            assert "Treasury yields fall after jobs report" in prompt
            assert '"language": "en"' in prompt
            assert "counting only articles with full text" in prompt
            return (
                LLMRelatedNewsSummary(
                    language="en",
                    summary="The Fed news points to a less hawkish policy path.",
                    digest_bullets=[
                        "Full text supports a softer Fed policy signal.",
                        "Related jobs-report context adds rates pressure relief.",
                    ],
                    why_it_matters="A softer policy path can support duration and equities.",
                    caveats=["One related item only has title/snippet context."],
                ),
                {"prompt_tokens": 123, "completion_tokens": 45, "total_tokens": 168},
            )

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr(event_service, "llm_provider", lambda _config: FakeProvider())

    response = await client.post(
        "/events/evt_1/related-news-summary",
        headers=AUTH_HEADERS,
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "generated"
    assert payload["event_id"] == "evt_1"
    assert payload["language"] == "en"
    assert payload["summary"] == "The Fed news points to a less hawkish policy path."
    assert payload["digest_bullets"][0] == "Full text supports a softer Fed policy signal."
    assert payload["why_it_matters"] == "A softer policy path can support duration and equities."
    assert payload["caveats"] == ["One related item only has title/snippet context."]
    assert payload["news_item_count"] == 3
    assert payload["full_text_item_count"] == 1
    assert payload["run_id"]
    assert payload["usage"]["total_tokens"] == 168


@pytest.mark.asyncio
async def test_related_news_summary_uses_dominant_native_language_for_mixed_articles(
    multilingual_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeProvider:
        async def summarize_related_news(self, prompt: str):
            assert "Ngân hàng Nhà nước công bố định hướng điều hành tiền tệ mới." in prompt
            assert "Cổ phiếu ngân hàng tăng khi nhà đầu tư" in prompt
            assert "Vietnamese bank shares rose after the central bank policy update." in prompt
            assert prompt.count('"language": "vi"') == 2
            assert prompt.count('"language": "en"') == 1
            assert "highest-scored full-text source to break a count tie" in prompt
            return (
                LLMRelatedNewsSummary(
                    language="VI",
                    summary="Các bài viết cho thấy chính sách mới hỗ trợ tâm lý thị trường.",
                    digest_bullets=["Cổ phiếu ngân hàng tăng sau thông báo."],
                    why_it_matters="Định hướng mới có thể ảnh hưởng thanh khoản và định giá.",
                    caveats=["Phản ứng dài hạn của thị trường vẫn chưa rõ ràng."],
                ),
                {"prompt_tokens": 210, "completion_tokens": 70, "total_tokens": 280},
            )

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr(event_service, "llm_provider", lambda _config: FakeProvider())

    response = await multilingual_client.post(
        "/events/evt_multilingual/related-news-summary",
        headers=AUTH_HEADERS,
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "generated"
    assert payload["language"] == "vi"
    assert payload["summary"].startswith("Các bài viết")
    assert payload["digest_bullets"] == ["Cổ phiếu ngân hàng tăng sau thông báo."]
    assert payload["full_text_item_count"] == 3


@pytest.mark.asyncio
async def test_related_news_summary_missing_event_returns_404(client: AsyncClient) -> None:
    response = await client.post(
        "/events/missing/related-news-summary",
        headers=AUTH_HEADERS,
    )

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_discussion_chat_is_authenticated(client: AsyncClient) -> None:
    response = await client.post(
        "/discussion/chat",
        json={"timeframe": "24h", "messages": [{"role": "user", "content": "Fed?"}]},
    )

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_discussion_chat_validates_the_final_message(client: AsyncClient) -> None:
    response = await client.post(
        "/discussion/chat",
        json={
            "timeframe": "24h",
            "messages": [{"role": "assistant", "content": "What would you like to know?"}],
        },
        headers=AUTH_HEADERS,
    )

    assert response.status_code == 422

    too_many_messages = await client.post(
        "/discussion/chat",
        json={
            "timeframe": "24h",
            "messages": [{"role": "user", "content": f"Question {index}"} for index in range(21)],
        },
        headers=AUTH_HEADERS,
    )
    assert too_many_messages.status_code == 422


@pytest.mark.asyncio
async def test_discussion_chat_returns_no_context_without_calling_providers(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Without an LLM key the fixed-timeframe conflict check is skipped too.
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setattr(app.state.settings, "openrouter_api_key", None)
    monkeypatch.setattr(
        discussion_service,
        "embedding_provider",
        lambda _config: pytest.fail("embedding provider should not be called"),
    )
    response = await client.post(
        "/discussion/chat",
        json={
            "timeframe": "24h",
            "messages": [{"role": "user", "content": "What happened?"}],
        },
        headers=AUTH_HEADERS,
    )

    assert response.status_code == 200
    body = response.json()
    window = body.pop("context_window")
    assert body == {
        "status": "no_context",
        "answer": discussion_service.NO_CONTEXT_MESSAGE,
        "sources": [],
    }
    assert (window["label"], window["source"], window["end"]) == (
        "last 24 hours",
        "selected",
        None,
    )


@pytest.mark.asyncio
async def test_discussion_chat_uses_semantic_context_and_does_not_persist_run(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeEmbeddingProvider:
        async def embed(self, texts: list[str]) -> list[list[float]]:
            assert texts == ["What did rates do?\nWhat does that mean for equities?"]
            return [[0.1] * 1536]

    class FakeLLMProvider:
        async def answer_discussion(self, prompt: str):
            assert "Full article text about the Federal Reserve policy path." in prompt
            assert "Labor data eased rates pressure." in prompt
            assert "Older oil supply analysis" not in prompt
            assert "What did rates do?" in prompt
            assert "What does that mean for equities?" in prompt
            assert "Write the answer field in Markdown with short paragraphs." in prompt
            assert "use a Markdown list with one item per line" in prompt
            return (
                LLMDiscussionAnswer(
                    answer="The articles describe a less hawkish policy path.",
                    cited_article_ids=["news_1", "not-a-retrieved-article"],
                ),
                {"total_tokens": 120},
            )

    settings = app.state.settings
    settings.embeddings.provider = "openai"
    settings.embeddings.model = "text-embedding-3-small"
    settings.embeddings.version = "1"
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr(
        discussion_service,
        "utcnow",
        lambda: datetime(2026, 5, 30, 12, 0, tzinfo=UTC),
    )
    monkeypatch.setattr(
        discussion_service,
        "embedding_provider",
        lambda _config: FakeEmbeddingProvider(),
    )
    monkeypatch.setattr(
        discussion_service,
        "llm_provider",
        lambda _config: FakeLLMProvider(),
    )

    before = await client.get("/maintenance/llm-runs")
    response = await client.post(
        "/discussion/chat",
        json={
            "timeframe": "24h",
            "messages": [
                {"role": "user", "content": "What did rates do?"},
                {"role": "assistant", "content": "They eased after the report."},
                {"role": "user", "content": "What does that mean for equities?"},
            ],
        },
        headers=AUTH_HEADERS,
    )
    after = await client.get("/maintenance/llm-runs")

    assert response.status_code == 200
    assert response.json()["status"] == "answered"
    assert response.json()["answer"] == "The articles describe a less hawkish policy path."
    assert [source["id"] for source in response.json()["sources"]] == ["news_1"]
    assert response.json()["sources"][0]["url"] == "https://www.example.com/news"
    assert before.json()["total"] == after.json()["total"] == 1


DISCUSSION_NOW = datetime(2026, 5, 30, 12, 0, tzinfo=UTC)  # 19:00 in Ho Chi Minh City


def _patch_discussion_providers(
    monkeypatch: pytest.MonkeyPatch,
    *,
    timeframe: LLMDiscussionTimeframe,
    embedded_texts: list[str],
    timeframe_prompts: list[str],
    answer_prompts: list[str],
    now: datetime = DISCUSSION_NOW,
    timeframe_error: Exception | None = None,
) -> None:
    class FakeEmbeddingProvider:
        async def embed(self, texts: list[str]) -> list[list[float]]:
            embedded_texts.extend(texts)
            return [[0.1] * 1536]

    class FakeLLMProvider:
        async def infer_discussion_timeframe(self, prompt: str):
            timeframe_prompts.append(prompt)
            if timeframe_error is not None:
                raise timeframe_error
            return timeframe, {"total_tokens": 20}

        async def answer_discussion(self, prompt: str):
            answer_prompts.append(prompt)
            return (
                LLMDiscussionAnswer(answer="Oil supply tightened.", cited_article_ids=[]),
                {"total_tokens": 50},
            )

    settings = app.state.settings
    settings.embeddings.provider = "openai"
    settings.embeddings.model = "text-embedding-3-small"
    settings.embeddings.version = "1"
    monkeypatch.setattr(settings.bot, "timezone", "Asia/Ho_Chi_Minh")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr(discussion_service, "utcnow", lambda: now)
    monkeypatch.setattr(
        discussion_service, "embedding_provider", lambda _config: FakeEmbeddingProvider()
    )
    monkeypatch.setattr(discussion_service, "llm_provider", lambda _config: FakeLLMProvider())


def _llm_period(
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    start_hours_ago: int | None = None,
    end_hours_ago: int | None = None,
    search_query: str = "Oil supply",
) -> LLMDiscussionTimeframe:
    return LLMDiscussionTimeframe(
        start_date=start_date,
        end_date=end_date,
        start_hours_ago=start_hours_ago,
        end_hours_ago=end_hours_ago,
        search_query=search_query,
    )


async def _auto_discussion(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    *,
    period: LLMDiscussionTimeframe,
    question: str,
    now: datetime = DISCUSSION_NOW,
    previous_window: tuple[datetime, datetime | None] | None = None,
) -> tuple[dict[str, Any], list[str], list[str], list[str]]:
    embedded_texts: list[str] = []
    timeframe_prompts: list[str] = []
    answer_prompts: list[str] = []
    _patch_discussion_providers(
        monkeypatch,
        timeframe=period,
        embedded_texts=embedded_texts,
        timeframe_prompts=timeframe_prompts,
        answer_prompts=answer_prompts,
        now=now,
    )
    payload: dict[str, object] = {
        "timeframe": "auto",
        "messages": [{"role": "user", "content": question}],
    }
    if previous_window is not None:
        payload["previous_window_start"] = previous_window[0].isoformat()
        if previous_window[1] is not None:
            payload["previous_window_end"] = previous_window[1].isoformat()
    response = await client.post("/discussion/chat", json=payload, headers=AUTH_HEADERS)
    assert response.status_code == 200
    return response.json(), embedded_texts, timeframe_prompts, answer_prompts


def _prompt_stories(prompt: str) -> list[dict[str, Any]]:
    return json.loads(prompt.split("Stories: ", 1)[1])


def _prompt_article_ids(prompt: str) -> set[str]:
    return {
        article["id"] for story in _prompt_stories(prompt) for article in story["articles"]
    }


def _window(body: dict[str, Any]) -> tuple[datetime, datetime | None, str, str]:
    window = body["context_window"]
    return (
        datetime.fromisoformat(window["start"]),
        datetime.fromisoformat(window["end"]) if window["end"] else None,
        window["label"],
        window["source"],
    )


@pytest.mark.asyncio
async def test_discussion_chat_auto_timeframe_uses_llm_window_and_query(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body, embedded_texts, timeframe_prompts, answer_prompts = await _auto_discussion(
        client,
        monkeypatch,
        period=_llm_period(start_hours_ago=168, end_hours_ago=0, search_query="Oil supply news"),
        question="Oil supply news last week",
    )

    assert body["answer"] == "Oil supply tightened."
    assert _window(body) == (
        DISCUSSION_NOW - timedelta(hours=168),
        None,
        "last 7 days",
        "inferred",
    )
    # The LLM's rewritten query, without the period words, drives semantic retrieval.
    assert embedded_texts == ["Oil supply news"]
    prompt = timeframe_prompts[0]
    assert "Oil supply news last week" in prompt
    assert (
        "Current time: Saturday 2026-05-30 12:00 UTC "
        "(Saturday 2026-05-30 19:00 Asia/Ho_Chi_Minh)"
    ) in prompt
    assert "- yesterday: Friday 2026-05-29" in prompt
    assert "Future horizons are topics" in prompt
    assert "3D printing" in prompt
    # A 3-day-old article falls inside the inferred week but outside the 24h default.
    assert "Older oil supply analysis" in answer_prompts[0]


@pytest.mark.asyncio
async def test_discussion_chat_auto_timeframe_falls_back_to_24h_and_says_so(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body, _embedded, _timeframe_prompts, answer_prompts = await _auto_discussion(
        client,
        monkeypatch,
        period=_llm_period(search_query="What moved oil supply?"),
        question="What moved oil supply?",
    )

    assert _window(body)[2:] == ("last 24 hours", "fallback")
    assert str(body["answer"]).startswith("Oil supply tightened.\n\n_No time period found")
    assert "last 24 hours" in str(body["answer"])
    assert "news_3" not in _prompt_article_ids(answer_prompts[0])


@pytest.mark.asyncio
async def test_discussion_chat_auto_timeframe_bounds_yesterday_to_local_calendar_day(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body, _embedded, _timeframe_prompts, answer_prompts = await _auto_discussion(
        client,
        monkeypatch,
        period=_llm_period(start_date="2026-05-29", end_date="2026-05-29", search_query="Rates"),
        question="What happened with rates yesterday?",
    )

    # Local midnights in Ho Chi Minh City (UTC+7).
    assert _window(body) == (
        datetime(2026, 5, 28, 17, 0, tzinfo=UTC),
        datetime(2026, 5, 29, 17, 0, tzinfo=UTC),
        "Friday 2026-05-29",
        "inferred",
    )
    article_ids = _prompt_article_ids(answer_prompts[0])
    # Published 13:00 UTC on May 29 (20:00 local): yesterday.
    assert "news_1" in article_ids
    # Fetched 09:00 UTC on May 30 (16:00 local): today, so excluded before ranking.
    assert "news_2" not in article_ids


@pytest.mark.asyncio
async def test_discussion_chat_auto_timeframe_uses_the_actual_local_date_late_at_night(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    late_night = datetime(2026, 5, 30, 16, 20, tzinfo=UTC)  # 23:20 local
    body, _embedded, timeframe_prompts, _answer_prompts = await _auto_discussion(
        client,
        monkeypatch,
        period=_llm_period(start_date="2026-05-29", end_date="2026-05-29"),
        question="Oil supply yesterday?",
        now=late_night,
    )

    assert "- today: Saturday 2026-05-30" in timeframe_prompts[0]
    assert _window(body)[:3] == (
        datetime(2026, 5, 28, 17, 0, tzinfo=UTC),
        datetime(2026, 5, 29, 17, 0, tzinfo=UTC),
        "Friday 2026-05-29",
    )


@pytest.mark.asyncio
async def test_discussion_chat_auto_timeframe_counts_rolling_spans_from_the_actual_time(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    just_after_noon = datetime(2026, 5, 30, 5, 1, tzinfo=UTC)  # 12:01 local
    body, _embedded, _timeframe_prompts, _answer_prompts = await _auto_discussion(
        client,
        monkeypatch,
        period=_llm_period(start_hours_ago=1, end_hours_ago=0),
        question="Oil supply in the last hour?",
        now=just_after_noon,
    )

    assert _window(body) == (
        datetime(2026, 5, 30, 4, 1, tzinfo=UTC),
        None,
        "last hour",
        "inferred",
    )


@pytest.mark.asyncio
async def test_discussion_chat_auto_timeframe_labels_calendar_periods_up_to_now(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body, _embedded, _timeframe_prompts, _answer_prompts = await _auto_discussion(
        client,
        monkeypatch,
        period=_llm_period(start_date="2026-05-28", end_date=None),
        question="Oil supply since Thursday?",
    )

    assert _window(body) == (
        datetime(2026, 5, 27, 17, 0, tzinfo=UTC),
        None,
        "Thursday 2026-05-28 to now",
        "inferred",
    )


@pytest.mark.asyncio
async def test_discussion_chat_auto_timeframe_carries_previous_window(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    previous = (DISCUSSION_NOW - timedelta(hours=168), DISCUSSION_NOW - timedelta(hours=48))
    body, embedded_texts, timeframe_prompts, answer_prompts = await _auto_discussion(
        client,
        monkeypatch,
        period=_llm_period(search_query="Oil supply outlook"),
        question="And the outlook?",
        previous_window=previous,
    )

    assert _window(body) == (*previous, "7 days to 2 days ago", "carried")
    assert body["answer"] == "Oil supply tightened."
    assert (
        "Previous search window: 7 days to 2 days ago "
        "(from 2026-05-23 19:00 to 2026-05-28 19:00 local time)"
    ) in timeframe_prompts[0]
    assert embedded_texts == ["Oil supply outlook"]
    assert "news_3" in _prompt_article_ids(answer_prompts[0])
    assert "news_1" not in _prompt_article_ids(answer_prompts[0])


@pytest.mark.asyncio
async def test_discussion_chat_auto_timeframe_bounds_older_periods_before_ranking(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body, embedded_texts, _timeframe_prompts, answer_prompts = await _auto_discussion(
        client,
        monkeypatch,
        period=_llm_period(start_hours_ago=168, end_hours_ago=48),
        question="And the days before that?",
    )

    assert _window(body)[2:] == ("7 days to 2 days ago", "inferred")
    assert embedded_texts == ["Oil supply"]
    # Recent articles are filtered out before ranking, so they cannot crowd out the
    # older period the follow-up asked about.
    article_ids = _prompt_article_ids(answer_prompts[0])
    assert "news_3" in article_ids
    assert {"news_1", "news_2", "news_newer_report"}.isdisjoint(article_ids)
    # news_3 belongs to evt_1, whose current headline and summary come from later
    # articles; a past period gets only the in-period outlet count.
    story = next(
        story
        for story in _prompt_stories(answer_prompts[0])
        if any(article["id"] == "news_3" for article in story["articles"])
    )
    assert story["event"] == {"outlets_in_period": 1}
    assert "Policy makers leaned less hawkish." not in answer_prompts[0]


@pytest.mark.asyncio
async def test_discussion_chat_auto_timeframe_caps_long_lookbacks(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app.state.settings.discussion, "max_days", 30)
    body, _embedded, timeframe_prompts, _answer_prompts = await _auto_discussion(
        client,
        monkeypatch,
        period=_llm_period(start_hours_ago=8_760, end_hours_ago=0),
        question="Gold performance this year",
    )

    assert _window(body) == (
        DISCUSSION_NOW - timedelta(days=30),
        None,
        "last 30 days",
        "inferred",
    )
    assert str(body["answer"]).endswith(
        "_Searched the last 30 days, as far back as the window goes._"
    )
    assert "Longest searchable period: the last 30 days" in timeframe_prompts[0]


@pytest.mark.asyncio
async def test_discussion_chat_reports_periods_older_than_the_max_window(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app.state.settings.discussion, "max_days", 7)
    body, embedded_texts, _timeframe_prompts, answer_prompts = await _auto_discussion(
        client,
        monkeypatch,
        period=_llm_period(start_hours_ago=336, end_hours_ago=168),
        question="Oil supply two weeks ago?",
    )

    assert body == {
        "status": "no_context",
        "answer": (
            "I can only search the last 7 days of coverage, so "
            "14 days to 7 days ago is out of range."
        ),
        "sources": [],
        "context_window": None,
    }
    assert embedded_texts == []
    assert answer_prompts == []


@pytest.mark.asyncio
async def test_discussion_chat_clips_periods_partly_older_than_the_max_window(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app.state.settings.discussion, "max_days", 7)
    body, _embedded, _timeframe_prompts, _answer_prompts = await _auto_discussion(
        client,
        monkeypatch,
        period=_llm_period(start_hours_ago=336, end_hours_ago=48),
        question="Oil supply from two weeks ago until two days ago?",
    )

    assert _window(body) == (
        DISCUSSION_NOW - timedelta(days=7),
        DISCUSSION_NOW - timedelta(hours=48),
        "7 days to 2 days ago",
        "inferred",
    )
    assert str(body["answer"]).endswith(
        "_Searched 7 days to 2 days ago, as far back as the window goes._"
    )


@pytest.mark.asyncio
async def test_discussion_chat_clamps_carried_window_to_configured_max(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app.state.settings.discussion, "max_days", 7)
    body, _embedded, _timeframe_prompts, _answer_prompts = await _auto_discussion(
        client,
        monkeypatch,
        period=_llm_period(),
        question="And oil?",
        previous_window=(DISCUSSION_NOW - timedelta(days=90), None),
    )

    assert _window(body) == (
        DISCUSSION_NOW - timedelta(days=7),
        None,
        "last 7 days",
        "carried",
    )


async def _fixed_discussion(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    *,
    timeframe: str,
    period: LLMDiscussionTimeframe,
    question: str,
    timeframe_error: Exception | None = None,
) -> tuple[dict[str, Any], list[str], list[str]]:
    embedded_texts: list[str] = []
    timeframe_prompts: list[str] = []
    _patch_discussion_providers(
        monkeypatch,
        timeframe=period,
        embedded_texts=embedded_texts,
        timeframe_prompts=timeframe_prompts,
        answer_prompts=[],
        timeframe_error=timeframe_error,
    )
    response = await client.post(
        "/discussion/chat",
        json={"timeframe": timeframe, "messages": [{"role": "user", "content": question}]},
        headers=AUTH_HEADERS,
    )
    assert response.status_code == 200
    return response.json(), embedded_texts, timeframe_prompts


@pytest.mark.asyncio
async def test_discussion_chat_flags_a_fixed_timeframe_that_misses_the_asked_period(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body, embedded_texts, timeframe_prompts = await _fixed_discussion(
        client,
        monkeypatch,
        timeframe="24h",
        period=_llm_period(start_hours_ago=168, end_hours_ago=0),
        question="Oil price last week",
    )

    # The selected window still decides the search; the question only adds a note.
    assert _window(body)[2:] == ("last 24 hours", "selected")
    assert embedded_texts == ["Oil price last week"]
    assert len(timeframe_prompts) == 1
    assert body["answer"] == (
        "Oil supply tightened.\n\n_Your question mentions the last 7 days, but the "
        "timeframe is set to the last 24 hours, so only part of that period was searched. "
        "Switch to Auto or a wider timeframe to include it._"
    )


@pytest.mark.asyncio
async def test_discussion_chat_flags_an_asked_period_wholly_outside_the_fixed_timeframe(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body, _embedded, _timeframe_prompts = await _fixed_discussion(
        client,
        monkeypatch,
        timeframe="24h",
        period=_llm_period(start_date="2026-05-27", end_date="2026-05-27"),
        question="Oil supply on Wednesday?",
    )

    assert str(body["answer"]).endswith(
        "_Your question mentions Wednesday 2026-05-27, but the timeframe is set to the "
        "last 24 hours, so that period wasn't searched. Switch to Auto or a wider "
        "timeframe to include it._"
    )


@pytest.mark.parametrize(
    ("timeframe", "period"),
    [
        # "today" (since 00:00 local, 19 hours ago) sits inside the last 24 hours.
        ("24h", _llm_period(start_date="2026-05-30", end_date=None)),
        # Narrower periods inside a wider fixed window are already searched.
        ("30d", _llm_period(start_hours_ago=168, end_hours_ago=0)),
        # No period named.
        ("24h", _llm_period()),
    ],
)
@pytest.mark.asyncio
async def test_discussion_chat_does_not_flag_periods_the_fixed_timeframe_covers(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    timeframe: str,
    period: LLMDiscussionTimeframe,
) -> None:
    body, _embedded, _timeframe_prompts = await _fixed_discussion(
        client, monkeypatch, timeframe=timeframe, period=period, question="Oil supply?"
    )

    assert body["answer"] == "Oil supply tightened."


@pytest.mark.asyncio
async def test_discussion_chat_answers_without_a_note_when_the_conflict_check_fails(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body, _embedded, timeframe_prompts = await _fixed_discussion(
        client,
        monkeypatch,
        timeframe="24h",
        period=_llm_period(),
        question="Oil price last week",
        timeframe_error=RuntimeError("provider down"),
    )

    assert len(timeframe_prompts) == 1
    assert body["status"] == "answered"
    assert body["answer"] == "Oil supply tightened."


@pytest.mark.asyncio
async def test_discussion_settings_default_max_window_to_article_retention(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = app.state.settings
    monkeypatch.setattr(settings.discussion, "max_days", None)
    monkeypatch.setattr(settings.retention, "normalized_news_items_days", 180)
    monkeypatch.setattr(settings.discussion, "event_limit", 6)
    monkeypatch.setattr(settings.discussion, "articles_per_event", 2)
    monkeypatch.setattr(settings.discussion, "article_text_chars", 6_000)

    response = await client.get("/discussion/settings", headers=AUTH_HEADERS)
    assert response.status_code == 200
    assert response.json() == {
        "max_window_days": 180,
        "event_limit": 6,
        "articles_per_event": 2,
        "article_text_chars": 6_000,
    }

    monkeypatch.setattr(settings.discussion, "max_days", 45)
    response = await client.get("/discussion/settings", headers=AUTH_HEADERS)
    assert response.json()["max_window_days"] == 45


@pytest.mark.asyncio
async def test_discussion_chat_max_timeframe_and_event_limits_follow_settings(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    embedded_texts: list[str] = []
    answer_prompts: list[str] = []
    _patch_discussion_providers(
        monkeypatch,
        timeframe=_llm_period(search_query="unused"),
        embedded_texts=embedded_texts,
        timeframe_prompts=[],
        answer_prompts=answer_prompts,
    )
    monkeypatch.setattr(app.state.settings.discussion, "max_days", 90)
    monkeypatch.setattr(app.state.settings.discussion, "event_limit", 1)
    monkeypatch.setattr(app.state.settings.discussion, "articles_per_event", 1)
    monkeypatch.setattr(app.state.settings.discussion, "article_text_chars", 20)

    response = await client.post(
        "/discussion/chat",
        json={
            "timeframe": "max",
            "messages": [{"role": "user", "content": "Oil supply"}],
        },
        headers=AUTH_HEADERS,
    )

    assert response.status_code == 200
    assert _window(response.json()) == (
        DISCUSSION_NOW - timedelta(days=90),
        None,
        "last 90 days",
        "selected",
    )
    assert embedded_texts == ["Oil supply"]
    stories = _prompt_stories(answer_prompts[0])
    assert len(stories) == 1
    assert len(stories[0]["articles"]) == 1
    assert len(stories[0]["articles"][0]["text"]) <= 20


@pytest.mark.asyncio
async def test_discussion_chat_rejects_previous_window_end_before_its_start(
    client: AsyncClient,
) -> None:
    response = await client.post(
        "/discussion/chat",
        json={
            "timeframe": "auto",
            "messages": [{"role": "user", "content": "And gold?"}],
            "previous_window_start": "2026-05-29T00:00:00Z",
            "previous_window_end": "2026-05-28T00:00:00Z",
        },
        headers=AUTH_HEADERS,
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_discussion_chat_reports_missing_embedding_configuration(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = app.state.settings
    settings.embeddings.provider = "openai"
    settings.embeddings.model = "text-embedding-3-small"
    settings.embeddings.version = "1"
    settings.openrouter_api_key = None
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setattr(
        discussion_service,
        "utcnow",
        lambda: datetime(2026, 5, 30, 12, 0, tzinfo=UTC),
    )

    response = await client.post(
        "/discussion/chat",
        json={"timeframe": "24h", "messages": [{"role": "user", "content": "Fed?"}]},
        headers=AUTH_HEADERS,
    )

    assert response.status_code == 503
    assert "required for discussion retrieval" in response.json()["detail"]


@pytest.mark.asyncio
async def test_related_news_summary_requires_write_auth(client: AsyncClient) -> None:
    response = await client.post("/events/evt_1/related-news-summary")

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_market_moves_endpoint_serializes_recent_moves(client: AsyncClient) -> None:
    response = await client.get("/market/moves?limit=2")

    assert response.status_code == 200
    payload = response.json()
    assert payload["total"] == 2
    assert {item["id"] for item in payload["items"]} == {"move_1", "move_unrelated"}
    spy_move = next(item for item in payload["items"] if item["id"] == "move_1")
    assert spy_move == {
        "id": "move_1",
        "asset_symbol": "SPY",
        "asset_class": "equity",
        "exchange": "NYSE",
        "timestamp": "2026-05-29T13:10:00",
        "window": "1h",
        "price_change_pct": 1.7,
        "volume_change_pct": 22.5,
        "value_traded_change_pct": None,
        "z_score": None,
        "created_at": spy_move["created_at"],
    }
    assert "_sa_instance_state" not in spy_move


@pytest.mark.asyncio
async def test_source_health_endpoint_reports_status_latency_and_daily_counts(
    client: AsyncClient,
) -> None:
    response = await client.get("/sources/health")

    assert response.status_code == 200
    payload = response.json()
    assert payload["total"] == 1
    source = payload["items"][0]
    assert source["source_id"] == "src_1"
    assert source["name"] == "Federal Reserve"
    assert source["health_status"] == "healthy"
    assert source["latest_status"] == "success"
    assert source["average_latency_ms"] == 120
    assert source["consecutive_failure_count"] == 0
    assert source["daily_item_counts"] == [{"date": RECENT_DAY, "count": 5}]


@pytest.mark.asyncio
async def test_source_health_endpoint_reports_disabled_sources_as_disabled(
    client: AsyncClient,
) -> None:
    response = await client.post("/sources/src_1/disable", headers=AUTH_HEADERS)
    assert response.status_code == 200

    health = await client.get("/sources/health")

    assert health.status_code == 200
    source = health.json()["items"][0]
    assert source["enabled"] is False
    assert source["health_status"] == "disabled"


@pytest.mark.asyncio
async def test_source_preview_parses_rss_without_writing_fetch_logs(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from api_server.app.services import sources as source_service

    async def fake_preview_source_url(
        *, url: str, source_type: str, limit: int
    ) -> SourcePreviewResult:
        assert url == "https://example.com/feed.xml"
        assert source_type == "rss"
        assert limit == 10
        return SourcePreviewResult.from_rss(
            url=url,
            source_type=source_type,
            http_status=200,
            duration_ms=12,
            body="""<?xml version="1.0" encoding="UTF-8"?>
            <rss version="2.0"><channel><item>
              <title>Oil jumps on shipping disruption</title>
              <link>https://example.com/oil</link>
              <description>Brent rises after a tanker incident.</description>
              <pubDate>Mon, 25 May 2026 03:00:00 GMT</pubDate>
              <guid>oil-1</guid>
            </item></channel></rss>""",
            limit=limit,
        )

    monkeypatch.setattr(source_service, "preview_source_url", fake_preview_source_url)

    before_logs = await client.get("/source-fetch-logs")
    response = await client.post(
        "/sources/preview",
        headers=AUTH_HEADERS,
        json={"url": "https://example.com/feed.xml", "source_type": "rss", "limit": 10},
    )
    after_logs = await client.get("/source-fetch-logs")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "success"
    assert payload["http_status"] == 200
    assert payload["item_count"] == 1
    assert payload["items"][0]["title"] == "Oil jumps on shipping disruption"
    assert payload["items"][0]["url"] == "https://example.com/oil"
    assert payload["items"][0]["description"] == "Brent rises after a tanker incident."
    assert before_logs.json()["total"] == after_logs.json()["total"] == 1


@pytest.mark.asyncio
async def test_source_preview_reports_blocked_fetch_without_db_writes(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from api_server.app.services import sources as source_service

    async def fake_preview_source_url(
        *, url: str, source_type: str, limit: int
    ) -> SourcePreviewResult:
        return SourcePreviewResult(
            status="error",
            url=url,
            source_type=source_type,
            http_status=403,
            duration_ms=8,
            item_count=0,
            items=[],
            error_message="HTTPStatusError: forbidden",
        )

    monkeypatch.setattr(source_service, "preview_source_url", fake_preview_source_url)

    before_logs = await client.get("/source-fetch-logs")
    response = await client.post(
        "/sources/preview",
        headers=AUTH_HEADERS,
        json={"url": "https://example.com/blocked.xml", "source_type": "rss"},
    )
    after_logs = await client.get("/source-fetch-logs")

    assert response.status_code == 200
    assert response.json()["status"] == "error"
    assert response.json()["http_status"] == 403
    assert "forbidden" in response.json()["error_message"]
    assert before_logs.json()["total"] == after_logs.json()["total"] == 1


@pytest.mark.asyncio
async def test_source_article_preview_extracts_and_caps_text(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from api_server.app.services import sources as source_service

    async def fake_preview_article_url(
        *,
        url: str,
        fallback_snippet: str | None,
        fallback_title: str | None,
        max_chars: int,
        source_type: str | None,
    ) -> ArticlePreviewResult:
        assert url == "https://example.com/oil"
        assert fallback_snippet == "RSS fallback"
        assert fallback_title == "Oil title"
        assert max_chars == 20
        assert source_type == "rss"
        return ArticlePreviewResult.from_text(
            url=url,
            http_status=200,
            duration_ms=15,
            text="Readable article text from the publisher",
            max_chars=max_chars,
        )

    monkeypatch.setattr(source_service, "preview_article_url", fake_preview_article_url)

    response = await client.post(
        "/sources/preview/article",
        headers=AUTH_HEADERS,
        json={
            "url": "https://example.com/oil",
            "fallback_snippet": "RSS fallback",
            "fallback_title": "Oil title",
            "source_type": "rss",
            "max_chars": 20,
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "success"
    assert payload["http_status"] == 200
    assert payload["text"] == "Readable article tex"
    assert payload["text_length"] == len("Readable article text from the publisher")
    assert payload["truncated"] is True


@pytest.mark.asyncio
async def test_source_preview_rejects_missing_or_invalid_url(client: AsyncClient) -> None:
    response = await client.post(
        "/sources/preview",
        headers=AUTH_HEADERS,
        json={"url": "", "source_type": "rss"},
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_maintenance_observability_endpoints_return_costs_and_pipeline_metrics(
    client: AsyncClient,
) -> None:
    costs = await client.get("/maintenance/llm-costs")

    assert costs.status_code == 200
    cost_payload = costs.json()
    assert cost_payload["daily"][0]["date"] == RECENT_DAY
    assert cost_payload["daily"][0]["total_tokens"] == 150
    assert cost_payload["weekly"]["total_tokens"] == 150
    assert cost_payload["by_model"][0]["model"] == "gpt-4o"
    assert cost_payload["by_analysis_type"][0]["analysis_type"] == "event_cluster"

    metrics = await client.get("/maintenance/pipeline-metrics")

    assert metrics.status_code == 200
    metric_payload = metrics.json()
    assert metric_payload["items"][0]["job_run_id"] == "jobrun_1"
    assert metric_payload["items"][0]["stages"][0]["stage_name"] == "poll_sources"
    assert metric_payload["items"][0]["stages"][0]["duration_ms"] == 1000


@pytest.mark.asyncio
async def test_event_stream_emits_heartbeat_and_existing_change_events(client: AsyncClient) -> None:
    async with client.stream("GET", "/events/stream?replay=true&limit=8") as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        body = ""
        async for chunk in response.aiter_text():
            body += chunk
            if body.count("\n\n") >= 8:
                break

    assert "event: heartbeat" in body
    assert "event: alert.created" in body
    assert "event: pipeline.completed" in body
    assert "event: command.updated" in body
    assert '"id":"alert_1"' in body
    assert '"id":"jobrun_1"' in body
    assert '"id":"cmd_1"' in body


@pytest.mark.asyncio
async def test_alert_controls_crud_acknowledge_and_channel_test_command(
    client: AsyncClient,
) -> None:
    created_channel = await client.post(
        "/alert-channels",
        headers=AUTH_HEADERS,
        json={
            "name": "Webhook",
            "channel_type": "webhook",
            "config": {"url": "https://hooks.example.test/alert"},
            "enabled": True,
            "is_default": False,
        },
    )
    assert created_channel.status_code == 201
    channel_id = created_channel.json()["id"]

    patched_channel = await client.patch(
        f"/alert-channels/{channel_id}",
        headers=AUTH_HEADERS,
        json={"enabled": False},
    )
    assert patched_channel.status_code == 200
    assert patched_channel.json()["enabled"] is False

    test_command = await client.post(
        f"/alert-channels/{channel_id}/test",
        headers=AUTH_HEADERS,
        json={"message": "hello"},
    )
    assert test_command.status_code == 201
    assert test_command.json()["command_type"] == "alert.test_channel"
    assert test_command.json()["payload"]["channel_id"] == channel_id

    created_rule = await client.post(
        "/alert-suppression-rules",
        headers=AUTH_HEADERS,
        json={
            "name": "Mute BTC",
            "rule_type": "entity_mute",
            "config": {"entities": ["BTC"]},
            "enabled": True,
        },
    )
    assert created_rule.status_code == 201
    rule_id = created_rule.json()["id"]

    patched_rule = await client.patch(
        f"/alert-suppression-rules/{rule_id}",
        headers=AUTH_HEADERS,
        json={"enabled": False},
    )
    assert patched_rule.status_code == 200
    assert patched_rule.json()["enabled"] is False

    acknowledged = await client.post("/alerts/alert_1/acknowledge", headers=AUTH_HEADERS)
    assert acknowledged.status_code == 200
    assert acknowledged.json()["acknowledged_at"] is not None

    dismissed = await client.post("/alerts/alert_1/dismiss", headers=AUTH_HEADERS)
    assert dismissed.status_code == 200
    assert dismissed.json()["suppression_reason"] == "dismissed"

    deleted_rule = await client.delete(
        f"/alert-suppression-rules/{rule_id}",
        headers=AUTH_HEADERS,
    )
    assert deleted_rule.status_code == 204

    deleted_channel = await client.delete(f"/alert-channels/{channel_id}", headers=AUTH_HEADERS)
    assert deleted_channel.status_code == 204


@pytest.mark.asyncio
async def test_ready_returns_503_when_database_check_fails() -> None:
    class BrokenReadinessSession:
        async def execute(self, _stmt):
            raise SQLAlchemyError("database unavailable")

    async def override_session():
        yield BrokenReadinessSession()

    app.state.settings = Settings(database_url="sqlite+aiosqlite:///:memory:")
    app.dependency_overrides[get_session] = override_session
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as test_client:
        response = await test_client.get("/ready")
    app.dependency_overrides.clear()

    assert response.status_code == 503
    assert response.json()["status"] == "not_ready"


@pytest.mark.asyncio
async def test_private_network_dashboard_origin_is_allowed(client: AsyncClient) -> None:
    response = await client.get("/health", headers={"Origin": "http://192.168.28.40:5173"})
    docker_response = await client.get(
        "/health", headers={"Origin": "http://192.168.28.40:3040"}
    )

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "http://192.168.28.40:5173"
    assert docker_response.status_code == 200
    assert (
        docker_response.headers["access-control-allow-origin"]
        == "http://192.168.28.40:3040"
    )


@pytest.mark.asyncio
async def test_dashboard_cors_origin_regex_is_configurable() -> None:
    test_app = create_app(
        Settings(
            database_url="sqlite+aiosqlite:///:memory:",
            api_cors_origin_regex=r"^https?://dashboard\.example\.test(:\d+)?$",
        )
    )
    async with AsyncClient(
        transport=ASGITransport(app=test_app), base_url="http://test"
    ) as test_client:
        response = await test_client.get(
            "/health", headers={"Origin": "https://dashboard.example.test:9443"}
        )

    assert response.status_code == 200
    assert (
        response.headers["access-control-allow-origin"]
        == "https://dashboard.example.test:9443"
    )


@pytest.mark.asyncio
async def test_dashboard_cors_origin_regex_is_loaded_for_default_app(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "api_server.app.main.load_settings",
        lambda: Settings(
            database_url="sqlite+aiosqlite:///:memory:",
            api_cors_origin_regex=r"^https?://ops-dashboard\.example\.test(:\d+)?$",
        ),
    )
    test_app = create_app()
    async with AsyncClient(
        transport=ASGITransport(app=test_app), base_url="http://test"
    ) as test_client:
        response = await test_client.get(
            "/health", headers={"Origin": "https://ops-dashboard.example.test:9443"}
        )

    assert response.status_code == 200
    assert (
        response.headers["access-control-allow-origin"]
        == "https://ops-dashboard.example.test:9443"
    )


@pytest.mark.asyncio
async def test_safe_configuration_and_command_endpoints(client: AsyncClient) -> None:
    created = await client.post(
        "/sources",
        headers=AUTH_HEADERS,
        json={
            "name": "CoinDesk",
            "url": "https://example.com/coindesk",
            "region": "crypto",
            "category": "crypto",
            "source_type": "rss",
            "language": "en",
            "source_score": 75,
            "polling_interval_seconds": 600,
        },
    )
    assert created.status_code == 201
    source_id = created.json()["id"]

    disabled = await client.post(f"/sources/{source_id}/disable", headers=AUTH_HEADERS)
    assert disabled.status_code == 200
    assert disabled.json()["enabled"] is False

    unauthenticated_bulk = await client.post("/sources/bulk-enabled", json={"enabled": False})
    assert unauthenticated_bulk.status_code == 401

    bulk_disabled = await client.post(
        "/sources/bulk-enabled",
        headers=AUTH_HEADERS,
        json={"enabled": False},
    )
    assert bulk_disabled.status_code == 200
    assert bulk_disabled.json()["total"] == 2
    assert all(row["enabled"] is False for row in bulk_disabled.json()["items"])

    bulk_enabled = await client.post(
        "/sources/bulk-enabled",
        headers=AUTH_HEADERS,
        json={"enabled": True},
    )
    assert bulk_enabled.status_code == 200
    assert bulk_enabled.json()["total"] == 2
    assert all(row["enabled"] is True for row in bulk_enabled.json()["items"])

    watchlist = await client.get("/watchlist")
    assert watchlist.status_code == 200
    assert watchlist.json()["items"][0]["symbol"] == "SPY"
    assert watchlist.json()["items"][0]["tier"] == "S"

    policy = await client.patch(
        "/settings/alert-policy",
        headers=AUTH_HEADERS,
        json={
            "immediate_threshold": 81,
            "watchlist_threshold": 56,
            "digest_threshold": 31,
            "default_channel": "telegram",
        },
    )
    assert policy.status_code == 200
    assert policy.json()["immediate_threshold"] == 81

    command = await client.post(
        "/bot/commands",
        headers=AUTH_HEADERS,
        json={"command_type": "source.quality.refresh", "payload": {}},
    )
    assert command.status_code == 201
    assert command.json()["status"] == "pending"

    listed = await client.get("/bot/commands")
    assert listed.status_code == 200
    assert listed.json()["items"][0]["command_type"] == "source.quality.refresh"

    cancelled = await client.post(
        f"/bot/commands/{command.json()['id']}/cancel",
        headers=AUTH_HEADERS,
    )
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"


@pytest.mark.asyncio
async def test_safe_configuration_mutations_normalize_tier_and_delete_watchlist(
    client: AsyncClient,
) -> None:
    patched_source = await client.patch(
        "/sources/src_1",
        headers=AUTH_HEADERS,
        json={
            "name": "Federal Reserve Watch",
            "url": "https://example.com/fed-watch",
            "category": "rates",
            "source_score": 95,
            "enabled": False,
        },
    )

    assert patched_source.status_code == 200
    assert patched_source.json()["name"] == "Federal Reserve Watch"
    assert patched_source.json()["category"] == "rates"
    assert patched_source.json()["asset_classes"] == ["rates"]
    assert patched_source.json()["enabled"] is False

    created_watch = await client.post(
        "/watchlist",
        headers=AUTH_HEADERS,
        json={
            "symbol": "btc",
            "name": "Bitcoin",
            "entity_type": "crypto",
            "tier": "s",
            "region": "global",
            "asset_class": "crypto",
            "aliases": ["digital gold"],
            "enabled": True,
        },
    )

    assert created_watch.status_code == 201
    assert created_watch.json()["tier"] == "S"
    assert created_watch.json()["market_data_resolution"] == {
        "status": "resolved",
        "provider": "binance",
        "provider_symbol": "BTCUSDT",
        "reason": None,
        "resolved_at": created_watch.json()["market_data_resolution"]["resolved_at"],
    }
    watch_id = created_watch.json()["id"]

    updated_watch = await client.patch(
        f"/watchlist/{watch_id}",
        headers=AUTH_HEADERS,
        json={"symbol": "eth", "tier": "a", "aliases": ["BTC"]},
    )

    assert updated_watch.status_code == 200
    assert updated_watch.json()["tier"] == "A"
    assert updated_watch.json()["symbol"] == "eth"
    assert updated_watch.json()["aliases"] == ["BTC"]
    assert updated_watch.json()["market_data_resolution"]["status"] == "resolved"
    assert updated_watch.json()["market_data_resolution"]["provider_symbol"] == "ETHUSDT"

    deleted_watch = await client.delete(f"/watchlist/{watch_id}", headers=AUTH_HEADERS)
    assert deleted_watch.status_code == 204

    missing_watch = await client.get("/watchlist")
    assert all(row["id"] != watch_id for row in missing_watch.json()["items"])


@pytest.mark.asyncio
async def test_watchlist_create_requires_region_and_asset_class(client: AsyncClient) -> None:
    missing_region = await client.post(
        "/watchlist",
        headers=AUTH_HEADERS,
        json={
            "symbol": "btc",
            "name": "Bitcoin",
            "entity_type": "crypto",
            "tier": "S",
            "asset_class": "crypto",
        },
    )
    missing_asset_class = await client.post(
        "/watchlist",
        headers=AUTH_HEADERS,
        json={
            "symbol": "btc",
            "name": "Bitcoin",
            "entity_type": "crypto",
            "tier": "S",
            "region": "crypto",
        },
    )

    assert missing_region.status_code == 422
    assert missing_asset_class.status_code == 422


@pytest.mark.asyncio
async def test_watchlist_create_uses_fast_fail_resolver_policy(
    client: AsyncClient,
    monkeypatch,
) -> None:
    observed: dict[str, object] = {}

    async def fake_resolve(session, entry, *, settings=None, client=None, retry_policy=None):
        observed["retry_policy"] = retry_policy
        observed["client"] = client
        return MarketSymbolResolution(
            watchlist_entity_id=entry.id,
            symbol=entry.symbol.upper(),
            asset_class=entry.asset_class,
            region=entry.region,
            provider="hyperliquid",
            provider_symbol="xyz:NVDA",
            status="resolved",
            reason=None,
            resolution_metadata={},
        )

    monkeypatch.setattr(watchlist_service, "resolve_watchlist_market_symbol", fake_resolve)

    response = await client.post(
        "/watchlist",
        headers=AUTH_HEADERS,
        json={
            "symbol": "NVDA",
            "name": "Nvidia",
            "entity_type": "equity",
            "tier": "A",
            "region": "us",
            "asset_class": "us_equity",
        },
    )

    assert response.status_code == 201
    assert observed["retry_policy"] == ProviderRetryPolicy(max_retries=0, delays=())
    assert observed["client"] is not None
    assert observed["client"].timeout.connect == 5


@pytest.mark.asyncio
async def test_alert_policy_defaults_and_updates(client: AsyncClient) -> None:
    default_policy = await client.get("/settings/alert-policy")

    assert default_policy.status_code == 200
    assert default_policy.json() == {
        "immediate_threshold": 80,
        "watchlist_threshold": 55,
        "digest_threshold": 30,
        "default_channel": "log",
    }

    updated_policy = await client.patch(
        "/settings/alert-policy",
        headers=AUTH_HEADERS,
        json={
            "immediate_threshold": 85,
            "watchlist_threshold": 60,
            "digest_threshold": 35,
            "default_channel": "telegram",
        },
    )

    assert updated_policy.status_code == 200
    assert updated_policy.json()["default_channel"] == "telegram"


@pytest.mark.asyncio
async def test_configuration_presets_are_served_by_api(client: AsyncClient) -> None:
    response = await client.get("/settings/presets")

    assert response.status_code == 200
    payload = response.json()
    assert payload["sources"]["source_types"] == ["rss"]
    assert "vietnam" in payload["sources"]["regions"]
    assert "crypto" in payload["sources"]["categories"]
    assert payload["sources"]["languages"] == ["en", "vi", "zh", "ja", "multi"]
    assert payload["watchlist"]["tiers"] == ["S", "A", "B", "C", "D"]
    assert "etf" in payload["watchlist"]["entity_types"]
    assert "equity" in payload["watchlist"]["asset_classes"]

    # Assert dynamic alert presets
    assert "alerts" in payload
    assert len(payload["alerts"]["channels"]) > 0
    assert len(payload["alerts"]["rules"]) > 0

    webhook_preset = next(c for c in payload["alerts"]["channels"] if c["type"] == "webhook")
    assert webhook_preset["placeholder"] == "e.g. Discord Webhook Alerts"
    assert "url" in webhook_preset["template"]

    cooldown_preset = next(r for r in payload["alerts"]["rules"] if r["type"] == "cooldown")
    assert cooldown_preset["placeholder"] == "e.g. 6-Hour Cooldown"
    assert cooldown_preset["template"]["hours"] == 6


@pytest.mark.asyncio
async def test_source_create_rejects_unsupported_source_type(client: AsyncClient) -> None:
    response = await client.post(
        "/sources",
        headers=AUTH_HEADERS,
        json={
            "name": "Unsupported API Source",
            "url": "https://example.com/source-api",
            "region": "global",
            "category": "global_macro",
            "source_type": "api",
            "language": "en",
            "source_score": 60,
            "polling_interval_seconds": 600,
        },
    )

    assert response.status_code == 422
    assert "unsupported source_type" in response.json()["detail"][0]["msg"].lower()


@pytest.mark.asyncio
async def test_source_create_accepts_crawler_source_type(client: AsyncClient) -> None:
    response = await client.post(
        "/sources",
        headers=AUTH_HEADERS,
        json={
            "name": "Reuters Business Crawler",
            "url": "https://www.reuters.com/business/",
            "region": "global",
            "category": "global_macro",
            "source_type": "crawler",
            "language": "en",
            "source_score": 85,
            "polling_interval_seconds": 600,
        },
    )

    assert response.status_code == 201
    assert response.json()["source_type"] == "crawler"


@pytest.mark.asyncio
async def test_source_create_accepts_google_rss_source_type(client: AsyncClient) -> None:
    response = await client.post(
        "/sources",
        headers=AUTH_HEADERS,
        json={
            "name": "FT Google RSS",
            "url": "https://news.google.com/rss/search?q=site:ft.com+markets",
            "region": "global",
            "category": "global_macro",
            "source_type": "google-rss",
            "language": "en",
            "source_score": 60,
            "polling_interval_seconds": 1800,
        },
    )

    assert response.status_code == 201
    assert response.json()["source_type"] == "google-rss"


@pytest.mark.asyncio
async def test_source_update_rejects_unsupported_source_type(client: AsyncClient) -> None:
    created = await client.post(
        "/sources",
        headers=AUTH_HEADERS,
        json={
            "name": "RSS Source",
            "url": "https://example.com/rss-source",
            "region": "global",
            "category": "global_macro",
            "source_type": "rss",
            "language": "en",
            "source_score": 60,
            "polling_interval_seconds": 600,
        },
    )
    assert created.status_code == 201

    response = await client.patch(
        f"/sources/{created.json()['id']}",
        headers=AUTH_HEADERS,
        json={"source_type": "official"},
    )

    assert response.status_code == 422
    assert "unsupported source_type" in response.json()["detail"][0]["msg"].lower()


@pytest.mark.asyncio
async def test_source_update_accepts_google_rss_source_type(client: AsyncClient) -> None:
    created = await client.post(
        "/sources",
        headers=AUTH_HEADERS,
        json={
            "name": "RSS Source For Google Update",
            "url": "https://example.com/rss-source-update",
            "region": "global",
            "category": "global_macro",
            "source_type": "rss",
            "language": "en",
            "source_score": 60,
            "polling_interval_seconds": 600,
        },
    )
    assert created.status_code == 201

    response = await client.patch(
        f"/sources/{created.json()['id']}",
        headers=AUTH_HEADERS,
        json={"source_type": "google-rss"},
    )

    assert response.status_code == 200
    assert response.json()["source_type"] == "google-rss"


@pytest.mark.asyncio
async def test_rejects_unknown_bot_command(client: AsyncClient) -> None:
    response = await client.post(
        "/bot/commands",
        headers=AUTH_HEADERS,
        json={"command_type": "shell.exec", "payload": {}},
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_bot_status_degrades_when_command_table_is_missing() -> None:
    class MissingCommandTableSession:
        def __init__(self) -> None:
            self.calls = 0
            self.rollbacks = 0

        async def scalar(self, _stmt):
            self.calls += 1
            if self.calls == 1:
                return None
            raise SQLAlchemyError("relation bot_commands does not exist")

        async def rollback(self):
            self.rollbacks += 1

    missing_session = MissingCommandTableSession()

    async def override_session():
        yield missing_session

    app.dependency_overrides[get_session] = override_session
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as test_client:
        response = await test_client.get("/bot/status")
    app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()["pending_commands"] == 0
    assert response.json()["running_commands"] == 0
    assert response.json()["latest_job_available"] is True
    assert response.json()["command_queue_available"] is False
    assert missing_session.rollbacks == 2


@pytest.mark.asyncio
async def test_bot_status_degrades_when_job_table_is_missing() -> None:
    class MissingJobTableSession:
        def __init__(self) -> None:
            self.rollbacks = 0

        async def scalar(self, _stmt):
            raise SQLAlchemyError("relation job_runs does not exist")

        async def rollback(self):
            self.rollbacks += 1

    missing_session = MissingJobTableSession()

    async def override_session():
        yield missing_session

    app.dependency_overrides[get_session] = override_session
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as test_client:
        response = await test_client.get("/bot/status")
    app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()["latest_job"] is None
    assert response.json()["latest_job_available"] is False
    assert response.json()["command_queue_available"] is False
    assert response.json()["worker_heartbeat_available"] is False
    assert response.json()["worker_running"] is None
    assert missing_session.rollbacks == 3


@pytest.mark.asyncio
async def test_bot_status_reports_stale_worker_heartbeat() -> None:
    app.state.settings = Settings(
        database_url="sqlite+aiosqlite:///:memory:",
        api_auth_token="test-token",
    )
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(engine, expire_on_commit=False)
    stale_seen_at = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=5)
    async with factory() as session:
        session.add(
            AppSetting(
                key="worker.heartbeat",
                value={"last_seen_at": stale_seen_at.isoformat(), "process": "worker"},
            )
        )
        await session.commit()

    async def override_session():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_session] = override_session
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as test_client:
        response = await test_client.get("/bot/status")
    app.dependency_overrides.clear()
    await engine.dispose()

    assert response.status_code == 200
    assert response.json()["worker_heartbeat_available"] is True
    assert response.json()["worker_running"] is False
    assert response.json()["worker_last_seen_at"] == stale_seen_at.isoformat()


@pytest.mark.asyncio
async def test_command_payload_validation_accepts_valid_payloads(client: AsyncClient) -> None:
    valid_commands = [
        ("digest.send", {"dry_run": True}),
        ("source.quality.refresh", {}),
        ("source.fetch", {"source_id": "src_1"}),
        ("alert.dispatch", {"channel": "telegram", "limit": 10, "dry_run": True}),
        ("alert.dispatch", {}),
        ("event.rescore", {"event_id": "evt_1"}),
        ("event.mark", {"event_id": "evt_1", "status": "confirmed"}),
        ("event.recluster", {"since": "48h", "limit": 100, "apply": False}),
        ("event.recluster", {"since": "168h", "llm": True}),
        ("event.recluster", {"since": "168h", "embed": True}),
        ("event.recluster", {}),
        ("investigation.run_event", {"event_id": "evt_1"}),
        ("retention.preview", {}),
        ("retention.run", {}),
    ]
    for command_type, payload in valid_commands:
        response = await client.post(
            "/bot/commands",
            headers=AUTH_HEADERS,
            json={"command_type": command_type, "payload": payload},
        )
        assert response.status_code == 201, (
            f"{command_type} with {payload} returned {response.status_code}: "
            f"{response.text}"
        )
        assert response.json()["status"] == "pending"


@pytest.mark.asyncio
async def test_command_payload_validation_rejects_invalid_payloads(client: AsyncClient) -> None:
    invalid_commands = [
        ("source.fetch", {}, "Missing required"),
        ("source.fetch", {"source_id": 123}, "must be str"),
        ("event.rescore", {}, "Missing required"),
        ("event.mark", {"event_id": "evt_1"}, "Missing required"),
        ("event.mark", {"event_id": "evt_1", "status": "invalid"}, "Invalid event status"),
        ("investigation.run_event", {}, "Missing required"),
        ("digest.send", {"dry_run": "yes"}, "must be bool"),
        ("digest.send", {"unknown_key": True}, "Unexpected payload key"),
        ("retention.run", {"extra": 1}, "Unexpected payload key"),
    ]
    for command_type, payload, _reason in invalid_commands:
        response = await client.post(
            "/bot/commands",
            headers=AUTH_HEADERS,
            json={"command_type": command_type, "payload": payload},
        )
        assert response.status_code == 422, (
            f"{command_type} with {payload} should be 422 ({_reason}), "
            f"got {response.status_code}: {response.text}"
        )


@pytest.mark.asyncio
async def test_creating_command_returns_503_when_table_missing() -> None:
    class BrokenSession:
        def add(self, _obj):
            pass

        async def flush(self):
            raise SQLAlchemyError("relation bot_commands does not exist")

        async def rollback(self):
            pass

    async def override_session():
        yield BrokenSession()

    app.state.settings = Settings(
        database_url="sqlite+aiosqlite:///:memory:",
        api_auth_token="test-token",
    )
    app.dependency_overrides[get_session] = override_session
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as test_client:
        response = await test_client.post(
            "/bot/commands",
            headers=AUTH_HEADERS,
            json={"command_type": "source.quality.refresh", "payload": {}},
        )
    app.dependency_overrides.clear()

    assert response.status_code == 503
    assert "migrate" in response.json()["detail"].lower()


@pytest.mark.asyncio
async def test_mutating_endpoints_require_bearer_token(client: AsyncClient) -> None:
    open_response = await client.get("/sources")
    assert open_response.status_code == 200

    payload = {
        "name": "CoinDesk Auth",
        "url": "https://example.com/coindesk-auth",
        "region": "crypto",
        "category": "crypto",
        "source_type": "rss",
        "language": "en",
        "source_score": 75,
        "polling_interval_seconds": 600,
    }

    missing = await client.post(
        "/sources",
        headers={"Origin": "http://localhost:5173"},
        json=payload,
    )
    assert missing.status_code == 401
    assert missing.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert missing.headers["access-control-allow-credentials"] == "true"

    invalid = await client.post(
        "/sources",
        headers={
            "Authorization": "Bearer wrong-token",
            "Origin": "http://localhost:5173",
        },
        json=payload,
    )
    assert invalid.status_code == 403
    assert invalid.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert invalid.headers["access-control-allow-credentials"] == "true"

    valid = await client.post("/sources", headers=AUTH_HEADERS, json=payload)
    assert valid.status_code == 201


@pytest.mark.asyncio
async def test_maintenance_endpoints(client: AsyncClient) -> None:
    # 1. Fetch Logs
    response = await client.get("/maintenance/fetch-logs")
    assert response.status_code == 200
    data = response.json()
    assert "items" in data
    assert "total" in data
    assert data["total"] == 1
    assert data["items"][0]["id"] == "fetch_1"
    assert data["items"][0]["status"] == "success"
    assert data["items"][0]["source_id"] == "src_1"

    # 2. Score History
    response = await client.get("/maintenance/score-history")
    assert response.status_code == 200
    data = response.json()
    assert "items" in data
    assert data["total"] == 1
    assert data["items"][0]["id"] == "score_1"
    assert data["items"][0]["final_score"] == 84
    assert data["items"][0]["score_breakdown"]["relevance_score"] == 100

    # 3. Missed Catalysts
    response = await client.get("/maintenance/catalysts")
    assert response.status_code == 200
    data = response.json()
    assert "items" in data
    assert data["total"] == 1
    assert data["items"][0]["id"] == "review_1"
    assert data["items"][0]["asset_symbol"] == "SPY"
    assert data["items"][0]["price_change_pct"] == 5.5

    # 4. Embeddings Status
    response = await client.get("/maintenance/embeddings/stats")
    assert response.status_code == 200
    data = response.json()
    assert "total_news_items" in data
    assert data["news_items_with_embeddings"] == 6
    assert data["embedding_coverage_pct"] == 100.0
    assert data["event_clusters_with_embeddings"] == 4
    assert data["cluster_embedding_coverage_pct"] == 100.0
    assert "openai" in data["news_providers"]
    assert "text-embedding-3-small" in data["news_models"]

    # 5. LLM Diagnostics
    response = await client.get("/maintenance/llm-runs")
    assert response.status_code == 200
    data = response.json()
    assert "items" in data
    assert data["total"] == 1
    assert data["items"][0]["id"] == "llm_1"
    assert data["items"][0]["model"] == "gpt-4o"
    assert data["items"][0]["usage"]["total_tokens"] == 150

    # 6. Retention Logs
    response = await client.get("/maintenance/retention-jobs")
    assert response.status_code == 200
    data = response.json()
    assert "items" in data
    assert data["total"] == 1
    assert data["items"][0]["id"] == "retention_1"
    assert data["items"][0]["status"] == "completed"
    assert data["items"][0]["deleted_counts"] == {"news": 10}


@pytest.mark.asyncio
async def test_watched_topics_settings(client):
    response = await client.get("/settings/watched-topics")
    assert response.status_code == 200
    assert response.json() == {"topics": []}
    payload = {"topics": [" Luật bất động sản ", "rate decision next FOMC meeting"]}
    response = await client.put("/settings/watched-topics", json=payload)
    assert response.status_code == 401
    response = await client.put(
        "/settings/watched-topics", json=payload, headers=AUTH_HEADERS,
    )
    assert response.status_code == 200
    assert response.json()["topics"][0] == "Luật bất động sản"
    assert (await client.get("/settings/watched-topics")).json() == response.json()
    for topics in [[" "], ["x" * 301], ["x", " X "], [str(i) for i in range(31)]]:
        response = await client.put(
            "/settings/watched-topics", json={"topics": topics}, headers=AUTH_HEADERS,
        )
        assert response.status_code == 422
    response = await client.put(
        "/settings/watched-topics", json={"topics": []}, headers=AUTH_HEADERS,
    )
    assert response.json() == {"topics": []}
    assert (await client.get("/settings/watched-topics")).json() == {"topics": []}
