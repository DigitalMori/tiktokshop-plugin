"""FastAPI router for the TikTok Shop plugin (``/api/v1/plugins/tiktok_shop``)."""

import hmac
import secrets
import time
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, Cookie, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.permissions import require_permission
from app.core.security import decrypt_sensitive_dict, encrypt_sensitive_dict
from app.db.models import CategoryORM, ProductORM
from app.db.session import get_db
from app.services.store_settings import IStoreSettingsProvider, get_store_settings_provider

from .client import TikTokShopApiError, TikTokShopHttpClient
from .config import (
    ACCESS_TOKEN_KEY,
    REFRESH_TOKEN_KEY,
    SHOP_CIPHER_KEY,
    WAREHOUSE_ID_KEY,
    TikTokShopConfig,
)
from .models import TikTokShopCategoryMapORM, TikTokShopProductMapORM, TikTokShopSyncLogORM
from .signing import OAUTH_STATE_TTL_SECONDS, create_oauth_state, verify_oauth_state
from .sync_service import TikTokCatalogSyncService

PERMISSION = "tiktok_shop:manage"
OAUTH_STATE_COOKIE = "tt_oauth_state"
MAX_CATEGORY_MAPS_BATCH = 500

# In-process single-use OAuth nonce registry: {nonce: expires_at_unix}
_PENDING_OAUTH_NONCES: Dict[str, int] = {}

router = APIRouter(prefix="/tiktok_shop", tags=["Plugin: TikTok Shop"])


def _prune_oauth_nonces(now: int) -> None:
    expired = [k for k, exp in _PENDING_OAUTH_NONCES.items() if exp <= now]
    for k in expired:
        _PENDING_OAUTH_NONCES.pop(k, None)
    # Hard cap to prevent unbounded memory growth under repeated /oauth/url calls.
    while len(_PENDING_OAUTH_NONCES) > 256:
        _PENDING_OAUTH_NONCES.pop(next(iter(_PENDING_OAUTH_NONCES)))


class CategoryMapInput(BaseModel):
    zenshop_category_id: int = Field(..., ge=1)
    tiktok_category_id: str = Field(..., min_length=1, max_length=100, pattern=r"^[0-9A-Za-z_-]{1,100}$")
    tiktok_category_name: Optional[str] = Field(default=None, max_length=255)


def _load_config(provider: IStoreSettingsProvider) -> TikTokShopConfig:
    store = provider.get_or_create_settings()
    raw = decrypt_sensitive_dict(dict(getattr(store, "extra_settings", None) or {}))
    return TikTokShopConfig.from_settings(raw)


def _persist_settings(provider: IStoreSettingsProvider, updates: Dict[str, Any]) -> None:
    store = provider.get_or_create_settings()
    current = decrypt_sensitive_dict(dict(getattr(store, "extra_settings", None) or {}))
    current.update(updates)
    store.extra_settings = encrypt_sensitive_dict(current)
    provider.save(store)


def _require_connected(cfg: TikTokShopConfig) -> TikTokShopHttpClient:
    if not cfg.is_connected:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="TikTok Shop is not connected. Configure App Key/Secret and complete OAuth first.",
        )
    return TikTokShopHttpClient(cfg)


@router.get("/status", dependencies=[Depends(require_permission(PERMISSION))])
def get_status(
    db: Session = Depends(get_db),
    provider: IStoreSettingsProvider = Depends(get_store_settings_provider),
) -> Dict[str, Any]:
    """Connection status, product sync counts, and latest sync logs."""
    cfg = _load_config(provider)
    counts_rows = (
        db.query(TikTokShopProductMapORM.status, func.count(TikTokShopProductMapORM.id))
        .group_by(TikTokShopProductMapORM.status)
        .all()
    )
    counts = {row[0]: int(row[1]) for row in counts_rows}
    logs = (
        db.query(TikTokShopSyncLogORM)
        .order_by(TikTokShopSyncLogORM.id.desc())
        .limit(20)
        .all()
    )
    return {
        "has_app_credentials": cfg.has_app_credentials,
        "connected": cfg.is_connected,
        "sandbox": cfg.sandbox,
        "auto_sync": cfg.auto_sync,
        "shop_cipher": cfg.shop_cipher,
        "warehouse_id": cfg.warehouse_id,
        "default_category_id": cfg.default_category_id,
        "counts": {
            "synced": counts.get("synced", 0),
            "pending": counts.get("pending", 0),
            "deactivated": counts.get("deactivated", 0),
            "error": counts.get("error", 0),
        },
        "recent_logs": [
            {
                "id": log.id,
                "action": log.action,
                "zenshop_product_id": log.zenshop_product_id,
                "tiktok_product_id": log.tiktok_product_id,
                "status": log.status,
                "message": log.message,
                "created_at": log.created_at.isoformat() if log.created_at else None,
            }
            for log in logs
        ],
    }


@router.get("/oauth/url", dependencies=[Depends(require_permission(PERMISSION))])
def get_oauth_url(
    response: Response,
    provider: IStoreSettingsProvider = Depends(get_store_settings_provider),
) -> Dict[str, str]:
    """Generate a CSRF-protected TikTok Shop Seller OAuth2 authorization URL."""
    cfg = _load_config(provider)
    if not cfg.has_app_credentials:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Configure TikTok Shop App Key and App Secret first.",
        )
    now = int(time.time())
    _prune_oauth_nonces(now)
    nonce = secrets.token_urlsafe(18)
    state = create_oauth_state(cfg.app_secret, nonce, issued_at=now)
    _PENDING_OAUTH_NONCES[nonce] = now + OAUTH_STATE_TTL_SECONDS

    redirect_uri = (
        f"{cfg.public_base_url}/api/v1/plugins/tiktok_shop/oauth/callback"
        if cfg.public_base_url
        else None
    )
    response.set_cookie(
        key=OAUTH_STATE_COOKIE,
        value=state,
        max_age=OAUTH_STATE_TTL_SECONDS,
        httponly=True,
        secure=bool(cfg.public_base_url),
        samesite="lax",
    )
    url = TikTokShopHttpClient(cfg).get_authorization_url(state=state, redirect_uri=redirect_uri)
    return {"authorization_url": url, "state": state}


@router.get("/oauth/callback", dependencies=[Depends(require_permission(PERMISSION))])
def oauth_callback(
    response: Response,
    code: str = Query(..., min_length=1, max_length=512),
    state: str = Query(..., min_length=1, max_length=256),
    tt_oauth_state: Optional[str] = Cookie(default=None, alias=OAUTH_STATE_COOKIE),
    db: Session = Depends(get_db),
    provider: IStoreSettingsProvider = Depends(get_store_settings_provider),
) -> Dict[str, Any]:
    """Verify OAuth2 state, exchange code for tokens, resolve shop_cipher and default warehouse."""
    cfg = _load_config(provider)
    if not cfg.has_app_credentials:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="App Key/Secret missing.")

    nonce = verify_oauth_state(cfg.app_secret, state)
    now = int(time.time())
    _prune_oauth_nonces(now)
    expected_exp = _PENDING_OAUTH_NONCES.pop(nonce, None) if nonce else None
    cookie_ok = tt_oauth_state is None or hmac.compare_digest(tt_oauth_state, state)
    response.delete_cookie(OAUTH_STATE_COOKIE)
    if not nonce or expected_exp is None or expected_exp <= now or not cookie_ok:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired OAuth state parameter.",
        )

    client = TikTokShopHttpClient(cfg)
    try:
        token_data = client.exchange_auth_code(code)
        access_token = str(token_data.get("access_token") or "")
        refresh_token = str(token_data.get("refresh_token") or "")
        if not access_token:
            raise TikTokShopApiError("OAuth response did not include access_token.")

        authed_cfg = TikTokShopConfig(
            app_key=cfg.app_key,
            app_secret=cfg.app_secret,
            access_token=access_token,
            refresh_token=refresh_token,
            sandbox=cfg.sandbox,
        )
        authed_client = TikTokShopHttpClient(authed_cfg)
        shops = authed_client.get_authorized_shops()
        shop_cipher = str(shops[0].get("cipher") or "") if shops else cfg.shop_cipher

        warehouse_id = cfg.warehouse_id
        if shop_cipher and not warehouse_id:
            wh_client = TikTokShopHttpClient(
                TikTokShopConfig(
                    app_key=cfg.app_key,
                    app_secret=cfg.app_secret,
                    access_token=access_token,
                    refresh_token=refresh_token,
                    shop_cipher=shop_cipher,
                    sandbox=cfg.sandbox,
                )
            )
            warehouses = wh_client.get_warehouses()
            if warehouses:
                warehouse_id = str(warehouses[0].get("id") or "")

        _persist_settings(
            provider,
            {
                ACCESS_TOKEN_KEY: access_token,
                REFRESH_TOKEN_KEY: refresh_token,
                SHOP_CIPHER_KEY: shop_cipher,
                WAREHOUSE_ID_KEY: warehouse_id,
            },
        )
        db.add(
            TikTokShopSyncLogORM(
                action="oauth",
                status="success",
                message=f"Connected TikTok Shop (warehouse={warehouse_id or 'unset'}).",
            )
        )
        db.commit()
        return {"connected": True, "warehouse_id": warehouse_id}
    except TikTokShopApiError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.get("/warehouses", dependencies=[Depends(require_permission(PERMISSION))])
def list_warehouses(provider: IStoreSettingsProvider = Depends(get_store_settings_provider)) -> Dict[str, Any]:
    client = _require_connected(_load_config(provider))
    try:
        return {"warehouses": client.get_warehouses()}
    except TikTokShopApiError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.get("/categories", dependencies=[Depends(require_permission(PERMISSION))])
def list_categories(
    locale: str = Query(default="it-IT"),
    provider: IStoreSettingsProvider = Depends(get_store_settings_provider),
) -> Dict[str, Any]:
    client = _require_connected(_load_config(provider))
    try:
        return {"categories": client.get_categories(locale=locale)}
    except TikTokShopApiError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.get("/category-maps", dependencies=[Depends(require_permission(PERMISSION))])
def list_category_maps(db: Session = Depends(get_db)) -> Dict[str, Any]:
    categories = db.query(CategoryORM).order_by(CategoryORM.name.asc()).all()
    existing = {
        m.zenshop_category_id: m
        for m in db.query(TikTokShopCategoryMapORM).all()
    }
    return {
        "items": [
            {
                "zenshop_category_id": c.id,
                "zenshop_category_name": c.name,
                "tiktok_category_id": existing[c.id].tiktok_category_id if c.id in existing else "",
                "tiktok_category_name": existing[c.id].tiktok_category_name if c.id in existing else "",
            }
            for c in categories
        ]
    }


@router.put("/category-maps", dependencies=[Depends(require_permission(PERMISSION))])
def upsert_category_maps(
    items: List[CategoryMapInput] = Body(..., max_length=MAX_CATEGORY_MAPS_BATCH),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    requested_ids = {item.zenshop_category_id for item in items}
    if requested_ids:
        existing_cat_ids = {
            row[0]
            for row in db.query(CategoryORM.id).filter(CategoryORM.id.in_(requested_ids)).all()
        }
        missing = sorted(requested_ids - existing_cat_ids)
        if missing:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Unknown ZenShop category IDs: {missing[:10]}",
            )
    for item in items:
        row = (
            db.query(TikTokShopCategoryMapORM)
            .filter(TikTokShopCategoryMapORM.zenshop_category_id == item.zenshop_category_id)
            .first()
        )
        if row is None:
            row = TikTokShopCategoryMapORM(
                zenshop_category_id=item.zenshop_category_id,
                tiktok_category_id=item.tiktok_category_id,
                tiktok_category_name=item.tiktok_category_name,
            )
            db.add(row)
        else:
            row.tiktok_category_id = item.tiktok_category_id
            row.tiktok_category_name = item.tiktok_category_name
    db.commit()
    return {"saved": len(items)}


@router.post("/sync/full", dependencies=[Depends(require_permission(PERMISSION))])
def sync_full_catalog(
    force: bool = Query(default=False),
    db: Session = Depends(get_db),
    provider: IStoreSettingsProvider = Depends(get_store_settings_provider),
) -> Dict[str, Any]:
    cfg = _load_config(provider)
    client = _require_connected(cfg)
    products = db.query(ProductORM).all()
    service = TikTokCatalogSyncService(db, client, cfg)
    return service.sync_full_catalog(products, force=force)


@router.post("/sync/product/{product_id}", dependencies=[Depends(require_permission(PERMISSION))])
def sync_single_product(
    product_id: int,
    force: bool = Query(default=True),
    db: Session = Depends(get_db),
    provider: IStoreSettingsProvider = Depends(get_store_settings_provider),
) -> Dict[str, Any]:
    cfg = _load_config(provider)
    client = _require_connected(cfg)
    product = db.query(ProductORM).filter(ProductORM.id == product_id).first()
    if product is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found.")
    service = TikTokCatalogSyncService(db, client, cfg)
    outcome = service.sync_product(product, force=force)
    return {
        "zenshop_product_id": outcome.zenshop_product_id,
        "action": outcome.action,
        "status": outcome.status,
        "tiktok_product_id": outcome.tiktok_product_id,
        "message": outcome.message,
    }
