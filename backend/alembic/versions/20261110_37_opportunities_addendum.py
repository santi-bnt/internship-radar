"""Compatibility placeholder for the retired private research addendum."""

revision = "20261110_37"
down_revision = "20261110_36"
branch_labels = None
depends_on = None


def upgrade():
    # The original revision wrote owner-specific opportunity rows. Never replay it.
    pass


def downgrade():
    pass
