"""TikTok Shop Open API v202309 HTTP client and protocol (DIP + SRP)."""

import re
import time
from typing import Any, Dict, List, Optional, Protocol
from urllib.parse import urlencode

import httpx

from .config import AUTH_BASE, TikTokShopConfig
from .signing import canonical_json, compute_tiktok_signature

_TIKTOK_ID_RE = re.compile(r"^[0-9A-Za-z_-]{1,64}$")


def _validate_tiktok_id(value: str, label: str = "tiktok_product_id") -> str:
    text = str(value or "").strip()
    if not _TIKTOK_ID_RE.fullmatch(text):
        raise ValueError(f"Invalid {label}.")
    return text


class TikTokShopApiError(RuntimeError):
    """Raised when TikTok Shop Open API returns a non-zero error code or HTTP error."""

    def __init__(
        self,
        message: str,
        *,
        code: Optional[int] = None,
        status_code: Optional[int] = None,
        request_id: Optional[str] = None,
    ):
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.request_id = request_id


class ITikTokShopClient(Protocol):
    """Port for TikTok Shop API operations (DIP: swappable in tests)."""

    def get_authorization_url(self, state: str, redirect_uri: Optional[str] = None) -> str: ...
    def exchange_auth_code(self, code: str) -> Dict[str, Any]: ...
    def refresh_access_token(self, refresh_token: str) -> Dict[str, Any]: ...
    def get_authorized_shops(self) -> List[Dict[str, Any]]: ...
    def get_warehouses(self) -> List[Dict[str, Any]]: ...
    def get_categories(self, locale: str = "en-US") -> List[Dict[str, Any]]: ...
    def create_product(self, payload: Dict[str, Any]) -> Dict[str, Any]: ...
    def update_product(self, tiktok_product_id: str, payload: Dict[str, Any]) -> Dict[str, Any]: ...
    def update_inventory(self, tiktok_product_id: str, skus: List[Dict[str, Any]]) -> Dict[str, Any]: ...
    def deactivate_products(self, tiktok_product_ids: List[str]) -> Dict[str, Any]: ...
    def delete_products(self, tiktok_product_ids: List[str]) -> Dict[str, Any]: ...


class TikTokShopHttpClient:
    """HTTP client implementing TikTok Shop Open API v202309 with HMAC-SHA256 signing."""

    def __init__(
        self,
        config: TikTokShopConfig,
        timeout: float = 20.0,
        http_client: Optional[httpx.Client] = None,
    ):
        self._config = config
        self._timeout = timeout
        self._client = http_client

    def _request(
        self,
        method: str,
        api_path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        payload: Optional[Dict[str, Any]] = None,
        include_shop_cipher: bool = True,
    ) -> Dict[str, Any]:
        if not self._config.has_app_credentials:
            raise TikTokShopApiError("TikTok Shop app_key and app_secret are required.")
        if not self._config.access_token:
            raise TikTokShopApiError("TikTok Shop access_token is missing. Authorize the shop first.")

        query: Dict[str, Any] = {
            "app_key": self._config.app_key,
            "timestamp": str(int(time.time())),
        }
        if include_shop_cipher and self._config.shop_cipher:
            query["shop_cipher"] = self._config.shop_cipher
        if params:
            for k, v in params.items():
                if v is not None:
                    query[k] = v

        body_str = "" if method.upper() == "GET" else canonical_json(payload)
        query["sign"] = compute_tiktok_signature(self._config.app_secret, api_path, query, body_str)

        url = f"{self._config.base_url}{api_path}"
        headers = {
            "Content-Type": "application/json",
            "x-tts-access-token": self._config.access_token,
        }

        def _send(client: httpx.Client) -> httpx.Response:
            return client.request(
                method=method.upper(),
                url=url,
                params=query,
                content=body_str.encode("utf-8") if body_str else None,
                headers=headers,
                timeout=self._timeout,
            )

        try:
            if self._client is not None:
                resp = _send(self._client)
            else:
                with httpx.Client(timeout=self._timeout) as client:
                    resp = _send(client)
        except httpx.HTTPError as exc:
            raise TikTokShopApiError(f"TikTok Shop network error ({type(exc).__name__}).") from exc

        if resp.status_code >= 400:
            raise TikTokShopApiError(
                f"TikTok Shop API returned HTTP {resp.status_code}.",
                status_code=resp.status_code,
            )

        try:
            data = resp.json()
        except ValueError as exc:
            raise TikTokShopApiError("TikTok Shop API returned invalid JSON.", status_code=resp.status_code) from exc

        code = data.get("code", 0)
        if code != 0:
            req_id = data.get("request_id")
            safe_msg = str(data.get("message") or "Upstream API error")[:200]
            raise TikTokShopApiError(
                f"TikTok Shop error {code}: {safe_msg}",
                code=code,
                status_code=resp.status_code,
                request_id=req_id,
            )
        return data.get("data") or {}

    def get_authorization_url(self, state: str, redirect_uri: Optional[str] = None) -> str:
        params: Dict[str, str] = {"app_key": self._config.app_key, "state": state}
        if redirect_uri:
            params["redirect_uri"] = redirect_uri
        return f"{AUTH_BASE}/oauth/authorize?{urlencode(params)}"

    def exchange_auth_code(self, code: str) -> Dict[str, Any]:
        return self._oauth_request(
            f"{AUTH_BASE}/api/v2/token/get",
            {
                "app_key": self._config.app_key,
                "app_secret": self._config.app_secret,
                "auth_code": code,
                "grant_type": "authorized_code",
            },
        )

    def refresh_access_token(self, refresh_token: str) -> Dict[str, Any]:
        return self._oauth_request(
            f"{AUTH_BASE}/api/v2/token/refresh",
            {
                "app_key": self._config.app_key,
                "app_secret": self._config.app_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
        )

    def _oauth_request(self, url: str, params: Dict[str, str]) -> Dict[str, Any]:
        try:
            if self._client is not None:
                resp = self._client.get(url, params=params, timeout=self._timeout)
            else:
                with httpx.Client(timeout=self._timeout) as client:
                    resp = client.get(url, params=params, timeout=self._timeout)
        except httpx.HTTPError as exc:
            # Never include the exception message directly: it may contain the request URL with app_secret.
            raise TikTokShopApiError(f"TikTok OAuth network error ({type(exc).__name__}).") from exc
        if resp.status_code >= 400:
            raise TikTokShopApiError(
                f"TikTok OAuth returned HTTP {resp.status_code}.",
                status_code=resp.status_code,
            )
        try:
            data = resp.json()
        except ValueError as exc:
            raise TikTokShopApiError("TikTok OAuth returned invalid JSON.", status_code=resp.status_code) from exc
        if data.get("code", 0) != 0:
            safe_msg = str(data.get("message") or "TikTok OAuth error")[:200]
            raise TikTokShopApiError(
                f"TikTok OAuth error {data.get('code')}: {safe_msg}",
                code=data.get("code"),
                status_code=resp.status_code,
            )
        return data.get("data") or {}

    def get_authorized_shops(self) -> List[Dict[str, Any]]:
        data = self._request("GET", "/authorization/202309/shops", include_shop_cipher=False)
        return list(data.get("shops") or [])

    def get_warehouses(self) -> List[Dict[str, Any]]:
        data = self._request("GET", "/logistics/202309/warehouses")
        return list(data.get("warehouses") or [])

    def get_categories(self, locale: str = "en-US") -> List[Dict[str, Any]]:
        data = self._request("GET", "/product/202309/categories", params={"locale": locale})
        return list(data.get("categories") or [])

    def create_product(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self._request("POST", "/product/202309/products", payload=payload)

    def update_product(self, tiktok_product_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        pid = _validate_tiktok_id(tiktok_product_id)
        return self._request("PUT", f"/product/202309/products/{pid}", payload=payload)

    def update_inventory(self, tiktok_product_id: str, skus: List[Dict[str, Any]]) -> Dict[str, Any]:
        pid = _validate_tiktok_id(tiktok_product_id)
        return self._request(
            "POST",
            f"/product/202309/products/{pid}/inventory/update",
            payload={"skus": skus},
        )

    def deactivate_products(self, tiktok_product_ids: List[str]) -> Dict[str, Any]:
        return self._request(
            "POST",
            "/product/202309/products/deactivate",
            payload={"product_ids": tiktok_product_ids},
        )

    def delete_products(self, tiktok_product_ids: List[str]) -> Dict[str, Any]:
        return self._request(
            "DELETE",
            "/product/202309/products",
            payload={"product_ids": tiktok_product_ids},
        )
