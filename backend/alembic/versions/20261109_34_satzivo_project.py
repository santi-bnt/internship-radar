"""Compatibility placeholder for the retired private profile-project revision."""

revision = "20261109_34"
down_revision = "20261104_33"
branch_labels = None
depends_on = None


def upgrade():
    # The original revision wrote owner-specific profile data. Never replay it.
    pass


def downgrade():
    pass
