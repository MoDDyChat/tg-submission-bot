"""drop publications caption snapshot

The publisher now always reads the live ``submissions.caption``, so an edit
made after scheduling reaches the channel instead of being hidden by the stale
snapshot. The stored snapshot values are dropped without preservation; the
downgrade restores the column but not its data.

Revision ID: 0006_drop_edited_caption
Revises: 0005_suggested_tags
Create Date: 2026-11-26
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0006_drop_edited_caption'
down_revision: Union[str, None] = '0005_suggested_tags'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_column('publications', 'edited_caption')


def downgrade() -> None:
    op.add_column('publications', sa.Column('edited_caption', sa.Text(), nullable=True))
