"""Advance enrolled users past the full pre-migration TOTP acceptance window.

The original replay-counter migration seeded only the database's current step.
This follow-up also blocks the verifier's one-step future drift allowance and
one additional step for bounded application/database clock skew.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "f4c20e91a6b3"
down_revision: Union[str, Sequence[str], None] = "e12f7a9c4d31"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _advance_totp_counters(bind, *, now_epoch: float | None = None) -> None:
    if now_epoch is None:
        now_epoch = bind.scalar(
            sa.select(sa.func.extract("epoch", sa.func.clock_timestamp()))
        )

    seed_counter = int(now_epoch // 30) + 2
    bind.execute(
        sa.text(
            """
            UPDATE users
            SET mfa_last_totp_counter =
                GREATEST(COALESCE(mfa_last_totp_counter, -1), :seed_counter)
            WHERE mfa_enabled IS TRUE
            """
        ),
        {"seed_counter": seed_counter},
    )


def upgrade() -> None:
    _advance_totp_counters(op.get_bind())


def downgrade() -> None:
    # Counter values cannot be lowered safely without reopening replay.
    pass
