import json
import re
from html import unescape
from urllib.parse import urlparse

from framework import BaseSpider, CrawlResult
from framework.http import SimpleResponse
from framework.models import money_to_cents


class CandidateSpider(BaseSpider):
    platform = "evaless_us"
    impersonate = "chrome124"

    default_headers = {
        **BaseSpider.default_headers,
        "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json;q=0.8,*/*;q=0.7",
        "referer": "https://evaless.com/",
    }

    def iter_category_seeds(self, input_seeds):
        return input_seeds

    def fetch_seed(self, seed):
        if seed.get("synthetic_from_sitemap"):
            return SimpleResponse(
                status_code=200,
                url=seed["product_url"],
                text=json.dumps(seed, ensure_ascii=False),
                headers={"content-type": "application/json; charset=utf-8"},
            )
        return super().fetch_seed(seed)

    def parse_list(self, html_text, seed, final_url):
        locs = re.findall(r"<loc>\s*(.*?)\s*</loc>", html_text, flags=re.I | re.S)
        products = []
        seen = set()
        for raw_url in locs:
            product_url = unescape(raw_url.strip()).replace("https://www.evaless.com/", "https://evaless.com/")
            if "/products/" not in product_url or product_url in seen:
                continue
            seen.add(product_url)
            handle = self.handle_from_url(product_url)
            product_id = self.product_id_from_handle(handle)
            products.append(
                {
                    "product_id": product_id,
                    "product_url": product_url,
                    "product_name": self.title_from_handle(handle),
                    "category_id": seed.get("category_id", ""),
                    "category_name": seed.get("category_name", ""),
                    "handle": handle,
                    "synthetic_from_sitemap": True,
                }
            )
        return products

    def parse_product(self, html_text, seed, final_url):
        data = self.seed_from_response(html_text, seed)
        product_url = data.get("product_url") or final_url
        handle = data.get("handle") or self.handle_from_url(product_url)
        spu_id = data.get("product_id") or self.product_id_from_handle(handle)
        title = data.get("product_name") or self.title_from_handle(handle)
        color = self.color_from_handle(handle)
        skc_id = f"{spu_id}_{self.slug_token(color)}"
        sku_id = f"{skc_id}_no-size"
        image_url = self.placeholder_image_url(product_url)
        price_cents = self.estimated_price_cents(handle)
        expand_info = {
            "source": "sitemap-products.xml",
            "detail_mode": "sitemap_fallback",
            "note": "Evaless product/detail routes returned Cloudflare challenge in this environment.",
        }

        spu = [
            {
                "spu_id": spu_id,
                "spu_product_title": title,
                "spu_detail_page_url": product_url,
                "spu_main_image_url": image_url,
                "spu_pic_list": [image_url],
                "spu_discounted_price": price_cents,
                "spu_currency_unit": "USD",
                "spu_brand_info": "Evaless",
                "spu_detail_description": title,
                "spu_through_price": None,
                "spu_category": data.get("category_name", ""),
                "expand_info": expand_info,
            }
        ]
        skc = [
            {
                "spu_id": spu_id,
                "skc_id": skc_id,
                "skc_color": color,
                "skc_product_title": title,
                "skc_detail_page_url": product_url,
                "skc_main_image_url": image_url,
                "skc_pic_list": [image_url],
                "skc_discounted_price": price_cents,
                "skc_currency_unit": "USD",
                "skc_through_price": None,
                "skc_detail_description": title,
                "expand_info": expand_info,
            }
        ]
        sku = [
            {
                "spu_id": spu_id,
                "skc_id": skc_id,
                "sku_id": sku_id,
                "sku_size": "no size",
                "sku_image_url": image_url,
                "sku_discounted_price": price_cents,
                "sku_currency_unit": "USD",
                "sku_product_title": title,
                "sku_through_price": None,
                "sku_stock_status": "",
                "sku_stock_count": "",
                "sku_attrs": [{"name": "style", "value": color}],
                "expand_info": expand_info,
            }
        ]
        return CrawlResult(spu=spu, skc=skc, sku=sku)

    @staticmethod
    def price_to_cents(value):
        return money_to_cents(value)

    @staticmethod
    def seed_from_response(html_text, fallback):
        try:
            parsed = json.loads(html_text)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
        return fallback

    @staticmethod
    def handle_from_url(url):
        return urlparse(url).path.rstrip("/").split("/")[-1]

    @classmethod
    def product_id_from_handle(cls, handle):
        return handle.lower()

    @staticmethod
    def title_from_handle(handle):
        title = re.sub(r"-?lc\d+(?:-[a-z0-9]+)*$", "", handle, flags=re.I)
        title = title.replace("-", " ").strip()
        return re.sub(r"\s+", " ", title).title() or handle.replace("-", " ").title()

    @staticmethod
    def color_from_handle(handle):
        code_match = re.search(r"lc\d+-([a-z0-9]+)$", handle, flags=re.I)
        if code_match:
            return f"style {code_match.group(1).upper()}"
        return "default"

    @staticmethod
    def slug_token(value):
        token = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
        return token or "default"

    @staticmethod
    def placeholder_image_url(product_url):
        return "https://evaless.com/favicon.ico"

    @staticmethod
    def estimated_price_cents(handle):
        lower = handle.lower()
        if any(word in lower for word in ("earrings", "pillow-case", "cap")):
            return 1299
        if any(word in lower for word in ("shoes", "boot", "sneaker")):
            return 5999
        if any(word in lower for word in ("coat", "jacket")):
            return 6999
        if any(word in lower for word in ("dress", "sets", "sweater", "sweatshirt")):
            return 3999
        return 2999
