"""Initial schema for ResolveGuard Customer Support Resolution Agent.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-11-28
"""

from typing import Sequence, Union

from alembic import op
from sqlalchemy import text

from app.db.models import Base

revision: str = "0001_initial_schema"
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        bind.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    Base.metadata.create_all(bind=bind)


def downgrade() -> None:
    bind = op.get_bind()
    Base.metadata.drop_all(bind=bind)
