import asyncio
import json
import re
import threading
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from framework import BaseSpider, CrawlResult
from framework.http import SimpleResponse
from framework.models import money_to_cents


class _BrowserSession:
    """Single long-lived tab; navigate in-place for each fetch."""

    def __init__(self):
        self._loop = None
        self._browser = None
        self._page = None
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=60)

    def _run(self):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self._init_browser())
        self._loop.run_forever()

    async def _init_browser(self):
        import nodriver as uc
        self._browser = await uc.start(headless=False)
        self._page = await self._browser.get("https://evaless.com/")
        await self._page.sleep(15)
        self._ready.set()

    async def _navigate(self, url):
        await self._page.get(url)
        await self._page.sleep(8)
        html = await self._page.get_content()
        return html

    def get(self, url):
        future = asyncio.run_coroutine_threadsafe(self._navigate(url), self._loop)
        try:
            html = future.result(timeout=90)
        except Exception as exc:
            return SimpleResponse(500, url, str(exc), {})
        return SimpleResponse(200, url, html, {})

    def stop(self):
        if self._loop:
            self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread:
            self._thread.join(timeout=5)


_SESSION = None


def _get_session():
    global _SESSION
    if _SESSION is None:
        _SESSION = _BrowserSession()
    return _SESSION


class CandidateSpider(BaseSpider):
    platform = "evaless_com"

    default_headers = {
        **BaseSpider.default_headers,
        "referer": "https://evaless.com/",
    }

    CATEGORIES = [
        ("dress-3", "Dresses"),
        ("jeans-4", "Jeans"),
        ("shoes-2", "Shoes"),
    ]

    # ================================================================
    # fetch_seed override
    # ================================================================

    def fetch_seed(self, seed):
        if seed.get("fixture"):
            return super().fetch_seed(seed)
        url = seed.get("category_url") or seed.get("product_url") or seed.get("list_url")
        if not url:
            raise ValueError("seed must contain a URL")
        return _get_session().get(url)

    # ================================================================
    # iter_category_seeds
    # ================================================================

    def iter_category_seeds(self, input_seeds):
        for slug, name in self.CATEGORIES:
            yield {
                "category_id": slug,
                "category_name": name,
                "category_url": f"https://evaless.com/collections/{slug}",
            }

    # ================================================================
    # parse_list
    # ================================================================

    def parse_list(self, html_text, seed, final_url):
        soup = BeautifulSoup(html_text, "lxml")
        products = []

        for card in soup.select(".product_inner.product_item"):
            link = card.select_one("a.pic.click_module")
            if not link:
                continue
            href = link.get("href", "").split("?")[0]
            if not href or "/products/" not in href:
                continue

            full_url = urljoin("https://evaless.com/", href)
            pid = self._extract_product_id(href)

            name_el = card.select_one(".product-name, .product-title, .title, a[title]")
            name = ""
            if name_el:
                name = name_el.get("title", "") or name_el.get_text(strip=True)
            if not name:
                name = link.get("title", "")

            products.append({
                "product_url": full_url,
                "product_id": pid,
                "product_name": name,
                "category_id": seed.get("category_id", ""),
                "category_name": seed.get("category_name", ""),
            })

        return products

    @staticmethod
    def _extract_product_id(href):
        match = re.search(r"(lc\d+(?:-\w+)?)", href, re.I)
        return match.group(1).lower() if match else ""

    # ================================================================
    # parse_product
    # ================================================================

    def parse_product(self, html_text, seed, final_url):
        soup = BeautifulSoup(html_text, "lxml")

        # --- JSON-LD ---
        ld = self._parse_json_ld(soup)
        mpn = (ld.get("mpn") or "").lower()
        spu_base = mpn if mpn else self._extract_product_id(final_url)

        title = ld.get("name", "") or self._h1_text(soup)
        raw_image = ld.get("image", "") or ""
        main_image = self._abs_image(raw_image)
        price = money_to_cents(ld.get("offers", {}).get("price", 0))
        currency = (ld.get("offers", {}).get("priceCurrency", "") or "USD").upper()
        description = ld.get("description", "") or ""
        in_stock = "InStock" in ld.get("offers", {}).get("availability", "")

        # --- image gallery ---
        images = self._collect_images(soup, main_image)

        # --- color ---
        color_name = self._current_color(soup)

        # --- sizes ---
        sizes = self._parse_sizes(soup)

        # --- SPU ---
        spu = [{
            "spu_id": spu_base,
            "spu_product_title": title,
            "spu_detail_page_url": final_url,
            "spu_main_image_url": main_image,
            "spu_pic_list": images,
            "spu_discounted_price": price,
            "spu_currency_unit": currency,
            "spu_detail_description": description,
            "spu_brand_info": "",
            "spu_through_price": None,
            "spu_stock_status": "in stock" if in_stock else "",
            "spu_stock_count": "",
        }]

        # --- SKC ---
        skc_id = f"{spu_base}_{color_name.lower().replace(' ', '_')}"
        skc = [{
            "spu_id": spu_base,
            "skc_id": skc_id,
            "skc_color": color_name,
            "skc_product_title": title,
            "skc_detail_page_url": final_url,
            "skc_main_image_url": main_image,
            "skc_pic_list": images,
            "skc_discounted_price": price,
            "skc_currency_unit": currency,
            "skc_through_price": None,
            "skc_stock_status": "in stock" if in_stock else "",
            "skc_stock_count": "",
        }]

        # --- SKU ---
        sku = []
        for size in sizes:
            size_key = size.replace(" ", "_").replace("/", "_")
            sku.append({
                "spu_id": spu_base,
                "skc_id": skc_id,
                "sku_id": f"{skc_id}_{size_key}",
                "sku_size": size,
                "sku_image_url": main_image,
                "sku_discounted_price": price,
                "sku_currency_unit": currency,
                "sku_through_price": None,
                "sku_stock_status": "in stock" if in_stock else "",
                "sku_stock_count": "",
            })

        return CrawlResult(spu=spu, skc=skc, sku=sku)

    # ----------------------------------------------------------------
    # helpers
    # ----------------------------------------------------------------

    @staticmethod
    def _parse_json_ld(soup):
        for script in soup.select('script[type="application/ld+json"]'):
            try:
                data = json.loads(script.string)
                if data.get("@type") == "Product":
                    return data
            except Exception:
                continue
        return {}

    @staticmethod
    def _h1_text(soup):
        h1 = soup.select_one("h1")
        return h1.get_text(strip=True) if h1 else ""

    @staticmethod
    def _abs_image(raw):
        if not raw:
            return ""
        if raw.startswith("//"):
            return "https:" + raw
        return raw

    @staticmethod
    def _collect_images(soup, main_image):
        images = []
        if main_image:
            images.append(main_image)
        for img in soup.select(".swiper-slide img[src*='cdn3.evaless'], .swiper-slide img[data-src*='cdn3.evaless']"):
            src = img.get("src") or img.get("data-src") or ""
            src = ("https:" + src) if src.startswith("//") else src
            if src and src not in images:
                images.append(src)
        return images

    @staticmethod
    def _current_color(soup):
        el = soup.select_one(".colorArr_select_value")
        if el:
            return el.get_text(strip=True)
        return "Default"

    @staticmethod
    def _parse_sizes(soup):
        for dl in soup.select("dl.picsize"):
            text = dl.get_text()
            if "Size" in text or "size" in text:
                found = re.findall(r"\(US[^)]+\)([A-Z0-9XL]+)", text)
                if found:
                    return [s.strip() for s in found if s.strip()]
                found = re.findall(r"\b(XS|S|M|L|XL|XXL|2XL|3XL)\b", text)
                if found:
                    return list(dict.fromkeys(found))
        return ["no size"]

    @staticmethod
    def price_to_cents(value):
        return money_to_cents(value)
