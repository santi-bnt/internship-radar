"""Compatibility placeholder for the retired private NXP opportunity import."""

revision = "20261112_40"
down_revision = "20261112_39"
branch_labels = None
depends_on = None


def upgrade():
    # The original revision wrote owner-specific opportunity rows. Never replay it.
    pass


def downgrade():
    pass
