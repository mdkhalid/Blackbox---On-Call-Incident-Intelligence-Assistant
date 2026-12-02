"""turn feedback with retrieval snapshot

Revision ID: 0007_turn_feedback
Revises: 0006_rls_force
Create Date: 2026-12-02
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0007_turn_feedback"
down_revision = "0006_rls_force"
branch_labels = None
depends_on = None


def _is_postgres() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def upgrade() -> None:
    op.create_table(
        "turn_feedback",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.String(), nullable=False),
        sa.Column("conversation_id", sa.String(), nullable=False),
        sa.Column("turn_id", sa.Integer(), nullable=False),
        sa.Column("helpful", sa.Boolean(), nullable=False),
        sa.Column("comment", sa.Text(), nullable=True),
        sa.Column("retrieval_json", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.String(), nullable=False),
    )
    op.create_index("ix_turn_feedback_tenant_id", "turn_feedback", ["tenant_id"])
    op.create_index(
        "ix_turn_feedback_conversation_id", "turn_feedback", ["conversation_id"]
    )
    op.create_index("ix_turn_feedback_turn_id", "turn_feedback", ["turn_id"])

    if _is_postgres():
        # Feedback is tenant data; the repository binds `app.tenant_id` per call.
        op.execute("ALTER TABLE turn_feedback ENABLE ROW LEVEL SECURITY")
        op.execute(
            """
            CREATE POLICY turn_feedback_tenant_isolation ON turn_feedback
            USING (tenant_id = current_setting('app.tenant_id', true))
            WITH CHECK (tenant_id = current_setting('app.tenant_id', true))
            """
        )
        op.execute("ALTER TABLE turn_feedback FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    if _is_postgres():
        op.execute(
            "DROP POLICY IF EXISTS turn_feedback_tenant_isolation ON turn_feedback"
        )
        op.execute("ALTER TABLE turn_feedback DISABLE ROW LEVEL SECURITY")
    op.drop_index("ix_turn_feedback_turn_id", table_name="turn_feedback")
    op.drop_index("ix_turn_feedback_conversation_id", table_name="turn_feedback")
    op.drop_index("ix_turn_feedback_tenant_id", table_name="turn_feedback")
    op.drop_table("turn_feedback")
