"""Track the most recently accepted TOTP time step.

Existing enrolled users are advanced through the migration-time step so a
code accepted before deployment cannot be replayed during its remaining
validity window. They may need to wait for the next authenticator code.
Downgrading removes this replay history and must be coordinated with an
application rollback.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "e12f7a9c4d31"
down_revision: Union[str, Sequence[str], None] = "a03f9c2e7b61"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("mfa_last_totp_counter", sa.BigInteger(), nullable=True),
    )
    op.execute(
        """
        UPDATE users
        SET mfa_last_totp_counter =
            FLOOR(EXTRACT(EPOCH FROM CURRENT_TIMESTAMP) / 30)::BIGINT
        WHERE mfa_enabled IS TRUE
        """
    )


def downgrade() -> None:
    op.drop_column("users", "mfa_last_totp_counter")
