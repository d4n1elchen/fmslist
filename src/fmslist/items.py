import json
import random
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Collection, Mapping

import pytz
import requests
from bs4 import BeautifulSoup

from .utils import (
    BREAK_TIME,
    FMS_BASE_URL,
    MAX_RETRIES,
    MAX_RETRY_WAIT,
    REQUEST_TIMEOUT,
    RETRY_PERIOD,
    fix_json,
)

GPO_PRODUCT_CARD_JSON_RE = re.compile(
    r"<!-- BEGIN app snippet: gpo-product-card-json -->\s*(\{.*?\})\s*<!-- END app snippet -->",
    re.DOTALL,
)
NON_PREORDER_PRODUCT_TYPES = frozenset({"デジタルコンテンツ"})
MAX_ADAPTIVE_INTERVAL = 10.0


class RateLimitError(RuntimeError):
    """Raised when FindMeStore continues returning HTTP 429 after max retries."""


def _parse_retry_after(header_value: str | None) -> float | None:
    """Parse an HTTP Retry-After header (seconds or HTTP-date) into seconds."""
    if not header_value:
        return None
    val = header_value.strip()
    try:
        seconds = float(val)
        return max(seconds, 0.0)
    except ValueError:
        pass
    try:
        target = parsedate_to_datetime(val)
        if target.tzinfo is None:
            target = target.replace(tzinfo=timezone.utc)
        delta = (target.astimezone(timezone.utc) - datetime.now(timezone.utc)).total_seconds()
        return max(delta, 0.0)
    except (TypeError, ValueError):
        return None


@dataclass
class Variant:
    """A class to hold details of a variant of an item."""

    id: int
    name: str
    price: str
    available: bool
    quantity: int
    created_at: datetime


@dataclass(frozen=True)
class Period:
    """A class to hold a period of time"""

    start_time: datetime
    end_time: datetime


@dataclass
class ItemDetails:
    """A class to hold details of an item."""

    id: int
    title: str
    vendor: str
    image_urls: list[str]
    link: str
    product_type: str
    published_at: datetime
    created_at: datetime
    variants: list[Variant]
    preorder_period: Period | None = None


@dataclass
class CollectionDetails:
    """A class to hold details of a Shopify collection."""

    id: int
    handle: str
    title: str
    link: str
    image_url: str | None
    products_count: int
    published_at: datetime
    updated_at: datetime


class FindMeStoreItemList:
    """A class to scrape the Find Me Store (FMS) list from the specified URL."""

    def __init__(
        self,
        *,
        request_interval: float = BREAK_TIME,
        max_retries: int = MAX_RETRIES,
        base_retry_wait: float = RETRY_PERIOD,
        max_retry_wait: float = MAX_RETRY_WAIT,
        timeout: float = REQUEST_TIMEOUT,
    ):
        self._session = requests.Session()
        self._session.headers.update(
            {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36"
            }
        )
        self._request_interval = max(float(request_interval), 0.0)
        self._current_request_interval = self._request_interval
        self._max_retries = max(int(max_retries), 0)
        self._base_retry_wait = max(float(base_retry_wait), 0.1)
        self._max_retry_wait = max(float(max_retry_wait), self._base_retry_wait)
        self._timeout = float(timeout)
        self._last_request_at: float | None = None

    def _wait_rate_limit_slot(self) -> None:
        """Ensure at least `_current_request_interval` seconds elapsed since the last request."""
        if self._last_request_at is not None and self._current_request_interval > 0:
            elapsed = time.monotonic() - self._last_request_at
            remaining = self._current_request_interval - elapsed
            if remaining > 0:
                time.sleep(remaining)

    def _slow_down_pacing(self) -> None:
        """Adaptively increase the inter-request interval after a 429 response."""
        if self._request_interval <= 0:
            return
        next_interval = max(
            self._current_request_interval * 1.5,
            self._current_request_interval + 1.0,
        )
        self._current_request_interval = min(next_interval, MAX_ADAPTIVE_INTERVAL)

    def _get(self, url: str) -> requests.Response:
        """Perform a polite HTTP GET with pacing, Retry-After support, and exponential backoff."""
        for attempt in range(self._max_retries + 1):
            self._wait_rate_limit_slot()
            self._last_request_at = time.monotonic()
            try:
                res = self._session.get(url, timeout=self._timeout)
            except requests.RequestException as exc:
                if attempt >= self._max_retries:
                    raise ValueError(f"Request failed for {url} after {attempt + 1} attempts: {exc}") from exc
                wait = min(self._base_retry_wait * (2**attempt), self._max_retry_wait)
                wait += random.uniform(0.0, 2.0)
                print(
                    f"Request error ({exc}), waiting {wait:.1f}s before retry {attempt + 1}/{self._max_retries} for {url}..."
                )
                time.sleep(wait)
                continue

            if res.status_code == 200:
                return res

            if res.status_code == 429 or 500 <= res.status_code < 600:
                if res.status_code == 429:
                    self._slow_down_pacing()
                if attempt >= self._max_retries:
                    if res.status_code == 429:
                        raise RateLimitError(
                            f"Rate limit (429) persisted after {self._max_retries} retries for {url}"
                        )
                    raise ValueError(
                        f"Server error [{res.status_code}] persisted after {self._max_retries} retries for {url}"
                    )
                retry_after = _parse_retry_after(res.headers.get("Retry-After"))
                backoff = min(self._base_retry_wait * (2**attempt), self._max_retry_wait)
                wait = max(retry_after or 0.0, backoff) + random.uniform(0.0, 2.0)
                print(
                    f"HTTP {res.status_code} for {url}, waiting {wait:.1f}s "
                    f"(retry {attempt + 1}/{self._max_retries}, interval={self._current_request_interval:.1f}s)..."
                )
                time.sleep(wait)
                continue

            raise ValueError(f"Failed to fetch {url}: [{res.status_code}] {res.text}")

        raise ValueError(f"Exhausted retries for {url}")

    def get_items(
        self,
        fill_quantity: bool = True,
        fill_preorder_period: bool = False,
        skip_preorder_ids: Collection[int] | None = None,
    ) -> list[ItemDetails]:
        """Fetches items from the FMS list and optionally fills their quantities and preorder periods."""
        if fill_preorder_period and not fill_quantity:
            raise ValueError("Preorder period is requiring quantity to work.")
        items = self._fetch_items()
        if fill_quantity:
            self._fill_quantities(items)
        if fill_preorder_period:
            self._fill_preorder_period(items, skip_preorder_ids=skip_preorder_ids)
        return items

    def get_collections(self, fill_banners: bool = True) -> list[CollectionDetails]:
        """Fetches all published collections from /collections.json, optionally enriching banner images from homepage."""
        all_collections: list[CollectionDetails] = []
        seen_ids: set[int] = set()
        page = 1
        while True:
            try:
                batch = self._fetch_collections(page)
                if not batch:
                    break
                for col in batch:
                    if col.id not in seen_ids:
                        seen_ids.add(col.id)
                        all_collections.append(col)
                if len(batch) < 250:
                    break
                page += 1
            except ValueError as e:
                print(f"Error fetching collections: {e}")
                break

        if fill_banners and all_collections:
            try:
                banners = self._fetch_homepage_collection_banners()
                for col in all_collections:
                    if col.handle in banners:
                        col.image_url = banners[col.handle]
            except Exception as e:
                print(f"Failed fetching homepage collection banners: {e}")

        all_collections.sort(key=lambda c: c.published_at, reverse=True)
        return all_collections

    def _fetch_homepage_collection_banners(self) -> dict[str, str]:
        """Extract collection handle -> banner image URL from homepage slider/links."""
        res = self._get(f"{FMS_BASE_URL}/")
        soup = BeautifulSoup(res.text, "html.parser")
        banners: dict[str, str] = {}
        for anchor in soup.select('a[href*="/collections/"]'):
            href = str(anchor.get("href") or "")
            m = re.search(r"/collections/([^/?#]+)", href)
            if not m:
                continue
            handle = m.group(1)
            if handle in banners:
                continue
            img = anchor.select_one("img.main-slider-image-pc") or anchor.select_one("img")
            if not img:
                continue
            src = str(img.get("src") or "").strip()
            if not src:
                continue
            if src.startswith("//"):
                src = f"https:{src}"
            elif src.startswith("/"):
                src = f"{FMS_BASE_URL}{src}"
            banners[handle] = src
        return banners

    def _parse_collection(self, col: dict) -> CollectionDetails:
        image = col.get("image") or {}
        image_url = image.get("src") if isinstance(image, dict) else None
        return CollectionDetails(
            id=int(col["id"]),
            handle=str(col["handle"]),
            title=str(col["title"]),
            link=f"{FMS_BASE_URL}/collections/{col['handle']}",
            image_url=image_url,
            products_count=int(col.get("products_count", 0)),
            published_at=self._parse_timestamp(col["published_at"]),
            updated_at=self._parse_timestamp(col["updated_at"]),
        )

    def _fetch_collections(self, page: int) -> list[CollectionDetails]:
        res = self._get(f"{FMS_BASE_URL}/collections.json?limit=250&page={page}")
        collections = res.json().get("collections", [])
        return [self._parse_collection(c) for c in collections]

    def _fill_preorder_period(
        self,
        items: list[ItemDetails],
        skip_preorder_ids: Collection[int] | None = None,
    ):
        """Fills the preorder period for possibly preorder items. Need the quantity be filled before calling this."""
        skip_set = set(skip_preorder_ids) if skip_preorder_ids else set()
        for item in items:
            if item.id in skip_set:
                continue
            if item.product_type in NON_PREORDER_PRODUCT_TYPES:
                continue
            maybe_preorder = False
            for variant in item.variants:
                if variant.quantity > 5000:
                    # This is just a guess
                    maybe_preorder = True
                    break
            if maybe_preorder:
                try:
                    period = self._fetch_preorder_period(item.link)
                except RateLimitError as e:
                    print(
                        f"Skipping remaining preorder period fetches due to rate limit: {e}"
                    )
                    break
                if period:
                    item.preorder_period = period

    def _fetch_items(self) -> list[ItemDetails]:
        """Fetches all items from the FMS list."""
        all_items: list[ItemDetails] = []
        page = 1
        while True:
            try:
                # Fetch the first page of products
                items = self._fetch_products(page)
                all_items.extend(items)
                if len(items) < 250:
                    break  # Reached the last page
                page += 1
            except ValueError as e:
                print(f"Error fetching products: {e}")
                break  # Exit the loop on error

        # Sort items by publish time
        all_items.sort(key=lambda item: item.published_at, reverse=True)

        return all_items

    def _fill_quantities(self, items: list[ItemDetails]) -> None:
        """Fills the quantities for each variant in the items."""
        quantities: Mapping[int, int] = {}
        page = 1
        while True:
            try:
                # Fetch quantities from the search API
                q = self._fetch_quantities(page)
                quantities.update(q)
                if not q:
                    break
                page += 1
            except ValueError as e:
                print(f"Error fetching quantities: {e}")
                break

        for item in items:
            for variant in item.variants:
                variant.quantity = max(quantities.get(variant.id, 0), -1)

    def _fetch_quantities(self, page: int) -> Mapping[int, int]:
        """Fetches the quantities from collection pages (Globo PreOrder JSON). Returns a mapping of variant IDs to quantities."""
        res = self._get(
            f"{FMS_BASE_URL}/collections/all?filter.v.availability=1&page={page}"
        )
        quantities: dict[int, int] = {}
        for block in GPO_PRODUCT_CARD_JSON_RE.findall(res.text):
            product = json.loads(fix_json(block))
            for variant in product.get("variants", []):
                if variant.get("available"):
                    quantities[variant["id"]] = variant["inventory_quantity"]
        return quantities

    def _parse_timestamp(self, timestamp: str) -> datetime:
        """Parses a timestamp string into a datetime object."""
        return datetime.strptime(timestamp, "%Y-%m-%dT%H:%M:%S%z").astimezone(pytz.utc)

    def _parse_product(self, product: dict) -> ItemDetails:
        """Parses a product dictionary into an ItemDetails object."""
        id = product["id"]
        title = product["title"]
        vendor = product.get("vendor", "Unknown Vendor")
        image_urls = [image["src"] for image in product.get("images", [])]
        link = f"{FMS_BASE_URL}/products/{product['handle']}"
        product_type = product.get("product_type", "Unknown Type")
        published_at = self._parse_timestamp(product["published_at"])
        created_at = self._parse_timestamp(product["created_at"])
        variants = [
            Variant(
                id=variant["id"],
                name=variant["title"] if variant["title"] != "Default Title" else "",
                price=variant["price"],
                available=variant["available"],
                quantity=0,
                created_at=self._parse_timestamp(variant["created_at"]),
            )
            for variant in product.get("variants", [])
        ]
        return ItemDetails(
            id,
            title,
            vendor,
            image_urls,
            link,
            product_type,
            published_at,
            created_at,
            variants,
        )

    def _fetch_products(self, page: int) -> list[ItemDetails]:
        """Fetches the products from the FMS list."""
        res = self._get(f"{FMS_BASE_URL}/products.json?limit=250&page={page}")
        products = res.json().get("products", [])
        return [self._parse_product(product) for product in products]

    def _unify_hyphen_symbol(self, text: str) -> str:
        """Unifies the tilde and hyphen symbols."""
        return re.sub(r"\s*[〜~-]\s*", "-", text).strip()

    def _extract_period(self, text: str) -> Period:
        """Extracts a periods from a string and returns it as datetime objects."""
        text = self._unify_hyphen_symbol(text)

        matches = re.findall(
            r"(\d{4}年\d{1,2}月\d{1,2}日\s*\d{1,2}:\d{1,2}-\d{4}年\d{1,2}月\d{1,2}日\s*\d{1,2}:\d{1,2})",
            text,
        )

        if len(matches) != 1:
            raise ValueError(f"Failed to match periods from '{text}'")

        start_str, end_str = matches[0].split("-", 1)

        try:
            jptz = pytz.timezone("Asia/Tokyo")
            start_date = jptz.localize(
                datetime.strptime(f"{start_str.strip()}", "%Y年%m月%d日 %H:%M")
            ).astimezone(pytz.utc)
            end_date = jptz.localize(
                datetime.strptime(f"{end_str.strip()}", "%Y年%m月%d日 %H:%M")
            ).astimezone(pytz.utc)
            return Period(start_date, end_date)
        except ValueError as e:
            raise ValueError(f"Error parsing date from '{text}': {e}")

    def _fetch_preorder_period(self, link: str) -> Period | None:
        """Fetches the preorder period from the product page."""
        res = self._get(link)

        soup = BeautifulSoup(res.text, "html.parser")
        order_term_elem = soup.select_one("p.order_orderterm, p.orderTerm")
        if not order_term_elem:
            print(f"No order term found from {link}")
            return None

        order_term = order_term_elem.get_text(strip=True)

        try:
            return self._extract_period(order_term)
        except ValueError as e:
            print(f"Failed to extract period for {link}: {e}")
            return None


if __name__ == "__main__":
    fms = FindMeStoreItemList()

    items = fms.get_items(fill_quantity=True, fill_preorder_period=True)
    for item in items:
        print(f"Item: {item.title} (ID: {item.id})")
        print(f"  Vendor: {item.vendor}")
        print(f"  Link: {item.link}")
        print(f"  Published at: {item.published_at}")
        if item.preorder_period:
            print(
                f"  Preorder period: {item.preorder_period.start_time.strftime('%Y/%m/%d %H:%M')} - {item.preorder_period.end_time.strftime('%Y/%m/%d %H:%M')}"
            )
        print(f"  Variants:")
        for variant in item.variants:
            print(
                f"    - Variant ID: {variant.id}, Name: {variant.name}, Price: {variant.price}, Available: {variant.available}, Quantity: {variant.quantity}"
            )
        print()
    print(f"Total items fetched: {len(items)}")
