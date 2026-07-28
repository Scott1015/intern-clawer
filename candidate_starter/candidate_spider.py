from framework import BaseSpider, CrawlResult
from framework.models import money_to_cents
from framework.http import SimpleResponse
from bs4 import BeautifulSoup
from urllib.parse import urljoin
from DrissionPage import ChromiumPage, ChromiumOptions
import time
import re
import datetime
import os
import json
import random


class CandidateSpider(BaseSpider):
    platform = "evaless_com"
    default_headers = {
        **BaseSpider.default_headers,
    }

    def __init__(self, project_dir: str):
        super().__init__(project_dir)
        self._browser = None
        self._cache_file = os.path.join(project_dir, "_page_cache.json")
        self._page_cache = self._load_cache()
        self._page_count = 0
        self._challenge_count = 0
        self._current_stage = "初始化"
        self._start_time = time.time()

    def _load_cache(self):
        if os.path.exists(self._cache_file):
            try:
                with open(self._cache_file, "r", encoding="utf-8") as f:
                    return json.load(f)
            except (json.JSONDecodeError, IOError):
                pass
        return {}

    def _save_cache(self):
        serializable = {}
        for url, resp in self._page_cache.items():
            if isinstance(resp, dict):
                serializable[url] = resp
            else:
                serializable[url] = {
                    "status_code": resp.status_code,
                    "url": resp.url,
                    "text": resp.text,
                    "headers": dict(resp.headers),
                }
        try:
            with open(self._cache_file, "w", encoding="utf-8") as f:
                json.dump(serializable, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def _print_progress(self, url, status="成功", extra_info=""):
        self._page_count += 1
        elapsed = time.time() - self._start_time
        now_str = datetime.datetime.now().strftime("%H:%M:%S")
        if status == "成功":
            icon = "✓"
        elif "挑战" in status or "刷新" in status:
            icon = "⚡"
            self._challenge_count += 1
        elif "缓存" in status:
            icon = "○"
        else:
            icon = "✗"
        short_url = url if len(url) <= 80 else "..." + url[-77:]
        print(
            f"  {icon} [{self._page_count:3d}] "
            f"{now_str} "
            f"| {status:6s} "
            f"| {short_url}"
            f"{' | ' + extra_info if extra_info else ''}"
        )

    def _print_summary(self):
        self._save_cache()  # 冗余保存，确保最后同步
        elapsed = time.time() - self._start_time
        print("\n" + "=" * 60)
        print(f"  📊 爬取完成汇总")
        print(f"  ⏱  耗时: {elapsed:.1f} 秒")
        print(f"  📄 页面数: {self._page_count}")
        print(f"  ⚡ 挑战次数: {self._challenge_count}")
        print(f"  💾 缓存命中: {len(self._page_cache)} 个 URL")
        print("=" * 60)

    def _close_subscribe_popup(self, page):
        try:
            close_btn = page.ele(
                'x://div[@class="_ymcart_subscribe_popup subscribe_step_2"]'
                '/div[@class="subscribe_popup_con"]'
                '/span[@class="subscribe_popup_con_close"][1]',
                timeout=3,
            )
            if close_btn:
                close_btn.click()
                time.sleep(1)
                page.ele(".ymcart_subscribe_popup_box", timeout=5, show=False)
        except Exception:
            pass

    def _get_browser(self):
        if self._browser is None:
            co = ChromiumOptions()
            co.auto_port()
            co.set_argument("--no-sandbox")
            co.headless(False)
            co.set_argument("--disable-blink-features=AutomationControlled")
            co.set_argument("--disable-gpu")
            co.set_argument("--window-size=1920,1080")
            self._browser = ChromiumPage(co)
        return self._browser

    def fetch_seed(self, seed):
        if seed.get("fixture"):
            return self.http.from_fixture(seed["fixture"], self.project_dir)
        url = (
            seed.get("category_url")
            or seed.get("list_url")
            or seed.get("product_url")
        )
        if not url:
            raise ValueError("seed missing url")
        return self._fetch_with_drissionpage(url)

    # ================== 核心修改：每次成功抓取后立即保存缓存 ==================
    def _fetch_with_drissionpage(self, url):
        # 缓存命中
        if url in self._page_cache:
            self._print_progress(url, status="缓存")
            cache = self._page_cache[url]
            if isinstance(cache, dict):
                return SimpleResponse(
                    status_code=cache["status_code"],
                    url=cache["url"],
                    text=cache["text"],
                    headers=cache.get("headers", {}),
                )
            else:
                return cache

        max_retries = 3
        for attempt in range(max_retries):
            try:
                self._current_stage = f"加载 {url[:50]}..."
                page = self._get_browser()
                page.get(url)
                try:
                    page.ele("body", timeout=15)
                except Exception:
                    pass
                self._close_subscribe_popup(page)
                try:
                    page.ele("#body_box", timeout=30)
                except Exception:
                    page.ele("body", timeout=15)

                if "请稍候" in page.html or "challenge" in page.html.lower():
                    self._print_progress(url, status="挑战", extra_info="正在刷新...")
                    page.refresh()
                    time.sleep(5)
                    try:
                        page.ele("#body_box", timeout=30)
                    except Exception:
                        page.ele("body", timeout=15)
                    status_text = "挑战后成功"
                else:
                    status_text = "成功"

                html = page.html
                response = SimpleResponse(
                    status_code=200,
                    url=url,
                    text=html,
                    headers={},
                )
                # 写入内存缓存
                self._page_cache[url] = {
                    "status_code": 200,
                    "url": url,
                    "text": html,
                    "headers": {},
                }
                self._print_progress(url, status=status_text)

                # ★★★★★ 立即持久化，确保下次运行可复用 ★★★★★
                self._save_cache()

                return response

            except Exception as e:
                self._print_progress(url, status="重试", extra_info=f"第{attempt+1}次")
                time.sleep(random.uniform(2, 5))
                if "browser" in str(e).lower():
                    if self._browser:
                        try:
                            self._browser.close()
                        except Exception:
                            pass
                        self._browser = None
                continue

        error_msg = f"请求失败 {url} 重试 {max_retries} 次"
        self._print_progress(url, status="失败", extra_info=error_msg)
        return SimpleResponse(status_code=500, url=url, text="", headers={})

    def __del__(self):
        if self._browser:
            try:
                self._browser.close()
            except Exception:
                pass

    def _build_absolute_url(self, base_url, relative_url):
        if not relative_url:
            return ""
        if relative_url.startswith("http"):
            return relative_url
        return urljoin(base_url, relative_url)

    # ---------- 以下方法完全保持不变 ----------
    def iter_category_seeds(self, input_seeds):
        # 原始代码，无需改动
        print("\n" + "━" * 60)
        print("  🚀 开始爬取分类种子页面")
        print("━" * 60)
        seen_categories = set()
        for seed in input_seeds:
            url = seed.get("category_url")
            print(f"\n  📂 处理种子: {url}")
            if not url:
                continue
            normalized = url.rstrip("/")
            if normalized in seen_categories:
                continue
            seen_categories.add(normalized)
            if normalized in ["https://evaless.com", "https://evaless.com/"]:
                print("  🌐 正在获取首页...")
                resp = self.fetch_seed(seed)
                if resp.status_code != 200:
                    continue
                soup = BeautifulSoup(resp.text, "html.parser")
                nav_links = soup.select(".menu_wrapper_bottom .nav-category-new a")
                print(f"  🔗 发现 {len(nav_links)} 个分类链接")
                for a in nav_links:
                    href = a.get("href")
                    if href and ("/collections/" in href or href == "/daily-new.html"):
                        cat_name = a.text.strip()
                        cat_id = href.split("/")[-1].split("?")[0]
                        cat_seed = {
                            "category_id": cat_id,
                            "category_name": cat_name,
                            "category_url": self._build_absolute_url(resp.url, href),
                        }
                        print(f"     ➜ 分类: {cat_name}")
                        yield from self._generate_pagination_seeds(cat_seed)
            else:
                yield from self._generate_pagination_seeds(seed)
        self._print_summary()

    def _generate_pagination_seeds(self, seed):
        first_resp = self.fetch_seed(seed)
        if first_resp.status_code != 200:
            yield seed
            return
        soup = BeautifulSoup(first_resp.text, "html.parser")
        base_url = first_resp.url.rstrip("/")
        total_pages = None
        total_span = soup.select_one(
            ".common_pages .total, .pagination .total, .page-total, .page-count"
        )
        if total_span:
            text = total_span.text.strip()
            match = re.search(r"(\d+)\s*页", text)
            if not match:
                match = re.search(r"Page\s*\d+\s*of\s*(\d+)", text, re.I)
            if match:
                total_pages = int(match.group(1))
        if total_pages is None:
            all_page_nums = set()
            for a in soup.select(".common_pages a"):
                href = a.get("href")
                if href:
                    m = re.search(r"page=(\d+)", href)
                    if m:
                        all_page_nums.add(int(m.group(1)))
            if all_page_nums:
                total_pages = max(all_page_nums)
        if total_pages is None or total_pages <= 1:
            cat_name = seed.get("category_name", "未知分类")
            print(f"     📄 {cat_name}: 无法确定总页数，仅爬首页")
            yield seed
            return
        separator = "&" if "?" in base_url else "?"
        page_urls = set()
        for page_num in range(1, total_pages + 1):
            if page_num == 1:
                page_url = base_url
            else:
                page_url = f"{base_url}{separator}page={page_num}"
            page_urls.add(page_url)
        page_url_list = sorted(
            page_urls,
            key=lambda u: (
                int(re.search(r"page=(\d+)", u).group(1))
                if re.search(r"page=(\d+)", u)
                else 0
            ),
        )
        cat_name = seed.get("category_name", "未知分类")
        print(f"     📄 {cat_name}: 共 {len(page_url_list)} 个分页（总页数 {total_pages}）")
        for page_url in page_url_list:
            new_seed = seed.copy()
            new_seed["category_url"] = page_url
            yield new_seed

    def parse_list(self, html_text, seed, final_url):
        soup = BeautifulSoup(html_text, "html.parser")
        products = []
        cards = soup.select("li.foreach_product_2")
        for card in cards:
            link = card.select_one(".pro-pic a.pic")
            if not link:
                continue
            href = link.get("href")
            if not href:
                continue
            product_url = self._build_absolute_url(final_url, href)
            product_id = href.split("/")[-1].split("?")[0]
            name_elem = card.select_one(".pro_content .name")
            name = name_elem.text.strip() if name_elem else ""
            products.append(
                {
                    "product_id": product_id,
                    "product_url": product_url,
                    "product_name": name,
                    "category_id": seed.get("category_id", ""),
                    "category_name": seed.get("category_name", ""),
                }
            )
        return products

    def parse_product(self, html_text, seed, final_url):
        soup = BeautifulSoup(html_text, "html.parser")
        title_elem = soup.select_one("h1.product_detail_h1")
        title = title_elem.text.strip() if title_elem else ""
        main_img = soup.select_one(".bigimgbox img#middleimag")
        main_image = self._build_absolute_url(
            final_url, main_img.get("src") or main_img.get("data-src")
        ) if main_img else ""
        thumbnails = soup.select("#goodsimagelist li a.smallimage")
        pic_list = []
        for img in thumbnails:
            data_pic = img.get("data_pic")
            if data_pic:
                pic_list.append(self._build_absolute_url(final_url, data_pic))
        if not pic_list and main_image:
            pic_list = [main_image]
        price_elem = soup.select_one(".goods_price_info .goods_price")
        if not price_elem:
            price_elem = soup.select_one(".pricebox .goods_price")
        price_text = price_elem.text.strip().replace("$", "").strip() if price_elem else ""
        discounted_price = self.price_to_cents(price_text)
        through_elem = soup.select_one(".goods_market_price_info .goods_market_price")
        through_price = self.price_to_cents(
            through_elem.text.strip().replace("$", "").strip()
        ) if through_elem else None
        currency = "USD"
        brand_info = ""
        desc_elem = soup.select_one(
            "#product-description .card-collapsible_content .rte"
        )
        detail_description = desc_elem.text.strip() if desc_elem else ""
        stock_elem = soup.select_one("#goods_stock_num")
        stock_status = "in stock" if stock_elem and int(stock_elem.text) > 0 else "out of stock"
        spu_id = seed.get("product_id") or final_url.split("/")[-1].split("?")[0]
        spu_record = {
            "spu_id": spu_id,
            "spu_product_title": title,
            "spu_detail_page_url": final_url,
            "spu_main_image_url": main_image,
            "spu_pic_list": pic_list,
            "spu_discounted_price": discounted_price,
            "spu_currency_unit": currency,
            "spu_brand_info": brand_info,
            "spu_detail_description": detail_description,
            "spu_through_price": through_price,
            "spu_stock_status": stock_status,
            "spu_stock_count": "",
            "spu_category": seed.get("category_name", ""),
        }
        color_box = soup.select_one("dd.group_codeno_box")
        color_options = []
        if color_box:
            for a in color_box.select("a"):
                label = a.select_one("label")
                if label and label.get("color"):
                    color_name = label.get("color")
                    style = label.get("style", "")
                    match = re.search(r"url\((.*?)\)", style)
                    color_img = match.group(1) if match else main_image
                    color_options.append(
                        {"name": color_name, "img": color_img, "href": a.get("href")}
                    )
        size_box = soup.select_one(
            'dl.viewdl.picsize .sale_property_box[property_name="Size"]'
        )
        size_options = []
        if size_box:
            size_options = size_box.select("a.sale_property")

        def _normalize_text(text):
            if not text:
                return "default"
            return re.sub(r"[^a-zA-Z0-9_]", "_", text.strip().lower()).replace(" ", "_").strip("_")

        def _build_skc(color_val, color_img):
            safe_color = _normalize_text(color_val) if color_val else "default"
            skc_id = f"{spu_id}-{safe_color}"
            return {
                "spu_id": spu_id,
                "skc_id": skc_id,
                "skc_color": color_val or "Default",
                "skc_product_title": title,
                "skc_detail_page_url": final_url,
                "skc_main_image_url": self._build_absolute_url(final_url, color_img or main_image),
                "skc_pic_list": pic_list,
                "skc_discounted_price": discounted_price,
                "skc_currency_unit": currency,
                "skc_through_price": through_price,
                "skc_stock_status": stock_status,
                "skc_stock_count": "",
                "skc_detail_description": detail_description,
            }

        skc_dict = {}
        sku_dict = {}

        if color_options and size_options:
            for color in color_options:
                skc = _build_skc(color["name"], color["img"])
                skc_dict[skc["skc_id"]] = skc
                for size in size_options:
                    size_val = size.text.strip()
                    safe_size = _normalize_text(size_val) if size_val else "onesize"
                    sku_id = f"{skc['skc_id']}-{safe_size}"
                    if sku_id not in sku_dict:
                        sku_dict[sku_id] = {
                            "spu_id": spu_id,
                            "skc_id": skc["skc_id"],
                            "sku_id": sku_id,
                            "sku_size": size_val,
                            "sku_image_url": skc["skc_main_image_url"],
                            "sku_discounted_price": discounted_price,
                            "sku_currency_unit": currency,
                            "sku_through_price": through_price,
                            "sku_stock_status": stock_status,
                            "sku_stock_count": "",
                            "sku_attrs": [{"name": "Size", "value": size_val}],
                        }
        elif color_options and not size_options:
            for color in color_options:
                skc = _build_skc(color["name"], color["img"])
                skc_dict[skc["skc_id"]] = skc
                sku_id = f"{skc['skc_id']}-default"
                if sku_id not in sku_dict:
                    sku_dict[sku_id] = {
                        "spu_id": spu_id,
                        "skc_id": skc["skc_id"],
                        "sku_id": sku_id,
                        "sku_size": "One Size",
                        "sku_image_url": skc["skc_main_image_url"],
                        "sku_discounted_price": discounted_price,
                        "sku_currency_unit": currency,
                        "sku_through_price": through_price,
                        "sku_stock_status": stock_status,
                        "sku_stock_count": "",
                        "sku_attrs": [],
                    }
        elif size_options and not color_options:
            skc = _build_skc(None, main_image)
            skc_dict[skc["skc_id"]] = skc
            for size in size_options:
                size_val = size.text.strip()
                safe_size = _normalize_text(size_val) if size_val else "onesize"
                sku_id = f"{skc['skc_id']}-{safe_size}"
                if sku_id not in sku_dict:
                    sku_dict[sku_id] = {
                        "spu_id": spu_id,
                        "skc_id": skc["skc_id"],
                        "sku_id": sku_id,
                        "sku_size": size_val,
                        "sku_image_url": main_image,
                        "sku_discounted_price": discounted_price,
                        "sku_currency_unit": currency,
                        "sku_through_price": through_price,
                        "sku_stock_status": stock_status,
                        "sku_stock_count": "",
                        "sku_attrs": [{"name": "Size", "value": size_val}],
                    }
        else:
            skc = _build_skc(None, main_image)
            skc_dict[skc["skc_id"]] = skc
            sku_id = f"{skc['skc_id']}-default"
            if sku_id not in sku_dict:
                sku_dict[sku_id] = {
                    "spu_id": spu_id,
                    "skc_id": skc["skc_id"],
                    "sku_id": sku_id,
                    "sku_size": "One Size",
                    "sku_image_url": main_image,
                    "sku_discounted_price": discounted_price,
                    "sku_currency_unit": currency,
                    "sku_through_price": through_price,
                    "sku_stock_status": stock_status,
                    "sku_stock_count": "",
                    "sku_attrs": [],
                }

        return CrawlResult(
            spu=[spu_record],
            skc=list(skc_dict.values()),
            sku=list(sku_dict.values()),
        )

    @staticmethod
    def price_to_cents(value):
        return money_to_cents(value)