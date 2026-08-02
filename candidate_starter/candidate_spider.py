"""
Evaless.com 商品采集 Spider

目标站点：https://evaless.com（基于 ymcart 系统搭建的跨境电商独立站）
站点保护：整站 Cloudflare（Turnstile 人机验证），curl 直接请求全部 403。

采集方案：
  * 使用本地一台已通过 Cloudflare 验证的 Chrome（CDP 端口 9222）收割有效
    cookie（含 cf_clearance / __cf_bm），缓存到本地文件；
  * 之后用 curl_cffi 的 chrome 指纹伪装 + 浏览器 UA + 这些 cookie 重放请求，
    命中 403 时自动重新收割 cookie 再重试；
  * 列表层对每个类目做分页（至少 2 页），商品按 product_inner 块发现；
  * 详情层输出 SPU / SKC / SKU 三层数据。

输出格式：SPU / SKC / SKU 三层 JSONL（见 DATA_FORMAT.md）。
"""
import json
import re
import time
import random
from pathlib import Path
from typing import Any, Dict, List, Optional, Iterable
from urllib.parse import urljoin

from curl_cffi import requests
from framework import BaseSpider, CrawlResult
from framework.models import money_to_cents


class CandidateSpider(BaseSpider):
    platform = "evaless_us"

    # --- Cloudflare 穿越配置 ---
    CDP_ENDPOINT = "http://127.0.0.1:9222"          # 已过验证的 Chrome CDP 端点
    COOKIE_CACHE = "browser_cookies.json"           # 收割到的 cookie 缓存文件
    IMPERSONATE = "chrome136"                       # 经验证可重放 cf_clearance 的指纹
    BROWSER_UA = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36"
    )
    HOME = "https://evaless.com"

    # --- 采集范围配置 ---
    MAX_LIST_PAGES = 3          # 每个类目最多采集页数（任务要求至少 2 页）
    REQUEST_DELAY = 0.4         # 每次请求后的间隔（秒），避免触发风控
    SAVE_DEBUG = False          # 是否把抓到的页面写入 debug_html（大采集时关闭）

    def __init__(self, project_dir=None, **kwargs):
        super().__init__(project_dir=project_dir, **kwargs)
        self.project_dir = Path(project_dir) if project_dir else Path.cwd()
        if self.SAVE_DEBUG:
            self.debug_dir = self.project_dir / "debug_html"
            self.debug_dir.mkdir(parents=True, exist_ok=True)
        self._headers = self._build_headers()
        self._cookies: Dict[str, str] = {}
        self._cookies_loaded = False
        self._load_cookies()

    # ------------------------------------------------------------------
    # Cloudflare cookie 管理
    # ------------------------------------------------------------------
    def _build_headers(self) -> Dict[str, str]:
        return {
            "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "accept-language": "en-US,en;q=0.9",
            "cache-control": "no-cache",
            "pragma": "no-cache",
            "sec-fetch-dest": "document",
            "sec-fetch-mode": "navigate",
            "sec-fetch-site": "none",
            "upgrade-insecure-requests": "1",
            "user-agent": self.BROWSER_UA,
        }

    def _harvest_cookies(self) -> Dict[str, str]:
        """通过 CDP 从已过验证的 Chrome 收割 evaless 相关 cookie。"""
        try:
            from websocket import create_connection
        except ImportError:
            raise RuntimeError("websocket-client not installed; cannot harvest cookies")

        import urllib.request
        # 页面 target 才支持 Network 域；浏览器级 target 不支持
        tabs = json.loads(urllib.request.urlopen(self.CDP_ENDPOINT + "/json", timeout=5).read())
        page = next((t for t in tabs if t.get("type") == "page"), None)
        if not page:
            raise RuntimeError("no page target on CDP endpoint")
        ws_url = page["webSocketDebuggerUrl"]
        ws = create_connection(ws_url, timeout=15)
        try:
            ws.send(json.dumps({"id": 1, "method": "Network.enable", "params": {}}))
            ws.recv()
            ws.send(json.dumps({"id": 2, "method": "Network.getAllCookies", "params": {}}))
            cookies = []
            while True:
                msg = json.loads(ws.recv())
                if msg.get("id") == 2:
                    if "error" in msg:
                        raise RuntimeError(f"CDP getAllCookies error: {msg['error']}")
                    cookies = msg["result"].get("cookies", [])
                    break
        finally:
            ws.close()

        wanted = {".evaless.com", "evaless.com", ".cdn3.evaless.com", "cdn3.evaless.com",
                  ".us01-analysis.shopxsy.com", "us01-analysis.shopxsy.com"}
        result = {}
        for c in cookies:
            if c.get("domain") in wanted:
                result[c["name"]] = c["value"]
        if not result:
            raise RuntimeError(f"harvested no evaless cookies from {self.CDP_ENDPOINT}")
        return result

    def _load_cookies(self):
        cache = self.project_dir / self.COOKIE_CACHE
        if cache.exists():
            try:
                data = json.loads(cache.read_text(encoding="utf-8"))
                if data.get("cookies"):
                    self._cookies = data["cookies"]
                    self._cookies_loaded = True
                    return
            except Exception:
                pass
        self.refresh_cookies()

    def refresh_cookies(self):
        """让浏览器重新过验证后收割 cookie，并写入缓存文件。

        只重放旧 cookie 无法让 Cloudflare 续期；必须先在浏览器里重新
        加载目标页拿到新的 cf_clearance / __cf_bm，收割才有意义。
        """
        self._reload_browser_session()
        self._cookies = self._harvest_cookies()
        self._cookies_loaded = True
        (self.project_dir / self.COOKIE_CACHE).write_text(
            json.dumps({"cookies": self._cookies}, ensure_ascii=False),
            encoding="utf-8",
        )
        print(f"  [cookies] re-harvested {len(self._cookies)} cookies after browser reload")

    def _reload_browser_session(self):
        """通过 CDP 让浏览器重新导航到首页，等待 Cloudflare 验证通过。"""
        import urllib.request
        try:
            from websocket import create_connection
        except ImportError:
            return
        try:
            tabs = json.loads(urllib.request.urlopen(self.CDP_ENDPOINT + "/json", timeout=5).read())
            page = next((t for t in tabs if t.get("type") == "page"), None)
            if not page:
                return
            ws = create_connection(page["webSocketDebuggerUrl"], timeout=15)
            ws.send(json.dumps({"id": 1, "method": "Page.navigate",
                                "params": {"url": self.HOME}}))
            ws.recv()
            ws.close()
            time.sleep(6)  # 等待 Turnstile 自动通过、新 cookie 写入
        except Exception as exc:
            print(f"  [cookies] browser reload failed: {exc}")

    @staticmethod
    def _is_challenge(text: str) -> bool:
        return "Just a moment" in text or "cf_chl" in text or "challenge" in text

    # ------------------------------------------------------------------
    # 请求层
    # ------------------------------------------------------------------
    def _request(self, url: str) -> requests.Response:
        if not self._cookies_loaded or not self._cookies:
            self.refresh_cookies()
        return requests.get(
            url,
            impersonate=self.IMPERSONATE,
            timeout=60,
            headers=self._headers,
            cookies=self._cookies,
            allow_redirects=True,
        )

    def _request_with_retry(self, url: str, max_retries: int = 3) -> requests.Response:
        last_error = None
        for attempt in range(max_retries):
            try:
                resp = self._request(url)
                if resp.status_code == 200 and not self._is_challenge(resp.text):
                    return resp
                if resp.status_code == 403 and self._is_challenge(resp.text):
                    print(f"    status=403 blocked, refreshing cookies...")
                    self.refresh_cookies()
                    time.sleep(2)
                    continue
                # 其他非 200：等待后重试
                time.sleep(1 + random.random())
            except Exception as exc:
                last_error = exc
                print(f"    request error: {type(exc).__name__}: {exc}")
                time.sleep(2 + random.random())
        raise ConnectionError(f"All requests failed after {max_retries} attempts, last error: {last_error}")

    def _fetch_html(self, url: str) -> str:
        resp = self._request_with_retry(url)
        if self.REQUEST_DELAY:
            time.sleep(self.REQUEST_DELAY)
        return resp.text

    # ------------------------------------------------------------------
    # 类目入口
    # ------------------------------------------------------------------
    def iter_category_seeds(self, input_seeds: List[Dict[str, Any]]) -> Iterable[Dict[str, Any]]:
        for seed in input_seeds:
            url = seed.get("category_url") or seed.get("url") or ""
            if url and not url.startswith("http"):
                url = urljoin(self.HOME, url)
            seed["url"] = url
            yield seed

    # ------------------------------------------------------------------
    # Fetch（列表页做分页合并，详情页单页）
    # ------------------------------------------------------------------
    def fetch_seed(self, seed: Dict[str, Any]) -> Any:
        url = seed.get("url") or seed.get("category_url") or seed.get("product_url")
        if not url:
            raise ValueError(f"Seed has no URL: {seed}")
        if not url.startswith("http"):
            url = urljoin(self.HOME, url)

        if "/products/" in url:
            # 详情页：单页
            text = self._fetch_html(url)
            self._save_debug("detail", seed.get("product_id", "unknown"), text)
            return self._response(text, url, 200, total_pages=1)

        # 类目/列表页：分页合并
        page1 = self._request_with_retry(url)
        self._save_debug("list", seed.get("category_id", "unknown") + "_p1", page1.text)
        total_pages = self._extract_total_pages(page1.text)
        total_pages = max(1, min(total_pages, self.MAX_LIST_PAGES))

        blocks = [self._extract_product_block(page1.text)]
        for page in range(2, total_pages + 1):
            page_url = self._page_url(url, page)
            try:
                ptext = self._fetch_html(page_url)
                blocks.append(self._extract_product_block(ptext))
            except Exception as exc:
                print(f"  page {page} fetch failed: {exc}")
                continue
            time.sleep(self.REQUEST_DELAY)

        combined = '<div class="synthetic_pages">' + "\n".join(blocks) + "</div>"
        return self._response(combined, url, 200, total_pages=total_pages)

    def _response(self, text: str, url: str, status: int, total_pages: int = 1):
        class ResponseWrapper:
            def __init__(self, text, url, status_code, total_pages, page_num):
                self.text = text
                self.url = url
                self.status_code = status_code
                self.total_pages = total_pages
                self.page_num = page_num

        return ResponseWrapper(text, url, status, total_pages=total_pages, page_num=1)

    def _save_debug(self, prefix: str, key: str, text: str):
        if not self.SAVE_DEBUG:
            return
        try:
            safe = re.sub(r"[^\w\-]+", "_", str(key))
            (self.debug_dir / f"fetch_{prefix}_{safe}.html").write_text(text, encoding="utf-8")
        except Exception as exc:
            print(f"  failed to save debug: {exc}")

    @staticmethod
    def _page_url(url: str, page: int) -> str:
        """在类目 URL 上拼接 page=N 分页参数。"""
        if page <= 1:
            return url
        sep = "&" if "?" in url else "?"
        return f"{url}{sep}page={page}"

    @staticmethod
    def _extract_total_pages(html_text: str) -> int:
        page_links = re.findall(r'<a\s+href="[^"]*page=(\d+)"[^>]*>\s*\d+\s*</a>', html_text)
        if page_links:
            return max(int(p) for p in page_links)
        m = re.search(r"/page=(\d+)", html_text)
        if m:
            return int(m.group(1))
        return 1

    @staticmethod
    def _extract_product_block(html_text: str) -> str:
        """提取列表页中的商品块（<ul class="common_pro_list1">…</ul>）。"""
        m = re.search(r'<ul\s+class="common_pro_list1"[^>]*>.*?</ul>', html_text, re.S)
        if m:
            return m.group(0)
        return html_text

    # ------------------------------------------------------------------
    # 列表页解析
    # ------------------------------------------------------------------
    def parse_list(self, html_text: str, seed: Dict[str, Any], final_url: str) -> List[Dict[str, Any]]:
        if len(html_text) < 200 or "Just a moment" in html_text:
            raise ValueError("Page blocked by Cloudflare or too short")

        products = []
        seen_goods = set()

        blocks = re.split(r'(?=<div class="product_inner product_item" goods_id=")', html_text)
        for block in blocks:
            m = re.search(r'<div class="product_inner product_item" goods_id="(\d+)"', block)
            if not m:
                continue
            goods_id = m.group(1)
            if goods_id in seen_goods:
                continue

            # 主图链接（primary color）+ 全部颜色变体链接
            hrefs = re.findall(r'href="(/products/[^"?]+)', block)
            if not hrefs:
                continue
            # 去重保序
            hrefs = list(dict.fromkeys(hrefs))
            primary = hrefs[0]

            title_m = re.search(r'class="pic[^"]*click_module"[^>]*title="([^"]*)"', block)
            title = title_m.group(1).strip() if title_m else ""

            seen_goods.add(goods_id)
            products.append({
                "product_id": goods_id,                      # SPU id（列表页 goods_id）
                "product_url": urljoin(self.HOME, primary),
                "product_name": title,
                "variant_urls": [urljoin(self.HOME, h) for h in hrefs],  # 颜色变体
                "category_id": seed.get("category_id", ""),
                "category_name": seed.get("category_name", ""),
            })

        print(f"  [parse_list] found {len(products)} products from {seed.get('category_name', 'unknown')}")
        return products

    # ------------------------------------------------------------------
    # 详情页解析
    # ------------------------------------------------------------------
    def parse_product(self, html_text: str, seed: Dict[str, Any], final_url: str) -> CrawlResult:
        if "Just a moment" in html_text or len(html_text) < 500:
            raise ValueError("Page blocked by Cloudflare or empty")

        goods_data = self._parse_ymcart_goods(html_text)
        skulist = self._parse_skulist(html_text)

        # ---- 基本信息 ----
        title = self._clean_title(goods_data.get("base_name", "") if goods_data else "")
        if not title:
            title = self._extract_title(html_text)

        price_raw = goods_data.get("price", "") if goods_data else ""
        discounted = money_to_cents(price_raw) or self._extract_price_cents(html_text)

        market_price_raw = goods_data.get("market_price", "") if goods_data else ""
        through = None
        try:
            mp = money_to_cents(market_price_raw)
            if mp and mp > discounted:
                through = mp
        except Exception:
            through = None

        images = self._extract_images(goods_data, html_text)
        main_image = images[0] if images else ""
        description = self._extract_description(goods_data, html_text)
        brand = "Evaless"

        spu_id = self._spu_id(goods_data, seed, final_url)
        color_goods_id = self._color_goods_id(final_url)

        # ---- SPU ----
        spu = [{
            "spu_id": spu_id,
            "spu_product_title": title,
            "spu_detail_page_url": final_url,
            "spu_main_image_url": main_image,
            "spu_pic_list": images,
            "spu_through_price": through,
            "spu_discounted_price": discounted,
            "spu_currency_unit": "USD",
            "spu_detail_description": description,
            "spu_brand_info": brand,
            "spu_category": seed.get("category_name", ""),
        }]

        # ---- SKC + SKU ----
        skc_list, sku_list = self._build_skc_sku(
            skulist, spu_id, color_goods_id, title, final_url, images, main_image,
            discounted, through,
        )
        if not skc_list:
            skc_list = [{
                "spu_id": spu_id,
                "skc_id": f"{spu_id}_{color_goods_id}",
                "skc_color": "Default",
                "skc_product_title": title,
                "skc_detail_page_url": final_url,
                "skc_main_image_url": main_image,
                "skc_pic_list": images,
                "skc_through_price": through,
                "skc_discounted_price": discounted,
                "skc_currency_unit": "USD",
            }]
            sku_list = [{
                "spu_id": spu_id,
                "skc_id": f"{spu_id}_{color_goods_id}",
                "sku_id": f"{spu_id}_{color_goods_id}_nosize",
                "sku_size": "no size",
                "sku_image_url": main_image,
                "sku_through_price": through,
                "sku_discounted_price": discounted,
                "sku_currency_unit": "USD",
            }]

        print(f"  [parse_product] SPU={spu_id} title={title[:40]!r} -> "
              f"SKC={len(skc_list)} SKU={len(sku_list)}")
        return CrawlResult(spu=spu, skc=skc_list, sku=sku_list)

    # ------------------------------------------------------------------
    # 解析 helpers
    # ------------------------------------------------------------------
    def _build_skc_sku(self, skulist, spu_id, color_goods_id, title, detail_url,
                       images, main_image, price, through):
        skc_list = []
        sku_list = []

        # 从 skulist 提取颜色与尺码
        color_name = "Default"
        sizes = []
        for item in skulist:
            sku_value = item.get("sku_value", "") or ""
            color_m = re.search(r'Color[:：]?\s*([^<\n]+?)(?:<br\s*/?>|$)', sku_value)
            size_m = re.search(r'Size[:：]?\s*([^<\n]+?)(?:<br\s*/?>|$)', sku_value)
            if color_m:
                cname = self._clean_color(color_m.group(1).strip())
                if cname and cname != "Default":
                    color_name = cname
            if size_m:
                sname = size_m.group(1).strip()
                if sname and sname not in sizes:
                    sizes.append(sname)

        # 无尺码商品 -> 输出一个 no size SKU
        if not sizes:
            sizes = ["no size"]

        skc_id = f"{spu_id}_{color_goods_id}"
        color_img = self._normalize_image_url(
            skulist[0].get("sku_img") if skulist and skulist[0].get("sku_img") else main_image
        ) if skulist else main_image

        skc_list.append({
            "spu_id": spu_id,
            "skc_id": skc_id,
            "skc_color": color_name,
            "skc_product_title": title,
            "skc_detail_page_url": detail_url,
            "skc_main_image_url": color_img,
            "skc_pic_list": images,
            "skc_through_price": through,
            "skc_discounted_price": price,
            "skc_currency_unit": "USD",
        })

        for size in sizes:
            sku = {
                "spu_id": spu_id,
                "skc_id": skc_id,
                "sku_id": f"{spu_id}_{color_goods_id}_{self._safe(size)}",
                "sku_size": size,
                "sku_image_url": color_img,
                "sku_through_price": through,
                "sku_discounted_price": price,
                "sku_currency_unit": "USD",
            }
            # 该尺码的库存（从 skulist 对应条目取）
            for item in skulist:
                size_m = re.search(r'Size[:：]?\s*([^<\n]+?)(?:<br\s*/?>|$)', item.get("sku_value", "") or "")
                if size_m and size_m.group(1).strip() == size and item.get("stock_nums") is not None:
                    sku["sku_stock_count"] = str(item["stock_nums"])
                    break
            sku_list.append(sku)

        return skc_list, sku_list

    @staticmethod
    def _clean_title(raw: str) -> str:
        return re.sub(r"\s+", " ", raw or "").strip()

    @staticmethod
    def _clean_color(raw: str) -> str:
        """'Color black' -> 'black'；'Black' 保留。"""
        s = re.sub(r"^[Cc]olor[:：]?\s*", "", raw.strip())
        s = re.sub(r"\s+", " ", s)
        return s or "Default"

    @staticmethod
    def _safe(name: str) -> str:
        return re.sub(r"[^\w\-]+", "_", name).strip("_") or "nosize"

    def _spu_id(self, goods_data, seed, final_url) -> str:
        if goods_data and goods_data.get("id"):
            return str(goods_data["id"])
        if seed.get("product_id"):
            return str(seed["product_id"])
        m = re.search(r"-lc(\d+)", final_url)
        if m:
            return m.group(1)
        return re.sub(r"[^\w]", "_", final_url.split("?")[0])[-40:]

    @staticmethod
    def _color_goods_id(final_url: str) -> str:
        m = re.search(r"-p(\d+)\b", final_url)
        if m:
            return m.group(1)
        m = re.search(r"-lc(\d+)", final_url)
        return m.group(1) if m else "default"

    @staticmethod
    def _normalize_image_url(url: str) -> str:
        if not url:
            return ""
        if url.startswith("//"):
            return "https:" + url
        if url.startswith("http://"):
            return "https://" + url[7:]
        if url.startswith("https://"):
            return url
        return "https://" + url

    def _extract_images(self, goods_data, html: str) -> List[str]:
        images = []
        if goods_data:
            for key in ("image", "second_image"):
                if goods_data.get(key):
                    images.append(self._normalize_image_url(goods_data[key]))
        if not images:
            m = re.search(r'<meta\s+property="og:image"\s+content="([^"]*)"', html)
            if m:
                images.append(self._normalize_image_url(m.group(1)))
        if not images:
            m = re.search(r'<img[^>]*id="[^"]*mainImg[^"]*"[^>]*src="([^"]*)"', html)
            if m:
                images.append(self._normalize_image_url(m.group(1)))
        return images

    @staticmethod
    def _extract_description(goods_data, html: str) -> str:
        if goods_data and goods_data.get("descript"):
            return str(goods_data["descript"])[:5000]
        m = re.search(r'<meta\s+name="description"\s+content="([^"]*)"', html)
        return m.group(1) if m else ""

    def _extract_price_cents(self, html: str) -> int:
        m = re.search(r'<span[^>]*class="[^"]*our_price[^"]*"[^>]*>\s*\$?\s*([\d.]+)', html, re.S)
        if m:
            return money_to_cents(m.group(1)) or 0
        m = re.search(r'"price"\s*:\s*"(\d+\.?\d*)"', html)
        if m:
            return money_to_cents(m.group(1)) or 0
        return 0

    @staticmethod
    def _extract_title(html: str) -> str:
        m = re.search(r'<h1[^>]*>\s*([^<]+?)\s*</h1>', html)
        if m:
            return m.group(1).strip()
        m = re.search(r'<meta\s+property="og:title"\s+content="([^"]*)"', html)
        if m:
            return m.group(1).strip()
        m = re.search(r'<title>([^<]+)</title>', html)
        return m.group(1).strip().split(" - ")[0] if m else ""

    def _parse_ymcart_goods(self, html: str) -> Optional[Dict]:
        m = re.search(r'ymcart_goods\s*=\s*(\{.*?\});', html, re.S)
        if not m:
            return None
        raw = m.group(1)
        raw = re.sub(r"//.*?(\n|$)", "", raw)
        raw = re.sub(r"/\*.*?\*/", "", raw, flags=re.S)
        raw = re.sub(r",\s*}", "}", raw)
        raw = re.sub(r",\s*]", "]", raw)
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            print(f"  ymcart_goods parse error: {exc}")
            return None

    def _parse_skulist(self, html: str) -> List[Dict]:
        m = re.search(r"skulist_str\s*=\s*'([^']+)'", html)
        if not m:
            return []
        raw = m.group(1)
        raw = raw.replace('\\"', '"').replace("\\'", "'").replace("\\\\", "\\")
        try:
            data = json.loads(raw)
            return data if isinstance(data, list) else []
        except json.JSONDecodeError as exc:
            print(f"  skulist parse error: {exc}")
            return []
