import uuid
from datetime import datetime, timezone

from sqlalchemy import DateTime, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


def _uuid() -> str:
    return str(uuid.uuid4())


def _now() -> datetime:
    return datetime.now(timezone.utc)


class VehicleLoading(Base):
    __tablename__ = "vehicle_loadings"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    organization_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    delivery_partner_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    vehicle_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("vehicles.id", ondelete="SET NULL"), nullable=True, index=True
    )
    warehouse_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("warehouses.id", ondelete="SET NULL"), nullable=True, index=True
    )
    date: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="active", nullable=False, index=True)
    # Whether the partner has confirmed what is on the vehicle -- separate from `status`
    # (active / closed). draft: first load not confirmed yet. pending: stock added or
    # edited after a confirm. confirmed: the partner confirmed the load. End of day is
    # refused until it is confirmed. Rows from before this column read as confirmed.
    # The default is "confirmed" on purpose (the startup column auto-add backfills existing
    # rows with it): the two places that start a run set "draft" explicitly.
    load_status: Mapped[str] = mapped_column(
        String(20), default="confirmed", server_default="confirmed", nullable=False
    )

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now, nullable=False
    )

    reconciliations: Mapped[list["VehicleStockReconciliation"]] = relationship(
        back_populates="loading", cascade="all, delete-orphan", lazy="selectin"
    )
    items: Mapped[list["VehicleLoadingItem"]] = relationship(
        back_populates="loading", cascade="all, delete-orphan", lazy="selectin"
    )
    delivery_partner: Mapped["User"] = relationship(foreign_keys=[delivery_partner_id], lazy="joined")  # noqa: F821
    vehicle: Mapped["Vehicle | None"] = relationship(foreign_keys=[vehicle_id], lazy="joined")  # noqa: F821
    warehouse: Mapped["Warehouse | None"] = relationship(foreign_keys=[warehouse_id], lazy="joined")  # noqa: F821


class VehicleLoadingItem(Base):
    __tablename__ = "vehicle_loading_items"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    loading_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("vehicle_loadings.id", ondelete="CASCADE"), nullable=False, index=True
    )
    product_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("products.id", ondelete="SET NULL"), nullable=True
    )
    variant_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("product_variants.id", ondelete="SET NULL"), nullable=True
    )
    product_name: Mapped[str] = mapped_column(String(200), nullable=False)
    loaded_qty: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    extra_qty: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    returned_qty: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    delivered_qty: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    loading: Mapped["VehicleLoading"] = relationship(back_populates="items")
    # Read-only, batch-loaded (one query per list, not per line) for the sku / uom /
    # variant name columns of the vehicle stock screens.
    product: Mapped["Product | None"] = relationship(  # noqa: F821
        foreign_keys=[product_id], lazy="selectin", viewonly=True
    )
    variant: Mapped["ProductVariant | None"] = relationship(  # noqa: F821
        foreign_keys=[variant_id], lazy="selectin", viewonly=True
    )

    @property
    def sku(self) -> str | None:
        """The variant's SKU when the line is a variant, else the product's."""
        if self.variant is not None and self.variant.sku:
            return self.variant.sku
        return self.product.sku if self.product is not None else None

    @property
    def uom(self) -> str | None:
        return self.product.uom if self.product is not None else None

    @property
    def variant_name(self) -> str | None:
        return self.variant.name if self.variant is not None else None

    @property
    def remaining_qty(self) -> int:
        """Stock remaining on vehicle before return (max(0, loaded + extra - delivered))."""
        return max((self.loaded_qty or 0) + (self.extra_qty or 0) - (self.delivered_qty or 0), 0)

    @property
    def expected_closing_qty(self) -> int:
        """Expected closing stock after return (max(0, loaded + extra - delivered - returned))."""
        return max((self.loaded_qty or 0) + (self.extra_qty or 0) - (self.delivered_qty or 0) - (self.returned_qty or 0), 0)


class VehicleStockReconciliation(Base):
    __tablename__ = "vehicle_stock_reconciliations"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    organization_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    loading_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("vehicle_loadings.id", ondelete="CASCADE"), nullable=False, index=True
    )
    reconciled_by_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    status: Mapped[str] = mapped_column(String(30), default="reconciled", nullable=False)
    notes: Mapped[str | None] = mapped_column(String(500), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now, nullable=False
    )

    loading: Mapped["VehicleLoading"] = relationship(back_populates="reconciliations")
    reconciled_by: Mapped["User"] = relationship(foreign_keys=[reconciled_by_id], lazy="joined")  # noqa: F821
    items: Mapped[list["VehicleReconciliationItem"]] = relationship(
        back_populates="reconciliation", cascade="all, delete-orphan", lazy="selectin"
    )


class VehicleReconciliationItem(Base):
    __tablename__ = "vehicle_reconciliation_items"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    reconciliation_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("vehicle_stock_reconciliations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    loading_item_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("vehicle_loading_items.id", ondelete="SET NULL"), nullable=True, index=True
    )
    product_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("products.id", ondelete="SET NULL"), nullable=True
    )
    variant_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("product_variants.id", ondelete="SET NULL"), nullable=True
    )
    product_name: Mapped[str] = mapped_column(String(200), nullable=False)
    loaded_qty: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    extra_qty: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    delivered_qty: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    returned_qty: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    expected_closing_qty: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    physical_qty: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    variance_qty: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    notes: Mapped[str | None] = mapped_column(String(300), nullable=True)

    reconciliation: Mapped["VehicleStockReconciliation"] = relationship(back_populates="items")

