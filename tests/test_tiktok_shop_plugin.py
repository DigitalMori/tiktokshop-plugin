"""Unit and integration tests for the TikTok Shop ZenShop plugin."""

from datetime import datetime, timezone
import json
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.system_keys import SIZE_KEY_NAME

from app.core.plugin_contracts import (
    PluginApiRoutable,
    PluginBackofficePagesProvider,
    PluginConfigurable,
    PluginModelsProvider,
    PluginNavigable,
    PluginPermissionsProvider,
    ProductEventsHandler,
)
from app.db.base import Base

from tiktok_shop.client import TikTokShopApiError, TikTokShopHttpClient
from tiktok_shop.config import (
    ACCESS_TOKEN_KEY,
    APP_KEY,
    APP_SECRET_KEY,
    AUTO_SYNC_KEY,
    DEFAULT_CATEGORY_ID_KEY,
    SANDBOX_KEY,
    SHOP_CIPHER_KEY,
    WAREHOUSE_ID_KEY,
    TikTokShopConfig,
)
from tiktok_shop.mapper import TikTokCatalogMapper, extract_skus
from tiktok_shop.models import (
    TikTokShopCategoryMapORM,
    TikTokShopProductMapORM,
    TikTokShopSkuMapORM,
    TikTokShopSyncLogORM,
)
from tiktok_shop.plugin import TikTokShopPlugin
from tiktok_shop.signing import canonical_json, compute_tiktok_signature
from tiktok_shop.sync_service import TikTokCatalogSyncService


# ---- Fake TikTok Shop client (DIP) ------------------------------------------


class FakeTikTokClient:
    def __init__(self, *, fail_on: Optional[str] = None):
        self.calls: List[tuple] = []
        self.fail_on = fail_on
        self._counter = 1000

    def _maybe_fail(self, op: str) -> None:
        if self.fail_on == op:
            raise TikTokShopApiError(f"Simulated error in {op}", code=12052001)

    def get_authorization_url(self, state: str, redirect_uri: Optional[str] = None) -> str:
        return f"https://auth.tiktok-shops.com/oauth/authorize?state={state}"

    def exchange_auth_code(self, code: str) -> Dict[str, Any]:
        return {"access_token": "tok_live", "refresh_token": "ref_live"}

    def refresh_access_token(self, refresh_token: str) -> Dict[str, Any]:
        return {"access_token": "tok_refreshed", "refresh_token": "ref_live"}

    def get_authorized_shops(self) -> List[Dict[str, Any]]:
        return [{"cipher": "ROW_CIPHER_1"}]

    def get_warehouses(self) -> List[Dict[str, Any]]:
        return [{"id": "wh_1", "name": "Main Warehouse"}]

    def get_categories(self, locale: str = "en-US") -> List[Dict[str, Any]]:
        return [{"id": "601234", "local_name": "T-Shirts"}]

    def create_product(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        self._maybe_fail("create")
        self._counter += 1
        pid = f"tt_prod_{self._counter}"
        skus = [
            {"id": f"tt_sku_{self._counter}_{i}", "seller_sku": s["seller_sku"]}
            for i, s in enumerate(payload.get("skus") or [], start=1)
        ]
        self.calls.append(("create", payload))
        return {"product_id": pid, "skus": skus}

    def update_product(self, tiktok_product_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        self._maybe_fail("update")
        skus = [
            {"id": f"tt_sku_upd_{i}", "seller_sku": s["seller_sku"]}
            for i, s in enumerate(payload.get("skus") or [], start=1)
        ]
        self.calls.append(("update", tiktok_product_id, payload))
        return {"product_id": tiktok_product_id, "skus": skus}

    def update_inventory(self, tiktok_product_id: str, skus: List[Dict[str, Any]]) -> Dict[str, Any]:
        self._maybe_fail("inventory")
        self.calls.append(("inventory", tiktok_product_id, skus))
        return {}

    def deactivate_products(self, tiktok_product_ids: List[str]) -> Dict[str, Any]:
        self._maybe_fail("deactivate")
        self.calls.append(("deactivate", list(tiktok_product_ids)))
        return {}

    def delete_products(self, tiktok_product_ids: List[str]) -> Dict[str, Any]:
        self._maybe_fail("delete")
        self.calls.append(("delete", list(tiktok_product_ids)))
        return {}


@pytest.fixture
def db_session():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(
        bind=engine,
        tables=[
            TikTokShopProductMapORM.__table__,
            TikTokShopSkuMapORM.__table__,
            TikTokShopCategoryMapORM.__table__,
            TikTokShopSyncLogORM.__table__,
        ],
    )
    Session = sessionmaker(bind=engine)
    session = Session()
    try:
        yield session
    finally:
        session.close()


def _config(**overrides: Any) -> TikTokShopConfig:
    base = {
        APP_KEY: "app_123",
        APP_SECRET_KEY: "secret_xyz",
        ACCESS_TOKEN_KEY: "token_abc",
        SHOP_CIPHER_KEY: "ROW_CIPHER",
        WAREHOUSE_ID_KEY: "wh_1",
        DEFAULT_CATEGORY_ID_KEY: "600001",
        SANDBOX_KEY: True,
        AUTO_SYNC_KEY: True,
    }
    base.update(overrides)
    return TikTokShopConfig.from_settings(base)


def _sample_product(
    pid: int = 10,
    *,
    name: str = "Zen Tee",
    price: float = 29.9,
    category_id: Optional[int] = 1,
    is_active: bool = True,
    archived_at: Optional[datetime] = None,
    variants: Optional[List[Any]] = None,
) -> Any:
    if variants is None:
        variants = [
            SimpleNamespace(
                id=101,
                name="Black",
                sku="ZEN-BLK",
                price=None,
                stock=12,
                is_active=True,
                archived_at=None,
                barcode="8001234567890",
                discount_value=None,
                discount_type=None,
                key_values=[],
            )
        ]
    return SimpleNamespace(
        id=pid,
        name=name,
        description="Soft organic cotton tee",
        price=price,
        discount_value=None,
        discount_type=None,
        category_id=category_id,
        is_active=is_active,
        archived_at=archived_at,
        weight=0.3,
        width=20,
        depth=30,
        height=3,
        image_url="/static/uploads/tee.jpg",
        images=["/static/uploads/tee.jpg"],
        variants=variants,
    )


# ---- Tests ------------------------------------------------------------------


def test_plugin_implements_expected_zenshop_protocols():
    plugin = TikTokShopPlugin()
    assert plugin.id == "tiktok_shop"
    assert isinstance(plugin, PluginPermissionsProvider)
    assert isinstance(plugin, PluginModelsProvider)
    assert isinstance(plugin, PluginConfigurable)
    assert isinstance(plugin, PluginApiRoutable)
    assert isinstance(plugin, PluginNavigable)
    assert isinstance(plugin, PluginBackofficePagesProvider)
    assert isinstance(plugin, ProductEventsHandler)
    assert len(plugin.get_models()) == 4


def test_hmac_sha256_signature_excludes_sign_and_access_token():
    params = {
        "timestamp": "1700000000",
        "app_key": "k1",
        "shop_cipher": "c1",
        "sign": "ignored",
        "access_token": "ignored",
    }
    body = canonical_json({"skus": [{"id": "1", "quantity": 5}]})
    sig1 = compute_tiktok_signature("sec", "/product/202309/products", params, body)
    sig2 = compute_tiktok_signature("sec", "/product/202309/products", {"app_key": "k1", "shop_cipher": "c1", "timestamp": "1700000000"}, body)
    assert sig1 == sig2
    assert len(sig1) == 64


def test_mapper_handles_size_rows_discounts_and_public_images():
    size_kv = SimpleNamespace(
        key_def=SimpleNamespace(name=SIZE_KEY_NAME),
        value=json.dumps([
            {"key_value": "S", "sku": "TEE-BLK-S", "price": 25.0, "stock": 4},
            {"key_value": "M", "sku": "TEE-BLK-M", "price": 25.0, "stock": 7, "discount_value": 10, "discount_type": "percent"},
        ]),
    )
    variant = SimpleNamespace(
        id=101, name="Black", sku=None, price=30.0, stock=0, is_active=True,
        archived_at=None, barcode=None, discount_value=None, discount_type=None,
        key_values=[size_kv],
    )
    product = _sample_product(variants=[variant])
    skus = extract_skus(product)
    assert len(skus) == 2
    assert skus[0].seller_sku == "TEE-BLK-S" and skus[0].quantity == 4 and skus[0].price == 25.0
    assert skus[1].seller_sku == "TEE-BLK-M" and skus[1].quantity == 7 and skus[1].price == 22.5

    mapper = TikTokCatalogMapper(
        currency="EUR", warehouse_id="wh_1", default_category_id="600001", public_base_url="https://shop.example.com"
    )
    payload = mapper.build_product_payload(product)
    assert payload["category_id"] == "600001"
    assert payload["main_images"] == [{"url": "https://shop.example.com/static/uploads/tee.jpg"}]
    assert len(payload["skus"]) == 2
    assert payload["skus"][1]["price"] == {"amount": "22.50", "currency": "EUR"}


def test_sync_lifecycle_create_skip_update_inventory_deactivate_delete(db_session):
    client = FakeTikTokClient()
    cfg = _config()
    service = TikTokCatalogSyncService(db_session, client, cfg)
    product = _sample_product()

    # 1. Create
    res1 = service.sync_product(product)
    assert res1.status == "synced" and res1.action == "create"
    assert res1.tiktok_product_id == "tt_prod_1001"

    # 2. Unchanged -> skipped by payload hash
    res2 = service.sync_product(product)
    assert res2.status == "skipped"
    assert len(client.calls) == 1

    # 3. Fast inventory-only update (e.g. after order deducts stock)
    product.variants[0].stock = 9
    res3 = service.sync_inventory(product)
    assert res3.status == "synced" and res3.action == "inventory"
    assert client.calls[-1][0] == "inventory"
    assert client.calls[-1][2][0]["inventory"][0]["quantity"] == 9

    # 4. Product price edit -> update_product
    product.price = 34.9
    res4 = service.sync_product(product)
    assert res4.status == "synced" and res4.action == "update"
    assert client.calls[-1][0] == "update"

    # 5. Archive -> deactivate_products
    product.archived_at = datetime.now(timezone.utc)
    res5 = service.sync_product(product)
    assert res5.status == "deactivated"
    assert client.calls[-1] == ("deactivate", ["tt_prod_1001"])

    # 6. Permanent delete -> delete_products
    res6 = service.delete_product(product.id)
    assert res6.status == "deleted"
    assert client.calls[-1] == ("delete", ["tt_prod_1001"])


def test_category_mapping_overrides_default_and_missing_category_is_pending(db_session):
    client = FakeTikTokClient()
    cfg = _config(**{DEFAULT_CATEGORY_ID_KEY: ""})
    service = TikTokCatalogSyncService(db_session, client, cfg)
    product = _sample_product(category_id=42)

    # No default and no mapping -> pending
    pending = service.sync_product(product)
    assert pending.status == "pending"
    assert len(client.calls) == 0

    # Add ZenShop category 42 -> TikTok category 609999
    db_session.add(TikTokShopCategoryMapORM(zenshop_category_id=42, tiktok_category_id="609999", tiktok_category_name="Tops"))
    db_session.commit()

    synced = service.sync_product(product)
    assert synced.status == "synced"
    assert client.calls[0][1]["category_id"] == "609999"


def test_api_error_is_recorded_without_raising(db_session):
    client = FakeTikTokClient(fail_on="create")
    service = TikTokCatalogSyncService(db_session, client, _config())
    outcome = service.sync_product(_sample_product())
    assert outcome.status == "error"
    row = db_session.query(TikTokShopProductMapORM).filter_by(zenshop_product_id=10).first()
    assert row is not None and row.status == "error" and "Simulated error" in (row.last_error or "")


def test_http_client_oauth_url():
    http_client = TikTokShopHttpClient(_config())
    url = http_client.get_authorization_url(state="st1", redirect_uri="https://shop.example.com/cb")
    assert "app_key=app_123" in url and "state=st1" in url


# ---- Security regression tests ----------------------------------------------


def test_oauth_state_hmac_ttl_and_tamper_resistance():
    from tiktok_shop.signing import create_oauth_state, verify_oauth_state

    state = create_oauth_state("secret_xyz", "nonce123", issued_at=1000)
    assert verify_oauth_state("secret_xyz", state, ttl_seconds=600, now=1200) == "nonce123"
    assert verify_oauth_state("wrong_secret", state, ttl_seconds=600, now=1200) is None
    assert verify_oauth_state("secret_xyz", state, ttl_seconds=600, now=1601) is None
    assert verify_oauth_state("secret_xyz", state + "a", ttl_seconds=600, now=1200) is None


def test_backoffice_template_avoids_innerhtml_xss():
    from pathlib import Path

    tpl = Path(__file__).resolve().parent.parent / "tiktok_shop" / "templates" / "connection.jinja2"
    content = tpl.read_text(encoding="utf-8")
    assert ".innerHTML" not in content
    assert "textContent" in content


def test_public_base_url_enforces_https_without_credentials():
    from tiktok_shop.config import normalize_public_base_url

    assert normalize_public_base_url("https://shop.example.com/") == "https://shop.example.com"
    assert normalize_public_base_url("http://shop.example.com") == ""
    assert normalize_public_base_url("javascript:alert(1)") == ""
    assert normalize_public_base_url("https://user:pass@shop.example.com") == ""


def test_client_rejects_invalid_tiktok_product_id_and_sanitizes_oauth_errors():
    import httpx

    http_client = TikTokShopHttpClient(_config())
    with pytest.raises(ValueError):
        http_client.update_product("../admin", {"title": "x"})
    with pytest.raises(ValueError):
        http_client.update_inventory("123/../../evil", [])

    def _boom(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("failed connecting to https://auth.tiktok-shops.com?app_secret=secret_xyz")

    failing = TikTokShopHttpClient(_config(), http_client=httpx.Client(transport=httpx.MockTransport(_boom)))
    with pytest.raises(TikTokShopApiError) as exc_info:
        failing.exchange_auth_code("auth_code_1")
    assert "secret_xyz" not in str(exc_info.value)
