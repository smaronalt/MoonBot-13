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
DRY_RUN = os.environ.get("DRY_RUN") == "1"

# --------------------------------------------------------------------------
# Matching: ONLY Moon 13
# --------------------------------------------------------------------------
CONTEXT_RE = re.compile(r"kayou|mlp|my little pony|\bpony\b|卡游|卡遊|小马|小馬")
EN_RE = re.compile(r"\bmoon ?(?:no ?)?13(?!\d)")
CN_RE = re.compile(r"[辉輝]月(?:包|系列)? ?(?:第 ?)?(?:13|十三)(?!\d)")
BRAND_RE = re.compile(r"kayou|卡游|卡遊")
PONY_RE = re.compile(r"pony|mlp|小马|小馬")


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
    en = EN_RE.search(t) and CONTEXT_RE.search(t)
    if not (cn or en):
        return False, False, ""
    exact = bool(BRAND_RE.search(t) and PONY_RE.search(t))
    return True, exact, "Chinese name" if cn else "English name"


# --------------------------------------------------------------------------
# Trust scoring
# --------------------------------------------------------------------------
BLOCKED_LABELS = {
    "youtube", "youtu", "reddit", "pinterest", "facebook", "instagram", "tiktok",
    "twitter", "x", "bilibili", "xiaohongshu", "zhihu", "wikipedia", "baidu",
    "weibo", "tumblr", "quora", "fandom",
}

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

PRICE_RE = re.compile(
    r"(us\$|usd|\$|¥|rmb|cny|€|£)\s?(\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)"
    r"|(\d+(?:\.\d{1,2})?)\s?(元|usd|rmb|cny)"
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
    if sym in ("$", "us$", "usd"):
        cur = "USD"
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


def score_listing(item, state, now, rdap_budget):
    """Rule-based 0-100 score from what a search snippet can tell us."""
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
        age = domain_age_days(domain, state, now, rdap_budget)
        if age is None:
            reasons.append("independent shop, domain age unknown (0)")
        elif age < 90:
            score -= 25
            reasons.append(f"independent shop, domain only {age} days old (-25)")
        elif age < 365:
            score -= 10
            reasons.append(f"independent shop, domain under 1 year old (-10)")
        elif age >= 1095:
            score += 10
            reasons.append(f"independent shop, domain {age // 365}+ years old (+10)")
        else:
            score += 3
            reasons.append("independent shop, domain 1-3 years old (+3)")

    if item["exact"]:
        score += 8
        reasons.append("full product name matches (+8)")

    text = f"{item['title']} {item['desc']}"
    if BAD_WORDS_RE.search(norm(text)) or BAD_WORDS_RE.search(text):
        score -= 25
        reasons.append("proxy/replica/custom-style wording (-25)")

    price, cur = extract_price(f"{item['title']} {item['desc']} {item.get('price', '')}", host)
    ptype = product_type(text)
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

    item["trust"] = max(0, min(100, score))
    item["reasons"] = reasons
    return item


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
    for attempt in range(2):
        try:
            r = requests.post("https://api.brightdata.com/request", json=body, headers=headers, timeout=90)
            if r.status_code >= 500:
                raise requests.HTTPError(f"{r.status_code}")
            r.raise_for_status()
            return r.json()
        except Exception as e:  # network, 5xx, bad JSON
            last = e
            time.sleep(3)
    raise RuntimeError(f"SERP failed for {query!r}: {last}")


def extract_results(data):
    """Pull listings out of Bright Data's parsed Google JSON, defensively."""
    out = []
    if not isinstance(data, dict):
        return out
    for key in ("organic", "shopping", "popular_products"):
        for it in data.get(key) or []:
            if not isinstance(it, dict):
                continue
            link = it.get("link") or it.get("url")
            if not link or not link.startswith("http"):
                continue
            out.append({
                "url": link,
                "title": it.get("title") or it.get("name") or "",
                "desc": it.get("description") or it.get("snippet") or "",
                "price": str(it.get("price") or ""),
            })
    return out


TRACKING = {"gclid", "fbclid", "ref", "ref_", "spm", "msclkid", "mc_cid", "mc_eid"}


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
    return s


def save_state(state):
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1, sort_keys=True)


def expire_seen(state, now):
    cutoff = now - timedelta(hours=SEEN_TTL_HOURS)
    state["seen"] = {u: t for u, t in state["seen"].items() if parse_dt(t) > cutoff}


# --------------------------------------------------------------------------
# Discord
# --------------------------------------------------------------------------
def build_embed(item):
    score = item["trust"]
    if score >= 75:
        color, tag = 0x2ECC71, "🟢 Looks good"
    elif score >= 50:
        color, tag = 0xF1C40F, "🟡 Mixed signals"
    else:
        color, tag = 0xE74C3C, "🔴 Be careful"
    host = urlparse(item["url"]).netloc.replace("www.", "")
    fields = [
        {"name": "Trust score", "value": f"**{score}/100**  {tag}", "inline": True},
        {"name": "Source", "value": host[:100], "inline": True},
    ]
    if item.get("price"):
        fields.append({"name": "Price (from snippet)",
                       "value": f"{item['price']:g} {item['currency']}", "inline": True})
    fields.append({"name": "Why this score",
                   "value": "\n".join("• " + r for r in item["reasons"])[:1000] or "-"})
    return {
        "title": (item["title"] or host)[:250],
        "url": item["url"],
        "description": (item["desc"] or "")[:300],
        "color": color,
        "fields": fields,
        "footer": {"text": f"Score uses search-snippet data only • matched {item['how']}"},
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
            "content": "✨ New **MLP Moon 13** listing found" + ("s" if len(chunk) > 1 else ""),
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
def run():
    now = datetime.now(timezone.utc)
    state = load_state()
    expire_seen(state, now)
    with open(QUERIES_PATH, encoding="utf-8") as f:
        queries = json.load(f)

    candidates, failures, rdap_budget = {}, 0, [MAX_RDAP_LOOKUPS]
    for q in queries:
        try:
            for page in range(q.get("pages", 1)):
                data = serp(q["q"], q.get("hl", "en"), q.get("gl", "us"), page)
                for r in extract_results(data):
                    key = canonical(r["url"])
                    if key in candidates:
                        continue
                    label = domain_label(urlparse(r["url"]).netloc)
                    if label in BLOCKED_LABELS:
                        continue
                    ok, exact, how = match_moon13(r["title"], r["desc"])
                    if not ok:
                        continue
                    r.update(exact=exact, how=how, key=key)
                    candidates[key] = r
        except Exception as e:
            failures += 1
            print(f"[warn] {e}", file=sys.stderr)

    if failures == len(queries):
        notify_admin("⚠️ Moon 13 bot: every search failed this run. Check the Bright Data key/zone/balance.")
        print("All searches failed", file=sys.stderr)
        return 1

    new = [c for k, c in candidates.items() if k not in state["seen"]]
    scored = [score_listing(c, state, now, rdap_budget) for c in new]
    scored = [s for s in scored if s["trust"] >= MIN_TRUST]
    scored.sort(key=lambda s: s["trust"], reverse=True)
    to_send = scored[:MAX_ALERTS_PER_RUN]  # the rest stay unseen and go out next run

    print(f"queries={len(queries)} failed={failures} matches={len(candidates)} new={len(new)} sending={len(to_send)}")
    for s in to_send:
        print(f"  {s['trust']:3d}  {s['url']}  | {'; '.join(s['reasons'])}")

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
        "trust": 82, "price": 0, "currency": "USD", "how": "English name",
        "reasons": ["test message (+0)"],
    }
    item["price"] = None
    post_discord(WEBHOOK, {"username": "Moon 13 Finder", "content": "🧪 Test message", "embeds": [build_embed(item)]})
    print("test sent")


if __name__ == "__main__":
    if "--test" in sys.argv:
        send_test()
        sys.exit(0)
    sys.exit(run())
