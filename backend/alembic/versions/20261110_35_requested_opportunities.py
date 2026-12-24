"""Compatibility placeholder for the retired private requested-opportunities import."""

revision = "20261110_35"
down_revision = "20261109_34"
branch_labels = None
depends_on = None


def upgrade():
    # The original revision wrote owner-specific opportunity rows. Never replay it.
    pass


def downgrade():
    pass
