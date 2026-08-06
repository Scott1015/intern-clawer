"""
futario.com 整站商品采集爬虫
目标站点：https://futario.com/
平台：Shopify 独立站（女装 Futario）
采集策略：使用 Shopify Storefront JSON API 进行采集
  - 列表层：/products.json?limit=250&page=N  （自动分页）
  - 详情层：/products/{handle}.json          （含完整 variants）
"""

import json
import re
import time
import warnings

# 关闭 "InsecureRequestWarning" 提示（框架请求时 verify=False，会刷屏警告）
warnings.filterwarnings("ignore")
try:
    import urllib3
    urllib3.disable_warnings()
except Exception:
    pass

from framework import BaseSpider, CrawlResult
from framework.models import money_to_cents
from framework.http import SimpleResponse

from crawler_utils import concurrent_fetch


# ===================================================================
# 通用小工具函数（独立出来，逻辑更直白）
# ===================================================================
def clean_html(raw_html):
    """去掉 HTML 标签，返回纯文本描述"""
    if not raw_html:
        return ""
    text = re.sub(r"<[^>]+>", " ", raw_html)   # 去掉所有标签
    text = re.sub(r"\s+", " ", text)           # 多个空白合并成一个空格
    return text.strip()


def make_id_part(text):
    """
    把颜色名/尺码名转成稳定、安全的 ID 片段。
    例如 "Light Blue" -> "light_blue"
    """
    if not text:
        return ""
    lowered = text.lower()
    safe = re.sub(r"[^a-z0-9]+", "_", lowered)   # 非字母数字统一替换为下划线
    return safe.strip("_")


def to_cents(value):
    """把价格字符串/数字转成整数分。空值返回 None。"""
    if value is None:
        return None
    if value == "":
        return None
    return money_to_cents(str(value))


def get_float(value):
    """安全地把价格转成 float，转不了就返回 0.0"""
    if not value:
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


class CandidateSpider(BaseSpider):
    # 平台标识：品牌名_地区（货币为 USD）
    platform = "futario_us"

    BASE_URL = "https://futario.com"

    # 模拟浏览器请求头
    default_headers = {
        **BaseSpider.default_headers,
        "referer": "https://futario.com/",
    }

    # 网络请求失败时的最大重试次数
    max_retries = 3
    # 令牌桶速率（每秒请求数）与最大并发数
    req_per_sec = 10
    concurrency = 8

    def __init__(self, project_dir):
        super().__init__(project_dir)
        self._detail_cache = {}      # product_url -> json 文本（预取缓存）
        self._product_seeds = []     # parse_list 累积的全部商品 seed
        self._prefetched = False     # 是否已执行过并发预取

    # ---------------------------------------------------------------
    # 0. 请求调度：列表页同步抓取；详情页令牌桶 + 异步并发预取后走缓存
    # ---------------------------------------------------------------
    def fetch_seed(self, seed):
        """
        覆盖框架默认 fetch_seed：
          - 列表页（category_url）：同步带重试，仅 4 页无需并发。
          - 详情页（product_url）：首次调用触发【令牌桶 + asyncio 并发】
            一次性抓取全部详情并缓存，后续直接命中缓存返回。
        """
        # 列表页请求：保持同步
        if seed.get("category_url") and not seed.get("product_url"):
            return self._fetch_with_retry(seed)

        url = seed.get("product_url")

        # 详情阶段首次进入：并发预取全部商品详情
        if not self._prefetched:
            self._prefetch_details()
            self._prefetched = True

        # 命中预取缓存，直接返回（避免框架串行再发一次请求）
        if url in self._detail_cache:
            return SimpleResponse(
                status_code=200, url=url,
                text=self._detail_cache[url], headers={},
            )
        # 预取未命中（极少数失败），回退同步重试
        return self._fetch_with_retry(seed)

    def _fetch_with_retry(self, seed):
        """同步带重试请求，应对连接重置 / 远程断开 / 超时等偶发错误"""
        last_exc = None
        for attempt in range(1, self.max_retries + 1):
            try:
                resp = super().fetch_seed(seed)
                if resp.status_code == 200:
                    return resp
                last_exc = RuntimeError(f"status_code={resp.status_code}")
            except Exception as e:
                last_exc = e
            if attempt < self.max_retries:
                time.sleep(attempt * 1.5)
        raise last_exc

    def _prefetch_details(self):
        """使用令牌桶 + 异步并发一次性抓取全部商品详情，写入缓存"""
        # 按 product_url 去重
        seen, uniq = set(), []
        for s in self._product_seeds:
            u = s.get("product_url")
            if u and u not in seen:
                seen.add(u)
                uniq.append(s)
        if not uniq:
            return

        print(f"[预取] 令牌桶+异步并发抓取 {len(uniq)} 个商品详情"
              f"（速率 {self.req_per_sec}/s，并发 {self.concurrency}）...")
        self._detail_cache = concurrent_fetch(
            uniq,
            headers=self.default_headers,
            timeout=self.timeout,
            impersonate=self.impersonate,
            rate=self.req_per_sec,
            concurrency=self.concurrency,
            max_retries=self.max_retries,
        )
        print(f"[预取] 完成，成功缓存 {len(self._detail_cache)}/{len(uniq)} 条")

    # ---------------------------------------------------------------
    # 1. 动态发现所有列表页（Shopify 分页 API）
    # ---------------------------------------------------------------
    def iter_category_seeds(self, input_seeds):
        """
        覆盖默认行为，通过 Shopify /products.json API 动态生成分页种子。
        每页 250 个商品，遍历直到返回空列表为止。
        """
        page = 1
        while True:
            url = f"{self.BASE_URL}/products.json?limit=250&page={page}"
            try:
                resp = self.http.get(
                    url,
                    headers=self.default_headers,
                    timeout=self.timeout,
                    impersonate=self.impersonate,
                )
                data = json.loads(resp.text)
                products = data.get("products", [])
                if not products:
                    break

                print(f"[列表] 第 {page} 页发现 {len(products)} 个商品")
                yield {
                    "category_url": url,
                    "category_id": f"all_page_{page}",
                    "category_name": "All Products",
                }

                if len(products) < 250:
                    break

                page += 1
            except Exception as e:
                print(f"[警告] 获取第 {page} 页失败：{e}")
                break

    # ---------------------------------------------------------------
    # 2. 解析列表页（Shopify products JSON 响应）
    # ---------------------------------------------------------------
    def parse_list(self, html_text, seed, final_url):
        """
        解析 /products.json 响应，返回每个商品的详情 JSON URL 作为产品种子。
        """
        try:
            data = json.loads(html_text)
        except json.JSONDecodeError:
            return []

        product_seeds = []
        for product in data.get("products", []):
            handle = product.get("handle", "")
            if not handle:
                continue

            product_seeds.append({
                "product_id": str(product.get("id", "")),
                # 指向产品 JSON 接口，parse_product 直接解析 JSON
                "product_url": f"{self.BASE_URL}/products/{handle}.json",
                "product_name": product.get("title", ""),
                "category_id": seed.get("category_id", ""),
                "category_name": seed.get("category_name", ""),
            })

        # 累积全部商品 seed，供详情阶段并发预取使用
        self._product_seeds.extend(product_seeds)
        return product_seeds

    # ---------------------------------------------------------------
    # 3. 解析商品详情（Shopify product JSON → SPU / SKC / SKU）
    # ---------------------------------------------------------------
    def parse_product(self, html_text, seed, final_url):
        """
        解析 /products/{handle}.json，生成 SPU / SKC / SKU 三层数据。

        数据层级说明：
          SPU  = 一个商品（product）
          SKC  = 一种颜色/款式（按颜色 option 分组）
          SKU  = 一个可购买规格（一个 variant）
        """
        # 1) 把 JSON 文本解析成字典
        try:
            data = json.loads(html_text)
        except json.JSONDecodeError:
            raise ValueError(f"JSON 解析失败：{final_url}")

        product = data.get("product")
        if not product:
            raise ValueError(f"响应中无 product 字段：{final_url}")

        # 2) 取出商品的基本信息
        product_id = str(product["id"])
        product_title = product.get("title", "")
        product_handle = product.get("handle", "")
        brand_name = product.get("vendor", "Futario")
        description = clean_html(product.get("body_html"))
        detail_page_url = f"{self.BASE_URL}/products/{product_handle}"

        # 3) 整理图片
        image_url_list = []          # 所有图片 URL
        image_id_to_url = {}         # 图片 id -> 图片 URL（给 variant 找图用）
        for image in product.get("images", []):
            image_src = image.get("src")
            if not image_src:
                continue
            image_url_list.append(image_src)
            image_id = image.get("id")
            if image_id:
                image_id_to_url[image_id] = image_src

        main_image_url = ""
        if image_url_list:
            main_image_url = image_url_list[0]

        # 4) 判断哪个 option 是颜色、哪个是尺码
        color_position = None        # 颜色对应 option1 / option2 ...
        size_position = None
        option_list = product.get("options", [])
        color_words = ["color", "colour", "style", "print", "design"]
        size_words = ["size", "taille", "größe", "talla"]

        for option in option_list:
            option_name = option.get("name", "").lower()
            position = option.get("position", 0)
            for word in color_words:
                if word in option_name:
                    color_position = position
            for word in size_words:
                if word in option_name:
                    size_position = position

        # 兜底：没识别到颜色就用第一个 option，没识别到尺码就用第二个
        if color_position is None and len(option_list) >= 1:
            color_position = option_list[0]["position"]
        if size_position is None and len(option_list) >= 2:
            size_position = option_list[1]["position"]

        variant_list = product.get("variants", [])

        # 5) 生成 SPU（取所有 variant 里的最低价作为商品价）
        spu_record = self.build_spu(
            product_id, product_title, detail_page_url,
            main_image_url, image_url_list, brand_name,
            description, variant_list,
        )

        # 6) 按颜色把 variant 分组
        color_to_variants = {}       # 颜色名 -> 该颜色下的 variant 列表
        for variant in variant_list:
            color_name = self.read_option(variant, color_position, "Default")
            if color_name not in color_to_variants:
                color_to_variants[color_name] = []
            color_to_variants[color_name].append(variant)

        # 7) 遍历每个颜色，生成 SKC 和它下面的 SKU
        skc_records = []
        sku_records = []
        for color_name, variants_of_color in color_to_variants.items():
            skc_id, skc_images = self.build_skc(
                product_id, product_title, detail_page_url,
                color_name, variants_of_color, image_id_to_url,
                image_url_list, skc_records,
            )
            self.build_skus(
                product_id, skc_id, skc_images, size_position,
                variants_of_color, image_id_to_url, sku_records,
            )

        return CrawlResult(spu=[spu_record], skc=skc_records, sku=sku_records)

    # ------------------------------------------------------------------
    # 辅助：从 variant 中读取指定位置的 option 值（颜色或尺码）
    # ------------------------------------------------------------------
    def read_option(self, variant, position, default_value):
        if position is None:
            return default_value
        key = f"option{position}"
        value = variant.get(key)
        if not value:
            return default_value
        return value

    # ------------------------------------------------------------------
    # 辅助：构建 SPU 记录
    # ------------------------------------------------------------------
    def build_spu(self, product_id, title, detail_url, main_image,
                  image_list, brand, description, variant_list):
        # 收集所有售价，取最低价作为 SPU 展示价
        sale_prices = []
        compare_prices = []
        for variant in variant_list:
            sale_prices.append(get_float(variant.get("price")))
            compare_value = variant.get("compare_at_price")
            if compare_value:
                compare_prices.append(get_float(compare_value))

        lowest_price = 0.0
        if sale_prices:
            lowest_price = min(sale_prices)

        lowest_compare = None
        if compare_prices:
            lowest_compare = min(compare_prices)

        return {
            "spu_id": product_id,
            "spu_product_title": title,
            "spu_detail_page_url": detail_url,
            "spu_main_image_url": main_image,
            "spu_pic_list": image_list,
            "spu_discounted_price": to_cents(lowest_price),
            "spu_through_price": to_cents(lowest_compare),
            "spu_currency_unit": "USD",
            "spu_brand_info": brand,
            "spu_detail_description": description,
        }
    # ------------------------------------------------------------------
    # 辅助：构建 SKC 记录，返回 (skc_id, 该颜色的图片列表)
    # ------------------------------------------------------------------
    def build_skc(self, product_id, title, detail_url, color_name,
                  variants_of_color, image_id_to_url, all_images, skc_records):
        # 生成稳定颜色 ID
        color_id = make_id_part(color_name)
        if not color_id:
            color_id = "default"
        skc_id = f"{product_id}_{color_id}"

        # 收集该颜色关联的图片；没有就退回用全部图片
        color_images = []
        for variant in variants_of_color:
            image_id = variant.get("image_id")
            image_url = image_id_to_url.get(image_id)
            if image_url and image_url not in color_images:
                color_images.append(image_url)
        if not color_images:
            color_images = list(all_images)

        skc_main_image = ""
        if color_images:
            skc_main_image = color_images[0]

        # 用该颜色第一个 variant 的价格作为 SKC 价格
        first_variant = variants_of_color[0]
        skc_price = get_float(first_variant.get("price"))
        skc_compare = None
        if first_variant.get("compare_at_price"):
            skc_compare = get_float(first_variant.get("compare_at_price"))

        skc_records.append({
            "spu_id": product_id,
            "skc_id": skc_id,
            "skc_color": color_name,
            "skc_product_title": title,
            "skc_detail_page_url": detail_url,
            "skc_main_image_url": skc_main_image,
            "skc_pic_list": color_images,
            "skc_discounted_price": to_cents(skc_price),
            "skc_through_price": to_cents(skc_compare),
            "skc_currency_unit": "USD",
        })
        return skc_id, color_images

    # ------------------------------------------------------------------
    # 辅助：为一个颜色下的所有 variant 生成 SKU 记录
    # ------------------------------------------------------------------
    def build_skus(self, product_id, skc_id, skc_images, size_position,
                   variants_of_color, image_id_to_url, sku_records):
        skc_main_image = ""
        if skc_images:
            skc_main_image = skc_images[0]

        for variant in variants_of_color:
            # 尺码
            size_name = self.read_option(variant, size_position, "no size")
            size_id = make_id_part(size_name)
            if not size_id:
                size_id = "no_size"
            sku_id = f"{skc_id}_{size_id}"

            # SKU 图片：优先用 variant 自己的图，没有就用 SKC 主图
            sku_image = image_id_to_url.get(variant.get("image_id"))
            if not sku_image:
                sku_image = skc_main_image

            # 价格
            sku_price = get_float(variant.get("price"))
            sku_compare = None
            if variant.get("compare_at_price"):
                sku_compare = get_float(variant.get("compare_at_price"))

            # 库存状态
            if variant.get("available", True):
                stock_status = "in_stock"
            else:
                stock_status = "out_of_stock"

            sku_records.append({
                "spu_id": product_id,
                "skc_id": skc_id,
                "sku_id": sku_id,
                "sku_size": size_name,
                "sku_image_url": sku_image,
                "sku_discounted_price": to_cents(sku_price),
                "sku_through_price": to_cents(sku_compare),
                "sku_currency_unit": "USD",
                "sku_stock_status": stock_status,
            })
