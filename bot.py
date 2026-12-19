#!/usr/bin/env python3
"""MLP Moon 13 finder.

SERP search -> strict "Moon 13 only" filter -> trust score -> Discord embed.
State (seen URLs, price history, domain-age cache) lives in state.json,
which the GitHub Actions workflow commits back to the repo.

Usage:
    python bot.py            normal run
    python bot.py --test     send one clearly-labelled TEST embed to the webhook
    DRY_RUN=1 python bot.py  search + score, print results, send nothing
"""
import json
import os
import re
import statistics
import sys
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, quote_plus, urlencode, urlparse, urlunparse

import requests

ROOT = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(ROOT, "state.json")
QUERIES_PATH = os.path.join(ROOT, "queries.json")

BD_KEY = os.environ.get("BRIGHTDATA_API_KEY", "")
BD_ZONE = os.environ.get("BRIGHTDATA_ZONE", "")
WEBHOOK = os.environ.get("DISCORD_WEBHOOK_URL", "")
ADMIN_WEBHOOK = os.environ.get("DISCORD_ADMIN_WEBHOOK_URL", "")
SEEN_TTL_HOURS = int(os.environ.get("SEEN_TTL_HOURS", "168"))
MAX_ALERTS_PER_RUN = int(os.environ.get("MAX_ALERTS_PER_RUN", "10"))
MIN_TRUST = int(os.environ.get("MIN_TRUST", "0"))
MAX_RDAP_LOOKUPS = 15
# User-confirmed rebrand: the current domain age does not represent the shop's operating history.
DOMAIN_REBRAND_EXEMPT = {"funtcg.com"}
DRY_RUN = os.environ.get("DRY_RUN") == "1"
US_ONLY = os.environ.get("US_ONLY", "1") == "1"        # only run US-targeted searches, drop China-domestic sites
STRICT_US = os.environ.get("STRICT_US", "1") == "1"    # require a sign the item ships from the US
DEBUG_SERP = os.environ.get("DEBUG_SERP") == "1"       # log the raw shape of search results
MAX_PAGE_CHECKS = int(os.environ.get("MAX_PAGE_CHECKS", "30"))
ALLOW_SOLD_OUT = os.environ.get("ALLOW_SOLD_OUT") == "1"
SHIP_ZIP = os.environ.get("SHIP_ZIP", "").strip()          # ZIP + state is all a shipping quote needs
SHIP_STATE = os.environ.get("SHIP_STATE", "").strip()
SHIP_COUNTRY = os.environ.get("SHIP_COUNTRY", "").strip() or "US"
_est = os.environ.get("SHIP_ESTIMATE_USD", "").strip()
SHIP_ESTIMATE_USD = float(_est) if _est else None          # one flat number overrides the built-in guesses
REJECT_TTL_HOURS = 24
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

# --------------------------------------------------------------------------
# Matching: ONLY Moon 13
# --------------------------------------------------------------------------
CONTEXT_RE = re.compile(r"kayou|mlp|my little pony|\bpony\b|卡游|卡遊|小马|小馬")
EN_RE = re.compile(
    r"\b(?:friendship\s+(?:forever|eternal)\s+)?moon\s*"
    r"(?:(?:vol(?:ume)?\.?\s*)|(?:edition\s*(?:wave\s*)?)|(?:no\.?\s*))?13(?!\d)"
)
VOL13_PONY_RE = re.compile(
    r"\b(?:my\s+little\s+pony|mlp|kayou).{0,60}\b(?:moon\s*)?(?:vol(?:ume)?\.?\s*)?13(?!\d)"
)
CN_RE = re.compile(r"[辉輝]月(?:包|系列)? ?(?:第 ?)?(?:13|十三)(?!\d)")
BRAND_RE = re.compile(r"kayou|卡游|卡遊")
PONY_RE = re.compile(r"pony|mlp|小马|小馬")

# Reject non-product pages, singles/sets, and sold/OOS listings.
NON_LISTING_URL_RE = re.compile(
    r"/(?:search|shop|deals|topics?|wiki|database|guides?|cards?)(?:/|$|[?#])",
    re.I,
)
NON_LISTING_TEXT_RE = re.compile(
    r"\bnew\s*&\s*used\s*deals\b|find great deals|card database|what rarities|rarity guide",
    re.I,
)
SINGLES_OR_SET_RE = re.compile(
    r"\b(?:you\s*pick|pick\s*your|choose\s*one|single\s*cards?|singles?|complete\s*set|"
    r"set\s*of\s*\d+|\d+\s*card\s*set|ungraded|pre\s*owned|used\s*card)\b"
    r"|单卡|散卡|自选|整套|二手",
    re.I,
)
SOLD_OR_OOS_RE = re.compile(
    r"\b(?:sold(?:\s+for)?(?:\s*\$|\b)|sold\s*out|out\s*of\s*stock|unavailable|ended)\b"
    r"|已售|售罄|无货|缺货",
    re.I,
)
BOX_SIGNAL_RE = re.compile(
    r"\b(?:booster\s*box|sealed\s*box|display\s*box|box\s*set|\bbox\b)\b|整盒",
    re.I,
)


def norm(text):
    """NFKC (full-width digits -> ascii), lowercase, separators -> spaces."""
    t = unicodedata.normalize("NFKC", text or "").lower()
    t = re.sub(r"[\-_/·・|,:;()\[\]【】「」*]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def match_moon13(title, desc=""):
    """Return (matched, exact, how). Chinese names are specific enough alone;
    English 'Moon 13' needs a pony/Kayou word nearby to avoid unrelated hits."""
    t = norm(f"{title} {desc}")
    cn = CN_RE.search(t)
    en = (EN_RE.search(t) or VOL13_PONY_RE.search(t)) and CONTEXT_RE.search(t)
    if not (cn or en):
        return False, False, ""
    exact = bool(BRAND_RE.search(t) and PONY_RE.search(t))
    return True, exact, "Chinese name" if cn else "English name"


def rejection_reason(url, title, desc, in_stock=None):
    """Return a skip reason if the item is a non-listing, single/set, or sold/OOS."""
    path = urlparse(url).path.lower()
    combined = norm(f"{title} {desc}")
    if NON_LISTING_URL_RE.search(path) or NON_LISTING_TEXT_RE.search(combined):
        return "non-listing/category/database page"
    # Allow explicit sealed booster boxes even if they mention "cards",
    # but drop "you pick", singles, and multi-card sets.
    if SINGLES_OR_SET_RE.search(combined) and not (
        BOX_SIGNAL_RE.search(combined) and "you pick" not in combined and "choose one" not in combined
    ):
        return "singles/set/used listing"
    if not ALLOW_SOLD_OUT:
        if in_stock is False:
            return "sold out"
        if SOLD_OR_OOS_RE.search(combined):
            return "sold/OOS listing"
    return None


# --------------------------------------------------------------------------
# Trust scoring
# --------------------------------------------------------------------------
BLOCKED_LABELS = {
    "youtube", "youtu", "reddit", "pinterest", "facebook", "instagram", "tiktok",
    "twitter", "x", "bilibili", "xiaohongshu", "zhihu", "wikipedia", "baidu",
    "weibo", "tumblr", "quora", "fandom",
}

GOOGLE_LABELS = {"google", "googleusercontent", "gstatic", "googleadservices", "goo"}

# Chinese domestic marketplaces: sellers there ship within China
CN_DOMESTIC_LABELS = {
    "taobao", "tmall", "jd", "goofish", "xianyu", "1688", "yangkeduo", "pinduoduo",
    "dewu", "douyin", "kuaishou", "alibaba", "weidian", "youzan",
}

US_SHIP_RE = re.compile(
    r"ships? from (?:the )?(?:us|usa|u\.s\.a?\.?|united states)\b"
    r"|(?:us|usa|u\.s\.) warehouse|from (?:our )?(?:us|usa) warehouse"
    r"|(?:us|usa) seller|fast (?:us|usa) shipping|ships? domestically"
    r"|(?:item location|located in)[:\s]{1,3}(?:[a-z .]{0,30}, ?)?(?:united states|usa)\b"
    r"|美国仓|美国现货|美国发货|美国直发|美仓|美国本土"
)
CN_SHIP_RE = re.compile(
    r"ships? from\s*:?\s*(?:china|hong kong|shenzhen|guangzhou|hk)\b"
    r"|shipping from\s*:?\s*(?:china|hong kong|hk)\b|china warehouse"
    r"|(?:item location|located in|ships? from)[:\s]{1,3}(?:[a-z .]{0,30}, ?)?(?:china|hong kong|hk)\b"
    r"|国内发货|国内现货|大陆发货"
)
# Explicit non-US origin signals. Unknown/ambiguous wording is NOT treated as non-US.
NON_US_SHIP_RE = re.compile(
    r"ships? from (?:japan|korea|south korea|taiwan|singapore|malaysia|thailand|vietnam|india|"
    r"australia|new zealand|canada|mexico|united kingdom|uk|england|germany|france|italy|spain|"
    r"netherlands|poland|sweden|turkey|uae|united arab emirates)\b"
    r"|shipping from (?:japan|korea|south korea|taiwan|singapore|malaysia|thailand|vietnam|india|"
    r"australia|new zealand|canada|mexico|united kingdom|uk|germany|france|italy|spain|netherlands)\b"
    r"|(?:item location|located in)[:\s]{1,3}(?:[a-z .]{0,30}, ?)?(?:japan|korea|south korea|taiwan|"
    r"singapore|malaysia|thailand|vietnam|india|australia|new zealand|canada|mexico|united kingdom|"
    r"uk|england|germany|france|italy|spain|netherlands|poland|sweden|turkey|uae)\b"
)

# label (second-level domain name, any TLD) -> (points, note)
MARKETPLACES = {
    "ebay": (12, "eBay: buyer protection"),
    "amazon": (10, "Amazon"),
    "tcgplayer": (10, "TCGplayer"),
    "tmall": (10, "Tmall: official-store marketplace"),
    "jd": (8, "JD.com"),
    "mercari": (8, "Mercari: buyer protection"),
    "aliexpress": (6, "AliExpress: buyer protection, many 3rd-party sellers"),
    "buyee": (6, "Buyee proxy-shopping service"),
    "zenmarket": (6, "ZenMarket proxy-shopping service"),
    "etsy": (4, "Etsy: mixed seller quality"),
    "whatnot": (4, "Whatnot"),
    "shopee": (4, "Shopee"),
    "taobao": (4, "Taobao: mixed seller quality"),
    "goofish": (0, "Xianyu: peer-to-peer, no strong protection"),
    "yangkeduo": (0, "Pinduoduo"),
    "1688": (0, "1688: wholesale"),
}

TWO_LEVEL_SUFFIXES = {
    "co.uk", "org.uk", "com.au", "com.cn", "net.cn", "com.tw", "com.hk",
    "co.jp", "or.jp", "com.sg", "com.br", "co.kr", "co.nz", "com.my",
}

BAD_WORDS_RE = re.compile(
    r"\b(proxy|proxies|replica|fake|bootleg|custom|fan ?made|unofficial|reprint|counterfeit)\b"
    r"|高仿|仿制|仿製|自制|自製|同人|盗版|盜版"
)

COUNTERFEIT_COMPLAINT_RE = re.compile(
    r"\b(counterfeit|fake|bootleg|knockoff|recaster|not authentic|inauthentic)\b"
)

PRICE_RE = re.compile(
    r"(hk\$|hkd|us\$|usd|\$|¥|rmb|cny|€|£)\s?(\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)"
    r"|(\d+(?:\.\d{1,2})?)\s?(元|usd|hkd|rmb|cny)"
)

TYPE_PATTERNS = [
    ("case", re.compile(r"\bcase\b|整箱|原箱")),
    ("box", re.compile(r"\bbox\b|booster box|display|整盒|盒")),
    ("pack", re.compile(r"\bpacks?\b|单包|散包")),
    ("single", re.compile(r"\bsingles?\b|单卡|散卡")),
]


def registrable_domain(host):
    host = host.lower().split(":")[0]
    if host.startswith("www."):
        host = host[4:]
    parts = host.split(".")
    if len(parts) >= 3 and ".".join(parts[-2:]) in TWO_LEVEL_SUFFIXES:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


def domain_label(host):
    return registrable_domain(host).split(".")[0]


def extract_price(text, host=""):
    """Return (amount, currency) from snippet text, or (None, None)."""
    m = PRICE_RE.search(text.lower() if text else "")
    if not m:
        return None, None
    sym = (m.group(1) or m.group(4) or "").lower()
    raw = m.group(2) or m.group(3)
    try:
        amount = float(raw.replace(",", ""))
    except (TypeError, ValueError):
        return None, None
    if sym in ("hk$", "hkd"):
        cur = "HKD"
    elif sym in ("$", "us$", "usd"):
        cur = "HKD" if host.endswith(".hk") else "USD"
    elif sym in ("¥", "rmb", "cny", "元"):
        cur = "JPY" if host.endswith(".jp") else "CNY"
    elif sym == "€":
        cur = "EUR"
    elif sym == "£":
        cur = "GBP"
    else:
        return None, None
    return amount, cur


def product_type(text):
    t = norm(text)
    for name, rx in TYPE_PATTERNS:
        if rx.search(t):
            return name
    return None


def parse_dt(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def domain_age_days(domain, state, now, budget):
    """Domain age via the free RDAP bootstrap (no key). None if unknown.
    budget is a one-item list used as a per-run lookup counter."""
    cache = state["domains"].get(domain)
    if cache:
        age = cache.get("age_days")
        checked = parse_dt(cache["checked"])
        if age is not None or (now - checked) < timedelta(days=7):
            return age
    if budget[0] <= 0:
        return cache.get("age_days") if cache else None
    budget[0] -= 1
    age = None
    try:
        r = requests.get(
            f"https://rdap.org/domain/{domain}",
            headers={"Accept": "application/rdap+json"},
            timeout=8,
        )
        if r.ok:
            for ev in r.json().get("events", []):
                if ev.get("eventAction") == "registration":
                    age = (now - parse_dt(ev["eventDate"])).days
                    break
    except Exception:
        pass
    state["domains"][domain] = {"age_days": age, "checked": now.isoformat()}
    return age


# --------------------------------------------------------------------------
# eBay HTML scraper seller trust (no API keys required)
# --------------------------------------------------------------------------
def scrape_ebay_seller_from_html(html, plain_text=""):
    """Best-effort seller extraction from eBay item HTML without OAuth keys.

    Returns a dict with: verified, username, feedback_pct, feedback_score,
    account_age_note, counterfeit_complaints, ship_origin.
    """
    if not html:
        return {"verified": False, "error": "empty page"}

    pct = None
    for rx in (
        r'"positiveFeedbackPercentage"\s*:\s*"?([0-9]+(?:\.[0-9]+)?)"?',
        r"([0-9]{2,3}(?:\.[0-9]+)?)\s*%\s*positive(?:\s*feedback)?",
    ):
        m = re.search(rx, html, re.I)
        if m:
            pct = to_float(m.group(1))
            if pct is not None:
                break

    score = None
    for rx in (
        r'"feedbackScore"\s*:\s*([0-9]+)',
        r'"sellerFeedbackScore"\s*:\s*([0-9]+)',
        r"\(([0-9,]+)\s*(?:feedback|ratings|reviews)\)",
    ):
        m = re.search(rx, html, re.I)
        if m:
            val = to_float(m.group(1))
            if val is not None:
                score = int(val)
                break

    username = None
    m = re.search(r'"sellerUserName"\s*:\s*"([^"]+)"', html)
    if m:
        username = m.group(1)

    age_note = None
    m = re.search(
        r"(?:member since|seller since|joined)\s*([a-z]{3,9}\s+\d{4}|\d{4})",
        plain_text or html,
        re.I,
    )
    if m:
        age_note = f"since {m.group(1)}"

    loc = None
    m = re.search(r'"itemLocation"\s*:\s*\{[^}]*?"country"\s*:\s*"([^"]+)"', html)
    if m:
        loc = m.group(1)

    verified = any(x is not None for x in (pct, score, username, age_note))
    return {
        "verified": verified,
        "username": username,
        "feedback_pct": pct,
        "feedback_score": score,
        "account_age_note": age_note,
        "counterfeit_complaints": bool(COUNTERFEIT_COMPLAINT_RE.search(plain_text or "")),
        "ship_origin": loc,
        "source": "html_scraper",
    }


def score_ebay_seller(info):
    """Score eBay seller reputation separately from product/listing claims.

    Caps high scores so 100% feedback alone does not produce 100/100 trust.
    Returns (delta, reasons_list).
    """
    if not info or not info.get("verified"):
        return 0, ["eBay seller info unverified (0; scraped fields unavailable)"]
    delta, reasons = 0, []
    pct = info.get("feedback_pct")
    count = info.get("feedback_score")
    if isinstance(pct, (int, float)):
        if pct >= 99.0:
            delta += 8
            reasons.append(f"eBay seller feedback {pct:.1f}% (+8; scraped)")
        elif pct >= 98.0:
            delta += 4
            reasons.append(f"eBay seller feedback {pct:.1f}% (+4; slightly lower, scraped)")
        elif pct >= 95.0:
            delta -= 6
            reasons.append(f"eBay seller feedback {pct:.1f}% (-6; moderate concern, scraped)")
        else:
            delta -= 18
            reasons.append(f"eBay seller feedback {pct:.1f}% (-18; below 95%, scraped)")
    if isinstance(count, int):
        if count < 25:
            delta -= 6
            reasons.append(f"low eBay feedback count ({count}) (-6; lower confidence)")
        elif count >= 500:
            delta += 3
            reasons.append(f"established eBay feedback volume ({count}) (+3)")
    if info.get("account_age_note"):
        reasons.append(f"eBay account age: {info['account_age_note']} (scraped)")
    if info.get("counterfeit_complaints"):
        delta -= 25
        reasons.append("counterfeit/authenticity complaints noted (-25)")
    return delta, reasons


def score_listing(item, state, now, rdap_budget):
    """Rule-based 0-100 score from what a search snippet, page, and seller data tell us."""
    score, reasons = 50, []
    url = item["url"]
    host = urlparse(url).netloc.lower()
    domain = registrable_domain(host)
    label = domain_label(host)

    if url.startswith("http://"):
        score -= 15
        reasons.append("no HTTPS (-15)")

    if label in MARKETPLACES:
        pts, note = MARKETPLACES[label]
        score += pts
        reasons.append(f"{note} ({pts:+d})")
    else:
        if domain in DOMAIN_REBRAND_EXEMPT:
            reasons.append("domain age excluded: known rebrand (seller history not inferred from domain)")
        else:
            age = domain_age_days(domain, state, now, rdap_budget)
            if age is None:
                reasons.append("independent shop, domain age unknown (0)")
            elif age < 90:
                score -= 5
                reasons.append(f"domain registered {age} days ago (-5; weak signal only)")
            elif age < 365:
                score -= 2
                reasons.append(f"domain registered under 1 year ago (-2; weak signal only)")
            elif age >= 1095:
                score += 3
                reasons.append(f"domain registered {age // 365}+ years ago (+3; not seller-age verification)")
            else:
                score += 1
                reasons.append("domain registered 1-3 years ago (+1; weak signal only)")

    if label == "ebay":
        seller_delta, seller_reasons = score_ebay_seller(item.get("seller_info"))
        score += seller_delta
        reasons.extend(seller_reasons)

    if item["exact"]:
        score += 8
        reasons.append("full product name matches (+8)")

    text = f"{item['title']} {item['desc']}"
    if BAD_WORDS_RE.search(norm(text)) or BAD_WORDS_RE.search(text):
        score -= 25
        reasons.append("proxy/replica/custom-style wording (-25)")

    if item.get("us"):
        score += 15
        reasons.append("mentions US warehouse/shipping (+15)")
    if item.get("cn"):
        score -= 25
        reasons.append("mentions shipping from China (-25)")

    # These are seller/page claims, not independently verified guarantees.
    claims = item.get("claims", {})
    if claims.get("licensed"):
        score += 4
        reasons.append("listing states officially licensed (+4; seller claim)")
    if claims.get("sealed"):
        score += 3
        reasons.append("listing states factory sealed (+3; seller claim)")

    price, cur = item.get("price"), item.get("currency")
    if not isinstance(price, (int, float)) or not price:
        price, cur = extract_price(f"{text} {item.get('price_text', '')}", host)
    ptype = item.get("ptype") or product_type(text)
    item["price"], item["currency"], item["ptype"] = price, cur, ptype
    if price and cur and ptype:
        hist = state["prices"].get(f"{cur}:{ptype}", [])
        if len(hist) >= 8:
            ratio = price / statistics.median(hist)
            if ratio < 0.4:
                score -= 25
                reasons.append(f"price far below usual {ptype} price (-25)")
            elif ratio < 0.6:
                score -= 10
                reasons.append(f"price well below usual {ptype} price (-10)")
            elif ratio <= 1.5:
                score += 8
                reasons.append(f"price in the usual {ptype} range (+8)")
            else:
                reasons.append(f"price above usual {ptype} range (0)")
        else:
            reasons.append("not enough price history yet (0)")

    # Cap at 95 so 100% feedback or snippet claims never imply guaranteed safety.
    item["trust"] = max(0, min(95, score))
    item["reasons"] = reasons
    return item


LD_RE = re.compile(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.S | re.I)
FREE_RE = re.compile(r"free (?:us |usa |standard |domestic )?shipping")
FREE_THRESH_RE = re.compile(r"free (?:us |usa |standard |domestic )?shipping[^.$]{0,40}\$\s?(\d{2,4})")
ESTIMATES = {"case": 20.0, "box": 8.0, "pack": 4.5, "single": 4.5}  # rough guesses, USD


def fetch_html(url):
    try:
        r = requests.get(url, timeout=8, stream=True,
                         headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
        if not r.ok:
            return ""
        return r.raw.read(400_000, decode_content=True).decode("utf-8", "ignore")
    except Exception:
        return ""


def walk_json(obj):
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from walk_json(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from walk_json(v)


def to_float(v):
    try:
        return float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def parse_jsonld(html):
    """(price, currency, shipping_cost, in_stock) from schema.org JSON-LD."""
    price = cur = ship = stock = None
    for m in LD_RE.finditer(html):
        try:
            data = json.loads(m.group(1))
        except Exception:
            continue
        for d in walk_json(data):
            types = d.get("@type")
            types = types if isinstance(types, list) else [types]
            if any(t in ("Offer", "AggregateOffer") for t in types):
                raw = d.get("price")
                if raw in (None, ""):
                    raw = d.get("lowPrice")
                p = to_float(raw)
                if p is not None and price is None:
                    price, cur = p, (d.get("priceCurrency") or "").upper() or None
                av = str(d.get("availability") or "").lower()
                if stock is None and av:
                    if "outofstock" in av or "soldout" in av:
                        stock = False
                    elif "instock" in av or "limitedavailability" in av:
                        stock = True
            sr = d.get("shippingRate")
            if isinstance(sr, dict) and ship is None:
                ship = to_float(sr.get("value"))
    return price, cur, ship, stock


def parse_meta_price(html):
    price = cur = None
    for tag in re.findall(r"<meta\b[^>]*>", html, flags=re.I):
        attrs = {k.lower(): v for k, v in re.findall(r'([\w:-]+)=["\']([^"\']*)["\']', tag)}
        name = (attrs.get("property") or attrs.get("name") or "").lower()
        if name in ("og:price:amount", "product:price:amount") and price is None:
            price = to_float(attrs.get("content"))
        elif name in ("og:price:currency", "product:price:currency") and cur is None:
            cur = (attrs.get("content") or "").upper() or None
    return price, cur


def shopify_currency(html):
    """Read the storefront's active currency; never silently assume USD."""
    patterns = (
        r'shopify\.currency\s*=\s*\{[^}]*?["\']active["\']\s*:\s*["\']([A-Z]{3})["\']',
        r'["\']currency_code["\']\s*:\s*["\']([A-Z]{3})["\']',
        r'["\']priceCurrency["\']\s*:\s*["\']([A-Z]{3})["\']',
    )
    for pattern in patterns:
        m = re.search(pattern, html, flags=re.I)
        if m:
            return m.group(1).upper()
    if "funtcg.com" in html.lower() and re.search(r"region and language.{0,500}\bHKD\b", html, re.I | re.S):
        return "HKD"
    return None


def shopify_info(url, html):
    """Return every Shopify variant so box and case options become separate listings."""
    p = urlparse(url)
    m = re.match(r"^/(?:[a-z]{2}(?:-[a-z]{2})?/)?products/([^/?#]+)", p.path)
    if not m or "shopify" not in html.lower():
        return None
    origin = f"{p.scheme}://{p.netloc}"
    try:
        r = requests.get(f"{origin}/products/{m.group(1)}.js", timeout=8, headers={"User-Agent": UA})
        r.raise_for_status()
        d = r.json()
    except Exception:
        return None
    variants = d.get("variants") or []
    if not variants:
        return None
    parsed = []
    for v in variants:
        raw_price = v.get("price")
        price = raw_price / 100 if isinstance(raw_price, int) else to_float(raw_price)
        parsed.append({
            "variant_id": v.get("id"),
            "title": (v.get("public_title") or v.get("title") or "Default").strip(),
            "price": price,
            "available": bool(v.get("available")),
        })
    return {"origin": origin, "variants": parsed}


def localized_variant_price_usd(url, variant_id):
    """Attempt to retrieve US-market USD pricing from Shopify localization.

    Returns None when USD localization cannot be verified so callers display
    the original storefront currency instead of guessing an exchange rate.
    """
    p = urlparse(url)
    path = p.path
    query = dict(parse_qsl(p.query, keep_blank_values=True))
    query["variant"] = str(variant_id)
    return_to = path + "?" + urlencode(query)
    session = requests.Session()
    session.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    try:
        session.get(f"{p.scheme}://{p.netloc}/?country=US", timeout=10)
        loc = session.post(f"{p.scheme}://{p.netloc}/localization",
                           data={"country_code": "US", "return_to": return_to},
                           timeout=10, allow_redirects=True)
        if not loc.ok:
            return None
        page = session.get(f"{p.scheme}://{p.netloc}{return_to}", timeout=10)
        if not page.ok:
            return None
        price, cur, _, _ = parse_jsonld(page.text)
        mprice, mcur = parse_meta_price(page.text)
        if cur == "USD" and price is not None:
            return price
        if mcur == "USD" and mprice is not None:
            return mprice
    except Exception:
        return None
    return None


def shopify_shipping(origin, variant_id):
    """Ask the store's own cart shipping estimator for rates to SHIP_ZIP.
    Uses a throwaway cart session; nothing is purchased or saved. Returns [(name, cost)] or []."""
    try:
        s = requests.Session()
        s.headers.update({"User-Agent": UA})
        if not s.post(f"{origin}/cart/add.js", json={"id": variant_id, "quantity": 1}, timeout=8).ok:
            return []
        r = s.get(f"{origin}/cart/shipping_rates.json", timeout=10, params={
            "shipping_address[zip]": SHIP_ZIP,
            "shipping_address[province]": SHIP_STATE,
            "shipping_address[country]": SHIP_COUNTRY,
        })
        if not r.ok:
            return []
        return [(x.get("name", "shipping"), float(x["price"]))
                for x in r.json().get("shipping_rates", []) if "price" in x]
    except Exception:
        return []


def inspect_funtcg_policy(url):
    """Read FUNTCG's linked store policy for seller-wide claims and shipping details.

    These are seller statements, not independent verification or proof of dispatch origin.
    """
    if registrable_domain(urlparse(url).netloc) != "funtcg.com":
        return {}
    policy_url = "https://funtcg.com/pages/shipping-information-ddp-delivery-tax-duty-included"
    html = fetch_html(policy_url)
    if not html:
        return {}
    clean = re.sub(r"<(style|script).*?</\1>", " ", html, flags=re.S | re.I)
    clean = re.sub(r"<[^>]+>", " ", clean)
    t = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", clean)).lower()
    return {
        "licensed": bool(re.search(r"officially licensed|official license|licensed", t)),
        "sealed": bool(re.search(r"factory[ -]?sealed", t)),
        "shipping_method": "Air Express Worldwide" if re.search(r"air express", t) else None,
        "shipping_note": "HK$200 flat-rate worldwide shipping (seller-stated)",
        "seller_contact_hk": bool(re.search(r"\+852|hong kong", t)),
    }


def inspect_listing(url):
    """Fetch the listing page (best effort) and pull out ship-from signals, price,
    shipping cost and stock. Any failure just leaves fields empty."""
    out = {
        "us": False, "cn": False, "non_us": False, "price": None, "currency": None,
        "ship_cost": None, "ship_note": "", "ship_source": None, "ship_origin": None,
        "in_stock": None, "shopify": None, "multi": 0, "seller_info": None,
    }
    html = fetch_html(url)
    if not html:
        return out
    text = re.sub(r"<(style|script).*?</\1>", " ", html, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    t = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text)).lower()

    domain = registrable_domain(urlparse(url).netloc.lower())
    if domain.startswith("ebay."):
        out["seller_info"] = scrape_ebay_seller_from_html(html, t)

    out["us"], out["cn"] = bool(US_SHIP_RE.search(t)), bool(CN_SHIP_RE.search(t))
    origin_match = re.search(
        r"(?:ships? from|shipping from|item location|located in)\s*[:\-]?\s*"
        r"(?:the\s+)?(hong kong|hk|china|shenzhen|guangzhou|united states|usa|us)\b", t
    )
    if origin_match:
        raw_loc = origin_match.group(1).lower()
        out["ship_origin"] = "HK" if raw_loc == "hk" else raw_loc.title()
    elif (out.get("seller_info") or {}).get("ship_origin"):
        out["ship_origin"] = out["seller_info"]["ship_origin"]

    claim_text = t + " " + html.lower()
    out["claims"] = {
        "licensed": bool(re.search(r"officially licensed|official license|officially authorised|officially authorized|officially-licensed", claim_text)),
        "sealed": bool(re.search(r"factory[ -]?sealed|factory sealed", claim_text)),
    }
    carrier = re.search(r"air\s*express\s*worldwide", claim_text, re.I)
    out["shipping_method"] = "Air Express Worldwide" if carrier else None
    out["non_us"] = bool(NON_US_SHIP_RE.search(t)) or out["cn"]

    price, cur, ship, stock = parse_jsonld(html)
    mprice, mcur = parse_meta_price(html)
    if price is None:
        price, cur = mprice, mcur
    elif cur is None:
        cur = mcur
    cur = (cur or shopify_currency(html) or "").upper() or None

    sh = shopify_info(url, html)
    if sh:
        out["shopify"] = {"origin": sh["origin"], "variants": sh["variants"]}
        available = [v for v in sh["variants"] if v["available"]]
        selected = available[0] if available else sh["variants"][0]
        out["multi"] = len(sh["variants"])
        stock = bool(available)
        if selected["price"] is not None:
            price = selected["price"]

    if ship is not None:
        out["ship_cost"], out["ship_source"] = ship, "page"
    else:
        m = FREE_THRESH_RE.search(t)
        if m:
            thr = float(m.group(1))
            if price and cur in (None, "USD") and price >= thr:
                out.update(ship_cost=0.0, ship_source="page", ship_note=f"free over ${thr:g}")
            else:
                out["ship_note"] = f"store offers free shipping over ${thr:g}"
        elif FREE_RE.search(t):
            out.update(ship_cost=0.0, ship_source="page", ship_note="page says free shipping")
    out.update(price=price, currency=cur, in_stock=stock)
    policy = inspect_funtcg_policy(url)
    if policy:
        out["claims"] = {
            **out.get("claims", {}),
            "licensed": out.get("claims", {}).get("licensed", False) or policy.get("licensed", False),
            "sealed": out.get("claims", {}).get("sealed", False) or policy.get("sealed", False),
        }
        out["shipping_method"] = out.get("shipping_method") or policy.get("shipping_method")
        out["shipping_note"] = policy.get("shipping_note")
        out["seller_contact_hk"] = policy.get("seller_contact_hk", False)
    return out


def estimate_shipping(ptype):
    if SHIP_ESTIMATE_USD is not None:
        return SHIP_ESTIMATE_USD
    return ESTIMATES.get(ptype, 7.0)


def expand_variants(item):
    """Split Shopify variant options into independently priced product listings."""
    sh = item.get("shopify") or {}
    variants = sh.get("variants") or []
    if len(variants) <= 1:
        return [item]
    expanded = []
    for variant in variants:
        vtitle = variant.get("title") or "Variant"
        if (product_type(vtitle) == "case" or
                re.search(r"\bcase\b|\bcarton\b|36\s*boxes?", norm(vtitle))):
            continue
        v = dict(item)
        v["title"] = f"{item.get('title', 'Moon 13')} — {vtitle}"
        v["price"] = variant.get("price")
        v["currency"] = item.get("currency") or "UNKNOWN"
        if v["currency"] != "USD" and variant.get("variant_id"):
            us_price = localized_variant_price_usd(item["url"], variant["variant_id"])
            if us_price is not None:
                v["price"], v["currency"] = us_price, "USD"
                v["price_source"] = "Shopify US market price"
            else:
                v["price_source"] = f"storefront currency ({v['currency']}; USD unverified)"
        v["in_stock"] = bool(variant.get("available"))
        v["shopify"] = {"origin": sh.get("origin"), "variant_id": variant.get("variant_id")}
        v["variant_title"] = vtitle
        v["multi"] = 0
        v["url"] = add_variant_to_url(item["url"], variant.get("variant_id"))
        v["key"] = canonical(v["url"])
        v["ptype"] = product_type(vtitle) or product_type(v["title"])
        expanded.append(v)

    def priority(v):
        kind = product_type(f"{v.get('variant_title', '')} {v.get('title', '')}")
        return {"box": 0, "case": 1, "pack": 2, "single": 3}.get(kind, 4)

    return sorted(expanded, key=priority)


def add_variant_to_url(url, variant_id):
    if not variant_id:
        return url
    p = urlparse(url)
    q = dict(parse_qsl(p.query, keep_blank_values=True))
    q["variant"] = str(variant_id)
    return urlunparse((p.scheme, p.netloc, p.path, p.params, urlencode(q), p.fragment))


def finalize_shipping(item):
    """Best shipping figure: store quote to SHIP_ZIP > what the page says > rough estimate."""
    sh = item.get("shopify")
    if SHIP_ZIP and sh and sh.get("variant_id"):
        rates = shopify_shipping(sh["origin"], sh["variant_id"])
        if rates:
            name, cost = min(rates, key=lambda x: x[1])
            item.update(ship_cost=cost, ship_source="quoted", ship_note=name)
            return
    if item.get("ship_cost") is None and item.get("currency") in (None, "USD"):
        item["ship_cost"] = estimate_shipping(item.get("ptype"))
        item["ship_source"] = "estimate"


# --------------------------------------------------------------------------
# Search (Bright Data SERP API)
# --------------------------------------------------------------------------
def serp(query, hl, gl, page=0):
    url = f"https://www.google.com/search?q={quote_plus(query)}&hl={hl}&gl={gl}&brd_json=1"
    if page:
        url += f"&start={page * 10}"
    body = {"zone": BD_ZONE, "url": url, "format": "raw"}
    headers = {"Authorization": f"Bearer {BD_KEY}", "Content-Type": "application/json"}
    last = None
    for attempt in range(3):
        try:
            r = requests.post("https://api.brightdata.com/request", json=body, headers=headers, timeout=90)
            if r.status_code == 429 or r.status_code >= 500:
                raise requests.HTTPError(f"{r.status_code}")
            r.raise_for_status()
            text = (r.text or "").strip()
            if not text:
                raise ValueError("empty SERP response body")
            return json.loads(text)
        except Exception as e:  # network, 429/5xx, empty/non-JSON body
            last = e
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"SERP failed for {query!r}: {last}")


def unwrap_google(link):
    """Real destination for a Google redirect link; None for Google-owned pages."""
    p = urlparse(link)
    if domain_label(p.netloc) in GOOGLE_LABELS:
        if p.path == "/url":
            q = dict(parse_qsl(p.query))
            dest = q.get("q") or q.get("url") or ""
            if dest.startswith("http") and domain_label(urlparse(dest).netloc) not in GOOGLE_LABELS:
                return dest
        return None
    return link


def pick_url(it):
    """Return a merchant URL, never a Google search/shopping URL."""
    preferred = {"link", "url", "original_link", "product_link", "merchant_link",
                 "offer_link", "seller_link", "website", "product_url"}
    found = []

    def walk(value):
        if isinstance(value, dict):
            for key, child in value.items():
                if key.lower() in preferred and isinstance(child, str) and child.startswith("http"):
                    found.append(child)
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    walk(it)
    for candidate in found:
        real = unwrap_google(candidate)
        if real and domain_label(urlparse(real).netloc) not in GOOGLE_LABELS:
            return real
    return None


def debug_dump(query, data):
    keys = list(data)[:20] if isinstance(data, dict) else type(data).__name__
    print(f"[debug] query={query!r} keys={keys}")
    if isinstance(data, dict):
        for key in ("organic", "shopping", "popular_products"):
            for it in (data.get(key) or [])[:2]:
                print(f"[debug] {key}: {json.dumps(it, ensure_ascii=False)[:300]}")


def extract_results(data):
    """Pull listings out of Bright Data's parsed Google JSON, defensively."""
    out = []
    if not isinstance(data, dict):
        return out
    for key in ("organic", "shopping", "popular_products"):
        for it in data.get(key) or []:
            if not isinstance(it, dict):
                continue
            link = pick_url(it)
            if not link:
                continue
            out.append({
                "url": link,
                "title": it.get("title") or it.get("name") or "",
                "desc": it.get("description") or it.get("snippet") or "",
                "price_text": str(it.get("price") or ""),
            })
    return out


TRACKING = {"gclid", "fbclid", "ref", "ref_", "spm", "msclkid", "mc_cid", "mc_eid", "srsltid"}


def canonical(url):
    p = urlparse(url)
    q = [(k, v) for k, v in parse_qsl(p.query)
         if not k.lower().startswith("utm_") and k.lower() not in TRACKING]
    return urlunparse((p.scheme, p.netloc.lower(), p.path.rstrip("/"), "", urlencode(q), ""))


# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------
def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            s = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        s = {}
    s.setdefault("seen", {})
    s.setdefault("prices", {})
    s.setdefault("domains", {})
    s.setdefault("rejected", {})
    return s


def save_state(state):
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1, sort_keys=True)


def expire_seen(state, now):
    cutoff = now - timedelta(hours=SEEN_TTL_HOURS)
    state["seen"] = {u: t for u, t in state["seen"].items() if parse_dt(t) > cutoff}
    rcut = now - timedelta(hours=REJECT_TTL_HOURS)
    state["rejected"] = {u: t for u, t in state["rejected"].items() if parse_dt(t) > rcut}


# --------------------------------------------------------------------------
# Discord
# --------------------------------------------------------------------------
def fmt_money(v, cur):
    if cur == "USD":
        return f"${v:,.2f}"
    return f"{v:,.2f} {cur or ''}".strip()


def ship_text(item):
    c, src, note = item.get("ship_cost"), item.get("ship_source"), item.get("ship_note")
    if c is None:
        return note or "unknown, check at checkout"
    money = "Free" if c == 0 else f"${c:,.2f}"
    if src == "quoted":
        return f"{money} ({note}, quoted to your ZIP)"
    if src == "estimate":
        return f"~{money} (rough estimate)"
    extra = f", {note}" if note else ""
    return f"{money} (from listing{extra}; verify)"


def est_total(item):
    p, c = item.get("price"), item.get("ship_cost")
    if not p or c is None or item.get("currency") != "USD":
        return None
    approx = "≈ " if item.get("ship_source") in ("estimate", "page") else ""
    return f"{approx}${p + c:,.2f}"


def build_embed(item):
    score = item["trust"]
    if score >= 75:
        color, tag = 0x2ECC71, "🟢 Looks good"
    elif score >= 50:
        color, tag = 0xF1C40F, "🟡 Mixed signals"
    else:
        color, tag = 0xE74C3C, "🔴 Be careful"
    host = urlparse(item["url"]).netloc.replace("www.", "")
    price, cur = item.get("price"), item.get("currency")
    if price:
        price_val = fmt_money(price, cur)
        if item.get("variant_title"):
            price_val += f" ({item['variant_title']})"
        if item.get("price_source"):
            price_val += f" · {item['price_source']}"
    else:
        price_val = "not found, check the listing"
    fields = [
        {"name": "Price", "value": price_val, "inline": True},
        {"name": "Shipping", "value": ship_text(item)[:200], "inline": True},
    ]
    total = est_total(item)
    if total:
        fields.append({"name": "Est. total (before tax)", "value": total, "inline": True})
    fields += [
        {"name": "Trust score", "value": f"**{score}/100**  {tag}", "inline": True},
        {"name": "Source", "value": host[:100], "inline": True},
        {
            "name": "Shipping origin",
            "inline": True,
            "value": (
                ("⛔ Confirmed non-US — " + str(item.get("ship_origin") or "origin not specified"))
                if item.get("ship_status") == "confirmed_non_us"
                else ("✅ Confirmed US — " + str(item.get("ship_origin") or "United States"))
                if item.get("ship_status") == "confirmed_us"
                else ("⚠️ Unverified" + (" — page mentions " + str(item.get("ship_origin")) if item.get("ship_origin") else " — shipping origin unavailable"))
            ),
        },
    ]

    seller = item.get("seller_info") or {}
    if "ebay" in host:
        if seller.get("verified"):
            pct = seller.get("feedback_pct")
            cnt = seller.get("feedback_score")
            age = seller.get("account_age_note")
            s_parts = []
            if pct is not None:
                s_parts.append(f"{pct:.1f}% positive")
            if cnt is not None:
                s_parts.append(f"{cnt:,} ratings")
            if age:
                s_parts.append(f"age: {age}")
            s_val = " · ".join(s_parts) if s_parts else "Scraped"
        else:
            s_val = "Unverified (scraped fields unavailable)"
        fields.append({"name": "eBay seller", "value": s_val[:200], "inline": False})

    claims = item.get("claims", {})
    claim_text = []
    if claims.get("licensed"):
        claim_text.append("Officially licensed (seller claim)")
    if claims.get("sealed"):
        claim_text.append("Factory sealed (seller claim)")
    if item.get("shipping_method"):
        claim_text.append(f"Shipping method: {item['shipping_method']}")
    if item.get("shipping_note"):
        claim_text.append(item["shipping_note"])
    if item.get("seller_contact_hk"):
        claim_text.append("Seller lists Hong Kong contact details; dispatch origin not independently confirmed")
    if claim_text:
        fields.append({"name": "Listing claims / delivery", "value": " • ".join(claim_text)[:200], "inline": False})
    if item.get("in_stock") is not None:
        fields.append({"name": "Stock", "inline": True,
                       "value": "✅ in stock" if item["in_stock"] else "⛔ appears sold out"})
    fields.append({"name": "Why this score",
                   "value": "\n".join("• " + r for r in item["reasons"])[:1000] or "-"})
    return {
        "title": (item["title"] or host)[:250],
        "url": item["url"],
        "description": (item["desc"] or "")[:300],
        "color": color,
        "fields": fields,
        "footer": {"text": f"Score uses search-snippet and page data • matched {item['how']}"},
    }


def post_discord(webhook, payload):
    for _ in range(4):
        r = requests.post(webhook, json=payload, timeout=20)
        if r.status_code == 429:
            time.sleep(float(r.json().get("retry_after", 2)) + 0.5)
            continue
        r.raise_for_status()
        return True
    return False


def send_alerts(items):
    for i in range(0, len(items), 5):  # Discord allows 10 embeds/msg; 5 stays readable
        chunk = items[i:i + 5]
        post_discord(WEBHOOK, {
            "username": "Moon 13 Finder",
            "content": "✨ New **MLP Moon 13** listing" + ("s" if len(chunk) > 1 else "") + " found",
            "embeds": [build_embed(x) for x in chunk],
        })
        time.sleep(1)


def notify_admin(msg):
    if ADMIN_WEBHOOK and not DRY_RUN:
        try:
            post_discord(ADMIN_WEBHOOK, {"username": "Moon 13 Bot (admin)", "content": msg[:1900]})
        except Exception:
            pass


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def reject(state, key, now, why, url):
    state["rejected"][key] = now.isoformat()
    print(f"[drop] {why}: {url}")


def run():
    now = datetime.now(timezone.utc)
    state = load_state()
    expire_seen(state, now)
    with open(QUERIES_PATH, encoding="utf-8") as f:
        queries = json.load(f)
    if US_ONLY:
        queries = [q for q in queries if q.get("gl", "us") == "us"]

    candidates, failures, rdap_budget = {}, 0, [MAX_RDAP_LOOKUPS]
    for q in queries:
        try:
            for page in range(q.get("pages", 1)):
                data = serp(q["q"], q.get("hl", "en"), q.get("gl", "us"), page)
                if DEBUG_SERP and page == 0:
                    debug_dump(q["q"], data)
                for r in extract_results(data):
                    key = canonical(r["url"])
                    if key in candidates or key in state["seen"] or key in state["rejected"]:
                        continue
                    host = urlparse(r["url"]).netloc.lower()
                    label = domain_label(host)
                    if label in BLOCKED_LABELS or label in GOOGLE_LABELS:
                        continue
                    ok, exact, how = match_moon13(r["title"], r["desc"])
                    if not ok:
                        continue
                    if US_ONLY and (label in CN_DOMESTIC_LABELS or host.endswith(".cn")):
                        reject(state, key, now, "China-domestic site", r["url"])
                        continue
                    skip_why = rejection_reason(r["url"], r["title"], r["desc"])
                    if skip_why:
                        reject(state, key, now, skip_why, r["url"])
                        continue
                    r.update(exact=exact, how=how, key=key)
                    candidates[key] = r
        except Exception as e:
            failures += 1
            print(f"[warn] {e}", file=sys.stderr)

    if queries and failures == len(queries):
        notify_admin("⚠️ Moon 13 bot: every search failed this run. Check the Bright Data key/zone/balance.")
        print("All searches failed", file=sys.stderr)
        return 1

    # 1) snippet signals, then 2) one page fetch per candidate for price / shipping / stock
    items = list(candidates.values())
    for it in items:
        low = unicodedata.normalize("NFKC", f"{it['title']} {it['desc']}").lower()
        it["us"], it["cn"], it["fetched"] = bool(US_SHIP_RE.search(low)), bool(CN_SHIP_RE.search(low)), False
        it["non_us"] = bool(NON_US_SHIP_RE.search(low)) or it["cn"]
        if FREE_RE.search(low):
            it.update(ship_cost=0.0, ship_source="snippet", ship_note="snippet says free shipping")
    to_fetch = [it for it in items if not it["cn"]][:MAX_PAGE_CHECKS]
    if to_fetch:
        with ThreadPoolExecutor(max_workers=5) as ex:
            details = list(ex.map(inspect_listing, [it["url"] for it in to_fetch]))
        for it, d in zip(to_fetch, details):
            it["fetched"] = True
            it["us"], it["cn"] = it["us"] or d["us"], it["cn"] or d["cn"]
            it["non_us"] = it.get("non_us", False) or d.get("non_us", False) or d["cn"]
            for k in (
                "price", "currency", "in_stock", "shopify", "multi", "claims",
                "shipping_method", "ship_origin", "shipping_note", "seller_contact_hk",
                "seller_info",
            ):
                if k in d:
                    it[k] = d[k]
            if d["ship_cost"] is not None or it.get("ship_cost") is None:
                for k in ("ship_cost", "ship_note", "ship_source"):
                    it[k] = d[k]

    # Expand multi-option Shopify products into one record per variant (box/case/etc.).
    expanded_items = []
    for it in items:
        expanded_items.extend(expand_variants(it))
    items = [
        it for it in expanded_items
        if not re.search(
            r"\bcase\b|\bcarton\b|36\s*boxes?",
            norm(f"{it.get('variant_title', '')} {it.get('title', '')}"),
        )
    ]
    scored = [score_listing(it, state, now, rdap_budget) for it in items]
    scored.sort(key=lambda s: s["trust"], reverse=True)

    final = []
    for s in scored:
        if s.get("non_us") or s.get("cn"):
            s["ship_status"] = "confirmed_non_us"
            reject(state, s["key"], now, "confirmed non-US shipping origin", s["url"])
            continue
        if s.get("us"):
            s["ship_status"] = "confirmed_us"
        else:
            s["ship_status"] = "unverified"
        skip_why = rejection_reason(s["url"], s["title"], s["desc"], in_stock=s.get("in_stock"))
        if skip_why:
            reject(state, s["key"], now, skip_why, s["url"])
            continue
        if s["trust"] >= MIN_TRUST:
            final.append(s)

    final.sort(key=lambda s: (
        {"box": 0, "case": 1, "pack": 2, "single": 3}.get(s.get("ptype"), 4),
        -s["trust"],
    ))
    to_send = final[:MAX_ALERTS_PER_RUN]
    for s in to_send:
        finalize_shipping(s)

    print(f"queries={len(queries)} failed={failures} matches={len(candidates)} "
          f"passed_filters={len(final)} sending={len(to_send)}")
    for s in to_send:
        print(f"  {s['trust']:3d}  [{s.get('ship_status', 'unverified')}]  {s['url']}  "
              f"| price={s.get('price')} {s.get('currency') or ''} "
              f"ship={s.get('ship_cost')} ({s.get('ship_source')}) | {'; '.join(s['reasons'])}")

    if to_send and not DRY_RUN:
        if not WEBHOOK:
            print("DISCORD_WEBHOOK_URL not set", file=sys.stderr)
            return 1
        try:
            send_alerts(to_send)
        except Exception as e:
            notify_admin(f"⚠️ Moon 13 bot: Discord send failed: {e}")
            print(f"[error] Discord send failed: {e}", file=sys.stderr)
            return 1
        for s in to_send:
            state["seen"][s["key"]] = now.isoformat()
            if s.get("price") and s.get("currency") and s.get("ptype"):
                hist = state["prices"].setdefault(f"{s['currency']}:{s['ptype']}", [])
                hist.append(s["price"])
                del hist[:-50]
    if not DRY_RUN:
        save_state(state)
    return 0


def send_test():
    item = {
        "url": "https://example.com/this-is-a-test", "title": "TEST - Kayou MLP Moon 13 booster box",
        "desc": "This is a test message from the bot setup. Nothing to buy here.",
        "trust": 82, "price": None, "currency": "USD", "how": "English name",
        "reasons": ["test message (+0)"],
    }
    post_discord(WEBHOOK, {"username": "Moon 13 Finder", "content": "🧪 Test message", "embeds": [build_embed(item)]})
    print("test sent")


if __name__ == "__main__":
    if "--test" in sys.argv:
        send_test()
        sys.exit(0)
    sys.exit(run())
