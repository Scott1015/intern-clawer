import re
import json
from urllib.parse import urljoin
from bs4 import BeautifulSoup
from framework import BaseSpider, CrawlResult
from framework.models import money_to_cents


class CandidateSpider(BaseSpider):
    platform = "theraggedpriest_uk"
    version = "1.0"

    default_headers = {
        **BaseSpider.default_headers,
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.5",
        "Referer": "https://theraggedpriest.com/"
    }

    def parse_list(self, html_text, seed, final_url):
        """从页面 JSON 中提取商品列表，返回商品种子列表"""
        soup = BeautifulSoup(html_text, "html.parser")
        products = []

        # 从页面中提取 ShopifyAnalytics.meta.products 数据
        scripts = soup.find_all("script")
        meta_data = None
        for script in scripts:
            if script.string and "window.ShopifyAnalytics.meta" in script.string:
                content = script.string
                start = content.find("meta = {")
                if start != -1:
                    bracket_count = 0
                    in_string = False
                    escape = False
                    for i, char in enumerate(content[start:], start=start):
                        if escape:
                            escape = False
                            continue
                        if char == '\\':
                            escape = True
                            continue
                        if char == '"' and not escape:
                            in_string = not in_string
                            continue
                        if not in_string:
                            if char == '{':
                                bracket_count += 1
                            elif char == '}':
                                bracket_count -= 1
                                if bracket_count == 0:
                                    json_str = content[start:start + (i - start) + 1]
                                    json_str = json_str.replace("meta = ", "", 1)
                                    try:
                                        meta_data = json.loads(json_str)
                                    except:
                                        pass
                                    break
                    break

        if meta_data and "products" in meta_data:
            for product in meta_data["products"]:
                product_id = str(product.get("id", ""))
                product_handle = product.get("handle", "")
                if product_handle:
                    product_url = f"https://theraggedpriest.com/products/{product_handle}"
                    product_name = product.get("title") or product.get("untranslatedTitle") or ""
                    products.append({
                        "product_id": product_id,
                        "product_url": product_url,
                        "product_name": product_name,
                        "category_id": seed.get("category_id", ""),
                        "category_name": seed.get("category_name", "")
                    })

        # 如果 JSON 提取失败，降级到 HTML 解析
        if not products:
            cards = soup.select("div.product-card")
            for card in cards:
                link_tag = card.find("a", href=True)
                if not link_tag:
                    continue
                href = link_tag.get("href")
                if not href or "/products/" not in href:
                    continue
                product_url = urljoin("https://theraggedpriest.com", href)
                product_url = product_url.split("?")[0]
                product_id = product_url.split("/products/")[-1]
                title_tag = card.find("h3", class_="product-card__title") or card.find("h3")
                product_name = title_tag.get_text(strip=True) if title_tag else ""
                products.append({
                    "product_id": product_id,
                    "product_url": product_url,
                    "product_name": product_name,
                    "category_id": seed.get("category_id", ""),
                    "category_name": seed.get("category_name", "")
                })

        return products

    def parse_product(self, html_text, seed, final_url):
        """
        通过 Shopify 的 .js API 获取商品数据（更稳定、更完整）
        """
        # 从 final_url 中提取商品 handle
        handle = final_url.split("/products/")[-1].split("?")[0]
        
        # 构建 API URL
        api_url = f"https://theraggedpriest.com/products/{handle}.js"
        
        # 使用框架的 fetch 方法请求 API
        response = self.fetch_seed({"product_url": api_url})
        
        if response.status_code != 200:
            raise RuntimeError(f"API 请求失败: {response.status_code}")
        
        try:
            product_data = json.loads(response.text)
        except json.JSONDecodeError as e:
            raise RuntimeError(f"API 响应解析失败: {e}")

        # 确保 product_data 有效
        if not product_data:
            raise RuntimeError("API 返回空数据")

        # ---------- 提取商品数据 ----------
        title = product_data.get("title", "")
        brand = product_data.get("vendor", "The Ragged Priest")
        description = product_data.get("description", "")
        currency = product_data.get("currency", "GBP")
        spu_id = str(product_data.get("id", seed.get("product_id", handle)))

        # 提取图片
        images = product_data.get("images", [])
        pic_list = []
        for img in images:
            if img:
                full_url = urljoin("https://theraggedpriest.com", img)
                if full_url not in pic_list:
                    pic_list.append(full_url)
        
        # 如果没有 images 字段，从变体中提取
        if not pic_list:
            variants = product_data.get("variants", [])
            for v in variants:
                img = v.get("image")
                if img:
                    full_url = urljoin("https://theraggedpriest.com", img)
                    if full_url not in pic_list:
                        pic_list.append(full_url)
        
        main_image = pic_list[0] if pic_list else ""

        # 提取价格（从变体中取最低价）
        variants = product_data.get("variants", [])
        prices = []
        for v in variants:
            if v.get("price") is not None:
                prices.append(float(v["price"]))
        price_value = min(prices) / 100.0 if prices else 0.0

        # 清理描述（去除 HTML 标签）
        if description:
            description = re.sub(r'<[^>]+>', '', description).strip()

        # ---------- 构建 SPU ----------
        spu = {
            "platform": self.platform,
            "version": self.version,
            "spu_id": spu_id,
            "spu_product_title": title,
            "spu_detail_page_url": final_url,
            "spu_main_image_url": main_image,
            "spu_pic_list": pic_list,
            "spu_discounted_price": money_to_cents(price_value),
            "spu_currency_unit": currency,
            "spu_brand_info": brand,
            "spu_detail_description": description,
            "spu_through_price": ""
        }

        # ---------- 构建 SKC 和 SKU ----------
        skc_list = []
        sku_list = []

        # 按颜色（option1）分组，处理 None 值
        color_map = {}
        for v in variants:
            # 关键修复：使用 or "" 将 None 转换为空字符串
            opt1 = v.get("option1") or ""
            opt2 = v.get("option2") or ""
            color = opt1.strip() if opt1 else "Default"
            size = opt2.strip() if opt2 else "no size"
            if color not in color_map:
                color_map[color] = []
            color_map[color].append({
                "variant_id": str(v.get("id", "")),
                "size": size,
                "price": float(v.get("price", 0)) / 100.0,
                "available": v.get("available", True),
                "sku_code": v.get("sku", ""),
                "image": v.get("image")
            })

        if not color_map:
            color_map["Default"] = [{
                "variant_id": "",
                "size": "no size",
                "price": price_value,
                "available": True,
                "sku_code": "",
                "image": None
            }]

        for color, items in color_map.items():
            skc_id = f"{spu_id}-{color.lower().replace(' ', '-')}"
            first = items[0]
            skc_main_img = first.get("image") or main_image
            if skc_main_img:
                skc_main_img = urljoin("https://theraggedpriest.com", skc_main_img)
            skc_pic_list = [skc_main_img] if skc_main_img else pic_list.copy()

            skc = {
                "platform": self.platform,
                "version": self.version,
                "spu_id": spu_id,
                "skc_id": skc_id,
                "skc_color": color,
                "skc_product_title": title,
                "skc_detail_page_url": final_url,
                "skc_main_image_url": skc_main_img or main_image,
                "skc_pic_list": skc_pic_list if skc_pic_list else [main_image] if main_image else [],
                "skc_discounted_price": money_to_cents(first["price"]),
                "skc_currency_unit": currency,
                "skc_through_price": ""
            }
            skc_list.append(skc)

            for item in items:
                sku_id = f"{skc_id}-{item['size'].lower().replace(' ', '-')}"
                sku_img = item.get("image") or skc_main_img
                if sku_img:
                    sku_img = urljoin("https://theraggedpriest.com", sku_img)
                sku = {
                    "platform": self.platform,
                    "version": self.version,
                    "spu_id": spu_id,
                    "skc_id": skc_id,
                    "sku_id": sku_id,
                    "sku_size": item["size"],
                    "sku_image_url": sku_img or main_image,
                    "sku_discounted_price": money_to_cents(item["price"]),
                    "sku_currency_unit": currency,
                    "sku_through_price": "",
                    "sku_stock_status": "in_stock" if item["available"] else "out_of_stock",
                    "sku_stock_count": None
                }
                sku_list.append(sku)

        return CrawlResult(spu=[spu], skc=skc_list, sku=sku_list)
