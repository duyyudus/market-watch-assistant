"""add story regions to news items and event clusters

Revision ID: 0018_story_regions
Revises: 0017_news_entity_is_primary
Create Date: 2026-12-27
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0018_story_regions"
down_revision: str | None = "0017_news_entity_is_primary"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("normalized_news_items", sa.Column("story_region", sa.String(32)))
    op.add_column("event_clusters", sa.Column("story_regions", postgresql.JSONB()))


def downgrade() -> None:
    op.drop_column("event_clusters", "story_regions")
    op.drop_column("normalized_news_items", "story_region")
