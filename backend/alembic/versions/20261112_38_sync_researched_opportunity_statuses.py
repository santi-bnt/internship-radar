"""Compatibility placeholder for the retired private opportunity-status sync."""

revision = "20261112_38"
down_revision = "20261110_37"
branch_labels = None
depends_on = None


def upgrade():
    # The original revision wrote owner-specific opportunity statuses. Never replay it.
    pass


def downgrade():
    pass
