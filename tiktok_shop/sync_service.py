"""Catalog and inventory synchronization orchestrator for TikTok Shop (SRP + DIP)."""

from dataclasses import dataclass
import logging
from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy.orm import Session

from app.core.utils import utc_now

from .client import ITikTokShopClient, TikTokShopApiError
from .config import TikTokShopConfig
from .mapper import MappedSku, TikTokCatalogMapper, extract_skus
from .models import (
    TikTokShopCategoryMapORM,
    TikTokShopProductMapORM,
    TikTokShopSkuMapORM,
    TikTokShopSyncLogORM,
)

logger = logging.getLogger(__name__)


@dataclass
class SyncOutcome:
    """Result of syncing a single ZenShop product."""

    zenshop_product_id: int
    action: str
    status: str  # "synced" | "skipped" | "deactivated" | "deleted" | "pending" | "error"
    tiktok_product_id: Optional[str] = None
    message: str = ""


class TikTokCatalogSyncService:
    """Orchestrates product, variant, and inventory synchronization between ZenShop and TikTok Shop."""

    def __init__(
        self,
        session: Session,
        client: ITikTokShopClient,
        config: TikTokShopConfig,
        mapper: Optional[TikTokCatalogMapper] = None,
    ):
        self._db = session
        self._client = client
        self._config = config
        self._mapper = mapper or TikTokCatalogMapper(
            currency=config.currency,
            warehouse_id=config.warehouse_id,
            default_category_id=config.default_category_id,
            public_base_url=config.public_base_url,
        )

    def resolve_category_id(self, product: Any) -> str:
        """2-level category resolution: per-category mapping first, then default fallback."""
        cat_id = getattr(product, "category_id", None)
        if cat_id is not None:
            mapped = (
                self._db.query(TikTokShopCategoryMapORM)
                .filter(TikTokShopCategoryMapORM.zenshop_category_id == cat_id)
                .first()
            )
            if mapped and mapped.tiktok_category_id:
                return str(mapped.tiktok_category_id).strip()
        return self._config.default_category_id

    def _get_or_create_map(self, product_id: int) -> TikTokShopProductMapORM:
        mapping = (
            self._db.query(TikTokShopProductMapORM)
            .filter(TikTokShopProductMapORM.zenshop_product_id == product_id)
            .first()
        )
        if mapping is None:
            mapping = TikTokShopProductMapORM(zenshop_product_id=product_id, status="pending")
            self._db.add(mapping)
            self._db.flush()
        return mapping

    def _log(
        self,
        action: str,
        status: str,
        message: str,
        *,
        product_id: Optional[int] = None,
        tiktok_product_id: Optional[str] = None,
    ) -> None:
        self._db.add(
            TikTokShopSyncLogORM(
                action=action,
                zenshop_product_id=product_id,
                tiktok_product_id=tiktok_product_id,
                status=status,
                message=message[:1000] if message else "",
                created_at=utc_now(),
            )
        )

    def _save_sku_mappings(
        self,
        mapping: TikTokShopProductMapORM,
        local_skus: List[MappedSku],
        remote_skus: List[Dict[str, Any]],
    ) -> None:
        remote_by_seller_sku: Dict[str, str] = {}
        for r in remote_skus or []:
            s_sku = str(r.get("seller_sku") or "").strip()
            r_id = str(r.get("id") or "").strip()
            if s_sku and r_id:
                remote_by_seller_sku[s_sku] = r_id

        existing_by_sku = {s.zenshop_sku: s for s in mapping.skus if s.zenshop_sku}
        mapping.skus.clear()
        self._db.flush()
        for local in local_skus:
            prev = existing_by_sku.get(local.seller_sku)
            tiktok_sku_id = remote_by_seller_sku.get(local.seller_sku) or (prev.tiktok_sku_id if prev else None)
            mapping.skus.append(
                TikTokShopSkuMapORM(
                    zenshop_variant_id=local.zenshop_variant_id,
                    size_value=local.size_value,
                    zenshop_sku=local.seller_sku,
                    tiktok_sku_id=tiktok_sku_id,
                    last_quantity=local.quantity,
                    updated_at=utc_now(),
                )
            )

    def sync_product(self, product: Any, *, force: bool = False) -> SyncOutcome:
        """Create, update, or deactivate a single ZenShop product on TikTok Shop."""
        product_id = int(product.id)
        is_archived = getattr(product, "archived_at", None) is not None
        is_active = bool(getattr(product, "is_active", True))

        if is_archived or not is_active:
            return self.deactivate_product(product_id)

        mapping = self._get_or_create_map(product_id)
        category_id = self.resolve_category_id(product)
        if not category_id:
            msg = "Missing TikTok Shop category mapping and default category_id."
            mapping.status = "pending"
            mapping.last_error = msg
            self._log("sync", "skipped", msg, product_id=product_id, tiktok_product_id=mapping.tiktok_product_id)
            self._db.commit()
            return SyncOutcome(product_id, "sync", "pending", mapping.tiktok_product_id, msg)

        payload = self._mapper.build_product_payload(product, category_id=category_id)
        payload_hash = self._mapper.payload_hash(payload)
        if not force and mapping.tiktok_product_id and mapping.status == "synced" and mapping.last_payload_hash == payload_hash:
            return SyncOutcome(product_id, "update", "skipped", mapping.tiktok_product_id, "No changes detected.")

        local_skus = extract_skus(product)
        action = "update" if mapping.tiktok_product_id else "create"
        try:
            if mapping.tiktok_product_id:
                resp = self._client.update_product(mapping.tiktok_product_id, payload)
                tiktok_id = str(resp.get("product_id") or mapping.tiktok_product_id)
            else:
                resp = self._client.create_product(payload)
                tiktok_id = str(resp.get("product_id") or "")
                if not tiktok_id:
                    raise TikTokShopApiError("TikTok Shop create_product did not return product_id.")

            mapping.tiktok_product_id = tiktok_id
            mapping.status = "synced"
            mapping.last_payload_hash = payload_hash
            mapping.last_synced_at = utc_now()
            mapping.last_error = None
            self._save_sku_mappings(mapping, local_skus, list(resp.get("skus") or []))
            self._log(action, "success", f"Product {action}d successfully.", product_id=product_id, tiktok_product_id=tiktok_id)
            self._db.commit()
            return SyncOutcome(product_id, action, "synced", tiktok_id, f"Product {action}d.")
        except Exception as exc:
            logger.warning("[TikTokShop] %s failed for product #%s: %s", action, product_id, exc)
            mapping.status = "error"
            mapping.last_error = str(exc)
            self._log(action, "error", str(exc), product_id=product_id, tiktok_product_id=mapping.tiktok_product_id)
            self._db.commit()
            return SyncOutcome(product_id, action, "error", mapping.tiktok_product_id, str(exc))

    def sync_inventory(self, product: Any) -> SyncOutcome:
        """Fast-path inventory-only update for a product; falls back to full product sync if SKUs are unmapped."""
        product_id = int(product.id)
        mapping = (
            self._db.query(TikTokShopProductMapORM)
            .filter(TikTokShopProductMapORM.zenshop_product_id == product_id)
            .first()
        )
        if mapping is None or not mapping.tiktok_product_id:
            return self.sync_product(product)

        local_skus = extract_skus(product)
        sku_map_by_code = {s.zenshop_sku: s for s in mapping.skus if s.zenshop_sku and s.tiktok_sku_id}
        if not local_skus or any(s.seller_sku not in sku_map_by_code for s in local_skus):
            return self.sync_product(product, force=True)

        inv_payload: List[Dict[str, Any]] = []
        changed = False
        for local in local_skus:
            row = sku_map_by_code[local.seller_sku]
            if row.last_quantity != local.quantity:
                changed = True
            inv_entry: Dict[str, Any] = {"quantity": local.quantity}
            if self._config.warehouse_id:
                inv_entry["warehouse_id"] = self._config.warehouse_id
            inv_payload.append({"id": row.tiktok_sku_id, "inventory": [inv_entry]})

        if not changed:
            return SyncOutcome(product_id, "inventory", "skipped", mapping.tiktok_product_id, "Stock unchanged.")

        try:
            self._client.update_inventory(mapping.tiktok_product_id, inv_payload)
            for local in local_skus:
                row = sku_map_by_code[local.seller_sku]
                row.last_quantity = local.quantity
                row.updated_at = utc_now()
            mapping.last_synced_at = utc_now()
            mapping.last_error = None
            self._log("inventory", "success", "Inventory quantities updated.", product_id=product_id, tiktok_product_id=mapping.tiktok_product_id)
            self._db.commit()
            return SyncOutcome(product_id, "inventory", "synced", mapping.tiktok_product_id, "Inventory updated.")
        except Exception as exc:
            logger.warning("[TikTokShop] inventory update failed for product #%s: %s", product_id, exc)
            mapping.last_error = str(exc)
            self._log("inventory", "error", str(exc), product_id=product_id, tiktok_product_id=mapping.tiktok_product_id)
            self._db.commit()
            return SyncOutcome(product_id, "inventory", "error", mapping.tiktok_product_id, str(exc))

    def deactivate_product(self, product_id: int) -> SyncOutcome:
        """Deactivate a mapped product on TikTok Shop when archived or disabled in ZenShop."""
        mapping = (
            self._db.query(TikTokShopProductMapORM)
            .filter(TikTokShopProductMapORM.zenshop_product_id == product_id)
            .first()
        )
        if mapping is None or not mapping.tiktok_product_id:
            return SyncOutcome(product_id, "deactivate", "skipped", None, "Product not synced to TikTok Shop.")
        if mapping.status == "deactivated":
            return SyncOutcome(product_id, "deactivate", "skipped", mapping.tiktok_product_id, "Already deactivated.")

        try:
            self._client.deactivate_products([mapping.tiktok_product_id])
            mapping.status = "deactivated"
            mapping.last_synced_at = utc_now()
            mapping.last_error = None
            self._log("deactivate", "success", "Product deactivated on TikTok Shop.", product_id=product_id, tiktok_product_id=mapping.tiktok_product_id)
            self._db.commit()
            return SyncOutcome(product_id, "deactivate", "deactivated", mapping.tiktok_product_id, "Deactivated.")
        except Exception as exc:
            logger.warning("[TikTokShop] deactivate failed for product #%s: %s", product_id, exc)
            mapping.status = "error"
            mapping.last_error = str(exc)
            self._log("deactivate", "error", str(exc), product_id=product_id, tiktok_product_id=mapping.tiktok_product_id)
            self._db.commit()
            return SyncOutcome(product_id, "deactivate", "error", mapping.tiktok_product_id, str(exc))

    def delete_product(self, product_id: int) -> SyncOutcome:
        """Delete a mapped product on TikTok Shop when permanently purged from ZenShop."""
        mapping = (
            self._db.query(TikTokShopProductMapORM)
            .filter(TikTokShopProductMapORM.zenshop_product_id == product_id)
            .first()
        )
        if mapping is None or not mapping.tiktok_product_id:
            return SyncOutcome(product_id, "delete", "skipped", None, "Product not synced to TikTok Shop.")

        tiktok_id = mapping.tiktok_product_id
        try:
            self._client.delete_products([tiktok_id])
            mapping.status = "deleted"
            mapping.last_synced_at = utc_now()
            mapping.last_error = None
            self._log("delete", "success", "Product deleted from TikTok Shop.", product_id=product_id, tiktok_product_id=tiktok_id)
            self._db.commit()
            return SyncOutcome(product_id, "delete", "deleted", tiktok_id, "Deleted.")
        except Exception as exc:
            logger.warning("[TikTokShop] delete failed for product #%s: %s", product_id, exc)
            mapping.status = "error"
            mapping.last_error = str(exc)
            self._log("delete", "error", str(exc), product_id=product_id, tiktok_product_id=tiktok_id)
            self._db.commit()
            return SyncOutcome(product_id, "delete", "error", tiktok_id, str(exc))

    def sync_full_catalog(self, products: Iterable[Any], *, force: bool = False) -> Dict[str, Any]:
        """Synchronize all provided ZenShop products and return a summary report."""
        summary = {"total": 0, "synced": 0, "skipped": 0, "deactivated": 0, "pending": 0, "errors": 0}
        for product in products:
            summary["total"] += 1
            outcome = self.sync_product(product, force=force)
            if outcome.status == "synced":
                summary["synced"] += 1
            elif outcome.status == "deactivated":
                summary["deactivated"] += 1
            elif outcome.status == "pending":
                summary["pending"] += 1
            elif outcome.status == "error":
                summary["errors"] += 1
            else:
                summary["skipped"] += 1

        self._log(
            "full_sync",
            "error" if summary["errors"] else "success",
            f"Full sync completed: {summary}",
        )
        self._db.commit()
        return summary
