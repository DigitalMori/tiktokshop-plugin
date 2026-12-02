"""SQLAlchemy ORM models for the TikTok Shop plugin (SRP: mapping & sync audit persistence)."""

from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import relationship

from app.core.utils import utc_now
from app.db.base import Base


class TikTokShopProductMapORM(Base):
    """Maps a ZenShop product ID to its TikTok Shop product ID and sync state."""

    __tablename__ = "tiktok_shop_product_maps"

    id = Column(Integer, primary_key=True, autoincrement=True)
    zenshop_product_id = Column(Integer, unique=True, nullable=False, index=True)
    tiktok_product_id = Column(String(100), nullable=True, index=True)
    status = Column(String(32), nullable=False, default="pending")
    last_payload_hash = Column(String(64), nullable=True)
    last_synced_at = Column(DateTime, nullable=True)
    last_error = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=utc_now)
    updated_at = Column(DateTime, nullable=False, default=utc_now, onupdate=utc_now)

    skus = relationship(
        "TikTokShopSkuMapORM",
        back_populates="product_map",
        cascade="all, delete-orphan",
        order_by="TikTokShopSkuMapORM.id.asc()",
    )


class TikTokShopSkuMapORM(Base):
    """Maps a ZenShop variant (and optional size row) to a TikTok Shop SKU ID."""

    __tablename__ = "tiktok_shop_sku_maps"

    id = Column(Integer, primary_key=True, autoincrement=True)
    product_map_id = Column(
        Integer,
        ForeignKey("tiktok_shop_product_maps.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    zenshop_variant_id = Column(Integer, nullable=True, index=True)
    size_value = Column(String(100), nullable=True)
    zenshop_sku = Column(String(120), nullable=True, index=True)
    tiktok_sku_id = Column(String(100), nullable=True)
    last_quantity = Column(Integer, nullable=True)
    updated_at = Column(DateTime, nullable=False, default=utc_now, onupdate=utc_now)

    product_map = relationship("TikTokShopProductMapORM", back_populates="skus")


class TikTokShopCategoryMapORM(Base):
    """Maps a ZenShop category ID to a TikTok Shop taxonomy category ID."""

    __tablename__ = "tiktok_shop_category_maps"

    id = Column(Integer, primary_key=True, autoincrement=True)
    zenshop_category_id = Column(Integer, unique=True, nullable=False, index=True)
    tiktok_category_id = Column(String(100), nullable=False)
    tiktok_category_name = Column(String(255), nullable=True)
    updated_at = Column(DateTime, nullable=False, default=utc_now, onupdate=utc_now)


class TikTokShopSyncLogORM(Base):
    """Audit log of TikTok Shop catalog, inventory, and OAuth operations."""

    __tablename__ = "tiktok_shop_sync_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    action = Column(String(32), nullable=False)
    zenshop_product_id = Column(Integer, nullable=True, index=True)
    tiktok_product_id = Column(String(100), nullable=True)
    status = Column(String(16), nullable=False)
    message = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=utc_now, index=True)
