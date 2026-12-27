from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from bot_worker.db.models import (
    EventCluster,
    LLMAnalysisRun,
    NewsEntity,
    NormalizedNewsItem,
    utcnow,
)
from bot_worker.scoring import ScoreInput, score_event
from bot_worker.services.market import market_move_score_for_cluster
from bot_worker.services.watchlists import tier_for_entities, watchlist_entries
from bot_worker.watchlist import WatchlistEntry, resolve_entity_ticker
from common.llm import (
    CLASSIFY_PROMPT_VERSION,
    CLUSTER_DECISION_PROMPT_VERSION,
    DIGEST_PROMPT_VERSION,
    PROMPT_VERSION,
    SCORE_PROMPT_VERSION,
    SUMMARY_PROMPT_VERSION,
    LLMAnalysis,
    LLMClassification,
    LLMClusterDecision,
    LLMConfig,
    LLMEditedDigest,
    build_cluster_decision_prompt,
    build_digest_summary_prompt,
    build_event_analysis_prompt,
    build_event_score_prompt,
    build_event_summary_prompt,
    build_news_classification_prompt,
    clamp_score_modifier,
    event_input_snapshot,
    event_needs_llm_analysis,
    llm_provider,
    prompt_hash,
)
from common.regions import story_region

NEWS_ENTITY_TEXT_MAX_LENGTH = 255
NEWS_ENTITY_CODE_MAX_LENGTH = 32
TICKER_RE = re.compile(r"^[A-Z0-9][A-Z0-9.\-:/]{0,31}$")


def _entity_text(value: object) -> str:
    text = str(value).strip()
    if len(text) > NEWS_ENTITY_TEXT_MAX_LENGTH:
        return text[:NEWS_ENTITY_TEXT_MAX_LENGTH]
    return text


def _ticker_text(value: object) -> str | None:
    ticker = str(value).strip().upper()
    if not ticker or len(ticker) > NEWS_ENTITY_CODE_MAX_LENGTH:
        return None
    if not TICKER_RE.fullmatch(ticker):
        return None
    return ticker


async def latest_successful_llm_analysis(
    session: AsyncSession,
    event_cluster_id: str,
) -> LLMAnalysisRun | None:
    return await session.scalar(
        select(LLMAnalysisRun)
        .where(
            LLMAnalysisRun.target_type == "event_cluster",
            LLMAnalysisRun.target_id == event_cluster_id,
            LLMAnalysisRun.status == "succeeded",
            LLMAnalysisRun.prompt_version == PROMPT_VERSION,
        )
        .order_by(LLMAnalysisRun.created_at.desc())
        .limit(1)
    )
async def latest_llm_analysis(
    session: AsyncSession,
    event_cluster_id: str,
    *,
    prompt_version: str | None = None,
) -> LLMAnalysisRun | None:
    stmt = select(LLMAnalysisRun).where(
        LLMAnalysisRun.target_type == "event_cluster",
        LLMAnalysisRun.target_id == event_cluster_id,
    )
    if prompt_version is not None:
        stmt = stmt.where(LLMAnalysisRun.prompt_version == prompt_version)
    return await session.scalar(
        stmt.order_by(LLMAnalysisRun.updated_at.desc(), LLMAnalysisRun.created_at.desc()).limit(1)
    )
async def _existing_llm_run(
    session: AsyncSession,
    *,
    target_type: str,
    target_id: str,
    config: LLMConfig,
    prompt_version: str,
) -> LLMAnalysisRun | None:
    return await session.scalar(
        select(LLMAnalysisRun).where(
            LLMAnalysisRun.target_type == target_type,
            LLMAnalysisRun.target_id == target_id,
            LLMAnalysisRun.provider == config.provider,
            LLMAnalysisRun.model == config.model,
            LLMAnalysisRun.prompt_version == prompt_version,
        )
    )
async def _prepare_llm_run(
    session: AsyncSession,
    *,
    existing_run: LLMAnalysisRun | None,
    target_type: str,
    target_id: str,
    config: LLMConfig,
    prompt_version: str,
    prompt: str,
    input_snapshot: dict[str, object],
) -> LLMAnalysisRun:
    if existing_run is None:
        run = LLMAnalysisRun(
            target_type=target_type,
            target_id=target_id,
            provider=config.provider,
            model=config.model,
            prompt_version=prompt_version,
            prompt_hash=prompt_hash(prompt),
            input_snapshot=input_snapshot,
            status="running",
        )
        session.add(run)
        return run
    existing_run.prompt_hash = prompt_hash(prompt)
    existing_run.input_snapshot = input_snapshot
    existing_run.status = "running"
    existing_run.error_message = None
    existing_run.result = None
    existing_run.usage = None
    existing_run.updated_at = utcnow()
    return existing_run


def _news_classification_snapshot(item: NormalizedNewsItem) -> dict[str, object]:
    return {
        "news_item_id": item.id,
        "title": item.title,
        "snippet": item.snippet,
        "source_name": item.source_name,
        "source_score": item.source_score,
        "region": item.region,
        "asset_classes": item.asset_classes,
        "language": item.language,
        "raw_content_available": bool(getattr(item, "raw_content", None)),
    }


def cluster_candidate_target_id(news_item_id: str, event_cluster_id: str) -> str:
    return prompt_hash(f"{news_item_id}:{event_cluster_id}")


def _cluster_decision_snapshot(
    item: NormalizedNewsItem,
    cluster: EventCluster,
    *,
    similarity: float,
    entities: list[str],
    tickers: list[str],
) -> dict[str, object]:
    return {
        "news_item_id": item.id,
        "event_cluster_id": cluster.id,
        "similarity": similarity,
        "title": item.title,
        "snippet": item.snippet,
        "item_region": item.region,
        "item_asset_classes": item.asset_classes,
        "item_entities": entities,
        "item_tickers": tickers,
        "cluster_headline": cluster.canonical_headline,
        "cluster_regions": cluster.regions,
        "cluster_asset_classes": cluster.asset_classes,
        "cluster_entities": cluster.affected_entities,
        "cluster_tickers": cluster.affected_tickers,
    }


def _cluster_decision_should_attach(
    result: dict[str, object] | None,
    *,
    config: LLMConfig,
) -> bool:
    if not result:
        return False
    decision = str(result.get("decision") or "")
    confidence = int(result.get("confidence") or 0)
    return (
        decision == "same_event"
        and confidence >= config.cluster_decision_min_confidence
    )


class LLMClusterOutcome(StrEnum):
    """Three-state result of an LLM same-event decision.

    ``DISABLED``/``FAILED`` are both "no verdict was reached" -- they differ only in
    cause (config off vs. provider error). Callers that need to fail safe should treat
    either as "no opinion" rather than collapsing them into a ``False`` attach signal.
    """

    DISABLED = "disabled"
    FAILED = "failed"
    ATTACH = "attach"
    REJECT = "reject"


async def evaluate_llm_cluster_decision(
    *,
    session: AsyncSession,
    item: NormalizedNewsItem,
    cluster: EventCluster,
    similarity: float,
    config: LLMConfig,
    entities: list[str],
    tickers: list[str],
) -> LLMClusterOutcome:
    if not config.enabled or not config.api_key or not config.cluster_decision_enabled:
        return LLMClusterOutcome.DISABLED

    target_id = cluster_candidate_target_id(item.id, cluster.id)
    run = await _existing_llm_run(
        session,
        target_type="cluster_candidate",
        target_id=target_id,
        config=config,
        prompt_version=CLUSTER_DECISION_PROMPT_VERSION,
    )
    if run is not None and run.status == "succeeded":
        return _cluster_outcome(run.result, config=config)

    prompt = build_cluster_decision_prompt(
        item,
        cluster,
        similarity=similarity,
        item_entities=entities,
        item_tickers=tickers,
    )
    run = await _prepare_llm_run(
        session,
        existing_run=run,
        target_type="cluster_candidate",
        target_id=target_id,
        config=config,
        prompt_version=CLUSTER_DECISION_PROMPT_VERSION,
        prompt=prompt,
        input_snapshot=_cluster_decision_snapshot(
            item,
            cluster,
            similarity=similarity,
            entities=entities,
            tickers=tickers,
        ),
    )
    await session.flush()
    try:
        result, usage = await llm_provider(config).decide_cluster_match(prompt)
    except Exception as exc:  # noqa: BLE001 - LLM clustering must fail open
        run.status = "failed"
        run.error_message = str(exc)
        run.updated_at = utcnow()
        return LLMClusterOutcome.FAILED
    run.status = "succeeded"
    decision = LLMClusterDecision.model_validate(result)
    run.result = decision.model_dump()
    run.usage = usage
    run.updated_at = utcnow()
    return _cluster_outcome(run.result, config=config)


def _cluster_outcome(result: object, *, config: LLMConfig) -> LLMClusterOutcome:
    return (
        LLMClusterOutcome.ATTACH
        if _cluster_decision_should_attach(result, config=config)
        else LLMClusterOutcome.REJECT
    )


async def resolve_llm_cluster_decision(
    *,
    session: AsyncSession,
    item: NormalizedNewsItem,
    cluster: EventCluster,
    similarity: float,
    config: LLMConfig,
    entities: list[str],
    tickers: list[str],
) -> tuple[bool, bool]:
    """Backward-compatible ``(attempted, should_attach)`` view of the outcome.

    ``attempted`` is True whenever a call was made (including a failed one, which still
    "fails open" to no attach); only ``DISABLED`` reports ``attempted=False``.
    """
    outcome = await evaluate_llm_cluster_decision(
        session=session,
        item=item,
        cluster=cluster,
        similarity=similarity,
        config=config,
        entities=entities,
        tickers=tickers,
    )
    return outcome is not LLMClusterOutcome.DISABLED, outcome is LLMClusterOutcome.ATTACH


async def classify_news_item_with_llm(
    session: AsyncSession,
    *,
    item_id: str,
    config: LLMConfig,
    force: bool = False,
) -> LLMAnalysisRun | None:
    if not config.enabled or not config.api_key:
        return None
    item = await session.get(NormalizedNewsItem, item_id)
    if item is None:
        return None
    run = await _existing_llm_run(
        session,
        target_type="news_item",
        target_id=item_id,
        config=config,
        prompt_version=CLASSIFY_PROMPT_VERSION,
    )
    if run is not None and run.status == "succeeded" and not force:
        return run
    watch_entries = await watchlist_entries(session)
    prompt = build_news_classification_prompt(
        item, watchlist_hint=_watchlist_classification_hint(watch_entries)
    )
    run = await _prepare_llm_run(
        session,
        existing_run=run,
        target_type="news_item",
        target_id=item_id,
        config=config,
        prompt_version=CLASSIFY_PROMPT_VERSION,
        prompt=prompt,
        input_snapshot=_news_classification_snapshot(item),
    )
    await session.flush()
    try:
        result, usage = await llm_provider(config).classify_news_item(prompt)
    except Exception as exc:  # noqa: BLE001
        run.status = "failed"
        run.error_message = str(exc)
        run.updated_at = utcnow()
        return run
    run.status = "succeeded"
    run.result = result.model_dump()
    run.usage = usage
    run.updated_at = utcnow()
    return run


def _watchlist_classification_hint(entries: list[WatchlistEntry]) -> str | None:
    lines: list[str] = []
    for entry in entries:
        if not entry.enabled or not entry.symbol:
            continue
        names = [entry.name, *(entry.aliases or [])]
        label = " / ".join(dict.fromkeys(name for name in names if name))
        region = f" ({entry.region})" if entry.region else ""
        lines.append(f"- {label} -> {entry.symbol}{region}")
    return "\n".join(lines) if lines else None


def _entity_mention_name(value: object) -> str:
    if isinstance(value, dict):
        return _entity_text(value.get("name") or "")
    return _entity_text(value)


def _entity_mention_ticker(value: object) -> str | None:
    if isinstance(value, dict) and value.get("ticker"):
        return _ticker_text(value.get("ticker"))
    return None


def _entity_mention_exchange(value: object) -> str | None:
    if isinstance(value, dict) and value.get("exchange"):
        exchange = str(value.get("exchange")).strip().upper()
        if exchange and len(exchange) <= NEWS_ENTITY_CODE_MAX_LENGTH:
            return exchange
    return None


def _entity_mention_is_primary(value: object) -> bool:
    return bool(value.get("is_primary")) if isinstance(value, dict) else False


def _classification_entities(
    *,
    item_id: str,
    result: dict[str, object],
    watch_entries: list[WatchlistEntry] | None = None,
) -> list[NewsEntity]:
    confidence = int(result.get("confidence") or 0)
    watch_entries = watch_entries or []
    entities: list[NewsEntity] = []
    seen: set[tuple[str, str | None]] = set()
    for value in result.get("entities") or []:
        name = _entity_mention_name(value)
        if not name:
            continue
        llm_ticker = _entity_mention_ticker(value)
        ticker = resolve_entity_ticker(name, llm_ticker, watch_entries)
        key = (name.casefold(), ticker)
        if key in seen:
            continue
        seen.add(key)
        entities.append(
            NewsEntity(
                news_item_id=item_id,
                entity_type="ticker" if ticker else "market_entity",
                raw_text=name,
                normalized_name=name,
                ticker=ticker,
                exchange=_entity_mention_exchange(value) if ticker == llm_ticker else None,
                confidence=confidence,
                is_primary=_entity_mention_is_primary(value),
            )
        )
    attached_tickers = {entity.ticker for entity in entities if entity.ticker}
    for value in result.get("tickers") or []:
        raw_text = _entity_text(value)
        if not raw_text:
            continue
        ticker = _ticker_text(value)
        # Skip codes already carried by a named entity above so the same ticker does
        # not also appear as a bare code-named entity.
        if ticker is not None and ticker in attached_tickers:
            continue
        key = (raw_text.casefold(), ticker)
        if key in seen:
            continue
        seen.add(key)
        if ticker is None:
            entities.append(
                NewsEntity(
                    news_item_id=item_id,
                    entity_type="market_entity",
                    raw_text=raw_text,
                    normalized_name=raw_text,
                    confidence=confidence,
                    # The flat `tickers` list is the LLM's primary-subject symbol set.
                    is_primary=True,
                )
            )
        else:
            entities.append(
                NewsEntity(
                    news_item_id=item_id,
                    entity_type="ticker",
                    raw_text=ticker,
                    normalized_name=ticker,
                    ticker=ticker,
                    confidence=confidence,
                    is_primary=True,
                )
            )
    return entities


def _extractable_news_items_stmt(limit: int | None):
    stmt = (
        select(NormalizedNewsItem)
        .where(NormalizedNewsItem.processing_status.in_(["normalized", "deduped"]))
        .order_by(NormalizedNewsItem.created_at.desc())
    )
    return stmt.limit(limit) if limit is not None else stmt


async def extract_entities_with_llm(
    session: AsyncSession,
    *,
    config: LLMConfig,
    limit: int | None = 500,
    force: bool = False,
    progress: Callable[[str, int, int], None] | None = None,
) -> int:
    if not config.enabled or not config.api_key:
        return 0
    items = list((await session.scalars(_extractable_news_items_stmt(limit))).all())
    provider = llm_provider(config)
    watch_entries = await watchlist_entries(session)
    watchlist_hint = _watchlist_classification_hint(watch_entries)
    completed_runs: list[tuple[str, LLMAnalysisRun]] = []
    work_items: list[tuple[str, LLMAnalysisRun, str]] = []
    for index, item in enumerate(items, start=1):
        if progress is not None:
            progress("preparing", index, len(items))
        existing_entities = list(
            (
                await session.scalars(
                    select(NewsEntity).where(NewsEntity.news_item_id == item.id).limit(1)
                )
            ).all()
        )
        if existing_entities and not force:
            continue
        if force and existing_entities:
            await session.execute(delete(NewsEntity).where(NewsEntity.news_item_id == item.id))

        run = await _existing_llm_run(
            session,
            target_type="news_item",
            target_id=item.id,
            config=config,
            prompt_version=CLASSIFY_PROMPT_VERSION,
        )
        if run is not None and run.status == "succeeded" and not force:
            completed_runs.append((item.id, run))
            continue

        prompt = build_news_classification_prompt(item, watchlist_hint=watchlist_hint)
        run = await _prepare_llm_run(
            session,
            existing_run=run,
            target_type="news_item",
            target_id=item.id,
            config=config,
            prompt_version=CLASSIFY_PROMPT_VERSION,
            prompt=prompt,
            input_snapshot=_news_classification_snapshot(item),
        )
        await session.flush()
        work_items.append((item.id, run, prompt))

    semaphore = asyncio.Semaphore(max(1, config.max_concurrency))
    total = len(work_items)
    done = 0

    def _tick() -> None:
        nonlocal done
        done += 1
        if progress is not None:
            progress("classifying", done, total)

    async def classify_with_limit(
        item_id: str,
        run: LLMAnalysisRun,
        prompt: str,
    ) -> tuple[
        str,
        LLMAnalysisRun,
        LLMClassification | None,
        dict[str, object] | None,
        Exception | None,
    ]:
        async with semaphore:
            try:
                result, usage = await provider.classify_news_item(prompt)
            except Exception as exc:  # noqa: BLE001 - LLM failures must not block extraction
                return item_id, run, None, None, exc
            finally:
                _tick()
            return item_id, run, result, usage, None

    results = await asyncio.gather(
        *(classify_with_limit(item_id, run, prompt) for item_id, run, prompt in work_items)
    )

    items_by_id = {item.id: item for item in items}
    extracted = 0
    for item_id, run in completed_runs:
        if not run.result:
            continue
        item = items_by_id[item_id]
        item.story_region = story_region(run.result, source_region=item.region)
        entities = _classification_entities(
            item_id=item_id, result=run.result, watch_entries=watch_entries
        )
        if not entities:
            continue
        for entity in entities:
            session.add(entity)
        extracted += 1
    for item_id, run, result, usage, error in results:
        if error is not None:
            run.status = "failed"
            run.error_message = str(error)
            run.updated_at = utcnow()
            continue
        if result is None:
            run.status = "failed"
            run.error_message = "LLM classification returned no result"
            run.updated_at = utcnow()
            continue
        run.status = "succeeded"
        run.result = result.model_dump()
        run.usage = usage
        run.updated_at = utcnow()
        item = items_by_id[item_id]
        item.story_region = story_region(run.result, source_region=item.region)
        entities = _classification_entities(
            item_id=item_id, result=run.result, watch_entries=watch_entries
        )
        if not entities:
            continue
        for entity in entities:
            session.add(entity)
        extracted += 1
    await session.flush()
    return extracted


async def backfill_primary_entity_flags(
    session: AsyncSession,
    *,
    limit: int | None = None,
    progress: Callable[[str, int, int], None] | None = None,
) -> int:
    """Rebuild NewsEntity rows from cached classification results so `is_primary` is set.

    Re-parses the persisted LLM classification (``LLMAnalysisRun.result``) for each news
    item and re-derives its entity rows through the same parser as live extraction, which
    now carries the primary-subject flag. Makes **no** new LLM calls. Returns the number
    of news items rebuilt. The newest succeeded run wins when an item has several.
    """
    watch_entries = await watchlist_entries(session)
    stmt = (
        select(LLMAnalysisRun)
        .where(
            LLMAnalysisRun.target_type == "news_item",
            LLMAnalysisRun.status == "succeeded",
            LLMAnalysisRun.prompt_version == CLASSIFY_PROMPT_VERSION,
        )
        .order_by(LLMAnalysisRun.created_at.desc())
    )
    runs = list((await session.scalars(stmt)).all())
    seen_items: set[str] = set()
    rebuilt = 0
    for index, run in enumerate(runs, start=1):
        if progress is not None:
            progress("rebuilding", index, len(runs))
        item_id = run.target_id
        if item_id in seen_items or not run.result:
            continue
        seen_items.add(item_id)
        if limit is not None and rebuilt >= limit:
            continue
        entities = _classification_entities(
            item_id=item_id, result=run.result, watch_entries=watch_entries
        )
        await session.execute(delete(NewsEntity).where(NewsEntity.news_item_id == item_id))
        for entity in entities:
            session.add(entity)
        rebuilt += 1
    await session.flush()
    return rebuilt


async def preview_entity_extraction(
    session: AsyncSession,
    *,
    config: LLMConfig,
    limit: int | None = 500,
    force: bool = False,
) -> dict[str, int]:
    """Report how many items `extract_entities_with_llm` would process.

    Read-only: makes no LLM calls and mutates nothing. `would_extract` is the
    number of fresh LLM classification calls that would run.
    """
    preview = {
        "candidates": 0,
        "would_extract": 0,
        "would_reuse_cached": 0,
        "skipped_existing": 0,
    }
    if not config.enabled or not config.api_key:
        return preview
    items = list((await session.scalars(_extractable_news_items_stmt(limit))).all())
    preview["candidates"] = len(items)
    for item in items:
        has_entities = bool(
            (
                await session.scalars(
                    select(NewsEntity).where(NewsEntity.news_item_id == item.id).limit(1)
                )
            ).first()
        )
        if has_entities and not force:
            preview["skipped_existing"] += 1
            continue
        run = await _existing_llm_run(
            session,
            target_type="news_item",
            target_id=item.id,
            config=config,
            prompt_version=CLASSIFY_PROMPT_VERSION,
        )
        if run is not None and run.status == "succeeded" and not force:
            preview["would_reuse_cached"] += 1
            continue
        preview["would_extract"] += 1
    return preview


async def summarize_event_with_llm(
    session: AsyncSession,
    *,
    event_cluster_id: str,
    config: LLMConfig,
    force: bool = False,
) -> LLMAnalysisRun | None:
    if not config.enabled or not config.api_key:
        return None
    event = await session.get(EventCluster, event_cluster_id)
    if event is None:
        return None
    run = await _existing_llm_run(
        session,
        target_type="event_cluster",
        target_id=event_cluster_id,
        config=config,
        prompt_version=SUMMARY_PROMPT_VERSION,
    )
    if run is not None and run.status == "succeeded" and not force:
        return run
    prompt = build_event_summary_prompt(event)
    snapshot = event_input_snapshot(event, score_breakdown={}, market_move_score=0)
    run = await _prepare_llm_run(
        session,
        existing_run=run,
        target_type="event_cluster",
        target_id=event_cluster_id,
        config=config,
        prompt_version=SUMMARY_PROMPT_VERSION,
        prompt=prompt,
        input_snapshot=snapshot,
    )
    await session.flush()
    try:
        result, usage = await llm_provider(config).summarize_event(prompt)
    except Exception as exc:  # noqa: BLE001
        run.status = "failed"
        run.error_message = str(exc)
        run.updated_at = utcnow()
        return run
    run.status = "succeeded"
    run.result = result.model_dump()
    run.usage = usage
    run.updated_at = utcnow()
    return run


async def build_digest_narrative(
    session: AsyncSession,
    *,
    events: list[EventCluster],
    since: datetime,
    until: datetime,
    config: LLMConfig,
    force: bool = False,
) -> str | None:
    """Generate a natural-language narrative for a digest window.

    Returns the narrative text, or ``None`` when the LLM is disabled/unconfigured,
    there are no events, or the call fails -- callers fall back to the deterministic
    bulletin. The run is recorded (and cached per window) as an ``LLMAnalysisRun``.
    """
    if not config.enabled or not config.api_key or not events:
        return None
    target_id = f"daily:{until.astimezone(UTC).isoformat()}"
    run = await _existing_llm_run(
        session,
        target_type="digest",
        target_id=target_id,
        config=config,
        prompt_version=DIGEST_PROMPT_VERSION,
    )
    if run is not None and run.status == "succeeded" and not force:
        cached = (run.result or {}).get("summary")
        if cached:
            return str(cached)
    window_label = (
        f"{since.astimezone(UTC):%Y-%m-%d %H:%M} - "
        f"{until.astimezone(UTC):%Y-%m-%d %H:%M} UTC"
    )
    prompt = build_digest_summary_prompt(events, window_label=window_label)
    snapshot = {
        "window_start": since.astimezone(UTC).isoformat(),
        "window_end": until.astimezone(UTC).isoformat(),
        "event_count": len(events),
        "event_ids": [event.id for event in events],
    }
    run = await _prepare_llm_run(
        session,
        existing_run=run,
        target_type="digest",
        target_id=target_id,
        config=config,
        prompt_version=DIGEST_PROMPT_VERSION,
        prompt=prompt,
        input_snapshot=snapshot,
    )
    await session.flush()
    try:
        result, usage = await llm_provider(config).summarize_digest(prompt)
    except Exception as exc:  # noqa: BLE001 - fall back to the deterministic bulletin
        run.status = "failed"
        run.error_message = str(exc)
        run.updated_at = utcnow()
        return None
    run.status = "succeeded"
    run.result = result.model_dump()
    run.usage = usage
    run.updated_at = utcnow()
    # Assemble topic-separated text: a lead paragraph, then one block per theme
    # with the topic on its own line above its body, blank lines between blocks.
    blocks = [result.lead]
    blocks.extend(f"{section.topic}\n{section.body}" for section in result.sections)
    return "\n\n".join(blocks)


async def remove_watched_topic_overlap(
    session: AsyncSession,
    *,
    general_content: str,
    watched_content: str,
    since: datetime,
    until: datetime,
    config: LLMConfig,
) -> str | None:
    """Return only uncovered general prose; an empty string is a successful edit."""
    if not config.enabled or not config.api_key:
        return None
    snapshot = {
        "general_content": general_content,
        "watched_content": watched_content,
        "window_start": since.astimezone(UTC).isoformat(),
        "window_end": until.astimezone(UTC).isoformat(),
    }
    prompt = json.dumps(snapshot, ensure_ascii=False, sort_keys=True)
    target_id = prompt_hash(prompt)
    version = "digest-overlap-v1"
    run = await _existing_llm_run(
        session, target_type="digest_edit", target_id=target_id,
        config=config, prompt_version=version,
    )
    if run is not None and run.status == "succeeded":
        result = LLMEditedDigest.model_validate(run.result)
    else:
        run = await _prepare_llm_run(
            session, existing_run=run, target_type="digest_edit", target_id=target_id,
            config=config, prompt_version=version, prompt=prompt, input_snapshot=snapshot,
        )
        await session.flush()
        try:
            result, usage = await llm_provider(config).remove_digest_overlap(prompt)
        except Exception as exc:  # noqa: BLE001 - keep the original digest on editing failure
            run.status = "failed"
            run.error_message = str(exc)
            run.updated_at = utcnow()
            return None
        run.status = "succeeded"
        run.result = result.model_dump()
        run.usage = usage
        run.updated_at = utcnow()
    blocks = [result.lead.strip()] if result.lead.strip() else []
    blocks.extend(f"{section.topic}\n{section.body}" for section in result.sections)
    return "\n\n".join(blocks)


async def score_event_with_llm(
    session: AsyncSession,
    *,
    event_cluster_id: str,
    config: LLMConfig,
    force: bool = False,
) -> LLMAnalysisRun | None:
    if not config.enabled or not config.api_key:
        return None
    event = await session.get(EventCluster, event_cluster_id)
    if event is None:
        return None
    run = await _existing_llm_run(
        session,
        target_type="event_cluster",
        target_id=event_cluster_id,
        config=config,
        prompt_version=SCORE_PROMPT_VERSION,
    )
    if run is not None and run.status == "succeeded" and not force:
        return run
    move_score = await market_move_score_for_cluster(session, event)
    watch_entries = await watchlist_entries(session)
    base_score = score_event(
        ScoreInput(
            top_source_score=event.top_source_score,
            source_count=event.source_count,
            watchlist_tier=tier_for_entities(
                entities=event.affected_entities or [],
                tickers=event.affected_tickers or [],
                entries=watch_entries,
            ),
            is_duplicate=False,
            is_stale=event.status == "stale",
            unique_high_quality_source_count=int(event.high_quality_source_count or 0),
            status=event.status,
            market_move_score=move_score,
        )
    )
    score_breakdown = asdict(base_score)
    prompt = build_event_score_prompt(
        event,
        score_breakdown=score_breakdown,
        market_move_score=move_score,
    )
    snapshot = event_input_snapshot(
        event,
        score_breakdown=score_breakdown,
        market_move_score=move_score,
    )
    run = await _prepare_llm_run(
        session,
        existing_run=run,
        target_type="event_cluster",
        target_id=event_cluster_id,
        config=config,
        prompt_version=SCORE_PROMPT_VERSION,
        prompt=prompt,
        input_snapshot=snapshot,
    )
    await session.flush()
    try:
        result, usage = await llm_provider(config).score_event(prompt)
    except Exception as exc:  # noqa: BLE001
        run.status = "failed"
        run.error_message = str(exc)
        run.updated_at = utcnow()
        return run
    run.status = "succeeded"
    score_result = result.model_dump()
    score_result["score_modifier"] = clamp_score_modifier(
        int(score_result["score_modifier"]),
        minimum=config.min_modifier,
        maximum=config.max_modifier,
    )
    run.result = score_result
    run.usage = usage
    run.updated_at = utcnow()
    return run
async def enrich_event_clusters_with_llm(
    session: AsyncSession,
    *,
    config: LLMConfig,
    limit: int = 50,
    event_cluster_id: str | None = None,
    force: bool = False,
) -> int:
    if not config.enabled or not config.api_key:
        return 0
    stmt = select(EventCluster).order_by(EventCluster.created_at.desc()).limit(limit)
    if event_cluster_id is not None:
        stmt = select(EventCluster).where(EventCluster.id == event_cluster_id)
    clusters = list((await session.scalars(stmt)).all())
    watch_entries = await watchlist_entries(session)
    provider = llm_provider(config)
    work_items: list[tuple[LLMAnalysisRun, str]] = []
    for cluster in clusters:
        run = await _existing_llm_run(
            session,
            target_type="event_cluster",
            target_id=cluster.id,
            config=config,
            prompt_version=config.prompt_version,
        )
        if run is not None and run.status == "succeeded":
            continue
        move_score = await market_move_score_for_cluster(session, cluster)
        base_score = score_event(
            ScoreInput(
                top_source_score=cluster.top_source_score,
                source_count=cluster.source_count,
                watchlist_tier=tier_for_entities(
                    entities=cluster.affected_entities or [],
                    tickers=cluster.affected_tickers or [],
                    entries=watch_entries,
                ),
                is_duplicate=False,
                is_stale=cluster.status == "stale",
                unique_high_quality_source_count=int(cluster.high_quality_source_count or 0),
                status=cluster.status,
                market_move_score=move_score,
            )
        )
        cluster.relevance_score = base_score.relevance_score
        cluster.final_score = base_score.final_score
        if not force and not event_needs_llm_analysis(
            cluster,
            config=config,
            market_move_score=move_score,
        ):
            continue
        score_breakdown = asdict(base_score)
        prompt = build_event_analysis_prompt(
            cluster,
            score_breakdown=score_breakdown,
            market_move_score=move_score,
        )
        snapshot = event_input_snapshot(
            cluster,
            score_breakdown=score_breakdown,
            market_move_score=move_score,
        )
        if run is None:
            run = LLMAnalysisRun(
                target_type="event_cluster",
                target_id=cluster.id,
                provider=config.provider,
                model=config.model,
                prompt_version=config.prompt_version,
                prompt_hash=prompt_hash(prompt),
                input_snapshot=snapshot,
                status="running",
            )
            session.add(run)
        else:
            run.prompt_hash = prompt_hash(prompt)
            run.input_snapshot = snapshot
            run.status = "running"
            run.error_message = None
            run.result = None
            run.usage = None
            run.updated_at = utcnow()
        await session.flush()
        work_items.append((run, prompt))

    semaphore = asyncio.Semaphore(max(1, config.max_concurrency))

    async def analyze_with_limit(
        run: LLMAnalysisRun,
        prompt: str,
    ) -> tuple[LLMAnalysisRun, LLMAnalysis | None, dict[str, object] | None, Exception | None]:
        async with semaphore:
            try:
                analysis, usage = await provider.analyze_event(prompt)
            except Exception as exc:  # noqa: BLE001 - LLM failures must not block pipeline scoring
                return run, None, None, exc
            return run, analysis, usage, None

    results = await asyncio.gather(
        *(analyze_with_limit(run, prompt) for run, prompt in work_items)
    )

    count = 0
    for run, analysis, usage, error in results:
        if error is not None:
            run.status = "failed"
            run.error_message = str(error)
            run.updated_at = utcnow()
            continue
        if analysis is None:
            run.status = "failed"
            run.error_message = "LLM analysis returned no result"
            run.updated_at = utcnow()
            continue
        result = analysis.model_dump()
        result["score_modifier"] = clamp_score_modifier(
            int(result["score_modifier"]),
            minimum=config.min_modifier,
            maximum=config.max_modifier,
        )
        run.status = "succeeded"
        run.result = result
        run.usage = usage
        run.updated_at = utcnow()
        count += 1
    return count
