from sqlalchemy import Boolean, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TenantScopedMixin, TimestampMixin, UUIDPKMixin


class InboundNumber(Base, UUIDPKMixin, TenantScopedMixin, TimestampMixin):
    """A Plivo destination number explicitly assigned to exactly one tenant."""
    __tablename__ = "inbound_numbers"

    number: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False, default="plivo")
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    __table_args__ = (UniqueConstraint("provider", "number", name="uq_inbound_number_provider_number"),)
