import html
import json
import re
import time
from collections import OrderedDict
from urllib.parse import urljoin, urlparse
from xml.etree import ElementTree

from bs4 import BeautifulSoup

from framework import BaseSpider, CrawlResult
from framework.models import money_to_cents


class CandidateSpider(BaseSpider):
    platform = "zemurea_us"
    impersonate = "safari184"

    default_headers = {
        **BaseSpider.default_headers,
        "accept-language": "en-US,en;q=0.9",
        "user-agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_6) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Safari/605.1.15",
        "referer": "https://zemurea.com/",
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._detail_fetch_count = 0
        self._parsed_product_count = 0

    def iter_category_seeds(self, input_seeds):
        print(f"[Zemurea] 分类入口数量：{len(input_seeds)}", flush=True)
        return input_seeds

    def fetch_seed(self, seed):
        # 商品详情页比 sitemap 更容易触发限流，这里控制请求节奏。
        if seed.get("product_url"):
            self._detail_fetch_count += 1
            print(
                f"[Zemurea] 正在抓取第 {self._detail_fetch_count} 个商品："
                f"{self._handle_from_url(seed.get('product_url', ''))}",
                flush=True,
            )
            time.sleep(0.8)
        else:
            print(f"[Zemurea] 正在抓取列表入口：{seed.get('category_url') or seed.get('list_url')}", flush=True)
        response = super().fetch_seed(seed)
        if response.status_code == 429:
            print("[Zemurea] 遇到 429 限流，等待 2 秒后重试", flush=True)
            time.sleep(2)
            response = super().fetch_seed(seed)
        return response

    def parse_list(self, html_text, seed, final_url):
        product_seeds = []

        # Zemurea 会在公开的 Shopify 产品 sitemap 中暴露商品详情页 URL。
        if "<urlset" in html_text:
            product_seeds.extend(self._parse_sitemap_products(html_text, seed))

        # 保留 HTML 解析兜底，后续如果入口换成分类页也能发现商品链接。
        if not product_seeds:
            product_seeds.extend(self._parse_html_product_links(html_text, seed, final_url))

        deduped = list(self._dedupe_by_url(product_seeds))
        print(f"[Zemurea] 列表解析完成，发现商品数量：{len(deduped)}", flush=True)
        return deduped

    def parse_product(self, html_text, seed, final_url):
        # xcotton_pp_variants 是详情页里的 Shopify 商品与变体数据块。
        product = self._extract_shopify_product(html_text)
        if not product:
            raise ValueError("Zemurea product data block not found")

        product_url = self._canonical_url(html_text) or final_url or seed.get("product_url", "")
        product_url = self._absolute_url(product_url)
        spu_id = str(product.get("id") or seed.get("product_id") or self._handle_from_url(product_url))
        title = product.get("title") or seed.get("product_name") or ""
        images = self._product_images(product)
        main_image = images[0] if images else self._absolute_url(product.get("featured_image", ""))
        if not main_image:
            raise ValueError("product image not found")

        variants = product.get("variants") or []
        price = self._price_from_product(product, variants)
        through_price = self._through_price_from_product(product, variants)
        currency = self._currency_from_html(html_text)
        description = self._clean_description(product.get("description") or product.get("content") or "")

        # SPU 是商品主层级，记录标题、标准 URL、品牌、图片和价格。
        spu = [
            {
                "spu_id": spu_id,
                "spu_product_title": title,
                "spu_detail_page_url": product_url,
                "spu_main_image_url": main_image,
                "spu_pic_list": images or [main_image],
                "spu_discounted_price": price,
                "spu_currency_unit": currency,
                "spu_brand_info": product.get("vendor", "Zemurea") or "Zemurea",
                "spu_detail_description": description,
                "spu_through_price": through_price,
                "spu_category": seed.get("category_name", "") or product.get("type", ""),
            }
        ]

        skc = []
        sku = []
        color_index, size_index = self._option_indexes(product)
        grouped_variants = self._group_variants_by_color(variants, color_index)
        if not grouped_variants:
            grouped_variants = OrderedDict([("Default", [])])

        # SKC 按颜色分组，SKU 对应具体的 Shopify 变体/尺码。
        for color, color_variants in grouped_variants.items():
            skc_id = f"{spu_id}_{self._slugify(color)}"
            color_images = self._images_for_variants(color_variants) or images or [main_image]
            color_price = self._min_variant_price(color_variants) or price
            color_through_price = self._min_variant_compare_price(color_variants) or through_price
            variant_id = color_variants[0].get("id") if color_variants else ""
            skc_url = f"{product_url}?variant={variant_id}" if variant_id else product_url
            skc.append(
                {
                    "spu_id": spu_id,
                    "skc_id": skc_id,
                    "skc_color": color,
                    "skc_product_title": title,
                    "skc_detail_page_url": skc_url,
                    "skc_main_image_url": color_images[0],
                    "skc_pic_list": color_images,
                    "skc_discounted_price": color_price,
                    "skc_currency_unit": currency,
                    "skc_through_price": color_through_price,
                    "skc_stock_status": self._stock_status(color_variants),
                }
            )

            if color_variants:
                for variant in color_variants:
                    size = self._variant_option(variant, size_index) or "no size"
                    sku_image = self._variant_image(variant) or color_images[0]
                    sku.append(
                        {
                            "spu_id": spu_id,
                            "skc_id": skc_id,
                            "sku_id": str(variant.get("id") or f"{skc_id}_{self._slugify(size)}"),
                            "sku_size": size,
                            "sku_image_url": sku_image,
                            "sku_discounted_price": int(variant.get("price") or color_price),
                            "sku_currency_unit": currency,
                            "sku_through_price": self._nullable_int(variant.get("compare_at_price")),
                            "sku_stock_status": "in_stock" if variant.get("available") else "out_of_stock",
                            "sku_product_title": title,
                        }
                    )
            else:
                sku.append(
                    {
                        "spu_id": spu_id,
                        "skc_id": skc_id,
                        "sku_id": f"{skc_id}_no_size",
                        "sku_size": "no size",
                        "sku_image_url": color_images[0],
                        "sku_discounted_price": color_price,
                        "sku_currency_unit": currency,
                        "sku_through_price": color_through_price,
                        "sku_stock_status": "",
                        "sku_product_title": title,
                    }
                )

        self._parsed_product_count += 1
        print(
            f"[Zemurea] 已解析第 {self._parsed_product_count} 个商品："
            f"{spu_id} -> {len(skc)} 个 SKC，{len(sku)} 个 SKU",
            flush=True,
        )
        return CrawlResult(spu=spu, skc=skc, sku=sku)

    @staticmethod
    def price_to_cents(value):
        return money_to_cents(value)

    def _parse_sitemap_products(self, xml_text, seed):
        root = ElementTree.fromstring(xml_text)
        ns = {
            "sm": "http://www.sitemaps.org/schemas/sitemap/0.9",
            "image": "http://www.google.com/schemas/sitemap-image/1.1",
        }
        product_seeds = []
        for item in root.findall("sm:url", ns):
            loc = item.findtext("sm:loc", default="", namespaces=ns)
            if "/products/" not in loc:
                continue
            image_title = item.findtext("image:image/image:title", default="", namespaces=ns)
            product_seeds.append(
                {
                    "product_id": self._handle_from_url(loc),
                    "product_url": loc,
                    "product_name": html.unescape(image_title),
                    "category_id": seed.get("category_id", ""),
                    "category_name": seed.get("category_name", ""),
                }
            )
        return product_seeds

    def _parse_html_product_links(self, html_text, seed, final_url):
        soup = BeautifulSoup(html_text, "lxml")
        product_seeds = []
        for link in soup.select('a[href*="/products/"]'):
            product_url = self._absolute_url(urljoin(final_url, link.get("href", "")))
            product_seeds.append(
                {
                    "product_id": self._handle_from_url(product_url),
                    "product_url": product_url,
                    "product_name": link.get_text(" ", strip=True),
                    "category_id": seed.get("category_id", ""),
                    "category_name": seed.get("category_name", ""),
                }
            )
        return product_seeds

    def _extract_shopify_product(self, html_text):
        match = re.search(
            r'<script[^>]+id=["\']xcotton_pp_variants["\'][^>]*>(.*?)</script>',
            html_text,
            re.S,
        )
        if match:
            return json.loads(match.group(1))
        for block in re.findall(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', html_text, re.S):
            try:
                data = json.loads(block)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict) and data.get("@type") in {"Product", "ProductGroup"}:
                return self._product_from_json_ld(data)
        return None

    def _product_from_json_ld(self, data):
        offers = data.get("offers") or {}
        if isinstance(offers, list):
            offers = offers[0] if offers else {}
        image = data.get("image") or ""
        images = image if isinstance(image, list) else ([image] if image else [])
        return {
            "id": data.get("productID") or data.get("sku") or data.get("@id", ""),
            "title": data.get("name", ""),
            "vendor": (data.get("brand") or {}).get("name") if isinstance(data.get("brand"), dict) else "",
            "description": data.get("description", ""),
            "featured_image": images[0] if images else "",
            "images": images,
            "price": self.price_to_cents(offers.get("price")),
            "variants": [],
        }

    def _product_images(self, product):
        images = []
        for image in product.get("images") or []:
            image_url = self._absolute_url(image)
            if image_url and image_url not in images:
                images.append(image_url)
        for media in product.get("media") or []:
            if media.get("media_type") != "image":
                continue
            image_url = self._absolute_url(media.get("src"))
            if image_url and image_url not in images:
                images.append(image_url)
        featured = self._absolute_url(product.get("featured_image"))
        if featured and featured not in images:
            images.insert(0, featured)
        return images

    def _images_for_variants(self, variants):
        images = []
        for variant in variants:
            image_url = self._variant_image(variant)
            if image_url and image_url not in images:
                images.append(image_url)
        return images

    def _variant_image(self, variant):
        featured = variant.get("featured_image") or {}
        image_url = featured.get("src")
        if not image_url:
            media = variant.get("featured_media") or {}
            preview = media.get("preview_image") or {}
            image_url = preview.get("src")
        return self._absolute_url(image_url)

    def _option_indexes(self, product):
        options = [str(option).lower() for option in product.get("options") or []]
        color_index = self._find_option_index(options, ("color", "colour"))
        size_index = self._find_option_index(options, ("size",))
        return color_index, size_index

    @staticmethod
    def _find_option_index(options, keywords):
        for index, option in enumerate(options):
            if any(keyword in option for keyword in keywords):
                return index
        return None

    def _group_variants_by_color(self, variants, color_index):
        grouped = OrderedDict()
        for variant in variants:
            color = self._variant_option(variant, color_index) or "Default"
            grouped.setdefault(color, []).append(variant)
        return grouped

    @staticmethod
    def _variant_option(variant, option_index):
        if option_index is None:
            return ""
        options = variant.get("options")
        if isinstance(options, list) and option_index < len(options):
            return str(options[option_index])
        value = variant.get(f"option{option_index + 1}")
        return str(value) if value not in ("", None) else ""

    def _price_from_product(self, product, variants):
        return (
            self._nullable_int(product.get("price_min"))
            or self._nullable_int(product.get("price"))
            or self._min_variant_price(variants)
        )

    def _through_price_from_product(self, product, variants):
        return (
            self._nullable_int(product.get("compare_at_price_min"))
            or self._nullable_int(product.get("compare_at_price"))
            or self._min_variant_compare_price(variants)
        )

    @staticmethod
    def _min_variant_price(variants):
        prices = [int(variant["price"]) for variant in variants if variant.get("price")]
        return min(prices) if prices else None

    @staticmethod
    def _min_variant_compare_price(variants):
        prices = [int(variant["compare_at_price"]) for variant in variants if variant.get("compare_at_price")]
        return min(prices) if prices else None

    @staticmethod
    def _nullable_int(value):
        if value in ("", None):
            return None
        return int(value)

    @staticmethod
    def _currency_from_html(html_text):
        match = re.search(r'"active"\s*:\s*"([A-Z]{3})"', html_text)
        if match:
            return match.group(1)
        match = re.search(r'<meta property=["\']og:price:currency["\'] content=["\']([A-Z]{3})["\']', html_text)
        return match.group(1) if match else "USD"

    @staticmethod
    def _canonical_url(html_text):
        match = re.search(r'<link rel=["\']canonical["\'] href=["\']([^"\']+)["\']', html_text)
        return match.group(1) if match else ""

    @staticmethod
    def _clean_description(description):
        return BeautifulSoup(description or "", "lxml").get_text(" ", strip=True)

    @staticmethod
    def _slugify(value):
        slug = re.sub(r"[^a-z0-9]+", "-", str(value).strip().lower()).strip("-")
        return slug or "default"

    @staticmethod
    def _handle_from_url(url):
        path = urlparse(url).path.rstrip("/")
        return path.rsplit("/", 1)[-1]

    @staticmethod
    def _absolute_url(url):
        if not url:
            return ""
        if url.startswith("//"):
            return "https:" + url
        return urljoin("https://zemurea.com/", url)

    @staticmethod
    def _dedupe_by_url(product_seeds):
        seen = set()
        for seed in product_seeds:
            url = seed.get("product_url")
            if not url or url in seen:
                continue
            seen.add(url)
            yield seed

    @staticmethod
    def _stock_status(variants):
        if not variants:
            return ""
        return "in_stock" if any(variant.get("available") for variant in variants) else "out_of_stock"
