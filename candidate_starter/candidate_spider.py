import json
import re
from urllib.parse import urlencode, urlparse, parse_qs, urlunparse

from bs4 import BeautifulSoup

from framework import BaseSpider, CrawlResult, SpuRecord, SkcRecord, SkuRecord
from framework.models import money_to_cents


class CandidateSpider(BaseSpider):
    platform = "evaless_us"

    default_headers = {
        **BaseSpider.default_headers,
        "referer": "https://evaless.com/",
    }

    MAX_LIST_PAGES = 3

    def iter_category_seeds(self, input_seeds):
        for seed in input_seeds:
            base_url = seed.get("category_url", "")
            parsed = urlparse(base_url)
            params = parse_qs(parsed.query)
            for page in range(1, self.MAX_LIST_PAGES + 1):
                params["page"] = [str(page)]
                new_query = urlencode(params, doseq=True)
                page_url = urlunparse((
                    parsed.scheme, parsed.netloc, parsed.path,
                    parsed.params, new_query, parsed.fragment,
                ))
                yield {
                    "category_id": seed.get("category_id", ""),
                    "category_name": seed.get("category_name", ""),
                    "category_url": page_url,
                }

    def parse_list(self, html_text, seed, final_url):
        soup = BeautifulSoup(html_text, "lxml")
        product_seeds = []
        seen = set()

        for a_tag in soup.find_all("a", href=True):
            href = a_tag["href"]
            if not href.startswith("/products/") and not href.startswith("https://evaless.com/products/"):
                continue

            full_url = href if href.startswith("http") else "https://evaless.com" + href
            clean_url = full_url.split("?")[0]

            if clean_url in seen:
                continue
            seen.add(clean_url)

            title = a_tag.get("title", "")
            if not title:
                parent_h = a_tag.find_parent(["h1", "h2", "h3", "h4"])
                if parent_h:
                    title = parent_h.get_text(strip=True)

            pid_match = re.search(r'[_-]p(\d+)(?:\?|$|-)', href)
            product_id = pid_match.group(1) if pid_match else ""

            product_seeds.append({
                "product_url": clean_url,
                "product_id": product_id,
                "product_name": title,
                "category_id": seed.get("category_id", ""),
                "category_name": seed.get("category_name", ""),
            })

        return product_seeds

    def parse_product(self, html_text, seed, final_url):
        product_url = final_url.split("?")[0]

        skulist_match = re.search(
            r"skulist_str\s*=\s*'([\s\S]*?)'\s*;",
            html_text,
        )
        if not skulist_match:
            raise ValueError("skulist_str not found in product page")

        skulist = json.loads(skulist_match.group(1))
        if not skulist:
            raise ValueError("Empty skulist_str")

        goods_id = str(skulist[0].get("goods_id", ""))
        if not goods_id:
            gid_match = re.search(r'ymcart_product_id\s*=\s*["\']?(\d+)', html_text)
            goods_id = gid_match.group(1) if gid_match else ""

        ld_json_match = re.search(
            r'<script\s+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
            html_text,
            re.S,
        )
        ld_json = None
        if ld_json_match:
            try:
                parsed = json.loads(ld_json_match.group(1))
                if isinstance(parsed, dict) and parsed.get("@type") == "Product":
                    ld_json = parsed
            except json.JSONDecodeError:
                pass

        if ld_json:
            title = ld_json.get("name", "")
            main_image = ld_json.get("image", "")
            description = ld_json.get("description", "")
            currency = ld_json["offers"].get("priceCurrency", "USD")
            price_val = ld_json["offers"].get("price", "0")
            discounted_price = money_to_cents(price_val)
        else:
            title_match = re.search(r'<h1[^>]*>(.*?)</h1>', html_text, re.S)
            title = title_match.group(1).strip() if title_match else ""
            main_image = ""
            description = ""
            currency = "USD"
            price_match = re.search(r'\$\s*([\d,]+\.?\d*)', html_text)
            discounted_price = money_to_cents(price_match.group(1)) if price_match else 0

        soup = BeautifulSoup(html_text, "lxml")
        all_images = []
        for img in soup.select("img[src*='cdn3.evaless.com']"):
            src = img.get("src") or img.get("data-src") or ""
            if not src:
                continue
            clean_src = re.sub(r"\?x-oss-process=.*", "", src)
            if clean_src.startswith("//"):
                clean_src = "https:" + clean_src
            if any(skip in clean_src.lower() for skip in ("logo", "icon", "/res/", "video_", "email")):
                continue
            if clean_src not in all_images:
                all_images.append(clean_src)

        if main_image and "?" in main_image:
            main_image = re.sub(r"\?x-oss-process=.*", "", main_image)

        colors = {}
        for item in skulist:
            sku_value = item.get("sku_value", "")
            color_match = re.search(r"Color:\s*([^<\n]+)", sku_value)
            color_name = color_match.group(1).strip() if color_match else "Default"

            size_match = re.search(r"Size:\s*([^<\n]+)", sku_value)
            size_name = size_match.group(1).strip() if size_match else "no size"

            price = money_to_cents(item.get("price", "0"))

            if color_name not in colors:
                colors[color_name] = {"items": [], "price": price}
            colors[color_name]["items"].append({
                "sku_id": str(item.get("id", "")),
                "size": size_name,
                "price": price,
                "stock": item.get("stock_nums", 0),
            })

        spu = SpuRecord(
            spu_id=goods_id,
            spu_product_title=title,
            spu_detail_page_url=product_url,
            spu_main_image_url=main_image or (all_images[0] if all_images else ""),
            spu_pic_list=all_images,
            spu_discounted_price=discounted_price if discounted_price else 0,
            spu_currency_unit=currency,
            spu_detail_description=description,
        )

        skc_records = []
        sku_records = []
        color_images = list(all_images)

        for color_name, color_data in colors.items():
            safe_color = color_name.lower().replace(" ", "_").replace("/", "_").replace("-", "_")
            skc_id = f"{goods_id}_{safe_color}"
            color_price = color_data["price"] if color_data["price"] else discounted_price

            skc = SkcRecord(
                spu_id=goods_id,
                skc_id=skc_id,
                skc_color=color_name,
                skc_product_title=title,
                skc_detail_page_url=product_url,
                skc_main_image_url=color_images[0] if color_images else (main_image or ""),
                skc_pic_list=color_images,
                skc_discounted_price=color_price,
                skc_currency_unit=currency,
            )
            skc_records.append(skc)

            for sku_item in color_data["items"]:
                sku = SkuRecord(
                    spu_id=goods_id,
                    skc_id=skc_id,
                    sku_id=sku_item["sku_id"],
                    sku_size=sku_item["size"],
                    sku_image_url=color_images[0] if color_images else (main_image or ""),
                    sku_discounted_price=sku_item["price"] if sku_item["price"] else color_price,
                    sku_currency_unit=currency,
                    sku_stock_status="in stock" if sku_item["stock"] > 0 else "out of stock",
                    sku_stock_count=str(sku_item["stock"]) if sku_item["stock"] else "",
                )
                sku_records.append(sku)

        if not skc_records:
            default_skc_id = f"{goods_id}_default"
            skc = SkcRecord(
                spu_id=goods_id,
                skc_id=default_skc_id,
                skc_color="Default",
                skc_product_title=title,
                skc_detail_page_url=product_url,
                skc_main_image_url=main_image or (color_images[0] if color_images else ""),
                skc_pic_list=color_images,
                skc_discounted_price=discounted_price if discounted_price else 0,
                skc_currency_unit=currency,
            )
            skc_records.append(skc)
            sku_records.append(SkuRecord(
                spu_id=goods_id,
                skc_id=default_skc_id,
                sku_id=f"{default_skc_id}_default",
                sku_size="no size",
                sku_image_url=main_image or "",
                sku_discounted_price=discounted_price if discounted_price else 0,
                sku_currency_unit=currency,
            ))

        return CrawlResult(spu=[spu], skc=skc_records, sku=sku_records)

    @staticmethod
    def price_to_cents(value):
        return money_to_cents(value)
