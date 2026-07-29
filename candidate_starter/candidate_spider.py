from framework import BaseSpider, CrawlResult
from framework.models import money_to_cents
import re
import json
from lxml import etree
from decimal import Decimal

def to_cents(price):
    price = Decimal(str(price))
    return int(price * 100)

class CandidateSpider(BaseSpider):
    platform = "demo_shop_gb"

    # Add site-specific headers here when needed.
    default_headers = {
        **BaseSpider.default_headers,
        "referer": "replace_with_site_homepage",
    }

    def iter_category_seeds(self, input_seeds):
        for page in range(1, 3):
            for seed in input_seeds:
                seed['params'] = {
                    'include[]': [
                        'product_ids',
                        'products',
                        'filters',
                        'sort_options',
                        'total_count',
                    ],
                    'page': str(page),
                    'per_page': '24',
                    'collectionId': seed.get('category_url').split('/')[-1],
                    'country': 'US',
                    'shop_id': 'i-am-gia-usa.myshopify.com',
                }
        return input_seeds

    def parse_list(self, html_text, seed, final_url):
        product_seeds = []
        json_data = json.loads(html_text)
        products = json_data.get('products', [])
        for attrs in products:
            product_seeds.append(
                {
                    "product_id": attrs.get("id", ""),
                    "product_url": "https://iamgia.com/products/" +attrs.get("handle", ""),
                    "product_name": attrs.get("title", ""),
                    "category_id": seed.get("category_id", ""),
                    "category_name": seed.get("category_name", ""),
                }
            )
        return (product_seeds, products)

    def parse_product(self, html_text, seed, final_url, product):
        html_elm = etree.HTML(html_text)
        spu = [
            {
                "spu_id": product["id"],
                "spu_product_title": product["title"],
                "spu_detail_page_url": seed.get("product_url", ""),
                "spu_main_image_url": product['featured_image']['src'],
                "spu_pic_list": [i['src'] for i in product['images']],
                "spu_discounted_price": to_cents(product['price']),
                "spu_currency_unit": html_elm.xpath('//meta[@property="product:price:currency"]/@content')[0],
                "spu_detail_description": html_elm.xpath('//meta[@name="twitter:description"]/@content')[0],
                "spu_brand_info": product['vendor'],
                "skc_through_price": to_cents(product.get('compare_at_price', None))
            }
        ]

        skc = []
        sku = []
        colors = product.get("variants", [])
        for color in colors:
            skc_id = f'{product["id"]}_{color["id"]}'
            images = product['images'] or product['featured_image']['src']
            skc.append(
                {
                    "spu_id": product["id"],
                    "skc_id": skc_id,
                    "skc_color": product["product_type"],
                    "skc_product_title": product["title"],
                    "skc_detail_page_url": f'{seed["product_url"]}?color={color["id"]}',
                    "skc_main_image_url": images[0]['src'],
                    "skc_pic_list": [i['src'] for i in product['images']],
                    "skc_through_price": to_cents(color.get('compare_at_price', None)),
                    "skc_discounted_price": to_cents(color['price']),
                    "skc_currency_unit": html_elm.xpath('//meta[@property="product:price:currency"]/@content')[0],
                }
            )
            size = color.get("option1") or ["no size"]
            sku.append(
                {
                    "spu_id": product["id"],
                    "skc_id": skc_id,
                    "sku_id": f"{skc_id}_{size}",
                    "sku_size": size,
                    "sku_image_url": images[0]['src'],
                    "sku_through_price": to_cents(color.get('compare_at_price', None)),
                    "sku_discounted_price": to_cents(color['price']),
                    "sku_currency_unit": html_elm.xpath('//meta[@property="product:price:currency"]/@content')[0],
                    "sku_stock_status": color.get("available", False),
                }
            )
        return CrawlResult(spu=spu, skc=skc, sku=sku)

    @staticmethod
    def price_to_cents(value):
        return money_to_cents(value)
