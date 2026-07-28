import atexit
import json
import os
import re
import time
from html import unescape
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from framework import BaseSpider, CrawlResult
from framework.http import SimpleResponse
from framework.models import money_to_cents


class CandidateSpider(BaseSpider):
    platform = "evaless_us"

    default_headers = {
        **BaseSpider.default_headers,
        "referer": "https://evaless.com/",
    }

    def __init__(self, project_dir: str):
        super().__init__(project_dir)
        self._page = None
        self._browser_started = False
        atexit.register(self.close_browser)

    def iter_category_seeds(self, input_seeds):
        return input_seeds

    def fetch_seed(self, seed):
        url = seed.get("category_url") or seed.get("list_url") or seed.get("product_url")
        if not url:
            raise ValueError("seed must contain category_url, list_url, or product_url")
        last_exc = None
        final_url = url
        html = ""
        for attempt in range(2):
            try:
                page = self.browser_page()
                page.get(url, timeout=25)
                self.wait_for_business_page(page, url)
                if seed.get("category_url") or seed.get("list_url"):
                    self.settle_list_page(page)
                final_url = page.url
                html = page.html
                break
            except Exception as exc:
                last_exc = exc
                self.close_browser()
                if attempt:
                    raise
                time.sleep(2)
        else:
            raise last_exc
        return SimpleResponse(
            status_code=200,
            url=final_url,
            text=html,
            headers={"content-type": "text/html; charset=utf-8", "x-source": "DrissionPage"},
        )

    def parse_list(self, html_text, seed, final_url):
        soup = BeautifulSoup(html_text, "lxml")
        products = []
        seen = set()
        for link in soup.select('a[href*="/products/"]'):
            item = link.find_parent(class_=re.compile(r"(product_inner|product_item|foreach_product_1|pro_content)"))
            product_url = self.clean_product_url(urljoin(final_url, link.get("href", "")))
            if not product_url or product_url in seen:
                continue
            seen.add(product_url)
            title = self.extract_card_title(item, link) if item else self.extract_link_title(link)
            image_url = self.extract_card_image(item) if item else ""
            products.append(
                {
                    "product_id": self.handle_from_url(product_url),
                    "product_url": product_url,
                    "product_name": title,
                    "category_id": seed.get("category_id", ""),
                    "category_name": seed.get("category_name", ""),
                    "list_image_url": image_url,
                    "list_price": self.extract_card_price(item),
                }
            )
        return products

    def parse_product(self, html_text, seed, final_url):
        soup = BeautifulSoup(html_text, "lxml")
        goods = self.extract_goods_json(html_text)
        if not goods:
            raise RuntimeError("ymcart_goods JSON not found")

        product_url = self.clean_product_url(final_url or seed.get("product_url", ""))
        spu_id = str(goods.get("id") or self.handle_from_url(product_url))
        codeno = str(goods.get("codeno") or self.handle_from_url(product_url)).strip()
        title = self.clean_text(goods.get("base_name") or seed.get("product_name") or soup.title.string)
        price_cents = self.price_to_cents(goods.get("price") or seed.get("list_price"))
        if not price_cents:
            raise RuntimeError("product price not found")
        through_price = self.price_to_cents(goods.get("market_price"))
        if through_price == 0:
            through_price = None
        currency = self.extract_currency(html_text)
        images = self.extract_goods_images(goods, soup)
        main_image = images[0]
        color = self.extract_color(soup, product_url)
        sizes = self.extract_sizes(soup)
        description = self.extract_description(goods, soup)
        stock_count = self.to_int(goods.get("real_stock_nums") or goods.get("stock_nums") or goods.get("total_qty"))
        stock_status = "in_stock" if stock_count is None or stock_count > 0 else "out_of_stock"
        skc_id = f"{spu_id}_{self.slug_token(color)}"
        expand_info = {
            "source": "drissionpage_detail",
            "goods_id": spu_id,
            "codeno": codeno,
            "category_id": goods.get("category_id", ""),
            "handle": goods.get("handle", self.handle_from_url(product_url)),
        }

        spu = [
            {
                "spu_id": spu_id,
                "spu_product_title": title,
                "spu_detail_page_url": product_url,
                "spu_main_image_url": main_image,
                "spu_pic_list": images,
                "spu_discounted_price": price_cents,
                "spu_currency_unit": currency,
                "spu_brand_info": "Evaless",
                "spu_detail_description": description,
                "spu_through_price": through_price,
                "spu_category": seed.get("category_name", ""),
                "spu_stock_status": stock_status,
                "spu_stock_count": stock_count if stock_count is not None else "",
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
                "skc_main_image_url": main_image,
                "skc_pic_list": images,
                "skc_discounted_price": price_cents,
                "skc_currency_unit": currency,
                "skc_through_price": through_price,
                "skc_stock_status": stock_status,
                "skc_stock_count": stock_count if stock_count is not None else "",
                "skc_detail_description": description,
                "expand_info": expand_info,
            }
        ]
        sku = []
        for size in sizes:
            sku_id = f"{skc_id}_{self.slug_token(size)}"
            sku.append(
                {
                    "spu_id": spu_id,
                    "skc_id": skc_id,
                    "sku_id": sku_id,
                    "sku_size": size,
                    "sku_image_url": main_image,
                    "sku_discounted_price": price_cents,
                    "sku_currency_unit": currency,
                    "sku_product_title": title,
                    "sku_through_price": through_price,
                    "sku_stock_status": stock_status,
                    "sku_stock_count": stock_count if stock_count is not None else "",
                    "sku_attrs": [
                        {"name": "Color", "value": color},
                        {"name": "Size", "value": size},
                    ],
                    "expand_info": expand_info,
                }
            )
        return CrawlResult(spu=spu, skc=skc, sku=sku)

    def browser_page(self):
        if self._page is not None:
            return self._page
        from DrissionPage import ChromiumOptions, ChromiumPage

        co = ChromiumOptions()
        profile_dir = os.environ.get("EVALESS_DRISSION_PROFILE") or str(self.project_dir / ".drission_profile")
        co.set_user_data_path(profile_dir)
        co.set_local_port(int(os.environ.get("EVALESS_DRISSION_PORT", "9333")))
        co.headless(False)
        co.set_argument("--start-maximized")
        self._page = ChromiumPage(co)
        self._browser_started = True
        return self._page

    def close_browser(self):
        if self._page is None:
            return
        try:
            self._page.quit()
        except Exception:
            pass
        self._page = None

    @staticmethod
    def wait_for_business_page(page, url, timeout=45):
        deadline = time.time() + timeout
        while time.time() < deadline:
            html = page.html or ""
            title = page.title or ""
            if (
                "Just a moment" not in html
                and "challenge-platform" not in html
                and "turnstile" not in html.lower()
                and "请稍候" not in title
            ):
                time.sleep(1)
                return
            time.sleep(2)
        raise RuntimeError(f"Cloudflare challenge did not clear for {url}")

    @staticmethod
    def settle_list_page(page):
        for _ in range(3):
            time.sleep(1.5)
            page.scroll.to_bottom()
        time.sleep(2)
        page.scroll.to_top()
        time.sleep(0.5)

    @staticmethod
    def extract_card_title(item, link):
        for node in (item.select_one("a.name"), link, item.select_one("img[alt]")):
            if not node:
                continue
            value = node.get("title") or node.get("alt") or node.get_text(" ", strip=True)
            value = CandidateSpider.clean_text(value)
            if value:
                return value
        return ""

    @staticmethod
    def extract_link_title(link):
        value = link.get("title") or link.get_text(" ", strip=True)
        value = CandidateSpider.clean_text(value)
        if value and not value.startswith("+"):
            return value
        img = link.select_one("img[alt]")
        if img:
            return CandidateSpider.clean_text(img.get("alt"))
        label = link.select_one("label[color]")
        if label:
            return CandidateSpider.clean_text(label.get("color"))
        return ""

    @staticmethod
    def extract_card_image(item):
        img = item.select_one("img[data-src], img[src]")
        if not img:
            return ""
        return CandidateSpider.normalize_url(img.get("data-src") or img.get("src") or "")

    @staticmethod
    def extract_card_price(item):
        price_node = item.select_one(".price")
        return CandidateSpider.clean_text(price_node.get_text(" ", strip=True) if price_node else "")

    @staticmethod
    def extract_goods_json(html_text):
        match = re.search(r"ymcart_goods\s*=\s*(\{.*?\});", html_text, flags=re.S)
        if not match:
            return {}
        return json.loads(match.group(1))

    @staticmethod
    def extract_currency(html_text):
        match = re.search(r"ymcart_currency_code\s*=\s*['\"]([A-Z]{3})['\"]", html_text)
        return match.group(1) if match else "USD"

    @staticmethod
    def extract_goods_images(goods, soup):
        images = []
        image_groups = goods.get("image_size_type_list") or {}
        for group in image_groups.values():
            if not isinstance(group, list):
                continue
            for item in group:
                image = CandidateSpider.normalize_url(item.get("image", ""))
                if image and image not in images:
                    images.append(image)
        for node in soup.select(".smallimage[data_pic], #middleimag[data-src], meta[property='og:image']"):
            image = node.get("data_pic") or node.get("data-src") or node.get("content") or ""
            image = CandidateSpider.normalize_url(image)
            if image and image not in images:
                images.append(image)
        image = CandidateSpider.normalize_url(goods.get("image", ""))
        if image and image not in images:
            images.insert(0, image)
        if not images:
            raise RuntimeError("product images not found")
        return images

    @staticmethod
    def extract_color(soup, product_url):
        selected = soup.select_one(".colorArr_select_value")
        if selected:
            color = CandidateSpider.clean_text(selected.get_text(" ", strip=True))
            if color:
                return color
        current = soup.select_one(".group_codeno_box a.cur label[color]")
        if current:
            color = CandidateSpider.clean_text(current.get("color"))
            if color:
                return color
        handle = CandidateSpider.handle_from_url(product_url)
        match = re.match(r"(.+?)-lc\d+", handle, flags=re.I)
        return CandidateSpider.clean_text(match.group(1).replace("-", " ") if match else "default")

    @staticmethod
    def extract_sizes(soup):
        sizes = []
        for box in soup.select('dd[property_name="Size"] a.sale_property'):
            size = CandidateSpider.clean_text(box.get_text(" ", strip=True))
            if size and size not in sizes:
                sizes.append(size)
        return sizes or ["no size"]

    @staticmethod
    def extract_description(goods, soup):
        raw = goods.get("descript_detail") or ""
        if raw:
            text = BeautifulSoup(raw, "lxml").get_text(" ", strip=True)
            text = CandidateSpider.clean_text(text)
            if text:
                return text
        meta = soup.select_one('meta[name="description"], meta[property="og:description"]')
        return CandidateSpider.clean_text(meta.get("content", "") if meta else goods.get("base_name", ""))

    @staticmethod
    def price_to_cents(value):
        return money_to_cents(value)

    @staticmethod
    def handle_from_url(url):
        return urlparse(url).path.rstrip("/").split("/")[-1]

    @staticmethod
    def clean_product_url(url):
        parsed = urlparse(url.strip())
        if not parsed.path or "/products/" not in parsed.path:
            return ""
        return f"https://evaless.com{parsed.path.rstrip('/')}"

    @staticmethod
    def normalize_url(url):
        if not url:
            return ""
        url = unescape(str(url)).strip()
        if url.startswith("//"):
            url = "https:" + url
        elif url.startswith("http://"):
            url = "https://" + url[len("http://") :]
        elif url.startswith("/"):
            url = "https://evaless.com" + url
        return url

    @staticmethod
    def clean_text(value):
        value = "" if value is None else str(value)
        return re.sub(r"\s+", " ", unescape(value)).strip()

    @staticmethod
    def slug_token(value):
        token = re.sub(r"[^a-z0-9]+", "-", str(value).lower()).strip("-")
        return token or "default"

    @staticmethod
    def to_int(value):
        if value in ("", None):
            return None
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return None
