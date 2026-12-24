"""Compatibility placeholder for the retired private research-opportunities import."""

revision = "20261110_36"
down_revision = "20261110_35"
branch_labels = None
depends_on = None


def upgrade():
    # The original revision wrote owner-specific opportunity rows. Never replay it.
    pass


def downgrade():
    pass
