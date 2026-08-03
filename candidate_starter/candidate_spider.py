import json
import re
from urllib.parse import urlparse

from framework import BaseSpider, CrawlResult
from framework.http import SimpleResponse
from framework.models import money_to_cents


class CandidateSpider(BaseSpider):
    """Spider for yohers.com (Shopify) — whole-site product collection.

    Uses Shopify's public JSON APIs to discover products from collection
    pages and parse detail data into SPU / SKC / SKU records.
    """

    platform = "yohers_gb"
    base_url = "https://yohers.com"
    default_currency = "USD"       # fallback when API doesn't declare currency
    list_page_limit = 250          # Shopify max per page
    max_list_pages = 2             # at least 2 pages per collection

    default_headers = {
        **BaseSpider.default_headers,
        "referer": "https://yohers.com/",
    }

    # ------------------------------------------------------------------
    #  Category seeds
    # ------------------------------------------------------------------

    def iter_category_seeds(self, input_seeds):
        """Return category seeds — uses seeds.json directly.

        Override this if you need to auto-discover collections from the
        homepage navigation or /collections.json API.
        """
        return input_seeds

    # ------------------------------------------------------------------
    #  List-page parsing  (Shopify collections API)
    # ------------------------------------------------------------------

    def fetch_seed(self, seed):
        """Skip the HTML fetch — parse_list / parse_product use the
        Shopify JSON API directly and don't need the HTML body.  Keeping
        the fixture path for local demo / testing.
        """
        if seed.get("fixture"):
            return self.http.from_fixture(seed["fixture"], self.project_dir)
        url = seed.get("category_url") or seed.get("list_url") or seed.get("product_url")
        if not url:
            raise ValueError("seed must contain category_url, list_url, product_url, or fixture")
        return SimpleResponse(status_code=200, url=url, text="", headers={})

    def parse_list(self, html_text, seed, final_url):
        """Discover product seeds from a Shopify collection via JSON API.

        Handles pagination (max_list_pages) and returns product seeds
        with stable product_id, product_url, product_name, and the
        product_handle needed by parse_product.
        """
        handle = self._extract_handle(final_url) or self._extract_handle(
            seed.get("category_url") or seed.get("list_url", "")
        )
        if not handle:
            raise ValueError(
                f"Cannot extract collection handle from URL: {final_url}"
            )

        category_id = seed.get("category_id", handle)
        category_name = seed.get("category_name", handle)

        all_products = []
        for page in range(1, self.max_list_pages + 1):
            api_url = (
                f"{self.base_url}/collections/{handle}/products.json"
                f"?page={page}&limit={self.list_page_limit}"
            )
            resp = self.http.get(api_url, headers=self.default_headers)
            if resp.status_code != 200:
                break

            try:
                data = json.loads(resp.text)
            except json.JSONDecodeError:
                break

            products = data.get("products", [])
            if not products:
                break

            for product in products:
                all_products.append({
                    "product_id": str(product["id"]),
                    "product_url": f"{self.base_url}/products/{product['handle']}",
                    "product_name": product.get("title", ""),
                    "product_handle": product["handle"],
                    "category_id": category_id,
                    "category_name": category_name,
                })

            # Fewer than limit → last page reached
            if len(products) < self.list_page_limit:
                break

        return all_products

    # ------------------------------------------------------------------
    #  Product-detail parsing  (Shopify product API)
    # ------------------------------------------------------------------

    def parse_product(self, html_text, seed, final_url):
        """Parse a single product into SPU / SKC / SKU via Shopify JSON API.

        SKC = colour level (grouped by option1).
        SKU = size / variant level (one per variant).
        """
        handle = seed.get("product_handle") or self._extract_handle(
            seed.get("product_url", final_url)
        )
        if not handle:
            raise ValueError(
                f"Cannot extract product handle from seed: {seed}"
            )

        api_url = f"{self.base_url}/products/{handle}.json"
        resp = self.http.get(api_url, headers=self.default_headers)
        if resp.status_code != 200:
            raise RuntimeError(
                f"Product API returned {resp.status_code} for {handle}"
            )

        product = json.loads(resp.text).get("product", {})
        if not product:
            raise ValueError(f"Empty product data for {handle}")

        # -- currency detection (not hardcoded) --------------------------
        currency = self._detect_currency(product)

        spu_id = str(product["id"])
        title = product.get("title", "")
        product_url = f"{self.base_url}/products/{product['handle']}"

        # -- images ----------------------------------------------------
        images = product.get("images", [])
        all_image_urls = [img["src"] for img in images]
        main_image = all_image_urls[0] if all_image_urls else ""
        # image_id → src lookup (product detail API uses image_id)
        image_map = {img["id"]: img["src"] for img in images}

        # -- variants --------------------------------------------------
        variants = product.get("variants", [])
        if not variants:
            raise ValueError(f"No variants found for product {spu_id}")

        # -- detect option indices -------------------------------------
        options = product.get("options", [])
        color_opt_idx = 0                # default: option1 = colour
        size_opt_idx = 1 if len(options) > 1 else None  # default: option2 = size

        for i, opt in enumerate(options):
            name = opt.get("name", "").lower()
            if name in ("color", "colour", "color name", "colors", "couleur"):
                color_opt_idx = i
            elif name in ("size", "sizes", "shoe size", "taille", "größe"):
                size_opt_idx = i

        # -- group variants by colour ----------------------------------
        color_groups = {}
        for v in variants:
            color = v.get(f"option{color_opt_idx + 1}", "Default") or "Default"
            color_groups.setdefault(color, []).append(v)

        # -- SPU-level prices ------------------------------------------
        spu_price = self._min_variant_price(variants)
        spu_compare = self._min_compare_price(variants)

        spu = [{
            "spu_id": spu_id,
            "spu_product_title": title,
            "spu_detail_page_url": product_url,
            "spu_main_image_url": main_image,
            "spu_pic_list": all_image_urls,
            "spu_discounted_price": spu_price,
            "spu_currency_unit": currency,
            "spu_brand_info": product.get("vendor", ""),
            "spu_detail_description": product.get("body_html", ""),
            "spu_through_price": spu_compare,
        }]

        # -- build SKC + SKU -------------------------------------------
        skc_list = []
        sku_list = []

        for color, color_variants in color_groups.items():
            skc_id = f"{spu_id}_{self._slugify(color)}"
            cv_ids = set(v["id"] for v in color_variants)

            # --- SKC images (only variant-specific; no blanket sharing) ---
            skc_images = []
            skc_main = ""
            for img in images:
                vids = set(img.get("variant_ids", []))
                if vids and vids & cv_ids:
                    skc_images.append(img["src"])
                    if not skc_main:
                        skc_main = img["src"]
            # Fallback: if the store didn't tag any images to this colour,
            # use the SPU-level image set so the SKC is never empty.
            if not skc_images:
                skc_images = list(all_image_urls)
            if not skc_main:
                skc_main = skc_images[0] if skc_images else main_image

            skc_price = self._min_variant_price(color_variants) or spu_price
            skc_compare = self._min_compare_price(color_variants)

            skc_list.append({
                "spu_id": spu_id,
                "skc_id": skc_id,
                "skc_color": color,
                "skc_product_title": title,
                "skc_detail_page_url": (
                    f"{product_url}?variant={color_variants[0]['id']}"
                ),
                "skc_main_image_url": skc_main,
                "skc_pic_list": skc_images,
                "skc_discounted_price": skc_price,
                "skc_currency_unit": currency,
                "skc_through_price": skc_compare,
            })

            for v in color_variants:
                if size_opt_idx is not None:
                    size = v.get(f"option{size_opt_idx + 1}", "") or "no size"
                else:
                    size = "no size"
                size = size.strip() or "no size"

                price = money_to_cents(v.get("price")) or 0
                compare_price = money_to_cents(v.get("compare_at_price"))

                # SKU image: try image_id first, then featured_image, fall back to SKC main
                image_id = v.get("image_id")
                if image_id and image_id in image_map:
                    sku_image = image_map[image_id]
                elif v.get("featured_image"):
                    sku_image = v["featured_image"]["src"]
                else:
                    sku_image = skc_main

                # Stock status: prefer "available", fall back to
                # inventory_quantity when the field is missing.
                available = v.get("available")
                inventory_qty = v.get("inventory_quantity")
                if available is True:
                    stock_status = "in_stock"
                elif available is False:
                    stock_status = "out_of_stock"
                elif inventory_qty is not None:
                    stock_status = "in_stock" if inventory_qty > 0 else "out_of_stock"
                else:
                    stock_status = ""

                stock_count = ""
                if inventory_qty is not None and isinstance(inventory_qty, (int, float)):
                    stock_count = str(int(inventory_qty))

                sku_list.append({
                    "spu_id": spu_id,
                    "skc_id": skc_id,
                    "sku_id": f"{skc_id}_{self._slugify(size)}",
                    "sku_size": size,
                    "sku_image_url": sku_image,
                    "sku_discounted_price": price,
                    "sku_currency_unit": currency,
                    "sku_through_price": compare_price,
                    "sku_stock_status": stock_status,
                    "sku_stock_count": stock_count,
                })

        # -- edge case: no SKC / SKU created ---------------------------
        if not skc_list:
            skc_list.append({
                "spu_id": spu_id,
                "skc_id": f"{spu_id}_default",
                "skc_color": "Default",
                "skc_product_title": title,
                "skc_detail_page_url": product_url,
                "skc_main_image_url": main_image,
                "skc_pic_list": all_image_urls,
                "skc_discounted_price": spu_price,
                "skc_currency_unit": currency,
                "skc_through_price": None,
            })
            sku_list.append({
                "spu_id": spu_id,
                "skc_id": f"{spu_id}_default",
                "sku_id": f"{spu_id}_default_no_size",
                "sku_size": "no size",
                "sku_image_url": main_image,
                "sku_discounted_price": spu_price,
                "sku_currency_unit": currency,
                "sku_through_price": None,
                "sku_stock_status": "",
                "sku_stock_count": "",
            })

        return CrawlResult(spu=spu, skc=skc_list, sku=sku_list)

    # ------------------------------------------------------------------
    #  Helpers
    # ------------------------------------------------------------------

    def _detect_currency(self, product):
        """Detect currency from Shopify product JSON.

        Checks (in order):
          1. ``currency`` field at product level
          2. ``presentment_prices`` inside the first variant
          3. falls back to ``self.default_currency``
        """
        # 1) explicit product-level currency
        if product.get("currency"):
            return product["currency"]

        # 2) presentment_prices from the first variant
        variants = product.get("variants", [])
        if variants:
            pp_list = variants[0].get("presentment_prices")
            if pp_list and len(pp_list) > 0:
                p_info = pp_list[0].get("price") or {}
                cc = p_info.get("currency_code")
                if cc:
                    return cc

        # 3) fallback
        return self.default_currency

    @staticmethod
    def _extract_handle(url):
        """Extract collection / product handle from a Shopify URL."""
        if not url:
            return None
        parsed = urlparse(url)
        path = parsed.path.rstrip("/")
        if path.endswith(".json"):
            path = path[:-5]
        parts = [p for p in path.split("/") if p]
        if len(parts) >= 2 and parts[-2] in ("collections", "products"):
            return parts[-1]
        if parts:
            return parts[-1]
        return None

    @staticmethod
    def _min_variant_price(variants):
        prices = []
        for v in variants:
            p = money_to_cents(v.get("price"))
            if p is not None and p > 0:
                prices.append(p)
        return min(prices) if prices else 0

    @staticmethod
    def _min_compare_price(variants):
        prices = []
        for v in variants:
            cp = money_to_cents(v.get("compare_at_price"))
            if cp is not None and cp > 0:
                prices.append(cp)
        return min(prices) if prices else None

    @staticmethod
    def _slugify(value):
        return re.sub(r"[^a-zA-Z0-9]+", "_", str(value).lower()).strip("_")

    @staticmethod
    def price_to_cents(value):
        return money_to_cents(value)
