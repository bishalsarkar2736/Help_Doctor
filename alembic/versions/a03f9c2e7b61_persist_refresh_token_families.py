"""Persist refresh-family session state for MFA and revocation.

Existing family IDs are retained and backfilled with no MFA proof. Fully
revoked families remain revoked; active families preserve their rolling expiry.
Downgrading drops family proof and revocation state, so it is intentionally
lossy and must be coordinated with an application rollback.

Revision ID: a03f9c2e7b61
Revises: b8d2f4e61a09
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "a03f9c2e7b61"
down_revision: Union[str, Sequence[str], None] = "b8d2f4e61a09"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _validate_existing_rows(connection) -> None:
    invalid_row = connection.execute(
        sa.text(
            """
            SELECT id
            FROM refresh_tokens
            WHERE user_id IS NULL OR family_id IS NULL
            LIMIT 1
            """
        )
    ).first()
    if invalid_row is not None:
        raise RuntimeError(
            "Cannot create refresh-token families: refresh_tokens contains "
            "a null user_id or family_id."
        )

    mixed_owner = connection.execute(
        sa.text(
            """
            SELECT family_id
            FROM refresh_tokens
            GROUP BY family_id
            HAVING COUNT(DISTINCT user_id) > 1
            LIMIT 1
            """
        )
    ).first()
    if mixed_owner is not None:
        raise RuntimeError(
            "Cannot create refresh-token families: a family_id is associated "
            "with multiple users."
        )


def _backfill_existing_families(connection) -> None:
    connection.execute(
        sa.text(
            """
            INSERT INTO refresh_token_families
                (id, user_id, mfa_verified_at, revoked_at, expires_at, created_at)
            SELECT
                family_id,
                user_id,
                NULL,
                CASE
                    WHEN BOOL_AND(COALESCE(revoked, FALSE))
                    THEN COALESCE(MAX(revoked_at), now())
                    ELSE NULL
                END,
                MAX(expires_at),
                COALESCE(MIN(created_at), now())
            FROM refresh_tokens
            GROUP BY family_id, user_id
            """
        )
    )


def upgrade() -> None:
    connection = op.get_bind()
    _validate_existing_rows(connection)

    op.create_table(
        "refresh_token_families",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column(
            "mfa_verified_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
        sa.Column(
            "revoked_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            ondelete="CASCADE",
            name="fk_refresh_token_families_user_id_users",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_refresh_token_families"),
        sa.UniqueConstraint(
            "id",
            "user_id",
            name="uq_refresh_token_families_id_user_id",
        ),
    )
    op.create_index(
        "ix_refresh_token_families_user_id",
        "refresh_token_families",
        ["user_id"],
    )

    _backfill_existing_families(connection)

    op.alter_column(
        "refresh_tokens",
        "user_id",
        existing_type=sa.Integer(),
        nullable=False,
    )
    op.create_foreign_key(
        "fk_refresh_tokens_family_owner",
        "refresh_tokens",
        "refresh_token_families",
        ["family_id", "user_id"],
        ["id", "user_id"],
        ondelete="CASCADE",
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_refresh_tokens_family_owner",
        "refresh_tokens",
        type_="foreignkey",
    )
    op.alter_column(
        "refresh_tokens",
        "user_id",
        existing_type=sa.Integer(),
        nullable=True,
    )
    op.drop_index(
        "ix_refresh_token_families_user_id",
        table_name="refresh_token_families",
    )
    op.drop_table("refresh_token_families")
