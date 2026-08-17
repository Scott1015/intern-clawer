import json
import re
import time
from urllib.parse import urljoin

from framework import BaseSpider, CrawlResult
from framework.models import money_to_cents


class CandidateSpider(BaseSpider):
    platform = "shapeez_us"

    default_headers = {
        **BaseSpider.default_headers,
        "referer": "https://shapeez.com/",
    }

    HOME = "https://shapeez.com"
    CURRENCY = "USD"
    MAX_LIST_PAGES = 20
    LIST_PAGE_SIZE = 250

    # ---------------- generic helpers ----------------

    @staticmethod
    def _absolute(url):
        if not url:
            return ""
        if url.startswith("//"):
            return "https:" + url
        if url.startswith("/"):
            return CandidateSpider.HOME + url
        return url

    @staticmethod
    def _slug(value):
        slug = re.sub(r"[^a-z0-9]+", "-", str(value).lower()).strip("-")
        return slug or "default"

    @staticmethod
    def _clean_text(value):
        if not value:
            return ""
        return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", value)).strip()

    @staticmethod
    def _is_purchasable(item):
        """Exclude free / zero-price entries that cannot satisfy the price rule."""
        for variant in item.get("variants") or []:
            try:
                price = float(variant.get("price") or 0)
            except (TypeError, ValueError):
                price = 0
            if price > 0:
                return True
        return False

    def _fetch_json(self, url, attempts=3):
        last_error = None
        for attempt in range(1, attempts + 1):
            time.sleep(0.4)  # polite request pacing to avoid rate limiting
            try:
                response = self.http.get(
                    url,
                    headers=self.default_headers,
                    timeout=self.timeout,
                    impersonate=self.impersonate,
                )
                if response.status_code != 200:
                    raise RuntimeError(
                        f"unexpected json status_code={response.status_code} for {url}"
                    )
                return json.loads(response.text)
            except Exception as exc:  # noqa: BLE001 - retry transient failures
                last_error = exc
                if attempt < attempts:
                    time.sleep(1.5 * attempt)
        snippet = (getattr(response, "text", "") or "")[:200]
        raise RuntimeError(
            f"fetch json failed after {attempts} attempts for {url}: "
            f"{last_error!r}; body head: {snippet!r}"
        )

    @staticmethod
    def _price_cents(value, already_cents):
        if value in (None, ""):
            return None
        if already_cents:
            return int(value)
        return money_to_cents(value)

    # ---------------- category seeds ----------------

    def iter_category_seeds(self, input_seeds):
        return input_seeds

    def fetch_seed(self, seed):
        """Fetch a seed URL with retry/backoff on transient HTTP errors."""
        if seed.get("fixture"):
            return self.http.from_fixture(seed["fixture"], self.project_dir)
        url = seed.get("category_url") or seed.get("list_url") or seed.get("product_url")
        if not url:
            raise ValueError(
                "seed must contain category_url, list_url, product_url, or fixture"
            )
        response = None
        for attempt in range(1, 4):
            response = self.http.get(
                url,
                headers=self.default_headers,
                timeout=self.timeout,
                impersonate=self.impersonate,
            )
            if response.status_code not in (429, 500, 502, 503, 504):
                return response
            if attempt < 3:
                time.sleep(2.0 * attempt)
        return response

    # ---------------- list discovery ----------------

    def parse_list(self, html_text, seed, final_url):
        collection_url = (
            seed.get("category_url") or seed.get("list_url") or final_url
        )
        products = self._products_from_json(collection_url, seed)
        if not products:
            products = self._products_from_html(html_text, final_url, seed)
        return products

    def _products_from_json(self, collection_url, seed):
        """Use the Shopify collection products.json API with pagination."""
        discovered = []
        base = collection_url.rstrip("/")
        if base.endswith("/products.json"):
            api_base = base
        else:
            api_base = f"{base}/products.json"
        for page in range(1, self.MAX_LIST_PAGES + 1):
            api_url = f"{api_base}?limit={self.LIST_PAGE_SIZE}&page={page}"
            data = self._fetch_json(api_url)
            items = data.get("products") or []
            if not items:
                break
            for item in items:
                handle = item.get("handle")
                if not handle:
                    continue
                if not self._is_purchasable(item):
                    continue
                discovered.append(
                    {
                        "product_id": str(item.get("id") or ""),
                        "product_url": urljoin(
                            self.HOME + "/", f"products/{handle}"
                        ),
                        "product_name": item.get("title", ""),
                        "category_id": seed.get("category_id", ""),
                        "category_name": seed.get("category_name", ""),
                    }
                )
        return discovered

    def _products_from_html(self, html_text, final_url, seed):
        """Fallback: extract product links from the rendered list page HTML."""
        discovered = []
        seen = set()
        for match in re.finditer(r'href="([^"]*?/products/[^"?#]+)"', html_text):
            raw = match.group(1)
            url = urljoin(final_url, raw)
            if url in seen:
                continue
            seen.add(url)
            discovered.append(
                {
                    "product_id": url.rstrip("/").rsplit("/", 1)[-1],
                    "product_url": url,
                    "product_name": "",
                    "category_id": seed.get("category_id", ""),
                    "category_name": seed.get("category_name", ""),
                }
            )
        return discovered

    # ---------------- product detail ----------------

    def parse_product(self, html_text, seed, final_url):
        product_url = (seed.get("product_url") or final_url).split("?")[0].rstrip("/")

        js_data = None
        try:
            js_data = self._fetch_json(product_url + ".js")
        except Exception:
            js_data = None
        if js_data:
            return self._build_from_shopify_json(js_data, product_url, html_text)

        jsonld = self._jsonld_product(html_text)
        if not jsonld:
            raise ValueError(f"no product data found for {product_url}")
        return self._build_from_jsonld(jsonld, product_url)

    @staticmethod
    def _jsonld_product(html_text):
        for match in re.finditer(
            r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
            html_text,
            re.S,
        ):
            try:
                data = json.loads(match.group(1).strip())
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict) and data.get("@type") == "Product":
                return data
        return None

    def _build_from_shopify_json(self, data, product_url, html_text=""):
        product_id = str(data.get("id") or "")
        if not product_id:
            product_id = self._slug(data.get("handle") or product_url)
        description = self._clean_text(data.get("body_html") or "")
        if not description and html_text:
            # The product .js payload omits body_html; take the description
            # from the JSON-LD embedded in the rendered detail page instead.
            jsonld = self._jsonld_product(html_text)
            if jsonld:
                description = self._clean_text(jsonld.get("description") or "")
        return self._build_records(
            product_id=product_id,
            title=data.get("title") or "",
            product_url=product_url,
            images=[self._absolute(url) for url in (data.get("images") or [])],
            options=data.get("options") or [],
            variants=data.get("variants") or [],
            brand=data.get("vendor") or "",
            description=description,
            already_cents=True,
        )

    def _build_from_jsonld(self, data, product_url):
        product_id = self._slug(product_url.rstrip("/").rsplit("/", 1)[-1])
        title = data.get("name") or ""
        image = self._absolute(data.get("image") or "")
        offer = data.get("offers") or {}
        variants = [
            {
                "id": product_id,
                "options": [],
                "price": offer.get("price"),
                "compare_at_price": None,
                "available": "InStock" in (offer.get("availability") or ""),
                "inventory_quantity": None,
                "image_url": image,
            }
        ]
        return self._build_records(
            product_id=product_id,
            title=title,
            product_url=product_url,
            images=[image] if image else [],
            options=[],
            variants=variants,
            brand=(data.get("brand") or {}).get("name") or "",
            description=self._clean_text(data.get("description") or ""),
            already_cents=False,
        )

    def _build_records(
        self,
        product_id,
        title,
        product_url,
        images,
        options,
        variants,
        brand,
        description,
        already_cents,
    ):
        # Detect which option plays the "color" role and which plays "size".
        color_idx = None
        size_idx = None
        fallback_size_idx = None
        for idx, option in enumerate(options):
            name = (option.get("name") or "").lower()
            if "color" in name or "colour" in name:
                color_idx = idx
            elif "size" in name:
                size_idx = idx
            else:
                fallback_size_idx = idx
        if size_idx is None:
            size_idx = fallback_size_idx

        normalized = []
        for variant in variants:
            option_values = [
                str(value)
                for value in (
                    variant.get("option1"),
                    variant.get("option2"),
                    variant.get("option3"),
                )
                if value
            ]
            featured = variant.get("featured_image") or {}
            variant_image = (
                featured.get("src")
                or (featured.get("preview_image") or {}).get("src")
                or ""
            )
            compare = self._price_cents(
                variant.get("compare_at_price"), already_cents
            )
            if compare is not None and compare <= 0:
                compare = None
            normalized.append(
                {
                    "id": str(variant.get("id") or ""),
                    "options": option_values,
                    "price": self._price_cents(variant.get("price"), already_cents),
                    "compare": compare,
                    "available": bool(variant.get("available")),
                    "inventory": variant.get("inventory_quantity"),
                    "image_url": self._absolute(variant_image),
                }
            )

        if not normalized:
            raise ValueError("product has no variants")

        # Group variants by color for the SKC layer.
        color_groups = {}
        for variant in normalized:
            color = "default"
            if (
                color_idx is not None
                and color_idx < len(variant["options"])
                and variant["options"][color_idx]
            ):
                color = variant["options"][color_idx]
            color_groups.setdefault(color, []).append(variant)

        first = normalized[0]
        spu_price = first["price"]
        if spu_price is None or spu_price <= 0:
            positive = [v["price"] for v in normalized if v["price"] and v["price"] > 0]
            if not positive:
                raise ValueError("no valid positive price")
            spu_price = min(positive)

        main_image = images[0] if images else first["image_url"]
        spu = [
            {
                "spu_id": product_id,
                "spu_product_title": title,
                "spu_detail_page_url": product_url,
                "spu_main_image_url": main_image,
                "spu_pic_list": images or [main_image],
                "spu_discounted_price": spu_price,
                "spu_currency_unit": self.CURRENCY,
                "spu_brand_info": brand,
                "spu_detail_description": description,
                "spu_through_price": first["compare"],
            }
        ]

        skc = []
        sku = []
        for color, color_variants in color_groups.items():
            color_images = []
            seen = set()
            for variant in color_variants:
                img = variant["image_url"]
                if img and img not in seen:
                    seen.add(img)
                    color_images.append(img)
            color_images = color_images or images or [main_image]

            skc_id = f"{product_id}_{self._slug(color)}"
            first_color = color_variants[0]
            skc.append(
                {
                    "spu_id": product_id,
                    "skc_id": skc_id,
                    "skc_color": color,
                    "skc_product_title": title,
                    "skc_detail_page_url": product_url,
                    "skc_main_image_url": color_images[0],
                    "skc_pic_list": color_images,
                    "skc_discounted_price": first_color["price"] or spu_price,
                    "skc_currency_unit": self.CURRENCY,
                    "skc_through_price": first_color["compare"],
                }
            )

            for variant in color_variants:
                if (
                    size_idx is not None
                    and size_idx < len(variant["options"])
                    and variant["options"][size_idx]
                ):
                    size = variant["options"][size_idx]
                else:
                    size = "no size"
                sku.append(
                    {
                        "spu_id": product_id,
                        "skc_id": skc_id,
                        "sku_id": variant["id"] or f"{skc_id}_{self._slug(size)}",
                        "sku_size": size,
                        "sku_image_url": variant["image_url"] or color_images[0],
                        "sku_discounted_price": variant["price"] or spu_price,
                        "sku_currency_unit": self.CURRENCY,
                        "sku_through_price": variant["compare"],
                        "sku_stock_status": (
                            "in stock" if variant["available"] else "out of stock"
                        ),
                        "sku_stock_count": (
                            ""
                            if variant["inventory"] is None
                            else str(variant["inventory"])
                        ),
                    }
                )

        return CrawlResult(spu=spu, skc=skc, sku=sku)

    @staticmethod
    def price_to_cents(value):
        return money_to_cents(value)
