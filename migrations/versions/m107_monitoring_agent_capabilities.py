"""Preserve legacy job access and require an explicit snapshot viewer grant."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "m107_monitoring_agent_caps"
down_revision = "m106_monitoring_archive_modes"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "monitoring_agents",
        sa.Column(
            "capabilities",
            ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("ARRAY['monitoring.jobs']"),
        ),
    )
    op.create_check_constraint(
        "monitoring_agent_capability",
        "monitoring_agents",
        "cardinality(capabilities) = 1 "
        "AND capabilities <@ ARRAY['monitoring.jobs', 'snapshot.open']",
    )
    op.alter_column("monitoring_agents", "capabilities", server_default=None)


def downgrade():
    op.drop_constraint("monitoring_agent_capability", "monitoring_agents", type_="check")
    op.drop_column("monitoring_agents", "capabilities")
