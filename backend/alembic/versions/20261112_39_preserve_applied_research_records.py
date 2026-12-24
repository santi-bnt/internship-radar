"""Compatibility placeholder for the retired private applied-status repair."""

revision = "20261112_39"
down_revision = "20261112_38"
branch_labels = None
depends_on = None


def upgrade():
    # The original revision touched owner-specific status and application data.
    pass


def downgrade():
    pass
