"""ShopAIKey image routes, credential lookup, and read-only catalog discovery."""
import json
import math
import os
import re
from html.parser import HTMLParser
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

API = "https://api.shopaikey.com"
PRICE_PAGE = "https://shopaikey.com/models"
NANO_LIMITS = {"nano-banana": 3, "nano-banana-2": 5, "nano-banana-2.1": 5, "nano-banana-pro": 5}
GEMINI_NANO_BANANA_21 = "gemini-nano-banana-2.1"
# These exact model IDs have a per-call price on the public ShopAIKey table.
# Live public data or a price entered for the user's group takes precedence.
PUBLISHED_PRICES = {
    GEMINI_NANO_BANANA_21: 0.210,
    "gpt-image-2.6-sunburst-1k": 0.240,
    "gpt-image-2.6-flare-1k": 0.240,
    "gpt-image-2.6-sunburst-all": 0.252,
    "gpt-image-2.5-flare-all": 0.252,
}
PUBLISHED_PRICE_GROUPS = {GEMINI_NANO_BANANA_21: "Gemini API"}
MODEL_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}\Z")
NO_CHANNEL = re.compile(r"No available channel for model ([a-zA-Z0-9][\w.-]{0,127})", re.IGNORECASE)


def unavailable_model(message):
    match = NO_CHANNEL.search(message)
    return match.group(1) if match else None


def credential(root, cfg):
    name = cfg.get("shopaikey", {}).get("key_env", "SHOPAIKEY_API_KEY")
    if name.startswith("sk-"):
        return name  # Allow existing local configs while users migrate to .env.local.
    if os.environ.get(name):
        return os.environ[name]
    path = root / ".env.local"
    if path.is_file():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            field, _, value = line.partition("=")
            if field.strip() == name:
                return value.strip().strip('"\'')
    return None


def price_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if math.isfinite(value) and value >= 0:
        return float(value)
    return None


def default_model(cfg):
    provider = cfg.get("provider", "google")
    shop = cfg.get("shopaikey", {})
    if provider == "shopaikey_native":
        return provider, shop.get("native_model")
    if provider == "shopaikey_rest":
        return provider, shop.get("rest_model")
    return provider, cfg.get("image_model")


def model_route(model):
    if model in NANO_LIMITS:
        return "shopaikey_rest", NANO_LIMITS[model]
    if model == GEMINI_NANO_BANANA_21:
        return "shopaikey_native", None
    if re.fullmatch(r"gpt-image-[a-zA-Z0-9][a-zA-Z0-9._-]*", model):
        return "shopaikey_openai", 4
    if re.fullmatch(r"gemini-[a-zA-Z0-9.-]+-image(?:-[a-zA-Z0-9.-]+)?", model):
        return "shopaikey_native", None
    return None


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def get(url, headers=None):
    request = Request(url, headers={"User-Agent": "HoSoDiAn-Toolkit/1.0", **(headers or {})})
    with build_opener(NoRedirect).open(request, timeout=5) as response:
        return response.read(5_000_000).decode("utf-8")


class PricingText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.skip = False
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip = True

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.skip = False

    def handle_data(self, data):
        if not self.skip and data.strip():
            self.parts.append(data.strip())


def published_prices(html):
    parser = PricingText()
    parser.feed(html)
    text = " ".join(parser.parts)
    # Only accept explicitly per-call USD figures from a model's pricing card.
    rows = re.findall(
        r"\b([a-zA-Z0-9][\w.-]{0,127})\s+(?:OpenAI|Google|Gemini)\s+"
        r"\d+\s+(?:kênh|channels?)\s+(?:(?:Hoạt động tốt|Operational|Healthy)\s+)?"
        r"(?:Lần|Per call)\s+[\d.,]+\s*[₫đ]\s*\$(\d+(?:\.\d+)?)(?![\d./,])",
        text, re.IGNORECASE,
    )
    return {model: float(price) for model, price in rows if model_route(model)}


def read_model_catalog(path, headers, collection, id_field):
    try:
        payload = json.loads(get(f"{API}{path}", headers))
        rows = payload.get(collection) if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            return set(), {"status": "invalid"}
    except HTTPError as exc:
        return set(), {"status": "http_error", "http_status": exc.code}
    except (URLError, OSError):
        return set(), {"status": "offline"}
    except ValueError:
        return set(), {"status": "invalid"}

    models = set()
    for row in rows:
        model = row.get(id_field) if isinstance(row, dict) else None
        if isinstance(model, str):
            model = model.removeprefix("models/")
            if MODEL_ID.fullmatch(model) and model_route(model):
                models.add(model)
    return models, {"status": "ok"}


def discover(key):
    openai_models, gemini_models = set(), set()
    checks = {"openai": {"status": "no_key"}, "gemini": {"status": "no_key"}}
    prices = {}
    if key:
        openai_models, checks["openai"] = read_model_catalog(
            "/v1/models", {"Authorization": f"Bearer {key}"}, "data", "id",
        )
        gemini_models, checks["gemini"] = read_model_catalog(
            "/v1beta/models", {"x-goog-api-key": key}, "models", "name",
        )
    verified_openai = {model for model in openai_models if model_route(model)[0] != "shopaikey_native"}
    verified_gemini = {model for model in gemini_models if model_route(model)[0] == "shopaikey_native"}
    checks["openai"]["image_models"] = len(verified_openai)
    checks["gemini"]["image_models"] = len(verified_gemini)
    notice = None
    if not key:
        notice = "Chưa cấu hình ShopAIKey API key."
    elif all(check["status"] != "ok" for check in checks.values()):
        notice = "Chưa tải được danh sách model theo key từ ShopAIKey."
    try:
        prices = published_prices(get(PRICE_PAGE))
    except (URLError, OSError, ValueError):
        pass
    return {"available": verified_openai | verified_gemini, "discovered": openai_models | gemini_models,
            "checks": checks, "prices": prices, "notice": notice}
