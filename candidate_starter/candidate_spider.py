import json
import re
from html import unescape
from urllib.parse import urljoin

from framework import BaseSpider, CrawlResult
from framework.models import money_to_cents


SITE = "https://withjean.com"


def clean_html(value):
    if not value:
        return ""
    value = re.sub(r"<[^>]+>", " ", value)
    value = unescape(value)
    return re.sub(r"\s+", " ", value).strip()


def normalize_color(value):
    value = (value or "default").strip().lower()
    value = re.sub(r"[^a-z0-9]+", "-", value)
    return value.strip("-") or "default"


class CandidateSpider(BaseSpider):
    platform = "withjean_us"

    default_headers = {
        **BaseSpider.default_headers,
        "referer": SITE + "/",
    }

    def fetch_seed(self, seed):
        if seed.get("api_url"):
            return self.http.get(
                seed["api_url"],
                headers=self.default_headers,
                timeout=self.timeout,
                impersonate=self.impersonate,
            )
        return super().fetch_seed(seed)

    def parse_list(self, html_text, seed, final_url):
        product_seeds = []
        seen = set()

        page = 1
        while True:
            if page == 1:
                text = html_text
            else:
                url = f"{SITE}/products.json?limit=50&page={page}"
                response = self.http.get(
                    url,
                    headers=self.default_headers,
                    timeout=self.timeout,
                    impersonate=self.impersonate,
                )
                if response.status_code != 200:
                    break
                text = response.text

            data = json.loads(text)
            products = data.get("products") or []
            if not products:
                break

            for product in products:
                product_id = str(product.get("id") or "")
                handle = product.get("handle") or ""
                if not product_id or not handle or product_id in seen:
                    continue

                seen.add(product_id)
                product_seeds.append(
                    {
                        "product_id": product_id,
                        "product_name": product.get("title") or "",
                        "product_url": urljoin(SITE, f"/products/{handle}"),
                        "api_url": urljoin(SITE, f"/products/{handle}.json"),
                        "category_id": seed.get("category_id", ""),
                        "category_name": seed.get("category_name", ""),
                    }
                )

            page += 1

        return product_seeds

    def parse_product(self, html_text, seed, final_url):
        data = json.loads(html_text)
        product = data.get("product") or data

        product_id = str(product["id"])
        title = product.get("title") or seed.get("product_name") or ""
        handle = product.get("handle") or ""
        detail_url = urljoin(SITE, f"/products/{handle}") if handle else seed.get("product_url", final_url)

        variants = product.get("variants") or []
        images = product.get("images") or []
        image_by_id = {str(img.get("id")): img.get("src") for img in images if img.get("id")}

        pic_list = [img.get("src") for img in images if img.get("src")]
        if not pic_list:
            raise ValueError("product images not found")

        first_variant = variants[0] if variants else {}
        price = money_to_cents(first_variant.get("price"))
        through_price = money_to_cents(first_variant.get("compare_at_price"))
        if through_price == 0:
            through_price = None

        currency = first_variant.get("price_currency") or "USD"

        if "|" in title:
            color = title.split("|", 1)[1].strip()
        else:
            color = ""
            tags = product.get("tags") or ""
            if isinstance(tags, str):
                for tag in tags.split(","):
                    tag = tag.strip()
                    if tag.startswith("colour_"):
                        color = tag.replace("colour_", "").replace("-", " ").title()
                        break
            color = color or "default"

        color_id = normalize_color(color)
        skc_id = f"{product_id}_{color_id}"

        main_image = pic_list[0]
        spu = [
            {
                "spu_id": product_id,
                "spu_product_title": title,
                "spu_detail_page_url": detail_url,
                "spu_main_image_url": main_image,
                "spu_pic_list": pic_list,
                "spu_discounted_price": price,
                "spu_currency_unit": currency,
                "spu_brand_info": product.get("vendor") or "With Jéan",
                "spu_detail_description": clean_html(product.get("body_html")),
                "spu_through_price": through_price,
                "spu_category": product.get("product_type") or seed.get("category_name", ""),
            }
        ]

        skc = [
            {
                "spu_id": product_id,
                "skc_id": skc_id,
                "skc_color": color,
                "skc_product_title": title,
                "skc_detail_page_url": detail_url,
                "skc_main_image_url": main_image,
                "skc_pic_list": pic_list,
                "skc_discounted_price": price,
                "skc_currency_unit": currency,
                "skc_through_price": through_price,
                "skc_detail_description": clean_html(product.get("body_html")),
            }
        ]

        sku = []
        if not variants:
            sku.append(
                {
                    "spu_id": product_id,
                    "skc_id": skc_id,
                    "sku_id": f"{skc_id}_no-size",
                    "sku_size": "no size",
                    "sku_image_url": main_image,
                    "sku_discounted_price": price,
                    "sku_currency_unit": currency,
                    "sku_through_price": through_price,
                    "sku_stock_status": "",
                }
            )
        else:
            for variant in variants:
                variant_id = str(variant.get("id"))
                size = variant.get("option1") or variant.get("title") or "no size"
                if size == "Default Title":
                    size = "no size"

                sku_price = money_to_cents(variant.get("price"))
                sku_through_price = money_to_cents(variant.get("compare_at_price"))
                if sku_through_price == 0:
                    sku_through_price = None

                image_url = image_by_id.get(str(variant.get("image_id"))) or main_image
                available = variant.get("available")

                sku.append(
                    {
                        "spu_id": product_id,
                        "skc_id": skc_id,
                        "sku_id": variant_id,
                        "sku_size": size,
                        "sku_image_url": image_url,
                        "sku_discounted_price": sku_price,
                        "sku_currency_unit": variant.get("price_currency") or currency,
                        "sku_through_price": sku_through_price,
                        "sku_stock_status": "in_stock" if available else "out_of_stock",
                        "sku_product_title": title,
                    }
                )

        return CrawlResult(spu=spu, skc=skc, sku=sku)

    @staticmethod
    def price_to_cents(value):
        return money_to_cents(value)