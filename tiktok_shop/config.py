"""Configuration for the TikTok Shop plugin (SRP: read and validate decrypted store settings).

Sensitive keys contain ``secret`` or ``token`` so ZenShop core automatically encrypts them
at rest and masks them in the backoffice settings UI.
"""

from dataclasses import dataclass
from typing import Any, Mapping, Optional
from urllib.parse import urlsplit

APP_KEY = "tiktok_shop_app_key"
APP_SECRET_KEY = "tiktok_shop_app_secret"
ACCESS_TOKEN_KEY = "tiktok_shop_access_token"
REFRESH_TOKEN_KEY = "tiktok_shop_refresh_token"
SHOP_CIPHER_KEY = "tiktok_shop_shop_cipher"
WAREHOUSE_ID_KEY = "tiktok_shop_warehouse_id"
DEFAULT_CATEGORY_ID_KEY = "tiktok_shop_default_category_id"
SANDBOX_KEY = "tiktok_shop_sandbox"
AUTO_SYNC_KEY = "tiktok_shop_auto_sync"
PUBLIC_BASE_URL_KEY = "tiktok_shop_public_base_url"
CURRENCY_KEY = "tiktok_shop_currency"

PROD_API_BASE = "https://open-api.tiktokglobalshop.com"
SANDBOX_API_BASE = "https://open-api-sandbox.tiktokglobalshop.com"
AUTH_BASE = "https://auth.tiktok-shops.com"


def _flag(value: Any, default: bool) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def normalize_public_base_url(raw: Any) -> str:
    """Accept only clean ``https://`` origins without embedded credentials."""
    text = str(raw or "").strip().rstrip("/")
    if not text:
        return ""
    parts = urlsplit(text)
    if parts.scheme.lower() != "https" or not parts.hostname or parts.username or parts.password:
        return ""
    return text


@dataclass(frozen=True)
class TikTokShopConfig:
    """Immutable runtime configuration for TikTok Shop API calls and catalog sync."""

    app_key: str
    app_secret: str
    access_token: str = ""
    refresh_token: str = ""
    shop_cipher: str = ""
    warehouse_id: str = ""
    default_category_id: str = ""
    sandbox: bool = True
    auto_sync: bool = True
    public_base_url: str = ""
    currency: str = "EUR"

    @property
    def base_url(self) -> str:
        return SANDBOX_API_BASE if self.sandbox else PROD_API_BASE

    @property
    def has_app_credentials(self) -> bool:
        return bool(self.app_key and self.app_secret)

    @property
    def is_connected(self) -> bool:
        return bool(self.has_app_credentials and self.access_token and self.shop_cipher)

    @classmethod
    def from_settings(cls, settings: Mapping[str, Any]) -> "TikTokShopConfig":
        """Build configuration from decrypted ZenShop ``extra_settings``."""
        return cls(
            app_key=str(settings.get(APP_KEY) or "").strip(),
            app_secret=str(settings.get(APP_SECRET_KEY) or "").strip(),
            access_token=str(settings.get(ACCESS_TOKEN_KEY) or "").strip(),
            refresh_token=str(settings.get(REFRESH_TOKEN_KEY) or "").strip(),
            shop_cipher=str(settings.get(SHOP_CIPHER_KEY) or "").strip(),
            warehouse_id=str(settings.get(WAREHOUSE_ID_KEY) or "").strip(),
            default_category_id=str(settings.get(DEFAULT_CATEGORY_ID_KEY) or "").strip(),
            sandbox=_flag(settings.get(SANDBOX_KEY), default=True),
            auto_sync=_flag(settings.get(AUTO_SYNC_KEY), default=True),
            public_base_url=normalize_public_base_url(settings.get(PUBLIC_BASE_URL_KEY)),
            currency=str(settings.get(CURRENCY_KEY) or "EUR").strip().upper() or "EUR",
        )


def optional_config(settings: Mapping[str, Any]) -> Optional[TikTokShopConfig]:
    """Return config only when app credentials are configured, else None."""
    cfg = TikTokShopConfig.from_settings(settings)
    return cfg if cfg.has_app_credentials else None
