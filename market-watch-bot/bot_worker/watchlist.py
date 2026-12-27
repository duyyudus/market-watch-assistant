from __future__ import annotations

import re
from dataclasses import dataclass, field


@dataclass(frozen=True)
class WatchlistEntry:
    name: str
    tier: str = "D"
    symbol: str | None = None
    entity_type: str = "macro_theme"
    region: str | None = None
    asset_class: str | None = None
    aliases: list[str] = field(default_factory=list)
    enabled: bool = True


def _term_matches(term: str, haystack: str) -> bool:
    """Whole-token match for ``term`` within an already-casefolded ``haystack``.

    Uses non-word-character lookarounds rather than naive ``in`` containment so a
    symbol/name cannot match as a substring of a larger word (e.g. "BID" inside
    "bidders" or "GAS" inside "gas-powered"). Lookarounds (not ``\\b``) are used so
    terms with internal punctuation such as "9988.HK" or "VN-Index" still match.
    """
    term = term.casefold().strip()
    if not term:
        return False
    return re.search(rf"(?<!\w){re.escape(term)}(?!\w)", haystack) is not None


def match_watchlist(text: str, entries: list[WatchlistEntry]) -> list[WatchlistEntry]:
    haystack = text.casefold()
    matches: list[WatchlistEntry] = []
    for entry in entries:
        if not entry.enabled:
            continue
        terms = [entry.name, *entry.aliases]
        if entry.symbol:
            terms.append(entry.symbol)
        if any(_term_matches(term, haystack) for term in terms):
            matches.append(entry)
    return matches


# Company names often contain these ("Barrick Gold", "Bitcoin Core") without being them.
EXACT_NAME_ENTITY_TYPES = {"commodity", "crypto", "currency"}


def exact_symbol_for_entity(name: str, entries: list[WatchlistEntry]) -> str | None:
    """Symbol of the watchlist entry whose name, alias or symbol is exactly ``name``."""
    wanted = name.casefold().strip()
    for entry in entries:
        if not entry.enabled or not entry.symbol:
            continue
        terms = [entry.name, entry.symbol, *entry.aliases]
        if wanted in {term.casefold().strip() for term in terms}:
            return entry.symbol
    return None


def resolve_entity_ticker(
    name: str, llm_ticker: str | None, entries: list[WatchlistEntry]
) -> str | None:
    """Pick an entity's ticker.

    An exact watchlist name beats the LLM's ticker, which may be hallucinated. A partial
    match only fills a missing ticker: "FPT Retail" (FRT) contains "FPT" but is another
    company.
    """
    return (
        exact_symbol_for_entity(name, entries)
        or llm_ticker
        or next(iter(symbols_for_entities([name], entries)), None)
    )


def symbols_for_entities(entities: list[str], entries: list[WatchlistEntry]) -> list[str]:
    """Map recognized entity names to watchlist ticker symbols.

    Matches each watchlist entry's name/aliases as whole tokens against the
    recognized entity strings. The symbol itself is deliberately *not* used as a
    match term: short ticker codes ("GAS", "BID") would otherwise hit substrings
    of ordinary words. Entity names extracted by the LLM are distinctive enough
    that whole-token name/alias matching is safe, so this lets a cluster acquire a
    ticker (e.g. "Vingroup" -> VIC) even when the LLM did not populate one.
    Pass only entities without a ticker of their own. Commodities, crypto and currencies
    must match the full name.
    """
    symbols: list[str] = []
    for entry in entries:
        if not entry.enabled or not entry.symbol:
            continue
        terms = [entry.name, *entry.aliases]
        if entry.entity_type in EXACT_NAME_ENTITY_TYPES:
            if any(exact_symbol_for_entity(entity, [entry]) for entity in entities if entity):
                symbols.append(entry.symbol)
            continue
        if any(
            _term_matches(term, entity.casefold())
            for entity in entities
            if entity
            for term in terms
        ):
            symbols.append(entry.symbol)
    return sorted(set(symbols))
