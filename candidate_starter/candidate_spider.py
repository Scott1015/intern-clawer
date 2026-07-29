import json
import re
from typing import Dict, Any, List
from urllib.parse import urlparse

import requests
from framework.base_spider import BaseSpider


class CandidateSpider(BaseSpider):
    """Lavechic独立站采集爬虫"""
    
    BASE_URL = "https://www.lavechic.com"
    
    default_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "ja,en;q=0.9",
        "X-Requested-With": "XMLHttpRequest",
        "Referer": "https://www.lavechic.com/",
        "Origin": "https://www.lavechic.com",
    }
    
    def iter_category_seeds(self, seeds) -> List[Dict]:
        result = []
        for url in seeds:
            result.append({
                "list_url": url,
                "seed_type": "category",
                "meta": {}
            })
        return result
    
    def parse_list(self, html: str, seed, url: str, *args, **kwargs) -> List[Dict]:
        print(f"parse_list 被调用，URL: {url}")
        product_seeds = []
        page = 1
        while True:
            products_url = f"{self.BASE_URL}/products.json?page={page}&limit=250"
            print(f"正在请求: {products_url}")
            try:
                resp = self._fetch_with_retry(products_url)
                if resp.status_code != 200:
                    print(f"请求失败，状态码: {resp.status_code}")
                    break
                data = resp.json()
                products = data.get("products", [])
                print(f"本页获取到 {len(products)} 个商品")
                if not products:
                    break
                for product in products:
                    handle = product.get("handle")
                    if handle:
                        product_url = f"{self.BASE_URL}/ja/products/{handle}"
                        product_seeds.append({
                            "product_url": product_url,
                            "seed_type": "product_detail",
                            "meta": {
                                "product_id": product.get("id"),
                                "handle": handle,
                            }
                        })
                        print(f"添加商品: {product_url}")
                if len(products) < 250:
                    break
                page += 1
            except Exception as e:
                print(f"请求商品列表失败: {e}")
                break
        
        print(f"总共发现 {len(product_seeds)} 个商品")
        
        # ========== 创建 output 目录 ==========
        import os
        os.makedirs("output", exist_ok=True)
        
        # ========== 写入 product_list.jsonl ==========
        with open("output/product_list.jsonl", "w", encoding="utf-8") as f:
            for s in product_seeds:
                f.write(json.dumps(s, ensure_ascii=False) + "\n")
        print(f"已写入 product_list.jsonl，共 {len(product_seeds)} 条")
        
        # ========== 采集全部商品 ==========
        print(f"\n开始采集全部 {len(product_seeds)} 个商品...")
        
        spu_list = []
        skc_list = []
        sku_list = []
        
        for i, s in enumerate(product_seeds):
            if (i + 1) % 50 == 0:
                print(f"进度: {i+1}/{len(product_seeds)}")
            result = self._parse_product_single(s)
            if result:
                spu, skc, sku = result
                if spu:
                    spu_list.extend(spu)
                if skc:
                    skc_list.extend(skc)
                if sku:
                    sku_list.extend(sku)
        
        print(f"\n采集完成！共解析 {len(spu_list)} 个 SPU，{len(skc_list)} 个 SKC，{len(sku_list)} 个 SKU")
        
        # ========== 写入详情数据 ==========
        with open("output/spu.jsonl", "w", encoding="utf-8") as f:
            for item in spu_list:
                f.write(json.dumps(item, ensure_ascii=False) + "\n")
        print(f"已写入 spu.jsonl，共 {len(spu_list)} 条")
        
        with open("output/skc.jsonl", "w", encoding="utf-8") as f:
            for item in skc_list:
                f.write(json.dumps(item, ensure_ascii=False) + "\n")
        print(f"已写入 skc.jsonl，共 {len(skc_list)} 条")
        
        with open("output/sku.jsonl", "w", encoding="utf-8") as f:
            for item in sku_list:
                f.write(json.dumps(item, ensure_ascii=False) + "\n")
        print(f"已写入 sku.jsonl，共 {len(sku_list)} 条")
        
        print("\n✅ 采集完成！请检查 output 文件夹中的文件。")
        
        return product_seeds
    
    def _parse_product_single(self, seed: Dict):
        """解析单个商品详情，返回 ([spu], skc_list, sku_list)"""
        try:
            product_url = seed.get("product_url", "")
            handle = seed.get("meta", {}).get("handle")
            if not handle:
                match = re.search(r'/products/([^/?]+)', product_url)
                if match:
                    handle = match.group(1)
            
            if not handle:
                print(f"  无法获取 handle: {product_url}")
                return None
            
            json_url = f"{self.BASE_URL}/products/{handle}.json"
            resp = self._fetch_with_retry(json_url)
            if resp.status_code != 200:
                print(f"  请求失败: {json_url}, 状态码: {resp.status_code}")
                return None
            
            data = resp.json()
            product_data = data.get("product", {})
            if not product_data:
                print(f"  商品数据为空: {json_url}")
                return None
            
            return self._parse_product_json(seed, product_data)
            
        except Exception as e:
            print(f"  _parse_product_single 错误: {e}")
            return None
    
    def _parse_product_json(self, seed: Dict, product_data: Dict):
        """从JSON接口解析商品数据，返回 ([spu], skc_list, sku_list) 元组"""
        try:
            product_id = str(product_data.get("id", ""))
            title = product_data.get("title", "") or ""
            description = product_data.get("body_html", "") or ""
            
            images = product_data.get("images") or []
            image_urls = []
            for img in images:
                if isinstance(img, dict):
                    src = img.get("src", "") or ""
                    if src:
                        if src.startswith("//"):
                            src = "https:" + src
                        elif src.startswith("/"):
                            src = self.BASE_URL + src
                        image_urls.append(src)
            
            vendor = product_data.get("vendor", "") or ""
            
            # 获取价格（所有变体的最低价作为SPU价格）
            variants = product_data.get("variants") or []
            prices = []
            for v in variants:
                if isinstance(v, dict):
                    p = v.get("price", "0") or "0"
                    try:
                        prices.append(float(p))
                    except:
                        pass
            min_price = min(prices) if prices else 0
            discounted_price_cents = int(min_price * 100)
            
            spu = {
                "platform": "lavechic",
                "version": "1.0",
                "spu_id": f"lavechic_spu_{product_id}",
                "spu_product_title": title,
                "spu_detail_page_url": seed.get("product_url", ""),
                "spu_main_image_url": image_urls[0] if image_urls else "",
                "spu_pic_list": image_urls,
                "spu_through_price": None,
                "spu_discounted_price": discounted_price_cents,
                "spu_currency_unit": "USD",
                "spu_detail_description": description,
                "spu_brand_info": vendor,
                "spu_category": "",
            }
            
            skc_list = []
            sku_list = []
            skc_map = {}
            
            for variant in variants:
                if not isinstance(variant, dict):
                    continue
                    
                variant_id = str(variant.get("id", ""))
                sku_code = variant.get("sku", "") or ""
                price = variant.get("price", "0") or "0"
                try:
                    price_cents = int(float(price) * 100)
                except (ValueError, TypeError):
                    price_cents = 0
                
                compare_at_price = variant.get("compare_at_price")
                original_price_cents = None
                if compare_at_price:
                    try:
                        original_price_cents = int(float(compare_at_price) * 100)
                    except (ValueError, TypeError):
                        original_price_cents = None
                
                option1 = variant.get("option1", "") or ""
                option2 = variant.get("option2", "") or ""
                option3 = variant.get("option3", "") or ""
                
                # 尺码通常在 option2 或 option1
                size = option2 or option1 or "One Size"
                
                sku = {
                    "platform": "lavechic",
                    "version": "1.0",
                    "sku_id": f"lavechic_sku_{variant_id}",
                    "spu_id": f"lavechic_spu_{product_id}",
                    "skc_id": "",
                    "sku_size": size,
                    "sku_image_url": image_urls[0] if image_urls else "",
                    "sku_through_price": original_price_cents,
                    "sku_discounted_price": price_cents,
                    "sku_currency_unit": "USD",
                }
                
                options_key = f"{option1}|{option2}|{option3}"
                
                if options_key not in skc_map:
                    skc_id = f"lavechic_skc_{product_id}_{len(skc_list)}"
                    skc_image = ""
                    for img in images:
                        if isinstance(img, dict):
                            img_alt = img.get("alt", "") or ""
                            if option1 and option1 in img_alt:
                                idx = images.index(img)
                                skc_image = image_urls[idx] if idx < len(image_urls) else ""
                                break
                    
                    skc = {
                        "platform": "lavechic",
                        "version": "1.0",
                        "skc_id": skc_id,
                        "spu_id": f"lavechic_spu_{product_id}",
                        "skc_color": option1,
                        "skc_product_title": title,
                        "skc_detail_page_url": seed.get("product_url", ""),
                        "skc_main_image_url": skc_image or (image_urls[0] if image_urls else ""),
                        "skc_pic_list": [skc_image] if skc_image else image_urls[:1] if image_urls else [],
                        "skc_through_price": original_price_cents,
                        "skc_discounted_price": price_cents,
                        "skc_currency_unit": "USD",
                    }
                    skc_map[options_key] = skc_id
                    skc_list.append(skc)
                
                sku["skc_id"] = skc_map[options_key]
                sku_list.append(sku)
            
            return ([spu], skc_list, sku_list)
            
        except Exception as e:
            print(f"  _parse_product_json 错误: {e}")
            return ([], [], [])
    
    def _fetch_with_retry(self, url: str, max_retries: int = 3) -> requests.Response:
        for attempt in range(max_retries):
            try:
                resp = requests.get(url, headers=self.default_headers, timeout=30)
                if resp.status_code == 200:
                    return resp
                if resp.status_code == 429:
                    import time
                    time.sleep(2 ** attempt)
                    continue
            except Exception as e:
                print(f"  请求失败 (尝试 {attempt+1}/{max_retries}): {url}")
                if attempt < max_retries - 1:
                    import time
                    time.sleep(1)
                else:
                    raise
        return requests.Response()
    
    def _record_error(self, url: str, error_msg: str, stage: str):
        error_record = {
            "url": url,
            "error": error_msg,
            "stage": stage,
            "timestamp": __import__("time").time(),
        }
        self._errors.append(error_record)