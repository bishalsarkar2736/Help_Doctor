from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func

from app.db.base import Base


class RefreshTokenFamily(Base):
    __tablename__ = "refresh_token_families"
    __table_args__ = (
        UniqueConstraint(
            "id",
            "user_id",
            name="uq_refresh_token_families_id_user_id",
        ),
    )

    id = Column(String(36), primary_key=True)
    user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    mfa_verified_at = Column(DateTime(timezone=True), nullable=True)
    revoked_at = Column(DateTime(timezone=True), nullable=True)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    tokens = relationship(
        "RefreshToken",
        back_populates="family",
        foreign_keys="[RefreshToken.family_id, RefreshToken.user_id]",
        passive_deletes=True,
        overlaps="refresh_tokens,user",
    )
