"""
CandidateSpider for YOHERS (yohers.com).

Shopify-powered women's fashion site.  Data is extracted from two sources
on each product detail page:

1. JSON-LD (``application/ld+json``) — SPU-level fields (productID, name,
   description, brand, url, currency).
2. Inline JS product object — images array, options definition, and the
   full **variants** array whose ``price`` / ``compare_at_price`` are
   already in integer cents so we **must not** pass them through
   ``money_to_cents`` again.
"""

import json
import re
from urllib.parse import urljoin

import demjson3
from parsel import Selector

from framework import BaseSpider, CrawlResult
from framework.models import money_to_cents


class CandidateSpider(BaseSpider):
    """Spider for https://yohers.com/ (Shopify)."""

    platform = "yohers_us"

    # ------------------------------------------------------------------
    # Request defaults
    # ------------------------------------------------------------------
    default_headers = {
        **BaseSpider.default_headers,
        "referer": "https://yohers.com/",
    }

    # ==================================================================
    # 1. Category / entry-point seeds
    # ==================================================================
    def iter_category_seeds(self, input_seeds):
        """Return the category seeds configured in *seeds.json*."""
        return list(input_seeds)

    # ==================================================================
    # 2. List-page parsing (collection → product seeds)
    # ==================================================================
    def parse_list(self, html_text, seed, final_url):
        """
        Parse a Shopify collection page.

        1. Discover every ``/products/<slug>`` link.
        2. Follow pagination (up to **2** pages) via ``?page=N``.
        3. Return deduplicated product seed dicts.
        """
        max_pages = 2
        base_url = seed.get("category_url", final_url)
        all_products = []  # type: list[dict]
        seen = set()       # type: set[str]   # dedup by product_id

        for page in range(1, max_pages + 1):
            # --- fetch the page (first page = already-fetched html_text) ---
            if page == 1:
                text = html_text
                page_url = final_url
            else:
                page_url = f"{base_url}?page={page}"
                try:
                    resp = self.fetch_seed({"category_url": page_url})
                except Exception:
                    break
                if resp.status_code != 200:
                    break
                text = resp.text

            sel = Selector(text=text)

            # --- extract /products/<slug> links ---
            newly_found = 0
            for node in sel.css('a[href*="/products/"]'):
                href = (node.attrib.get("href") or "").strip()
                if not href or "/products/" not in href:
                    continue
                # Skip links that are actually collection links masquerading
                if "/collections/" in href:
                    continue

                # Stable ID from URL slug
                parsed = href.split("/products/")[-1]
                product_id = parsed.split("?")[0].split("#")[0].rstrip("/")
                if not product_id or product_id in seen:
                    continue
                seen.add(product_id)
                newly_found += 1

                # Absolute product URL (strip query / fragment for cleanliness)
                absolute_url = urljoin(page_url, href.split("?")[0].split("#")[0])

                # Best-effort product name from the link node
                name = (
                    node.attrib.get("title")
                    or node.attrib.get("aria-label")
                    or "".join(node.css("::text").getall()).strip()
                )

                all_products.append({
                    "product_id": product_id,
                    "product_url": absolute_url,
                    "product_name": name or product_id.replace("-", " ").title(),
                    "category_id": seed.get("category_id", ""),
                    "category_name": seed.get("category_name", ""),
                })

            # --- pagination guard: no new products → stop early ---
            if page == 1 and newly_found == 0:
                # First page returned nothing — don't bother with page 2
                break

        return all_products

    # ==================================================================
    # 3. Product-detail parsing  (SPU / SKC / SKU)
    # ==================================================================
    def parse_product(self, html_text, seed, final_url):
        """
        Parse one YOHERS product detail page.

        Returns a ``CrawlResult`` whose ``spu`` / ``skc`` / ``sku`` lists
        contain plain dicts (``normalize_result`` will add *platform* and
        *version* automatically).
        """
        # ---- 3a. JSON-LD (SPU metadata) -----------------------------------
        ld = self._extract_jsonld_product(html_text)
        if ld is None:
            raise ValueError("JSON-LD Product block not found")

        spu_id = str(ld.get("productID", ""))
        title = ld.get("name", "") or ""
        description = ld.get("description", "") or ""
        brand = ""
        brand_obj = ld.get("brand") or {}
        if isinstance(brand_obj, dict):
            brand = brand_obj.get("name", "") or ""
        product_url = ld.get("url") or final_url

        # Currency — pick from the first offer
        offers = ld.get("offers") or []
        currency = "USD"
        if offers and isinstance(offers[0], dict):
            currency = offers[0].get("priceCurrency", "USD") or "USD"

        # ---- 3b. Inline JS product data (variants, images, options) -------
        js = self._extract_shopify_js_data(html_text)

        # Images: prefer the JS *images* array (more complete) ------------
        images = []  # type: list[str]
        if js and js.get("images"):
            images = [self._abs(img) for img in js["images"] if self._abs(img)]
        if not images:
            # Fall back to JSON-LD single image
            ld_img = ld.get("image")
            if isinstance(ld_img, dict):
                ld_img = ld_img.get("url", "")
            elif isinstance(ld_img, str):
                pass  # already a string
            else:
                ld_img = ""
            if ld_img:
                images = [self._abs(ld_img)]

        spu_main = images[0] if images else ""

        # Variants ----------------------------------------------------------
        variants = js.get("variants", []) if js else []
        if not variants:
            raise ValueError("No variants found in inline JS data")

        # Prices are ALREADY integer cents in the Shopify JS payload.
        spu_price = variants[0].get("price", 0) or 0
        spu_through = variants[0].get("compare_at_price")

        # ---- 3c. Assemble SPU ---------------------------------------------
        spu = [{
            "spu_id": spu_id,
            "spu_product_title": title,
            "spu_detail_page_url": product_url,
            "spu_main_image_url": spu_main,
            "spu_pic_list": images,
            "spu_discounted_price": spu_price,
            "spu_currency_unit": currency,
            "spu_brand_info": brand,
            "spu_detail_description": description,
            "spu_through_price": spu_through,
        }]

        # ---- 3d. Assemble SKC (group by option1 / colour) -----------------
        color_groups = {}  # type: dict[str, list[dict]]
        for v in variants:
            color = (v.get("option1") or "Default").strip()
            color_groups.setdefault(color, []).append(v)

        skc_list = []  # type: list[dict]
        sku_list = []  # type: list[dict]

        for color, group in color_groups.items():
            skc_id = f"{spu_id}_{color}"

            # Collect unique images referenced by this colour's variants
            color_imgs = []  # type: list[str]
            for v in group:
                fi = v.get("featured_image") or {}
                src = self._abs(fi.get("src", ""))
                if src and src not in color_imgs:
                    color_imgs.append(src)

            if not color_imgs:
                color_imgs = images[:]

            skc_price = group[0].get("price", spu_price) or spu_price
            skc_through = group[0].get("compare_at_price")

            skc_list.append({
                "spu_id": spu_id,
                "skc_id": skc_id,
                "skc_color": color,
                "skc_product_title": title,
                "skc_detail_page_url": product_url,
                "skc_main_image_url": color_imgs[0] if color_imgs else "",
                "skc_pic_list": color_imgs,
                "skc_discounted_price": skc_price,
                "skc_currency_unit": currency,
                "skc_through_price": skc_through,
            })

            # ---- 3e. Assemble SKU (one per variant) -----------------------
            for v in group:
                size = v.get("option2") or "no size"
                size = size.strip() if isinstance(size, str) else "no size"
                sku_id = f"{skc_id}_{size}"

                fi = v.get("featured_image") or {}
                sku_img = self._abs(fi.get("src", ""))
                if not sku_img and color_imgs:
                    sku_img = color_imgs[0]

                # Stock status
                avail = v.get("available")
                if avail is True:
                    stock = "in_stock"
                elif avail is False:
                    stock = "out_of_stock"
                else:
                    stock = ""

                sku_list.append({
                    "spu_id": spu_id,
                    "skc_id": skc_id,
                    "sku_id": sku_id,
                    "sku_size": size,
                    "sku_image_url": sku_img,
                    "sku_discounted_price": v.get("price", skc_price) or skc_price,
                    "sku_currency_unit": currency,
                    "sku_through_price": v.get("compare_at_price"),
                    "sku_stock_status": stock,
                })

        return CrawlResult(spu=spu, skc=skc_list, sku=sku_list)

    # ==================================================================
    #  Helper: JSON-LD extraction
    # ==================================================================
    @staticmethod
    def _extract_jsonld_product(html_text):
        """Return the first ``@type: Product`` JSON-LD block, or *None*."""
        pattern = re.compile(
            r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>'
            r'(.*?)'
            r'</script>',
            re.S | re.I,
        )
        for raw in (m.group(1).strip() for m in pattern.finditer(html_text)):
            if not raw:
                continue
            # Try standard JSON first; if it fails try after cleaning \xa0
            for candidate in (raw, raw.replace("\xa0", " ")):
                try:
                    data = json.loads(candidate)
                except json.JSONDecodeError:
                    continue
                # Normalise to a list for uniform handling
                items = data if isinstance(data, list) else [data]
                for item in items:
                    if isinstance(item, dict) and item.get("@type") == "Product":
                        return item
        return None

    # ==================================================================
    #  Helper: Shopify inline JS extraction (via demjson3)
    # ==================================================================
    @staticmethod
    def _extract_shopify_js_data(html_text):
        """
        Find the ``<script>`` tag that contains the inline product data
        (``variants``, ``images``, ``options``) and return a dict with
        those keys parsed as Python objects.
        """
        script_pat = re.compile(r"<script[^>]*>(.*?)</script>", re.S)
        for content in (m.group(1) for m in script_pat.finditer(html_text)):
            if "variants" not in content:
                continue
            if "images" not in content:
                continue

            result = {}

            # -- scalar fields -------------------------------------------------
            for field in ("product", "title"):
                m = re.search(rf'{field}\s*:\s*"([^"]*)"', content)
                if m:
                    result[field] = m.group(1)

            # -- array fields (bracket-matched → JSON/demjson3 parse) ----------
            for field in ("images", "options", "variants"):
                arr = _bracket_extract(content, field)
                if arr is not None:
                    result[field] = arr

            if result.get("variants"):
                return result

        return None

    # ==================================================================
    #  Helper: URL normalisation
    # ==================================================================
    @staticmethod
    def _abs(url):
        """Turn a protocol-relative or absolute URL into an ``https:`` URL."""
        if not url:
            return ""
        url = url.strip()
        if url.startswith("//"):
            return "https:" + url
        if url.startswith(("http://", "https://")):
            return url
        return url

    # ==================================================================
    #  Utility
    # ==================================================================
    @staticmethod
    def price_to_cents(value):
        """Convert a float/string price into integer cents (framework helper)."""
        return money_to_cents(value)


# ======================================================================
#  Module-level helper
# ======================================================================
def _bracket_extract(text, key):
    """
    Extract ``key: [...]`` from a JS code fragment using simple
    bracket-depth matching, then parse with ``json.loads`` (or fall
    back to ``demjson3`` for JS-style literals).
    """
    pat = re.compile(rf"{key}\s*:\s*\[", re.S)
    m = pat.search(text)
    if not m:
        return None

    start = m.end() - 1  # position of the opening '['

    depth = 0
    for i in range(start, len(text)):
        ch = text[i]
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                raw = text[start:i + 1]
                # Try standard JSON first
                try:
                    return json.loads(raw)
                except json.JSONDecodeError:
                    pass
                # Fall back to demjson3 (handles unquoted keys, etc.)
                try:
                    return demjson3.decode(raw)
                except Exception:
                    return None

    return None
