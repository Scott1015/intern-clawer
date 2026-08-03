import json
import re
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

from framework import BaseSpider, CrawlResult
from framework.http import SimpleResponse
from framework.models import money_to_cents


class CandidateSpider(BaseSpider):
    platform = "zemurea_us"

    default_headers = {
        **BaseSpider.default_headers,
        "referer": "https://zemurea.com/",
    }

    SITE_BASE = "https://zemurea.com"
    PRODUCTS_API = "https://zemurea.com/products.json"
    PAGE_SIZE = 250  # Shopify max per page
    MAX_PAGES = 30   # safety cap

    def __init__(self, project_dir):
        super().__init__(project_dir)
        self._currency = None
        # Pre-fetched product data cache: handle -> product_json
        self._product_cache = {}

    # ------------------------------------------------------------------ #
    #  Currency detection                                                 #
    # ------------------------------------------------------------------ #
    def _detect_currency(self):
        if self._currency:
            return self._currency
        try:
            resp = requests.get(
                self.SITE_BASE, headers=self.default_headers,
                timeout=self.timeout, verify=False,
            )
            m = re.search(r'<meta[^>]+name="currency"[^>]+content="([A-Z]{3})"', resp.text)
            if m:
                self._currency = m.group(1)
                return self._currency
            m = re.search(r'"currency"\s*:\s*"([A-Z]{3})"', resp.text)
            if m:
                self._currency = m.group(1)
                return self._currency
        except Exception:
            pass
        self._currency = "USD"
        return self._currency

    # ------------------------------------------------------------------ #
    #  Fast products.json fetching (parallel pages)                       #
    # ------------------------------------------------------------------ #
    def _fetch_products_page(self, page: int):
        """Fetch one page of products.json, return (page_number, products_list)."""
        url = f"{self.PRODUCTS_API}?page={page}&limit={self.PAGE_SIZE}"
        resp = requests.get(url, headers=self.default_headers, timeout=self.timeout, verify=False)
        resp.raise_for_status()
        data = resp.json()
        return page, data.get("products", [])

    def _fetch_all_products(self):
        """
        Fetch all products from Shopify products.json with parallel page requests.
        Returns a list of product dicts.
        """
        # Fetch first page to determine total
        _, first_page_products = self._fetch_products_page(1)
        all_products = list(first_page_products)

        if len(first_page_products) < self.PAGE_SIZE:
            return all_products

        # Calculate remaining pages
        # We don't know exact total, so fetch pages 2..MAX_PAGES in parallel
        # Stop as soon as we find an empty page
        remaining_pages = list(range(2, self.MAX_PAGES + 1))
        page_results = {}

        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = {
                executor.submit(self._fetch_products_page, p): p
                for p in remaining_pages
            }
            for future in as_completed(futures):
                try:
                    page_num, products = future.result()
                    page_results[page_num] = products
                except Exception:
                    pass

        # Assemble in order, stop at first empty page
        for page_num in remaining_pages:
            products = page_results.get(page_num, [])
            if not products:
                break
            all_products.extend(products)

        return all_products

    # ------------------------------------------------------------------ #
    #  Helpers                                                            #
    # ------------------------------------------------------------------ #
    @staticmethod
    def _strip_html(text):
        if not text:
            return ""
        return re.sub(r"<[^>]+>", "", text).strip()

    @staticmethod
    def _color_slug(color):
        if not color:
            return "default"
        return re.sub(r"[^a-z0-9]+", "_", color.strip().lower()).strip("_")

    # ------------------------------------------------------------------ #
    #  Seeds: fetch everything upfront, cache product data                #
    # ------------------------------------------------------------------ #
    def iter_category_seeds(self, input_seeds):
        """
        Pre-fetch ALL products.json pages (parallel), cache each product's
        full JSON data, then yield one lightweight seed per product.
        """
        currency = self._detect_currency()
        print("[spider] Fetching all products from products.json ...")
        all_products = self._fetch_all_products()
        print(f"[spider] Fetched {len(all_products)} products total")

        for product in all_products:
            handle = product.get("handle", "")
            product_id = str(product.get("id", ""))
            title = product.get("title", "")

            # Cache the full product data keyed by handle
            self._product_cache[handle] = product

            yield {
                "category_id": "all-products",
                "category_name": "All Products",
                "product_id": product_id,
                "product_url": f"{self.SITE_BASE}/products/{handle}",
                # Lightweight URL — real data comes from cache
                "category_url": f"{self.SITE_BASE}/products/{handle}",
                "product_name": title,
                "_handle": handle,
                "_currency": currency,
            }

    def fetch_seed(self, seed):
        """
        Override: skip redundant HTTP requests for product detail pages.
        If the product data is already cached, return a fake response instantly.
        """
        handle = seed.get("_handle", "")
        if handle and handle in self._product_cache:
            cached = self._product_cache[handle]
            fake_body = json.dumps({"product": cached})
            return SimpleResponse(
                status_code=200,
                url=seed.get("category_url", ""),
                text=fake_body,
                headers={"content-type": "application/json"},
            )
        # Fallback to normal fetch for non-cached seeds
        return super().fetch_seed(seed)

    def parse_list(self, html_text, seed, final_url):
        """
        Each seed already represents a single product (discovered in
        iter_category_seeds). Just pass it through to parse_product.
        """
        return [seed]

    # ------------------------------------------------------------------ #
    #  Product parsing — uses cached data, no extra HTTP                  #
    # ------------------------------------------------------------------ #
    def parse_product(self, html_text, seed, final_url):
        """Parse product JSON (from cache or fetch) → SPU / SKC / SKU."""
        data = json.loads(html_text)
        product = data.get("product")
        if not product:
            raise ValueError("No product data found")

        spu_id = str(product["id"])
        title = product.get("title", "")
        handle = product.get("handle", "")
        product_url = f"{self.SITE_BASE}/products/{handle}"
        currency = seed.get("_currency", "USD")
        description = self._strip_html(product.get("body_html", ""))
        brand = product.get("vendor", "")

        # ---- Images ----
        all_images = [
            img["src"] for img in product.get("images", []) if img.get("src")
        ]
        main_image = all_images[0] if all_images else ""

        # ---- Detect Color / Size option positions ----
        options = product.get("options", [])
        color_pos = None
        size_pos = None
        for opt in options:
            name_lower = opt.get("name", "").lower()
            pos = opt.get("position")
            if name_lower in ("color", "colour"):
                color_pos = pos
            elif name_lower in ("size", "sizes"):
                size_pos = pos

        has_color = color_pos is not None
        has_size = size_pos is not None

        # ---- Group variants by color ----
        color_groups = defaultdict(list)
        for variant in product.get("variants", []):
            color_name = (variant.get(f"option{color_pos}", "") or "Default") if has_color else "Default"
            color_groups[color_name].append(variant)

        # ---- SPU (one per product) ----
        first_variant = product.get("variants", [{}])[0]
        spu_price = money_to_cents(first_variant.get("price", "0"))
        spu_through = money_to_cents(first_variant.get("compare_at_price"))

        spu = [{
            "spu_id": spu_id,
            "spu_product_title": title,
            "spu_detail_page_url": product_url,
            "spu_main_image_url": main_image,
            "spu_pic_list": list(all_images) if all_images else [main_image],
            "spu_discounted_price": spu_price,
            "spu_currency_unit": currency,
            "spu_brand_info": brand,
            "spu_detail_description": description,
            "spu_through_price": spu_through,
        }]

        # ---- SKC (per color) + SKU (per size) ----
        skc_list = []
        sku_list = []

        for color_name, variants in color_groups.items():
            color_id = self._color_slug(color_name)
            skc_id = f"{spu_id}_{color_id}"

            # Best image for this color
            skc_image = ""
            for v in variants:
                fi = v.get("featured_image")
                if fi and fi.get("src"):
                    skc_image = fi["src"]
                    break
            if not skc_image:
                skc_image = main_image

            skc_pics = [skc_image] + [img for img in all_images if img != skc_image]
            skc_price = money_to_cents(variants[0].get("price", "0"))
            skc_through = money_to_cents(variants[0].get("compare_at_price"))

            skc_list.append({
                "spu_id": spu_id,
                "skc_id": skc_id,
                "skc_color": color_name,
                "skc_product_title": title,
                "skc_detail_page_url": f"{product_url}?variant={variants[0]['id']}",
                "skc_main_image_url": skc_image,
                "skc_pic_list": skc_pics,
                "skc_discounted_price": skc_price,
                "skc_currency_unit": currency,
                "skc_through_price": skc_through,
            })

            for variant in variants:
                size = (variant.get(f"option{size_pos}", "") or "no size") if has_size else "no size"
                sku_id = f"{skc_id}_{size}"

                sku_image = ""
                fi = variant.get("featured_image")
                if fi and fi.get("src"):
                    sku_image = fi["src"]
                if not sku_image:
                    sku_image = skc_image

                sku_price = money_to_cents(variant.get("price", "0"))
                sku_through = money_to_cents(variant.get("compare_at_price"))
                available = variant.get("available", False)

                sku_list.append({
                    "spu_id": spu_id,
                    "skc_id": skc_id,
                    "sku_id": sku_id,
                    "sku_size": size,
                    "sku_image_url": sku_image,
                    "sku_discounted_price": sku_price,
                    "sku_currency_unit": currency,
                    "sku_through_price": sku_through,
                    "sku_stock_status": "in_stock" if available else "out_of_stock",
                })

        return CrawlResult(spu=spu, skc=skc_list, sku=sku_list)

    @staticmethod
    def price_to_cents(value):
        return money_to_cents(value)
