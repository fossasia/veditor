"""Add multi-speaker support and cut edit tracking to talks.

Revision ID: 0026
Revises: 0025
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision: str = '0026'
down_revision: str | Sequence[str] | None = '0025'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.drop_index(op.f('ix_talks_speaker_email'), table_name='talks', if_exists=True)
    op.add_column(
        'talks',
        sa.Column(
            'speaker_emails',
            postgresql.ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
    )
    op.execute(
        """
        UPDATE talks
        SET speaker_emails = ARRAY[lower(btrim(speaker_email))]
        WHERE speaker_email IS NOT NULL AND btrim(speaker_email) <> ''
        """
    )
    op.drop_column('talks', 'speaker_email')
    op.create_index(
        'ix_talks_speaker_emails',
        'talks',
        ['speaker_emails'],
        unique=False,
        postgresql_using='gin',
    )
    op.add_column(
        'talks', sa.Column('cut_by_email', sa.String(length=255), nullable=True)
    )
    op.add_column(
        'talks', sa.Column('cut_at', sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    """Downgrade schema."""
    has_multi_speaker = (
        op.get_bind()
        .execute(
            sa.text(
                'SELECT EXISTS (SELECT 1 FROM talks WHERE cardinality(speaker_emails) > 1)'
            )
        )
        .scalar()
    )
    if has_multi_speaker:
        raise RuntimeError(
            'Cannot downgrade migration 0026 while talks have multiple speaker_emails; reduce each talk to at most one speaker first.'
        )
    op.drop_column('talks', 'cut_at')
    op.drop_column('talks', 'cut_by_email')
    op.drop_index('ix_talks_speaker_emails', table_name='talks')
    op.add_column(
        'talks', sa.Column('speaker_email', sa.String(length=255), nullable=True)
    )
    op.execute(
        """
        UPDATE talks
        SET speaker_email = speaker_emails[1]
        WHERE cardinality(speaker_emails) > 0
        """
    )
    op.drop_column('talks', 'speaker_emails')
    op.create_index(
        op.f('ix_talks_speaker_email'), 'talks', ['speaker_email'], unique=False
    )
