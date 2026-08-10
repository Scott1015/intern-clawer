import json

from framework import BaseSpider, CrawlResult
from framework.http import SimpleResponse
from framework.models import money_to_cents


GRAPHQL_ENDPOINT = (
    "https://hey-harper-shop-us.myshopify.com/api/2023-07/graphql.json"
)
# Public storefront token embedded in the site's pages (safe for client-side use).
STORE_TOKEN = "07745a3fa3461c8832d7b9e46a9fb36c"
SITE_URL = "https://heyharper.com/us/en"
PAGE_SIZE = 250

LIST_QUERY = """
query Products($cursor: String) {
  products(first: %(page_size)d, after: $cursor) {
    pageInfo { hasNextPage endCursor }
    edges {
      node {
        id
        title
        handle
        priceRange { minVariantPrice { amount } }
      }
    }
  }
}
""" % {"page_size": PAGE_SIZE}

PRODUCT_QUERY = """
query Product($handle: String!) {
  product(handle: $handle) {
    id
    title
    handle
    description
    vendor
    productType
    featuredImage { url }
    images(first: 250) { edges { node { url } } }
    priceRange {
      minVariantPrice { amount currencyCode }
      maxVariantPrice { amount currencyCode }
    }
    variants(first: 250) {
      edges {
        node {
          id
          title
          sku
          availableForSale
          quantityAvailable
          price { amount currencyCode }
          compareAtPrice { amount currencyCode }
          image { url }
          selectedOptions { name value }
        }
      }
    }
  }
}
"""

# Option names that do not represent a size/measurement.
NON_SIZE_OPTIONS = {"Color", "Month/Color", "Title", "Select an option"}


def _gid_numeric(gid: str) -> str:
    return gid.rsplit("/", 1)[-1]


class CandidateSpider(BaseSpider):
    platform = "heyharper_us"

    default_headers = {
        **BaseSpider.default_headers,
        "referer": SITE_URL,
    }

    def iter_category_seeds(self, input_seeds):
        # Use seeds.json directly: one "All Products" entry that is crawled
        # through the Shopify Storefront GraphQL API.
        return input_seeds

    def _graphql(self, query, variables=None):
        """POST a GraphQL query to the public Storefront API."""
        payload = {"query": query, "variables": variables or {}}
        headers = {
            "X-Shopify-Storefront-Access-Token": STORE_TOKEN,
            "Content-Type": "application/json",
        }
        try:
            from curl_cffi import requests

            response = requests.post(
                GRAPHQL_ENDPOINT,
                json=payload,
                headers=headers,
                timeout=self.timeout,
                impersonate=self.impersonate,
                verify=False,
            )
        except ImportError:
            import requests

            response = requests.post(
                GRAPHQL_ENDPOINT,
                json=payload,
                headers=headers,
                timeout=self.timeout,
                verify=False,
            )
        if response.status_code != 200:
            raise RuntimeError(f"graphql status_code={response.status_code}")
        data = response.json()
        if "errors" in data:
            raise RuntimeError(f"graphql errors: {data['errors']}")
        return data["data"]

    def fetch_seed(self, seed):
        """Override to route list/detail pages through the GraphQL API."""
        if seed.get("via_graphql") == "list":
            variables = {}
            if seed.get("cursor"):
                variables["cursor"] = seed["cursor"]
            data = self._graphql(LIST_QUERY, variables)
            return SimpleResponse(
                status_code=200,
                url=seed.get("category_url") or SITE_URL,
                text=json.dumps(data, ensure_ascii=False),
                headers={"content-type": "application/json"},
            )
        if seed.get("via_graphql") == "product":
            data = self._graphql(PRODUCT_QUERY, {"handle": seed["handle"]})
            product = data.get("product")
            if not product:
                raise RuntimeError(f"product not found for handle={seed['handle']}")
            return SimpleResponse(
                status_code=200,
                url=seed.get("product_url", ""),
                text=json.dumps(product, ensure_ascii=False),
                headers={"content-type": "application/json"},
            )
        return super().fetch_seed(seed)

    def parse_list(self, html_text, seed, final_url):
        """Fetch all product pages through the GraphQL list API (cursor-paged)."""
        product_seeds = []
        cursor = seed.get("cursor", "")
        first_page = json.loads(html_text)

        pages = [first_page]
        while True:
            page_info = first_page.get("products", {}).get("pageInfo", {})
            if not page_info.get("hasNextPage"):
                break
            cursor = page_info.get("endCursor", "")
            if not cursor:
                break
            data = self._graphql(LIST_QUERY, {"cursor": cursor})
            pages.append(data)
            first_page = data

        for page in pages:
            for edge in page.get("products", {}).get("edges", []):
                node = edge["node"]
                handle = node["handle"]
                min_price = (
                    node.get("priceRange", {})
                    .get("minVariantPrice", {})
                    .get("amount")
                )
                # 免费商品（价格为 0）不进入采集，避免产出不满足
                # “discounted_price 必须大于 0”的数据。
                if not min_price or float(min_price) <= 0:
                    continue
                product_seeds.append(
                    {
                        "product_id": _gid_numeric(node["id"]),
                        "product_url": f"{SITE_URL}/products/{handle}",
                        "product_name": node["title"],
                        "handle": handle,
                        "via_graphql": "product",
                        "category_id": seed.get("category_id", ""),
                        "category_name": seed.get("category_name", ""),
                    }
                )
        return product_seeds

    def parse_product(self, html_text, seed, final_url):
        """Build SPU/SKC/SKU from the GraphQL product JSON."""
        product = json.loads(html_text)
        product_id = _gid_numeric(product["id"])
        url = f"{SITE_URL}/products/{product['handle']}"

        images = [
            img["node"]["url"]
            for img in product.get("images", {}).get("edges", [])
            if img.get("node", {}).get("url")
        ]
        main_image = (product.get("featuredImage") or {}).get("url") or (
            images[0] if images else ""
        )

        variants = [
            edge["node"]
            for edge in product.get("variants", {}).get("edges", [])
        ]
        currency = product["priceRange"]["minVariantPrice"]["currencyCode"]
        if variants:
            prices = [float(v["price"]["amount"]) for v in variants]
            price = money_to_cents(str(min(prices)))
            compare_prices = [
                float(v["compareAtPrice"]["amount"])
                for v in variants
                if v.get("compareAtPrice")
            ]
        else:
            price = money_to_cents(product["priceRange"]["minVariantPrice"]["amount"])
            compare_prices = []
        if not price or price <= 0:
            raise ValueError(
                f"product {product_id} has no positive price "
                f"(got {product['priceRange']['minVariantPrice']['amount']})"
            )
        through_price = money_to_cents(str(min(compare_prices))) if compare_prices else None

        spu = [
            {
                "spu_id": product_id,
                "spu_product_title": product["title"],
                "spu_detail_page_url": url,
                "spu_main_image_url": main_image,
                "spu_pic_list": images,
                "spu_discounted_price": price,
                "spu_currency_unit": currency,
                "spu_brand_info": product.get("vendor", ""),
                "spu_detail_description": product.get("description", ""),
                "spu_through_price": through_price,
                "spu_category": product.get("productType", ""),
            }
        ]

        # 按题目简化约定：SKC 统一用款式名（商品标题），每个商品一条 SKC。
        skc_id = f"{product_id}_style"
        skc = [
            {
                "spu_id": product_id,
                "skc_id": skc_id,
                "skc_color": product["title"],
                "skc_product_title": product["title"],
                "skc_detail_page_url": url,
                "skc_main_image_url": main_image,
                "skc_pic_list": images,
                "skc_discounted_price": price,
                "skc_currency_unit": currency,
                "skc_through_price": through_price,
            }
        ]

        sku = []
        if not variants:
            variants = [
                {
                    "id": f"gid://shopify/ProductVariant/{product_id}_default",
                    "price": product["priceRange"]["minVariantPrice"],
                }
            ]
        for variant in variants:
            selected_options = {
                opt["name"]: opt["value"]
                for opt in variant.get("selectedOptions", [])
            }
            size_values = [
                value
                for name, value in selected_options.items()
                if name not in NON_SIZE_OPTIONS
            ]
            sku.append(
                {
                    "spu_id": product_id,
                    "skc_id": skc_id,
                    "sku_id": _gid_numeric(variant["id"]),
                    "sku_size": " / ".join(size_values) if size_values else "no size",
                    "sku_image_url": (variant.get("image") or {}).get("url") or main_image,
                    "sku_discounted_price": money_to_cents(variant["price"]["amount"]),
                    "sku_currency_unit": variant["price"]["currencyCode"],
                    "sku_through_price": (
                        money_to_cents(variant["compareAtPrice"]["amount"])
                        if variant.get("compareAtPrice")
                        else None
                    ),
                    "sku_stock_status": (
                        "in stock" if variant.get("availableForSale") else "out of stock"
                    ),
                    "sku_stock_count": (
                        str(variant["quantityAvailable"])
                        if variant.get("quantityAvailable") is not None
                        else ""
                    ),
                }
            )
        return CrawlResult(spu=spu, skc=skc, sku=sku)

    @staticmethod
    def price_to_cents(value):
        return money_to_cents(value)
