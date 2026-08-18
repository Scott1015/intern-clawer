# -*- coding: utf-8 -*-
"""BaubleBar (https://www.baublebar.com) ????????? spider.

??????Shopify??????? Shopify ?? JSON ???robots.txt ???
"we use Shopify as our ecommerce platform"??

- ??/???GET /collections/{handle}/products.json?limit=250&page=N
- ???     GET /products/{handle}.json

?????? run.py ????
1. iter_category_seeds()  -> ?? seeds.json ??????
2. fetch_seed()           -> ?? seed ???? API??? seed ???? API
3. parse_list()           -> ???? JSON???????????????
                             ?????? seed?product_list?
4. parse_product()        -> ???? JSON??? SPU/SKC/SKU ????

SPU/SKC/SKU ???
- SKC = ??/???????? color ??????????????
  ?????????????????????????? "Default" SKC?
- SKU = ??/?????????????? size ???? sku_size ????
  ???????????????? "no size"?
- ???????????? USD?SPU ???????????????
  compare_at_price ?????
- ????? API ???? inventory_quantity??????? available?
  ??????????? ID ??? SKU ??????
"""

import html
import json
import re
import time
from urllib.parse import quote

from framework import BaseSpider, CrawlResult
from framework.models import money_to_cents

# ??/???????SKC ???
COLOR_OPTION_RE = re.compile(r"color|colour|finish|metal|tone|shade|style|shape|design", re.IGNORECASE)
# ??/???????SKU ???
SIZE_OPTION_RE = re.compile(r"size|width|length|diameter|height|circum|ring", re.IGNORECASE)
# Shopify ?????????
DEFAULT_OPTION_NAMES = {"title", "default title", "default"}


class CandidateSpider(BaseSpider):
    platform = "baublebar_us"
    base_url = "https://www.baublebar.com"
    list_page_size = 250          # Shopify ?? API ????
    list_max_pages = 200          # ????????????
    request_delay = 0.3           # ???????????????
    max_retries = 4               # 429/5xx ????????
    retry_backoff = 2.0           # ??????????2,4,8,16

    default_headers = {
        **BaseSpider.default_headers,
        "referer": "https://www.baublebar.com/",
    }

    def __init__(self, project_dir: str):
        super().__init__(project_dir)
        # ???????product_id -> ?? API ????? dict?
        # ??????????????? available / featured_image ???
        self._list_cache = {}

    # ------------------------------------------------------------------ #
    # ???
    # ------------------------------------------------------------------ #
    def fetch_seed(self, seed):
        if seed.get("fixture"):
            return super().fetch_seed(seed)
        if seed.get("category_url") or seed.get("list_url"):
            url = self._collection_api_url(seed, page=1)
        elif seed.get("product_url"):
            url = self._product_api_url(seed)
        else:
            raise ValueError("seed must contain category_url, list_url, product_url, or fixture")
        resp = None
        for attempt in range(self.max_retries + 1):
            resp = self.http.get(
                url,
                headers=self.default_headers,
                timeout=self.timeout,
                impersonate=self.impersonate,
            )
            if resp.status_code not in (429, 500, 502, 503, 504):
                break
            time.sleep(self.retry_backoff * (2 ** attempt))
        if self.request_delay:
            time.sleep(self.request_delay)
        return resp

    def _collection_api_url(self, seed, page):
        """?? seed -> ?? JSON API URL?"""
        url = seed.get("category_url") or seed.get("list_url") or ""
        m = re.search(r"/collections/([^/?#]+)", url)
        handle = m.group(1) if m else seed.get("category_id", "")
        if not handle:
            raise ValueError(f"cannot resolve collection handle from seed: {seed}")
        return f"{self.base_url}/collections/{handle}/products.json?limit={self.list_page_size}&page={page}"

    def _product_api_url(self, seed):
        """?? seed -> ?? JSON API URL?"""
        url = seed.get("product_url") or ""
        m = re.search(r"/products/([^/?#]+)", url)
        handle = m.group(1) if m else ""
        if not handle:
            raise ValueError(f"cannot resolve product handle from seed: {seed}")
        return f"{self.base_url}/products/{handle}.json"

    # ------------------------------------------------------------------ #
    # ???
    # ------------------------------------------------------------------ #
    def iter_category_seeds(self, input_seeds):
        """????????? seeds.json ??????????????"""
        return input_seeds

    def parse_list(self, html_text, seed, final_url):
        """???? JSON????????????????????? seed ???"""
        products = self._parse_product_list(html_text)
        if not products:
            raise RuntimeError(f"list page returned no products for seed={seed}")

        product_seeds = []
        for product in products:
            product_seeds.append(self._make_product_seed(product, seed))
            self._cache_product(product)

        page = 2
        while len(products) >= self.list_page_size and page <= self.list_max_pages:
            if self.request_delay:
                time.sleep(self.request_delay)
            url = self._collection_api_url(seed, page=page)
            resp = self.http.get(
                url,
                headers=self.default_headers,
                timeout=self.timeout,
                impersonate=self.impersonate,
            )
            if resp.status_code != 200:
                raise RuntimeError(f"list page {page} status_code={resp.status_code} url={url}")
            products = self._parse_product_list(resp.text)
            if not products:
                break
            for product in products:
                product_seeds.append(self._make_product_seed(product, seed))
                self._cache_product(product)
            page += 1
        return product_seeds

    @staticmethod
    def _parse_product_list(text):
        data = json.loads(text)
        return data.get("products") or []

    def _cache_product(self, product):
        pid = product.get("id")
        if pid is not None:
            self._list_cache[str(pid)] = product

    def _make_product_seed(self, product, seed):
        handle = product.get("handle") or ""
        return {
            "product_id": str(product.get("id") or ""),
            "product_url": f"{self.base_url}/products/{handle}" if handle else "",
            "product_name": product.get("title") or "",
            "category_id": seed.get("category_id", ""),
            "category_name": seed.get("category_name", ""),
        }

    # ------------------------------------------------------------------ #
    # ???
    # ------------------------------------------------------------------ #
    def parse_product(self, html_text, seed, final_url):
        """???? JSON??? SPU/SKC/SKU?"""
        data = json.loads(html_text)
        if isinstance(data, dict) and "product" in data:
            product = data["product"]
        else:
            product = data
        return self._build_records(product, seed)

    def _build_records(self, product, seed):
        pid = str(product.get("id") or "")
        title = product.get("title") or ""
        handle = product.get("handle") or ""
        detail_url = f"{self.base_url}/products/{handle}" if handle else ""
        if not pid or not title or not detail_url:
            raise ValueError(f"missing basic product info: id={pid!r} title={title!r} handle={handle!r}")

        images = [img["src"] for img in (product.get("images") or []) if img.get("src")]
        main_image = images[0] if images else ""
        if not main_image:
            raise ValueError(f"product {pid} has no images")

        variants = product.get("variants") or []
        if not variants:
            raise ValueError(f"product {pid} has no variants")

        options = product.get("options") or []
        color_idx, size_idx = self._classify_options(options)

        # ??????? available / featured_image??? API ????????
        cached = self._list_cache.get(pid, {})
        cached_variants = {}
        for cv in cached.get("variants") or []:
            cached_variants[str(cv.get("id"))] = cv

        # ????
        parsed_variants = []
        for v in variants:
            vid = str(v.get("id") or "")
            price = money_to_cents(v.get("price"))
            if not isinstance(price, int) or price <= 0:
                raise ValueError(f"product {pid} variant {vid} has invalid price={v.get('price')!r}")
            through = money_to_cents(v.get("compare_at_price"))
            if isinstance(through, int) and through <= price:
                through = None
            cvar = cached_variants.get(vid, {})
            feat_img = (cvar.get("featured_image") or {}).get("src")
            available = cvar.get("available")
            currency = v.get("price_currency") or "USD"
            parsed_variants.append(
                {
                    "variant_id": vid,
                    "price": price,
                    "through_price": through,
                    "currency": currency,
                    "image_url": feat_img or "",
                    "available": available,
                    "color_value": self._option_value(v, color_idx) if color_idx is not None else None,
                    "size_value": self._option_value(v, size_idx) if size_idx is not None else "",
                    "other_values": [
                        self._option_value(v, i)
                        for i in range(len(options))
                        if i not in (color_idx, size_idx)
                        and (options[i].get("name") or "").strip().lower() not in DEFAULT_OPTION_NAMES
                    ],
                }
            )

        # ---- SPU ----
        min_price = min(p["price"] for p in parsed_variants)
        max_through = max(
            (p["through_price"] for p in parsed_variants if p["through_price"]),
            default=None,
        )
        spu = [
            {
                "spu_id": pid,
                "spu_product_title": title,
                "spu_detail_page_url": detail_url,
                "spu_main_image_url": main_image,
                "spu_pic_list": images,
                "spu_discounted_price": min_price,
                "spu_currency_unit": currency,
                "spu_brand_info": product.get("vendor") or "",
                "spu_detail_description": self._clean_description(product.get("body_html") or ""),
                "spu_through_price": max_through,
            }
        ]

        # ---- SKC????/???? ----
        groups = []          # (color_value, [parsed_variants])
        group_index = {}
        for pv in parsed_variants:
            key = pv["color_value"] if pv["color_value"] is not None else ""
            if key not in group_index:
                group_index[key] = len(groups)
                groups.append((key, []))
            groups[group_index[key]][1].append(pv)

        used_skc_ids = set()
        skc_list = []
        sku_list = []
        for color_value, group_variants in groups:
            if color_value:
                skc_color = color_value
                skc_detail_url = f"{detail_url}?color={quote(color_value)}"
            else:
                skc_color = "Default"
                skc_detail_url = detail_url

            base = f"{pid}_{self._slugify(color_value) if color_value else 'default'}"
            skc_id = base
            n = 1
            while skc_id in used_skc_ids:
                skc_id = f"{base}-{n}"
                n += 1
            used_skc_ids.add(skc_id)

            group_min = min(p["price"] for p in group_variants)
            group_through = max(
                (p["through_price"] for p in group_variants if p["through_price"]),
                default=None,
            )
            group_image = next(
                (p["image_url"] for p in group_variants if p["image_url"]),
                main_image,
            )
            skc_list.append(
                {
                    "spu_id": pid,
                    "skc_id": skc_id,
                    "skc_color": skc_color,
                    "skc_product_title": title,
                    "skc_detail_page_url": skc_detail_url,
                    "skc_main_image_url": group_image,
                    "skc_pic_list": images,
                    "skc_discounted_price": group_min,
                    "skc_currency_unit": currency,
                    "skc_through_price": group_through,
                }
            )

            # ---- SKU??????? SKU ----
            for pv in group_variants:
                size_parts = []
                if size_idx is not None and pv["size_value"]:
                    size_parts.append(pv["size_value"])
                size_parts.extend(v for v in pv["other_values"] if v)
                sku_size = " / ".join(size_parts) if size_parts else "no size"
                sku_list.append(
                    {
                        "spu_id": pid,
                        "skc_id": skc_id,
                        "sku_id": f"{skc_id}_{pv['variant_id']}",
                        "sku_size": sku_size,
                        "sku_image_url": pv["image_url"] or group_image,
                        "sku_discounted_price": pv["price"],
                        "sku_currency_unit": pv["currency"],
                        "sku_product_title": title,
                        "sku_through_price": pv["through_price"],
                        "sku_stock_status": self._stock_status(pv["available"]),
                        "sku_stock_count": "",
                    }
                )

        return CrawlResult(spu=spu, skc=skc_list, sku=sku_list)

    # ------------------------------------------------------------------ #
    # ????
    # ------------------------------------------------------------------ #
    def _classify_options(self, options):
        """????(SKC)/??(SKU)?????

        - color_idx??????????/?????????
          ????????????????????????????? None?
        - size_idx??????????/????????????? None?
        """
        color_idx = None
        size_idx = None
        meaningful = []
        for i, opt in enumerate(options or []):
            name = (opt.get("name") or "").strip()
            if not name or name.lower() in DEFAULT_OPTION_NAMES:
                continue
            meaningful.append(i)
            if color_idx is None and COLOR_OPTION_RE.search(name):
                color_idx = i
            if size_idx is None and SIZE_OPTION_RE.search(name):
                size_idx = i
        if color_idx is None:
            non_size = [i for i in meaningful if i != size_idx]
            if non_size:
                color_idx = non_size[0]
        return color_idx, size_idx

    @staticmethod
    def _option_value(variant, idx):
        if idx is None:
            return ""
        value = variant.get(f"option{idx + 1}")
        return str(value).strip() if value is not None else ""

    @staticmethod
    def _slugify(value):
        slug = re.sub(r"[^a-z0-9]+", "-", str(value).lower()).strip("-")
        return slug or "default"

    @staticmethod
    def _clean_description(body_html):
        if not body_html:
            return ""
        text = re.sub(r"<[^>]+>", " ", body_html)
        text = html.unescape(text)
        return re.sub(r"\s+", " ", text).strip()

    @staticmethod
    def _stock_status(available):
        if available is None:
            return ""
        return "in_stock" if available else "out_of_stock"
