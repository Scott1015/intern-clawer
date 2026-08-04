"""Route Werks Shopify product crawler.

The store exposes Shopify's public global-products and product-detail JSON
endpoints. The global endpoint is used for discovery so discontinued products
omitted from collections are included, while the detail endpoint is preferred
for the full variant and image data needed for SPU/SKC/SKU output.
"""

import hashlib
import json
import re
from html import unescape
from typing import Any, Dict, Iterable, List
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup

from framework import BaseSpider, CrawlResult
from framework.http import SimpleResponse
from framework.models import money_to_cents


SITE_ROOT = "https://routewerks.cc"
LIST_PAGE_LIMIT = 250
MAX_LIST_PAGES = 100


def absolute_url(value: str, base_url: str = SITE_ROOT) -> str:
    """Return an absolute URL and normalize protocol-relative image URLs."""

    if not value:
        return ""
    return urljoin(base_url, unescape(str(value).strip()))


def stable_token(value: Any) -> str:
    """Create a readable, deterministic token suitable for a record ID."""

    text = str(value or "").strip().lower()
    token = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    if token:
        return token
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]


def unique(values: Iterable[str]) -> List[str]:
    result = []
    seen = set()
    for value in values:
        if value and value not in seen:
            seen.add(value)
            result.append(value)
    return result


class CandidateSpider(BaseSpider):
    platform = "routewerks_us"
    default_headers = {
        **BaseSpider.default_headers,
        "accept": "application/json,text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
    }

    def __init__(self, project_dir: str):
        super().__init__(project_dir)
        self._product_cache: Dict[str, Dict[str, Any]] = {}

    def iter_category_seeds(self, input_seeds: List[Dict[str, Any]]) -> Iterable[Dict[str, Any]]:
        # The category URL documents the storefront entry. Its list_api_url is
        # Shopify's global products feed, which also includes discontinued
        # records omitted from every collection.
        return input_seeds

    def fetch_seed(self, seed: Dict[str, Any]) -> SimpleResponse:
        """Fetch the public JSON representation for list and product seeds."""

        if seed.get("fixture"):
            return super().fetch_seed(seed)

        if seed.get("list_api_url"):
            return self._fetch_all_product_pages(seed["list_api_url"])

        if seed.get("product_api_url"):
            response = self.http.get(
                seed["product_api_url"],
                headers=self.default_headers,
                timeout=self.timeout,
                impersonate=self.impersonate,
            )
            if response.status_code == 200:
                return response

            # Shopify's global products endpoint can expose complete records
            # for discontinued products whose canonical detail page is 404.
            # Keep those records in the crawl instead of silently losing them.
            cached_product = self._product_cache.get(str(seed.get("product_id") or ""))
            if response.status_code in {404, 410} and cached_product:
                seed["detail_source"] = "products_json_fallback"
                seed["detail_status_code"] = response.status_code
                return SimpleResponse(
                    status_code=200,
                    url=seed.get("product_url") or response.url,
                    text=json.dumps({"product": cached_product}, ensure_ascii=False),
                    headers={"content-type": "application/json; charset=utf-8"},
                )
            return response

        return super().fetch_seed(seed)

    def _fetch_all_product_pages(self, list_api_url: str) -> SimpleResponse:
        """Fetch every page from Shopify's global products endpoint."""

        parts = urlsplit(list_api_url)
        base_params = dict(parse_qsl(parts.query, keep_blank_values=True))
        try:
            limit = int(base_params.get("limit", LIST_PAGE_LIMIT))
        except (TypeError, ValueError):
            limit = LIST_PAGE_LIMIT
        limit = max(1, min(limit, LIST_PAGE_LIMIT))
        base_params["limit"] = str(limit)
        base_params.pop("page", None)

        all_products = []
        last_response = None
        for page in range(1, MAX_LIST_PAGES + 1):
            params = dict(base_params)
            params["page"] = str(page)
            page_url = urlunsplit(
                (parts.scheme, parts.netloc, parts.path, urlencode(params), parts.fragment)
            )
            last_response = self.http.get(
                page_url,
                headers=self.default_headers,
                timeout=self.timeout,
                impersonate=self.impersonate,
            )
            if last_response.status_code != 200:
                return last_response

            payload = json.loads(last_response.text)
            page_products = payload.get("products", []) if isinstance(payload, dict) else []
            if not isinstance(page_products, list):
                raise ValueError("Shopify products response has no products list")
            all_products.extend(page_products)
            if len(page_products) < limit:
                break
        else:
            raise RuntimeError(f"product pagination exceeded {MAX_LIST_PAGES} pages")

        return SimpleResponse(
            status_code=200,
            url=list_api_url,
            text=json.dumps({"products": all_products}, ensure_ascii=False),
            headers=(last_response.headers if last_response else {"content-type": "application/json"}),
        )

    def parse_list(self, html_text: str, seed: Dict[str, Any], final_url: str) -> List[Dict[str, Any]]:
        """Parse Shopify collection JSON, with an HTML product-link fallback."""

        try:
            payload = json.loads(html_text)
        except json.JSONDecodeError:
            payload = None

        if isinstance(payload, dict) and isinstance(payload.get("products"), list):
            products = payload["products"]
            product_seeds = []
            for product in products:
                handle = str(product.get("handle") or "").strip()
                product_id = str(product.get("id") or "").strip()
                if not handle or not product_id:
                    continue
                self._product_cache[product_id] = product
                product_url = absolute_url(f"/products/{handle}")
                product_seeds.append(
                    {
                        "product_id": product_id,
                        "product_url": product_url,
                        "product_api_url": f"{product_url}.json",
                        "product_name": str(product.get("title") or handle),
                        "variant_availability": {
                            str(variant.get("id")): {
                                "available": variant.get("available"),
                                "inventory_quantity": variant.get("inventory_quantity", ""),
                            }
                            for variant in product.get("variants", [])
                            if variant.get("id")
                        },
                        "category_id": seed.get("category_id", ""),
                        "category_name": seed.get("category_name", ""),
                    }
                )
            return product_seeds

        # This fallback makes the spider usable if a Shopify theme or proxy
        # returns HTML instead of the public collection JSON endpoint.
        soup = BeautifulSoup(html_text, "lxml")
        product_seeds = []
        seen = set()
        for anchor in soup.select('a[href*="/products/"]'):
            href = anchor.get("href", "").split("?", 1)[0]
            match = re.search(r"/products/([^/]+)", href)
            if not match:
                continue
            handle = match.group(1)
            product_url = absolute_url(f"/products/{handle}", final_url)
            if product_url in seen:
                continue
            seen.add(product_url)
            title = anchor.get("data-product-title") or anchor.get_text(" ", strip=True)
            if not title:
                image = anchor.find("img")
                title = (image.get("alt") if image else "") or handle.replace("-", " ").title()
            product_seeds.append(
                {
                    "product_id": "",
                    "product_url": product_url,
                    "product_api_url": f"{product_url}.json",
                    "product_name": title.strip(),
                    "category_id": seed.get("category_id", ""),
                    "category_name": seed.get("category_name", ""),
                }
            )
        return product_seeds

    def parse_product(self, html_text: str, seed: Dict[str, Any], final_url: str) -> CrawlResult:
        """Parse one Shopify product JSON document into three record levels."""

        try:
            payload = json.loads(html_text)
        except json.JSONDecodeError as exc:
            raise ValueError("Shopify product response is not valid JSON") from exc

        product = payload.get("product", payload) if isinstance(payload, dict) else {}
        if not isinstance(product, dict) or not product.get("id"):
            raise ValueError("Shopify product payload has no product id")

        spu_id = str(product["id"])
        title = str(product.get("title") or seed.get("product_name") or spu_id).strip()
        handle = str(product.get("handle") or "").strip()
        product_url = seed.get("product_url") or absolute_url(f"/products/{handle}")
        product_url = product_url.split("?", 1)[0]

        images = self._product_images(product, product_url)
        variants = [item for item in product.get("variants", []) if isinstance(item, dict)]
        if not variants:
            raise ValueError(f"product {spu_id} has no variants")

        prices = [money_to_cents(item.get("price")) for item in variants]
        prices = [item for item in prices if item is not None and item > 0]
        if not prices:
            raise ValueError(f"product {spu_id} has no positive price")
        through_prices = [money_to_cents(item.get("compare_at_price")) for item in variants]
        through_prices = [item for item in through_prices if item is not None and item > 0]
        currency = self._currency(variants)
        description = self._description(product.get("body_html", ""))
        source_info: Any = ""
        if seed.get("detail_source"):
            source_info = {
                "detail_source": seed["detail_source"],
                "detail_status_code": seed.get("detail_status_code"),
            }

        spu = [
            {
                "spu_id": spu_id,
                "spu_product_title": title,
                "spu_detail_page_url": product_url,
                "spu_main_image_url": images[0],
                "spu_pic_list": images,
                "spu_discounted_price": min(prices),
                "spu_currency_unit": currency,
                "spu_through_price": min(through_prices) if through_prices else None,
                "spu_brand_info": str(product.get("vendor") or "Route Werks"),
                "spu_detail_description": description,
                "expand_info": source_info,
            }
        ]

        groups = self._variant_groups(product, variants)
        skc = []
        sku = []
        used_sku_ids = set()
        for group_label, group_variants in groups:
            skc_id = f"{spu_id}_{stable_token(group_label)}"
            group_images = self._group_images(product, group_variants, images, product_url)
            group_prices = [money_to_cents(item.get("price")) for item in group_variants]
            group_prices = [item for item in group_prices if item is not None and item > 0]
            group_through = [money_to_cents(item.get("compare_at_price")) for item in group_variants]
            group_through = [item for item in group_through if item is not None and item > 0]
            if not group_prices or not group_images:
                continue

            skc.append(
                {
                    "spu_id": spu_id,
                    "skc_id": skc_id,
                    "skc_color": group_label,
                    "skc_product_title": title,
                    "skc_detail_page_url": f"{product_url}?variant={group_variants[0].get('id')}",
                    "skc_main_image_url": group_images[0],
                    "skc_pic_list": group_images,
                    "skc_discounted_price": min(group_prices),
                    "skc_currency_unit": currency,
                    "skc_through_price": min(group_through) if group_through else None,
                    "skc_detail_description": description,
                    "expand_info": source_info,
                }
            )

            for variant in group_variants:
                size = self._variant_size(product, variant)
                sku_id = f"{skc_id}_{stable_token(size)}"
                if sku_id in used_sku_ids:
                    # Covers a future product with two variants sharing the
                    # same color and size but differing in another option.
                    sku_id = f"{sku_id}_{variant.get('id')}"
                used_sku_ids.add(sku_id)
                variant_image = self._variant_image(product, variant, group_images, product_url)
                price = money_to_cents(variant.get("price"))
                if price is None or price <= 0:
                    continue
                availability = variant.get("available")
                availability_data = seed.get("variant_availability", {}).get(str(variant.get("id")), {})
                if availability is None:
                    availability = availability_data.get("available")
                inventory_quantity = variant.get("inventory_quantity")
                if inventory_quantity is None:
                    inventory_quantity = availability_data.get("inventory_quantity", "")
                sku.append(
                    {
                        "spu_id": spu_id,
                        "skc_id": skc_id,
                        "sku_id": sku_id,
                        "sku_size": size,
                        "sku_image_url": variant_image,
                        "sku_discounted_price": price,
                        "sku_currency_unit": currency,
                        "sku_product_title": title,
                        "sku_through_price": money_to_cents(variant.get("compare_at_price")),
                        "sku_stock_status": (
                            "in_stock" if availability is True else
                            "out_of_stock" if availability is False else ""
                        ),
                        "sku_stock_count": inventory_quantity,
                        "sku_attrs": self._variant_attrs(product, variant),
                        "expand_info": source_info,
                    }
                )

        if not skc or not sku:
            raise ValueError(f"product {spu_id} produced no SKC/SKU records")
        return CrawlResult(spu=spu, skc=skc, sku=sku)

    @staticmethod
    def _currency(variants: List[Dict[str, Any]]) -> str:
        for variant in variants:
            value = str(variant.get("price_currency") or "").upper()
            if len(value) == 3:
                return value
        return "USD"

    @staticmethod
    def _description(body_html: str) -> str:
        if not body_html:
            return ""
        return BeautifulSoup(unescape(str(body_html)), "lxml").get_text(" ", strip=True)

    @staticmethod
    def _product_images(product: Dict[str, Any], base_url: str) -> List[str]:
        values = []
        for image in product.get("images", []):
            value = image.get("src") if isinstance(image, dict) else image
            value = absolute_url(value, base_url)
            if value:
                values.append(value)
        return unique(values)

    def _group_images(
        self,
        product: Dict[str, Any],
        variants: List[Dict[str, Any]],
        fallback: List[str],
        base_url: str,
    ) -> List[str]:
        variant_ids = {str(item.get("id")) for item in variants}
        specific = []
        shared = []
        for image in product.get("images", []):
            if not isinstance(image, dict):
                continue
            image_variant_ids = {str(item) for item in image.get("variant_ids", [])}
            image_url = absolute_url(image.get("src"), base_url)
            if image_url and image_variant_ids.intersection(variant_ids):
                specific.append(image_url)
            elif image_url and not image_variant_ids:
                shared.append(image_url)
        values = unique(specific + shared)
        return values or fallback

    @staticmethod
    def _variant_image(
        product: Dict[str, Any],
        variant: Dict[str, Any],
        group_images: List[str],
        base_url: str,
    ) -> str:
        featured = variant.get("featured_image") or {}
        featured_url = absolute_url(featured.get("src"), base_url)
        if featured_url:
            return featured_url
        image_id = str(variant.get("image_id") or "")
        variant_id = str(variant.get("id") or "")
        for image in product.get("images", []):
            if not isinstance(image, dict):
                continue
            if str(image.get("id") or "") == image_id or variant_id in {
                str(item) for item in image.get("variant_ids", [])
            }:
                image_url = absolute_url(image.get("src"), base_url)
                if image_url:
                    return image_url
        return group_images[0]

    @staticmethod
    def _option_definitions(product: Dict[str, Any]) -> List[Dict[str, Any]]:
        return [item for item in product.get("options", []) if isinstance(item, dict)]

    def _variant_groups(
        self, product: Dict[str, Any], variants: List[Dict[str, Any]]
    ) -> List[Any]:
        options = self._option_definitions(product)
        color_index = None
        for index, option in enumerate(options):
            name = str(option.get("name") or "").lower()
            if any(word in name for word in ("color", "colour", "style", "finish")):
                color_index = index
                break
        if color_index is None and len(options) == 1:
            option_name = str(options[0].get("name", "")).lower()
            is_specification = any(
                word in option_name for word in ("size", "value", "amount", "denomination")
            )
            if option_name not in {"title", "default title"} and not is_specification:
                color_index = 0

        groups = {}
        for variant in variants:
            if color_index is not None:
                label = str(variant.get(f"option{color_index + 1}") or "Default")
            else:
                label = "Default"
            groups.setdefault(label, []).append(variant)
        return list(groups.items())

    def _variant_size(self, product: Dict[str, Any], variant: Dict[str, Any]) -> str:
        options = self._option_definitions(product)
        for index, option in enumerate(options):
            option_name = str(option.get("name") or "").lower()
            if any(word in option_name for word in ("size", "value", "amount", "denomination")):
                return str(variant.get(f"option{index + 1}") or "no size")
        return "no size"

    @staticmethod
    def _variant_attrs(product: Dict[str, Any], variant: Dict[str, Any]) -> List[Dict[str, Any]]:
        attrs = []
        for index, option in enumerate(product.get("options", []), start=1):
            value = variant.get(f"option{index}")
            if value and str(value).lower() != "default title":
                attrs.append({"name": option.get("name", f"option{index}"), "value": value})
        return attrs
