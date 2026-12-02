"""TikTok Shop ZenShop plugin entrypoint: lifecycle hooks, settings, routes, and order stock sync."""

import logging
from typing import Any, Callable, Dict, List, Optional

from fastapi import APIRouter
from sqlalchemy.orm import Session

from app.core.i18n import N_, _
from app.core.plugin_contracts import BasePlugin
from app.core.security import decrypt_sensitive_dict

from .client import ITikTokShopClient, TikTokShopHttpClient
from .config import (
    ACCESS_TOKEN_KEY,
    APP_KEY,
    APP_SECRET_KEY,
    AUTO_SYNC_KEY,
    CURRENCY_KEY,
    DEFAULT_CATEGORY_ID_KEY,
    PUBLIC_BASE_URL_KEY,
    REFRESH_TOKEN_KEY,
    SANDBOX_KEY,
    SHOP_CIPHER_KEY,
    WAREHOUSE_ID_KEY,
    TikTokShopConfig,
)
from .models import (
    TikTokShopCategoryMapORM,
    TikTokShopProductMapORM,
    TikTokShopSkuMapORM,
    TikTokShopSyncLogORM,
)
from .sync_service import TikTokCatalogSyncService

logger = logging.getLogger(__name__)

PLUGIN_ID = "tiktok_shop"
PAGE_SLUG = "sync"
PERMISSION = "tiktok_shop:manage"

_ORDER_EVENTS = ("order.created", "order.status_changed", "order.deleted")


class TikTokShopPlugin(BasePlugin):
    """Synchronizes ZenShop catalog (products, variants, sizes, stock) with TikTok Shop Open API v202309."""

    id = "tiktok_shop"
    name = "TikTok Shop"
    version = "1.0.1"
    description = "Automatically publishes and keeps ZenShop products, variants, and inventory in sync with TikTok Shop."
    author = "ZenShop Core Team"

    def __init__(self, client_factory: Optional[Callable[[TikTokShopConfig], ITikTokShopClient]] = None):
        self._client_factory = client_factory or (lambda cfg: TikTokShopHttpClient(cfg))
        self._subscribed = False

    def get_permissions(self) -> List[Dict[str, str]]:
        return [{"code": PERMISSION, "description": N_("Manage TikTok Shop catalog synchronization")}]

    def get_models(self) -> List[Any]:
        return [
            TikTokShopProductMapORM,
            TikTokShopSkuMapORM,
            TikTokShopCategoryMapORM,
            TikTokShopSyncLogORM,
        ]

    def get_extra_settings_schema(self) -> List[Dict[str, Any]]:
        return [
            {
                "key": APP_KEY,
                "type": "text",
                "default": "",
                "label": _("TikTok Shop App Key"),
                "description": _("App Key from the TikTok Shop Partner Center."),
            },
            {
                "key": APP_SECRET_KEY,
                "type": "password",
                "default": "",
                "label": _("TikTok Shop App Secret"),
                "description": _("App Secret used to sign v202309 API requests. Stored encrypted."),
            },
            {
                "key": ACCESS_TOKEN_KEY,
                "type": "password",
                "default": "",
                "label": _("Access token"),
                "description": _("OAuth2 access token (filled automatically after connecting the shop). Stored encrypted."),
            },
            {
                "key": REFRESH_TOKEN_KEY,
                "type": "password",
                "default": "",
                "label": _("Refresh token"),
                "description": _("OAuth2 refresh token. Stored encrypted."),
            },
            {
                "key": SHOP_CIPHER_KEY,
                "type": "text",
                "default": "",
                "label": _("Shop cipher"),
                "description": _("TikTok Shop cipher identifier (resolved automatically via OAuth)."),
            },
            {
                "key": WAREHOUSE_ID_KEY,
                "type": "text",
                "default": "",
                "label": _("Warehouse ID"),
                "description": _("TikTok Shop warehouse ID used for inventory updates."),
            },
            {
                "key": DEFAULT_CATEGORY_ID_KEY,
                "type": "text",
                "default": "",
                "label": _("Default TikTok category ID"),
                "description": _("Fallback TikTok Shop category ID when a ZenShop category is not mapped."),
            },
            {
                "key": PUBLIC_BASE_URL_KEY,
                "type": "text",
                "default": "",
                "label": _("Public store URL"),
                "description": _("Public HTTPS base URL (e.g. https://shop.example.com) used to resolve local product image paths."),
            },
            {
                "key": CURRENCY_KEY,
                "type": "text",
                "default": "EUR",
                "label": _("Currency"),
                "description": _("ISO 4217 currency code sent with product prices (e.g. EUR, USD, GBP)."),
            },
            {
                "key": SANDBOX_KEY,
                "type": "boolean",
                "default": True,
                "label": _("Sandbox mode"),
                "description": _("Use TikTok Shop Sandbox API (open-api-sandbox.tiktokglobalshop.com)."),
            },
            {
                "key": AUTO_SYNC_KEY,
                "type": "boolean",
                "default": True,
                "label": _("Automatic synchronization"),
                "description": _("Sync automatically whenever products, variants, or order stock change."),
            },
        ]

    def get_api_router(self) -> Optional[APIRouter]:
        from .router import router

        return router

    def get_backoffice_pages(self) -> List[Dict[str, Any]]:
        return [
            {
                "slug": PAGE_SLUG,
                "template": f"{PLUGIN_ID}/templates/connection.jinja2",
                "permission": PERMISSION,
                "active_view": PLUGIN_ID,
            }
        ]

    def get_navigation_items(self) -> List[Dict[str, Any]]:
        return [
            {
                "title": N_("TikTok Shop"),
                "url": f"/backoffice/plugins/{PLUGIN_ID}/{PAGE_SLUG}",
                "icon": "ti ti-brand-tiktok",
                "active_view": PLUGIN_ID,
                "permission": PERMISSION,
            }
        ]

    # ---- Lifecycle & EventBus wiring ----------------------------------------

    def on_enable(self, session: Session) -> None:
        self._subscribe_order_events()

    def on_disable(self, session: Session) -> None:
        self._unsubscribe_order_events()

    def _subscribe_order_events(self) -> None:
        if self._subscribed:
            return
        try:
            from app.core.collaborators import get_event_bus

            bus = get_event_bus()
            for ev in _ORDER_EVENTS:
                bus.subscribe(ev, self._on_order_stock_event)
            self._subscribed = True
        except Exception as exc:
            logger.warning("[TikTokShop] Could not subscribe to order events: %s", exc)

    def _unsubscribe_order_events(self) -> None:
        if not self._subscribed:
            return
        try:
            from app.core.collaborators import get_event_bus

            bus = get_event_bus()
            for ev in _ORDER_EVENTS:
                bus.unsubscribe(ev, self._on_order_stock_event)
            self._subscribed = False
        except Exception as exc:
            logger.warning("[TikTokShop] Could not unsubscribe from order events: %s", exc)

    def _build_sync_service(self, session: Optional[Session]) -> Optional[TikTokCatalogSyncService]:
        if session is None:
            return None
        from app.db.models import StoreSettingsORM

        store = session.query(StoreSettingsORM).first()
        raw = decrypt_sensitive_dict(dict(getattr(store, "extra_settings", None) or {})) if store else {}
        cfg = TikTokShopConfig.from_settings(raw)
        if not cfg.auto_sync or not cfg.is_connected:
            return None
        return TikTokCatalogSyncService(session, self._client_factory(cfg), cfg)

    # ---- ProductEventsHandler hooks -----------------------------------------

    def on_product_create(self, product: Any, session: Session) -> None:
        service = self._build_sync_service(session)
        if service is not None:
            service.sync_product(product)

    def on_product_update(self, product: Any, session: Session) -> None:
        service = self._build_sync_service(session)
        if service is not None:
            service.sync_product(product)

    def on_product_delete(self, product_id: int, session: Session) -> None:
        service = self._build_sync_service(session)
        if service is not None:
            service.delete_product(product_id)

    # ---- Order stock EventBus handler ---------------------------------------

    def _on_order_stock_event(self, order_id: Optional[int] = None, **_: Any) -> None:
        """Sync inventory quantities to TikTok Shop when orders deduct or restore stock."""
        if not order_id:
            return
        try:
            from app.db.models import OrderORM, ProductORM
            from app.db.session import SessionLocal

            with SessionLocal() as db:
                service = self._build_sync_service(db)
                if service is None:
                    return
                order = db.query(OrderORM).filter(OrderORM.id == order_id).first()
                if order is None:
                    return
                product_ids = {
                    item.product_id
                    for item in (getattr(order, "items", None) or [])
                    if getattr(item, "product_id", None)
                }
                for pid in product_ids:
                    product = db.query(ProductORM).filter(ProductORM.id == pid).first()
                    if product is not None:
                        service.sync_inventory(product)
        except Exception as exc:
            logger.warning("[TikTokShop] Order stock sync failed for order #%s: %s", order_id, exc)
