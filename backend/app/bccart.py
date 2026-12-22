"""Buy an in-app cart on Bandcamp (contract C8).

How Bandcamp's own web cart works (researched Dec 2026 from the tralbum page JS,
see ``Sidecart.add_to_cart`` / ``Sidecart.request`` in trackpipe/tralbum-*.js):

* The cart is ONE cart per browser, identified by the HttpOnly cookie
  ``cart_client_id`` on ``.bandcamp.com`` (set on the first page view). It spans
  every artist/label subdomain: an album added on radiohead.bandcamp.com and one
  added on burial.bandcamp.com end up in the same cart.
* Items are added with a same-origin, form-encoded ``POST /cart/cb`` (works on any
  ``*.bandcamp.com`` host, including bandcamp.com itself) with
  ``req=add, item_type (a|t), item_id, unit_price, quantity=1, band_id,
  local_id, req_id, sync_num, cart_length`` (+ ``client_id`` when the page has a
  ``ClientID``, ``ip_country_code``, ``fan_id`` when logged in). ``unit_price`` is
  in the SELLER's currency; the server converts the totals. ``band_id`` is the
  page's ``BandData.id`` (the artist), not ``selling_band_id`` (the label).
* The response carries the new ``sync_num``; a stale one gets
  ``{"resync": true, "cart_data": {...full cart...}}`` (the add is still applied).
* ``https://bandcamp.com/cart`` redirects to the last item's page with
  ``?cart_redirected=1``, which opens the cart (on phones too); its "Check out"
  button goes to ``/cart/checkout_start``.
* Price rules (buy dialog): fixed-price items (``is_set_price``) cost
  ``set_price``; otherwise ``minimum_price`` is the name-your-price floor. A
  ``minimum_price`` of 0 means "free / pay what you want": Bandcamp's own floor
  for paying then is the currency's small/medium minimum. ``download_pref`` 1 is
  a plain free download (nothing to buy), falsy means not sold digitally (e.g. an
  album-only track). The server does NOT reject an underpriced add (it records a
  negative "additional contribution"), so the price must be right client-side.

Only the Bandcamp page itself (same origin, the user's cookies) can put items in
the user's cart. So this module only RESOLVES in-app cart items into exact cart
entries (item_type/item_id/band_id/unit_price) by reading each item's page; the
Android activity then posts them from inside a Bandcamp page. Server-side (the
desktop fallback) we can't reach the browser's cart, so ``helper_html`` builds a
page that opens each item's buy dialog (``?action=buy``).
"""
from __future__ import annotations

import html
import json
import re
import secrets
import threading
import urllib.error
import urllib.request
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

try:  # shared ~2 req/s throttle with the rest of the scraper (polite)
    import bandcamp_bot as _bot
    _LIMITER = _bot._LIMITER
    _UA = _bot.USER_AGENT
except Exception:  # noqa: BLE001 — keep the module importable on its own
    _bot = None
    _LIMITER = None
    _UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

MAX_ITEMS = 200
MAX_PAGE_BYTES = 16 * 1024 * 1024   # a release page is ~0.5 MB
CART_URL = "https://bandcamp.com/cart"
DL_FREE, DL_PAID = 1, 2      # TralbumData.FREE / .PAID (download_pref)

_TRALBUM_RE = re.compile(r'data-tralbum="(.*?)"', re.S)
_BAND_RE = re.compile(r'data-band="(.*?)"', re.S)


def is_bandcamp_url(url: str) -> bool:
    try:
        p = urlparse(str(url or ""))
        host = (p.hostname or "").lower()
    except ValueError:
        return False
    return p.scheme in ("http", "https") and (host == "bandcamp.com" or host.endswith(".bandcamp.com"))


def _fetch(url: str, timeout: int = 20) -> str:
    """Anonymous GET of a Bandcamp page (no user cookies: prices and ids are public).
    Browser-like Accept headers: without them Bandcamp may serve a stripped page."""
    last: Exception | None = None
    for _ in range(2):
        if _LIMITER is not None:
            _LIMITER.acquire()
        req = urllib.request.Request(url, headers={
            "User-Agent": _UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        })
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read(MAX_PAGE_BYTES + 1)
                if len(body) > MAX_PAGE_BYTES:
                    raise ValueError("page too large")
                return body.decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise
            last = e
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            last = e
    raise last or OSError("fetch failed")


def parse_page(page: str) -> tuple[dict, int | None] | None:
    """(tralbum JSON, BandData.id) from a release/track page, None if absent."""
    m = _TRALBUM_RE.search(page or "")
    if not m:
        return None
    try:
        t = json.loads(html.unescape(m.group(1)))
    except ValueError:
        return None
    band_id = None
    mb = _BAND_RE.search(page)
    if mb:
        try:
            band_id = int(json.loads(html.unescape(mb.group(1))).get("id") or 0) or None
        except (ValueError, TypeError, AttributeError):
            band_id = None
    return t, band_id


def _num(v) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and f >= 0 else None


def cart_entry(tralbum: dict, band_id: int | None, item: dict | None = None) -> dict:
    """The exact Bandcamp cart entry for a parsed page, or {"error": "..."}.
    `item` is the in-app cart item (its price is the fallback for a $0-minimum
    name-your-price release). Pure: unit-tested."""
    item = item or {}
    cur = tralbum.get("current") or {}
    ttype = str(cur.get("type") or tralbum.get("item_type") or "")
    if ttype not in ("album", "track"):
        return {"error": "not an album or track page"}
    item_id = cur.get("id") or tralbum.get("id")
    try:
        item_id = int(item_id)
    except (TypeError, ValueError):
        return {"error": "no item id on the page"}
    title = str(cur.get("title") or item.get("track") or item.get("title") or "")
    pref = cur.get("download_pref")
    minimum = _num(cur.get("minimum_price"))
    if not pref:
        return {"error": ("this track is only sold with its album" if ttype == "track"
                          and cur.get("album_id") else "not sold as a digital download")}
    if pref == DL_FREE or (tralbum.get("freeDownloadPage") and not minimum):
        return {"error": "free download — nothing to buy (download it from the app)"}
    nyp = not cur.get("is_set_price")
    if cur.get("is_set_price"):
        price = _num(cur.get("set_price")) or minimum
    else:
        price = minimum
    if not price:   # name-your-price with a $0 floor: pay what the app showed, else
        price = _num(item.get("price")) or None   # Bandcamp's per-currency minimum (page JS)
    bid = band_id or cur.get("band_id")
    try:
        bid = int(bid)
    except (TypeError, ValueError):
        return {"error": "no band id on the page"}
    url = str(tralbum.get("url") or item.get("track_url") or item.get("url") or "")
    if urlparse(url).scheme not in ("http", "https"):
        return {"error": "no web link for this item"}
    return {
        "item_type": "a" if ttype == "album" else "t",
        "item_id": item_id,
        "band_id": bid,
        "unit_price": round(price, 2) if price else None,
        "nyp": bool(nyp),
        "min_price": minimum,
        "currency": str(item.get("currency") or ""),
        "title": title,
        "artist": str(tralbum.get("artist") or item.get("artist") or ""),
        "url": url,
    }


def _label(item: dict) -> str:
    t = item.get("track") or item.get("title") or item.get("url") or "item"
    a = item.get("artist")
    return f"{t} — {a}" if a else str(t)


def _norm(s) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip().lower()


def _track_url_from_album(tralbum: dict, page_url: str, track: str) -> str | None:
    want = _norm(track)
    infos = tralbum.get("trackinfo") or []
    hit = (next((t for t in infos if _norm(t.get("title")) == want), None)
           or next((t for t in infos if want and want in _norm(t.get("title"))), None))
    link = (hit or {}).get("title_link")
    if not link:
        return None
    p = urlparse(page_url)
    url = f"{p.scheme}://{p.netloc}{link}" if link.startswith("/") and not link.startswith("//") \
        else link
    # Page data decides this URL: only ever follow it to Bandcamp itself.
    return url if is_bandcamp_url(url) else None


def resolve_item(item: dict, fetch=_fetch) -> dict:
    """In-app cart item -> {"ok": True, **cart_entry} or {"ok": False, title, error}."""
    label = _label(item)
    url = str(item.get("track_url") or "") if item.get("track") else ""
    if not url:
        url = str(item.get("url") or "")
    if not is_bandcamp_url(url):
        return {"ok": False, "title": label, "error": "not a Bandcamp link"}
    try:
        parsed = parse_page(fetch(url))
        if parsed and item.get("track") and not item.get("track_url") \
                and (parsed[0].get("current") or {}).get("type") == "album":
            turl = _track_url_from_album(parsed[0], url, item["track"])
            if not turl:
                return {"ok": False, "title": label, "error": "track not found on the release page"}
            parsed = parse_page(fetch(turl))
    except urllib.error.HTTPError as e:
        return {"ok": False, "title": label,
                "error": "page not found (removed?)" if e.code == 404 else f"HTTP {e.code}"}
    except Exception as e:  # noqa: BLE001 — network: report, don't abort the batch
        return {"ok": False, "title": label, "error": f"couldn't load the page ({e})"[:200]}
    if not parsed:
        return {"ok": False, "title": label, "error": "no release data on the page"}
    ent = cart_entry(parsed[0], parsed[1], item)
    if "error" in ent:
        return {"ok": False, "title": label, "error": ent["error"]}
    if not ent["title"]:
        ent["title"] = label
    return {"ok": True, **ent}


def prepare(items, fetch=_fetch, workers: int = 3) -> dict:
    """Resolve a list of in-app cart items. Returns {"items": [cart entries, in
    order, deduplicated], "failed": [{"title","error"}]}."""
    items = [it for it in (items or []) if isinstance(it, dict)][:MAX_ITEMS]
    if not items:
        return {"items": [], "failed": []}
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(items)))) as ex:
        results = list(ex.map(lambda it: resolve_item(it, fetch), items))
    out, failed, seen = [], [], set()
    for r in results:
        if not r.get("ok"):
            failed.append({"title": r.get("title") or "item", "error": r.get("error") or "failed"})
            continue
        key = (r["item_type"], r["item_id"])
        if key in seen:
            continue
        seen.add(key)
        r.pop("ok", None)
        out.append(r)
    return {"items": out, "failed": failed}


def prepare_json(payload: str) -> str:
    """Android entry: payload is the C8 JSON {"name", "items":[...]}."""
    try:
        data = json.loads(payload or "{}")
    except ValueError:
        return json.dumps({"ok": False, "error": "bad payload", "items": [], "failed": []})
    items = data.get("items") if isinstance(data, dict) else None
    res = prepare(items if isinstance(items, list) else [])
    return json.dumps({"ok": True, **res}, ensure_ascii=False)


_PAGES: "OrderedDict[str, str]" = OrderedDict()
_PAGES_LOCK = threading.Lock()


def store_helper_page(page: str) -> str:
    """Keep a generated helper page (last 20) and return its unguessable token."""
    tok = secrets.token_urlsafe(16)
    with _PAGES_LOCK:
        _PAGES[tok] = page
        while len(_PAGES) > 20:
            _PAGES.popitem(last=False)
    return tok


def helper_page(tok: str) -> str | None:
    with _PAGES_LOCK:
        return _PAGES.get(tok or "")


def buy_url(url: str) -> str:
    """A release/track page URL that opens Bandcamp's own buy dialog
    (HiddenParams "action=buy" in the page JS)."""
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}action=buy"


def helper_html(name: str, items: list, failed: list) -> str:
    """Desktop fallback page: one "Add on Bandcamp" link per item (opens the item's
    buy dialog in the user's own browser, where its cart lives) + the cart link."""
    e = html.escape
    rows = []
    # Page data decides each item's URL: never let a javascript: / data: one
    # become a clickable link on a page served from the app's own origin.
    items = [it for it in items if urlparse(str(it.get("url") or "")).scheme in ("http", "https")]
    for it in items:
        price = it.get("unit_price")
        ptxt = (f"{price:g} {e(it.get('currency') or '')}".strip() + ("+" if it.get("nyp") else "")) \
            if price else "name your price"
        rows.append(
            f'<li><a class="go" target="_blank" rel="noopener" href="{e(buy_url(it["url"]))}" '
            f'onclick="this.parentNode.classList.add(\'done\')">Add on Bandcamp</a>'
            f'<span class="t">{e(it.get("title") or "")}</span>'
            f'<span class="a">{e(it.get("artist") or "")}</span><span class="p">{e(ptxt)}</span></li>')
    bad = "".join(f'<li><span class="t">{e(f.get("title") or "")}</span>'
                  f'<span class="a">{e(f.get("error") or "")}</span></li>' for f in failed)
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Buy on Bandcamp — {e(name or 'Cart')}</title>
<style>
:root{{color-scheme:light dark;--bg:#0c0e12;--fg:#e8eaed;--mut:#9aa0a6;--acc:#1da0c3}}
body{{margin:0;padding:24px 16px;background:var(--bg);color:var(--fg);font:15px/1.45 system-ui,sans-serif}}
main{{max-width:720px;margin:0 auto}} h1{{font-size:20px;margin:0 0 6px}} p{{color:var(--mut);margin:0 0 16px}}
ul{{list-style:none;padding:0;margin:0 0 20px}} li{{display:grid;grid-template-columns:auto 1fr auto;gap:2px 12px;
padding:10px 0;border-bottom:1px solid #ffffff18;align-items:center}}
li .t{{font-weight:600}} li .a{{grid-column:2;color:var(--mut);font-size:13px}} li .p{{grid-row:1/3;grid-column:3}}
a.go{{grid-row:1/3;background:var(--acc);color:#fff;text-decoration:none;padding:6px 10px;border-radius:6px;font-size:13px}}
li.done a.go{{background:#2e7d32}} li.done a.go::before{{content:"✓ "}}
a.cart{{color:var(--acc)}} .bad li{{grid-template-columns:1fr}} .bad .a{{grid-column:1}}
</style></head><body><main>
<h1>{e(name or 'Cart')}: buy on Bandcamp</h1>
<p>Your Bandcamp cart lives in your browser, so the app can't fill it for you here.
Click each “Add on Bandcamp” (it opens the item's buy dialog), choose “Add to cart”,
then open your <a class="cart" href="{CART_URL}" target="_blank" rel="noopener">Bandcamp cart</a> to check out.</p>
<ul>{''.join(rows) or '<li><span class="t">Nothing to add.</span></li>'}</ul>
{f'<h1>Couldn’t add</h1><ul class="bad">{bad}</ul>' if bad else ''}
</main></body></html>"""
