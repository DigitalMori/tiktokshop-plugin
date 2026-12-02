# TikTok Shop Plugin for ZenShop

Standalone ZenShop plugin that publishes your ZenShop catalog to **TikTok Shop Open API v202309** and keeps products, variants, sizes, and inventory quantities automatically synchronized.

## Features
- **OAuth2 + HMAC-SHA256 v202309 signing** (`open-api.tiktokglobalshop.com` & Sandbox).
- **2-level Category Mapping**: map individual ZenShop categories to TikTok Shop category IDs, with a fallback default category ID.
- **Full & Incremental Catalog Sync**:
  - Product creation (`on_product_create` → `POST /product/202309/products`)
  - Product/variant/price/size edits (`on_product_update` → `PUT /product/202309/products/{id}` with payload hash deduplication)
  - Archiving/disabling (`POST /product/202309/products/deactivate`)
  - Permanent deletion (`on_product_delete` → `DELETE /product/202309/products`)
  - Fast inventory sync on order stock movements (`order.created`, `order.status_changed`, `order.deleted` → `POST /product/202309/products/{id}/inventory/update`).

## Running Tests
Run with ZenShop on `PYTHONPATH`:

```bash
PYTHONPATH=/home/loris/Documenti/Progetti/ZenShop:/home/loris/Documenti/Progetti/tiktokshop-plugin \
  /home/loris/Documenti/Progetti/ZenShop/.venv/bin/pytest tests/ -v
```

## Packaging
```bash
python tools/build_zip.py --key /path/to/plugin_signing_key.pem
```
