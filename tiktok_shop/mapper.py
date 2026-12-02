"""Maps ZenShop products, variants, size rows, prices, and stock to TikTok Shop v202309 payloads (SRP)."""

from dataclasses import dataclass
import hashlib
import json
from typing import Any, Dict, List, Optional

from app.core.size_rows import dict_rows, row_label, to_number
from app.core.system_keys import is_size_key_name


@dataclass(frozen=True)
class MappedSku:
    """Normalized representation of a ZenShop sellable unit (variant or variant+size row)."""

    zenshop_variant_id: Optional[int]
    size_value: Optional[str]
    seller_sku: str
    price: float
    quantity: int
    sales_attributes: List[Dict[str, str]]
    barcode: Optional[str] = None


def _compute_discounted_price(base_price: float, discount_value: Optional[float], discount_type: Optional[str]) -> float:
    if discount_value is None or discount_value <= 0:
        return round(max(0.0, base_price), 2)
    dtype = (discount_type or "percent").lower()
    if dtype == "final":
        return round(max(0.0, float(discount_value)), 2)
    if dtype == "amount":
        return round(max(0.0, base_price - float(discount_value)), 2)
    return round(max(0.0, base_price * (1.0 - float(discount_value) / 100.0)), 2)


def _extract_size_rows(variant: Any) -> List[Dict[str, Any]]:
    for kv in (getattr(variant, "key_values", None) or []):
        key_def = getattr(kv, "key_def", None)
        if key_def is not None and is_size_key_name(key_def.name):
            rows = dict_rows(kv.value)
            if rows:
                return rows
    return []


def extract_skus(product: Any) -> List[MappedSku]:
    """Extract all active, non-archived sellable SKUs from a ZenShop ProductORM."""
    base_product_price = float(getattr(product, "price", 0.0) or 0.0)
    prod_disc_val = getattr(product, "discount_value", None)
    prod_disc_type = getattr(product, "discount_type", None)

    variants = [
        v for v in (getattr(product, "variants", None) or [])
        if getattr(v, "archived_at", None) is None and getattr(v, "is_active", True)
    ]

    skus: List[MappedSku] = []
    if not variants:
        price = _compute_discounted_price(base_product_price, prod_disc_val, prod_disc_type)
        skus.append(
            MappedSku(
                zenshop_variant_id=None,
                size_value=None,
                seller_sku=f"ZS-{product.id}",
                price=price,
                quantity=0,
                sales_attributes=[],
            )
        )
        return skus

    for variant in variants:
        v_price_raw = getattr(variant, "price", None)
        v_base_price = float(v_price_raw) if v_price_raw is not None else base_product_price
        v_disc_val = getattr(variant, "discount_value", None)
        v_disc_type = getattr(variant, "discount_type", None)
        if v_disc_val is None:
            v_disc_val, v_disc_type = prod_disc_val, prod_disc_type

        size_rows = _extract_size_rows(variant)
        if size_rows:
            for row in size_rows:
                size_name = row_label(row)
                if not size_name:
                    continue
                r_price_raw = to_number(row.get("price"))
                r_base = r_price_raw if r_price_raw is not None else v_base_price
                r_disc_val = to_number(row.get("discount_value"))
                r_disc_type = row.get("discount_type")
                if r_disc_val is None:
                    r_disc_val, r_disc_type = v_disc_val, v_disc_type
                final_price = _compute_discounted_price(r_base, r_disc_val, r_disc_type)
                qty = max(0, int(to_number(row.get("stock")) or 0))
                seller_sku = str(row.get("sku") or f"ZS-{product.id}-{variant.id}-{size_name}").strip()
                skus.append(
                    MappedSku(
                        zenshop_variant_id=variant.id,
                        size_value=size_name,
                        seller_sku=seller_sku,
                        price=final_price,
                        quantity=qty,
                        sales_attributes=[
                            {"name": "Variant", "value_name": str(variant.name)},
                            {"name": "Size", "value_name": size_name},
                        ],
                        barcode=row.get("barcode") or getattr(variant, "barcode", None),
                    )
                )
        else:
            final_price = _compute_discounted_price(v_base_price, v_disc_val, v_disc_type)
            qty = max(0, int(getattr(variant, "stock", 0) or 0))
            seller_sku = str(getattr(variant, "sku", None) or f"ZS-{product.id}-{variant.id}").strip()
            skus.append(
                MappedSku(
                    zenshop_variant_id=variant.id,
                    size_value=None,
                    seller_sku=seller_sku,
                    price=final_price,
                    quantity=qty,
                    sales_attributes=[{"name": "Variant", "value_name": str(variant.name)}],
                    barcode=getattr(variant, "barcode", None),
                )
            )
    return skus


class TikTokCatalogMapper:
    """Converts ZenShop ProductORM objects into TikTok Shop v202309 API payloads."""

    def __init__(
        self,
        *,
        currency: str = "EUR",
        warehouse_id: str = "",
        default_category_id: str = "",
        public_base_url: str = "",
    ):
        self._currency = (currency or "EUR").upper()
        self._warehouse_id = warehouse_id
        self._default_category_id = default_category_id
        self._public_base_url = (public_base_url or "").rstrip("/")

    def _resolve_image_urls(self, product: Any) -> List[str]:
        urls: List[str] = []
        raw_images = list(getattr(product, "images", None) or [])
        if not raw_images and getattr(product, "image_url", None):
            raw_images = [product.image_url]
        for img in raw_images:
            if not img or not isinstance(img, str):
                continue
            if img.startswith(("http://", "https://")):
                urls.append(img)
            elif self._public_base_url and img.startswith("/"):
                urls.append(f"{self._public_base_url}{img}")
        return urls[:9]

    def build_product_payload(self, product: Any, category_id: Optional[str] = None) -> Dict[str, Any]:
        """Build a TikTok Shop v202309 create/update product payload."""
        skus = extract_skus(product)
        tiktok_skus: List[Dict[str, Any]] = []
        for s in skus:
            inv_entry: Dict[str, Any] = {"quantity": s.quantity}
            if self._warehouse_id:
                inv_entry["warehouse_id"] = self._warehouse_id
            sku_entry: Dict[str, Any] = {
                "seller_sku": s.seller_sku,
                "price": {"amount": f"{s.price:.2f}", "currency": self._currency},
                "sales_attributes": s.sales_attributes,
                "inventory": [inv_entry],
            }
            if s.barcode:
                sku_entry["identifier_code"] = {"code": str(s.barcode), "type": "EAN"}
            tiktok_skus.append(sku_entry)

        weight_val = max(0.01, float(getattr(product, "weight", None) or 0.5))
        payload: Dict[str, Any] = {
            "title": str(getattr(product, "name", "") or f"Product #{product.id}")[:255],
            "description": str(getattr(product, "description", None) or getattr(product, "name", "") or ""),
            "category_id": str(category_id or self._default_category_id or ""),
            "skus": tiktok_skus,
            "package_weight": {"value": f"{weight_val:.2f}", "unit": "KILOGRAM"},
            "is_cod_allowed": False,
        }

        width = getattr(product, "width", None)
        depth = getattr(product, "depth", None)
        height = getattr(product, "height", None)
        if width and depth and height:
            payload["package_dimensions"] = {
                "length": str(int(round(float(depth)))),
                "width": str(int(round(float(width)))),
                "height": str(int(round(float(height)))),
                "unit": "CENTIMETER",
            }

        image_urls = self._resolve_image_urls(product)
        if image_urls:
            payload["main_images"] = [{"url": u} for u in image_urls]

        return payload

    @staticmethod
    def payload_hash(payload: Dict[str, Any]) -> str:
        """Deterministic SHA-256 hash of a product payload to skip redundant updates."""
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()
