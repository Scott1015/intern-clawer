"""
爬虫辅助工具：令牌桶限流 + 异步并发抓取
用于加速 futario.com 商品详情采集。

- AsyncTokenBucket：令牌桶算法，以固定速率发放令牌，平滑控制请求速率，
  既能应对突发，又能避免触发对方服务器限流。
- concurrent_fetch：基于 asyncio + curl_cffi 的并发抓取入口；
  若异步环境不可用，自动降级为线程池 + 同步令牌桶。
"""

import asyncio
import time
import warnings

# 关闭 HTTPS 未验证证书的刷屏警告
warnings.filterwarnings("ignore")
try:
    import urllib3
    urllib3.disable_warnings()
except Exception:
    pass


class AsyncTokenBucket:
    """异步令牌桶限流器"""

    def __init__(self, rate, capacity=None):
        self.rate = float(rate)                    # 每秒生成的令牌数
        if capacity:
            self.capacity = float(capacity)        # 桶容量（突发上限）
        else:
            self.capacity = float(rate)
        self.tokens = self.capacity
        self.timestamp = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self):
        """获取一个令牌，令牌不足时异步等待"""
        while True:
            async with self._lock:
                now = time.monotonic()
                elapsed = now - self.timestamp
                # 按流逝时间补充令牌，不超过桶容量
                self.tokens = min(self.capacity, self.tokens + elapsed * self.rate)
                self.timestamp = now
                if self.tokens >= 1:
                    self.tokens -= 1
                    return
                wait = (1 - self.tokens) / self.rate
            await asyncio.sleep(wait)


async def _async_fetch_all(seeds, headers, timeout, impersonate,
                           rate, concurrency, max_retries):
    """asyncio + curl_cffi 异步并发抓取"""
    from curl_cffi.requests import AsyncSession

    bucket = AsyncTokenBucket(rate=rate, capacity=rate)
    sem = asyncio.Semaphore(concurrency)
    results = {}
    total = len(seeds)
    done = {"n": 0}

    async with AsyncSession() as session:
        async def worker(seed):
            url = seed["product_url"]
            for attempt in range(1, max_retries + 1):
                await bucket.acquire()          # 令牌桶限流
                try:
                    async with sem:             # 并发数限制
                        resp = await session.get(
                            url, headers=headers, timeout=timeout,
                            impersonate=impersonate, verify=False,
                        )
                    if resp.status_code == 200:
                        results[url] = resp.text
                        break
                except Exception:
                    pass
                await asyncio.sleep(attempt * 1.0)
            done["n"] += 1
            if done["n"] % 50 == 0 or done["n"] == total:
                print(f"[预取] {done['n']}/{total}")

        await asyncio.gather(*(worker(s) for s in seeds))
    return results


def _threaded_fetch_all(seeds, headers, timeout, impersonate,
                        rate, concurrency, max_retries):
    """降级方案：线程池 + 同步令牌桶"""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    lock = threading.Lock()
    state = {"tokens": float(rate), "ts": time.monotonic()}

    def acquire():
        while True:
            with lock:
                now = time.monotonic()
                state["tokens"] = min(rate, state["tokens"] + (now - state["ts"]) * rate)
                state["ts"] = now
                if state["tokens"] >= 1:
                    state["tokens"] -= 1
                    return
                wait = (1 - state["tokens"]) / rate
            time.sleep(wait)

    try:
        from curl_cffi import requests as cffi
        def _get(url):
            return cffi.get(url, headers=headers, timeout=timeout,
                            impersonate=impersonate, verify=False)
    except ImportError:
        import requests
        def _get(url):
            return requests.get(url, headers=headers, timeout=timeout, verify=False)

    results, rlock = {}, threading.Lock()
    total, done = len(seeds), {"n": 0}

    def worker(seed):
        url = seed["product_url"]
        for attempt in range(1, max_retries + 1):
            acquire()
            try:
                resp = _get(url)
                if resp.status_code == 200:
                    with rlock:
                        results[url] = resp.text
                    break
            except Exception:
                pass
            time.sleep(attempt * 1.0)
        with rlock:
            done["n"] += 1
            if done["n"] % 50 == 0 or done["n"] == total:
                print(f"[预取] {done['n']}/{total}")

    with ThreadPoolExecutor(max_workers=concurrency) as ex:
        list(ex.map(worker, seeds))
    return results


def concurrent_fetch(seeds, headers, timeout=30, impersonate="chrome131",
                     rate=10, concurrency=8, max_retries=3):
    """
    并发抓取所有 seed 的 product_url，返回 {url: text}。
    优先 asyncio 异步；异步不可用时降级线程池。
    """
    try:
        return asyncio.run(_async_fetch_all(
            seeds, headers, timeout, impersonate, rate, concurrency, max_retries))
    except Exception as e:
        print(f"[预取] 异步模式不可用（{e!r}），降级为线程池")
        return _threaded_fetch_all(
            seeds, headers, timeout, impersonate, rate, concurrency, max_retries)
