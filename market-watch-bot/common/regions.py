"""Where a story takes place, as opposed to the region its news source covers.

``NormalizedNewsItem.region`` and ``EventCluster.regions`` come from the source and gate
clustering. ``story_region`` and ``story_regions`` come from the LLM classification and
drive filters and display.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Any

_US = {"us", "usa", "united_states", "united_states_of_america"}
_CHINA = {"china", "hong_kong"}
_ASIA = {
    "asia",
    "asia_pacific",
    "bangladesh",
    "cambodia",
    "central_asia",
    "east_asia",
    "india",
    "indonesia",
    "japan",
    "kazakhstan",
    "korean_peninsula",
    "laos",
    "malaysia",
    "myanmar",
    "nepal",
    "north_korea",
    "pakistan",
    "philippines",
    "singapore",
    "south_asia",
    "south_korea",
    "southeast_asia",
    "sri_lanka",
    "taiwan",
    "thailand",
}


def story_region(result: Mapping[str, Any], *, source_region: str) -> str | None:
    """Map a classification to us, vietnam, china, asia, crypto or global.

    Crypto counts as a region of its own, as it does for sources. None means the
    classification named no region.
    """
    label = "_".join(str(result.get("region") or "").casefold().replace("-", " ").split())
    if not label:
        return None
    if "vietnam" in label or label == "vn":
        return "vietnam"
    assets = [str(value).casefold() for value in result.get("asset_classes") or []]
    crypto_source = source_region.casefold() == "crypto"
    if label == "crypto" or assets[:1] == ["crypto"] or (crypto_source and "crypto" in assets):
        return "crypto"
    if label in _US:
        return "us"
    if label in _CHINA:
        return "china"
    if label in _ASIA:
        return "asia"
    return "global"


def summarize_story_regions(regions: Iterable[str | None]) -> list[str] | None:
    """Regions covering at least a third of an event's classified articles.

    The most common region always counts, so a stray article cannot retag an event.
    """
    counts = Counter(region for region in regions if region)
    if not counts:
        return None
    total, top = counts.total(), max(counts.values())
    return sorted(
        region for region, count in counts.items() if count == top or count * 3 >= total
    )


def event_regions(event: Any) -> list[str]:
    """Regions to show for an event, falling back to its sources' regions."""
    return list(getattr(event, "story_regions", None) or event.regions or [])
