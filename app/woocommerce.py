"""WooCommerce REST API client — Phase 2.

Fetches published products from the WooCommerce store with pagination.
Read-only: only retrieves products, never modifies the store.
All credentials come from :class:`app.config.Settings` and are never
hardcoded.
"""

from __future__ import annotations

import base64
import logging
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse, urlunparse

import requests
from pydantic import BaseModel, Field
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .config import Settings
from .database import (
    cache_woocommerce_products,
    db_session,
    get_cached_products,
    get_last_woocommerce_sync,
    update_last_woocommerce_sync,
)

logger = logging.getLogger(__name__)


class WooCommerceError(Exception):
    """Raised when the WooCommerce REST API returns an error response."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        response_text: str | None = None,
        url: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.response_text = response_text
        self.url = url


class WooCommerceProduct(BaseModel):
    """A product fetched from the WooCommerce store."""

    id: int
    name: str
    slug: str
    permalink: str
    description: str = ""
    short_description: str = ""
    price: str | None = None
    stock_status: str = ""
    status: str = ""
    categories: list[str] = Field(default_factory=list)
    image_url: str | None = None
    image_alt: str = ""
    author: str | None = None


class WooCommerceClient:
    """Thin read-only client around the WooCommerce REST API.

    Uses Basic Auth with consumer key/secret. Only GET requests are made.
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        base = settings.site_url.rstrip("/")
        self.api_base = f"{base}/wp-json/wc/v3"

        if not settings.wc_consumer_key or not settings.wc_consumer_secret:
            raise ValueError(
                "WooCommerce consumer key and secret are required. "
                "Set WP_WC_CONSUMER_KEY and WP_WC_CONSUMER_SECRET."
            )

        token = base64.b64encode(
            f"{settings.wc_consumer_key}:{settings.wc_consumer_secret}".encode()
        ).decode("ascii")

        self.session = requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"Basic {token}",
                "User-Agent": "wordpress-blog-automation/1.0",
            }
        )

        retry = Retry(
            total=settings.max_retries,
            backoff_factor=1,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset(["GET", "OPTIONS", "HEAD"]),
            raise_on_status=False,
        )
        self.session.mount("https://", HTTPAdapter(max_retries=retry))
        self.session.mount("http://", HTTPAdapter(max_retries=retry))

    # ------------------------------------------------------------------ request

    def _request(
        self, path: str, params: dict[str, Any] | None = None
    ) -> tuple[Any, dict[str, str]]:
        """GET a WooCommerce endpoint and return (parsed JSON, response headers)."""
        url = f"{self.api_base}/{path.lstrip('/')}"
        try:
            response = self.session.request(
                "GET",
                url,
                params=params,
                timeout=self.settings.wc_api_timeout,
            )
        except requests.RequestException as exc:
            logger.error("WooCommerce request failed: GET %s -> %s", url, exc)
            raise WooCommerceError(str(exc), url=url) from exc

        if not response.ok:
            body = response.text[:500]
            logger.error(
                "WooCommerce API error: GET %s -> HTTP %s: %s",
                url,
                response.status_code,
                body,
            )
            raise WooCommerceError(
                f"WooCommerce API returned HTTP {response.status_code}",
                status_code=response.status_code,
                response_text=body,
                url=url,
            )

        if response.status_code == 204 or not response.content:
            return None, dict(response.headers)
        return response.json(), dict(response.headers)

    # ------------------------------------------------------------ products

    def get_published_products(self, per_page: int = 100) -> list[WooCommerceProduct]:
        """Fetch all published, purchasable products with pagination.

        Only products with ``status=publish`` and ``stock_status=instock`` are
        returned. The store's actual permalink is used for each product URL;
        URLs are never constructed manually.
        """
        products: list[WooCommerceProduct] = []
        page = 1

        while True:
            data, headers = self._request(
                "products",
                params={
                    "status": "publish",
                    "stock_status": "instock",
                    "per_page": per_page,
                    "page": page,
                },
            )
            if not data:
                break

            for item in data:
                product = self._parse_product(item)
                if product:
                    products.append(product)

            total_pages = int(headers.get("X-WP-TotalPages", "1") or "1")
            page += 1
            if page > total_pages:
                break

        logger.info("Fetched %d published products from WooCommerce", len(products))
        return products

    def sync_products(
        self, modified_after: str | None = None
    ) -> list[dict[str, Any]]:
        """Fetch products from WooCommerce, optionally filtered by modification date.

        Returns a list of product dicts with normalized permalinks, ready for
        caching in SQLite.
        """
        products: list[dict[str, Any]] = []
        page = 1

        while True:
            params: dict[str, Any] = {
                "status": "publish",
                "stock_status": "instock",
                "per_page": 100,
                "page": page,
            }
            if modified_after:
                params["modified_after"] = modified_after

            data, headers = self._request("products", params=params)
            if not data:
                break

            for item in data:
                product = self._parse_product(item)
                if product:
                    products.append(product.model_dump())

            total_pages = int(headers.get("X-WP-TotalPages", "1") or "1")
            page += 1
            if page > total_pages:
                break

        logger.info(
            "Fetched %d products from WooCommerce (modified_after=%s)",
            len(products),
            modified_after or "none (full sync)",
        )
        return products

    def _parse_product(self, item: dict[str, Any]) -> WooCommerceProduct | None:
        """Parse a raw WooCommerce product into :class:`WooCommerceProduct`."""
        try:
            product_id = item.get("id")
            name = item.get("name") or ""
            slug = item.get("slug") or ""
            permalink = item.get("permalink") or ""

            # Override the domain with the configured site URL so product links
            # point to the friend's actual store, not whatever domain WooCommerce
            # is configured with (e.g. example.com). The WooCommerce permalink
            # path is preserved.
            if permalink and self.settings.site_url:
                original_host = urlparse(permalink).netloc
                parsed = urlparse(permalink)
                site = urlparse(self.settings.site_url)
                permalink = urlunparse((
                    site.scheme or "https",
                    site.netloc,
                    parsed.path,
                    parsed.params,
                    parsed.query,
                    parsed.fragment,
                ))
                logger.debug(
                    "Product id=%s slug=%s: permalink hostname %s -> %s",
                    product_id, slug, original_host, site.netloc,
                )

            # Skip products without a usable URL or name
            if not product_id or not name or not permalink:
                return None

            # Author from product attributes (e.g. "Author") or meta_data
            author = self._extract_author(item)

            # Categories as readable names
            categories = [
                cat.get("name", "")
                for cat in (item.get("categories") or [])
                if cat.get("name")
            ]

            # Featured image (first image) — URL only, never downloaded here
            images = item.get("images") or []
            image_url = None
            image_alt = ""
            if images:
                first_image = images[0]
                image_url = first_image.get("src")
                image_alt = first_image.get("alt") or name

            return WooCommerceProduct(
                id=product_id,
                name=name,
                slug=slug,
                permalink=permalink,
                description=item.get("description") or "",
                short_description=item.get("short_description") or "",
                price=item.get("price"),
                stock_status=item.get("stock_status") or "",
                status=item.get("status") or "",
                categories=categories,
                image_url=image_url,
                image_alt=image_alt,
                author=author,
            )
        except Exception as exc:  # pragma: no cover - defensive parse guard
            logger.warning("Skipping malformed WooCommerce product: %s", exc)
            return None

    @staticmethod
    def _extract_author(item: dict[str, Any]) -> str | None:
        """Try to find an author from product attributes or meta data."""
        # Check product attributes first (e.g. "Author" attribute)
        for attr in item.get("attributes") or []:
            attr_name = (attr.get("name") or "").strip().lower()
            if attr_name in ("author", "pa_author", "writers"):
                options = attr.get("options") or []
                if options:
                    return options[0]

        # Check meta data as a fallback
        for meta in item.get("meta_data") or []:
            key = (meta.get("key") or "").strip().lower()
            if key in ("_author", "author", "pa_author", "book_author"):
                return meta.get("value") or None

        return None


def sync_woocommerce_cache(settings: Settings) -> list[dict[str, Any]]:
    """Sync WooCommerce products to the SQLite cache and return cached products.

    On first run (no prior sync timestamp), fetches the entire catalogue.
    On subsequent runs, fetches only products modified since the last sync.

    All product permalinks are normalized to the configured ``WP_SITE_URL``
    domain before being stored in the cache.
    """
    wc_client = WooCommerceClient(settings)

    with db_session(settings) as conn:
        last_sync = get_last_woocommerce_sync(conn)

        if last_sync:
            products = wc_client.sync_products(modified_after=last_sync)
        else:
            products = wc_client.sync_products()  # Full sync on first run

        cache_woocommerce_products(conn, products)

        update_last_woocommerce_sync(
            conn, datetime.now(timezone.utc).isoformat()
        )

        return get_cached_products(conn)
