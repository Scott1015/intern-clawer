import json
import re
from urllib.parse import urljoin

from framework import BaseSpider, CrawlResult
from framework.models import money_to_cents


def parse_attrs(tag_text):
    return dict(re.findall(r'([\w-]+)="([^"]*)"', tag_text))


class CandidateSpider(BaseSpider):
    platform = "demo_shop_gb"

    def parse_list(self, html_text, seed, final_url):
        product_seeds = []
        for match in re.finditer(
            r'<a\s+([^>]*class="product-card"[^>]*)>(.*?)</a>', html_text, re.S
        ):
            attrs = parse_attrs(match.group(1))

            raw_href = attrs.get("href", "")
            product_url = urljoin(final_url, raw_href)

            product_seeds.append(
                {
                    "product_id": attrs.get("data-product-id", ""),
                    "product_url": product_url,
                    "product_name": attrs.get(
                        "data-product-name",
                        re.sub(r"<.*?>", "", match.group(2)).strip(),
                    ),
                    "fixture": attrs.get("data-fixture", ""),
                    "category_id": seed.get("category_id", ""),
                    "category_name": seed.get("category_name", ""),
                }
            )
        return product_seeds

    def parse_product(self, html_text, seed, final_url):
        match = re.search(
            r'<script id="__PRODUCT_DATA__" type="application/json">(.*?)</script>',
            html_text,
            re.S,
        )
        if not match:
            raise ValueError("product data script not found")
        product = json.loads(match.group(1))


        price = money_to_cents(product["price"])
        original_price = money_to_cents(product.get("original_price"))


        colors = product.get("colors") or []

        main_images = colors[0]["images"] if colors else []
        spu_images = [urljoin(final_url, img) for img in main_images]
        spu = [
            {
                "id": str(product["id"]),              
                "title": product["title"],
                "description": product.get("description", ""),
                "images": json.dumps(spu_images),        
                "vendor": product.get("brand", ""),     
                "product_type": product.get("product_type", ""),
                "url": urljoin(final_url, product["url"]),
            }
        ]

        skc = []
        sku = []
        for color in colors:
            skc_id = f'{product["id"]}_{color["id"]}'

            color_images = color.get("images") or main_images
            skc_images = [urljoin(final_url, img) for img in color_images]
            skc_main_image = skc_images[0] if skc_images else ""

            skc.append(
                {
                    "id": skc_id,                        
                    "spu_id": str(product["id"]),
                    "color": color["name"],              
                    "image": skc_main_image,
                }
            )

            sizes = color.get("sizes") or ["no size"]
            for size in sizes:
                sku.append(
                    {
                        "id": f"{skc_id}_{size}",          
                        "skc_id": skc_id,
                        "spu_id": str(product["id"]),
                        "size": size,                      
                        "price": price,
                        "compare_at_price": original_price,
                        "available": True,               
                        "sku_code": "",                   
                    }
                )

        return CrawlResult(spu=spu, skc=skc, sku=sku)
