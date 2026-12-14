#!/usr/bin/env python3
"""
recipeclean - turn a recipe page into just the recipe.

No cookie banners, no ad slots, no newsletter modals, no "sign in to continue".
It does not scrape the page furniture at all: it lifts the recipe out of the
page's own schema.org/Recipe structured data and renders a clean page around it,
picture included.

    python3 recipeclean.py https://www.bbcgoodfood.com/recipes/classic-lasagne
    python3 recipeclean.py <url> --markdown          # print markdown to stdout
    python3 recipeclean.py <url> --json              # print parsed data
    python3 recipeclean.py                           # local web UI on :8765

Standard library only for the basics. Optional: curl_cffi and Playwright,
which let it step past sites that block plain requests.
"""

from __future__ import annotations

import argparse
import base64
from datetime import datetime
import gzip
import html
import json
import os
import re
import socket
import sys
import threading
import webbrowser
from dataclasses import dataclass, field
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlparse
from urllib.request import Request, urlopen

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0 Safari/537.36"
)
HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-GB,en;q=0.9",
    "Accept-Encoding": "gzip, deflate",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
}
TIMEOUT = 25
SITE_HOSTS = ("bbcgoodfood.com",)


# ---------------------------------------------------------------- fetching


class CleanError(Exception):
    """Something we can explain to a human."""


FETCH_MODE = "auto"  # auto | http | browser
LAST_TRANSPORT = "http"
BLOCK_MARKERS = (
    "just a moment",
    "enable javascript and cookies",
    "checking your browser",
    "attention required",
    "access denied",
    "pardon our interruption",
    "verify you are human",
    "cf-challenge",
    "captcha",
)


def _blocked(status: int, page: str) -> bool:
    """Is this the site's bouncer rather than the recipe?"""
    if status in (401, 403, 429, 503, 520, 521, 522, 523):
        return True
    head = page[:6000].lower()
    return any(marker in head for marker in BLOCK_MARKERS)


def _gunzip(raw: bytes) -> bytes:
    return gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw


def _plain(url: str, limit: int):
    """One ordinary HTTP GET, with a browser's headers but a script's TLS."""
    req = Request(url, headers=dict(HEADERS))
    try:
        with urlopen(req, timeout=TIMEOUT) as res:
            raw = res.read(limit + 1)
            final = res.geturl()
            ctype = res.headers.get("Content-Type") or ""
            status = getattr(res, "status", 200)
    except HTTPError as e:
        raw = (e.read() or b"")[: limit + 1]
        final = getattr(e, "url", url)
        headers = e.headers or {}
        ctype = headers.get("Content-Type") or "text/html"
        status = e.code
    return status, final, _gunzip(raw), ctype


def _impersonated(url: str, limit: int):
    """Same GET, but with a real browser's TLS and HTTP/2 fingerprint.

    Cloudflare and friends fingerprint the client before they look at headers,
    so this gets past the blocks a plain request can't. Needs curl_cffi.
    """
    from curl_cffi import requests as cffi_requests

    out = None
    for profile in ("safari", "chrome"):
        res = cffi_requests.get(
            url,
            impersonate=profile,
            timeout=TIMEOUT,
            allow_redirects=True,
            headers={"Accept-Language": HEADERS["Accept-Language"]},
        )
        raw = res.content[: limit + 1]
        out = (res.status_code, res.url, raw, (res.headers.get("content-type") or ""))
        if not _blocked(res.status_code, raw[:6000].decode("utf-8", "replace")):
            return out
    return out


def _browser(url: str, limit: int):
    """Last resort: actually run the page in Chromium and read the result.

    A headless browser is what the site's bot check is asking for, so a real
    one gets through the ones that only exist to stop scripts. Needs Playwright.
    Blocks are probabilistic, so a wipe and a second try is worth the wait.
    """
    from playwright.sync_api import sync_playwright

    best = (403, url, b"", "text/html")
    with sync_playwright() as play:
        browser = play.chromium.launch(args=["--disable-blink-features=AutomationControlled"])
        for attempt in range(2):
            context = browser.new_context(
                user_agent=UA,
                locale="en-GB",
                viewport={"width": 1366, "height": 900},
            )
            page = context.new_page()
            try:
                response = page.goto(url, wait_until="domcontentloaded", timeout=45000)
                status = response.status if response else 0
                try:
                    page.wait_for_load_state("networkidle", timeout=8000)
                except Exception:
                    pass
                markup = page.content()
                if _blocked(status, markup):
                    page.wait_for_timeout(6000)  # let the challenge solve itself
                    markup = page.content()
                    if not _blocked(status, markup):
                        status = 200
                best = (status, page.url, markup.encode("utf-8")[: limit + 1], "text/html")
            except Exception:
                pass
            context.close()
            if not _blocked(best[0], best[2][:6000].decode("utf-8", "replace")):
                break
        browser.close()
    return best


ARCHIVE_INDEX = "https://archive.org/wayback/available?url="
ARCHIVE_PREFIX = re.compile(r"^https?://web\.archive\.org/web/[0-9A-Za-z_.\-]+/")
LAST_ARCHIVE = ""


def _unarchive(url: str) -> str:
    """The archive rewrites every link on a page through itself; undo that."""
    return ARCHIVE_PREFIX.sub("", url or "")


def _stamp_date(stamp: str) -> str:
    try:
        return datetime.strptime(stamp[:8], "%Y%m%d").strftime("%d %B %Y").lstrip("0")
    except Exception:
        return stamp[:8]


def _archive(url: str, limit: int):
    """Read the Internet Archive's copy when the live site won't talk to scripts.

    No dependency, no browser: a snapshot is a plain GET, which is the one thing
    a script is always allowed to do. It may be months old, so the page says when
    the copy was taken.
    """
    global LAST_ARCHIVE
    try:
        _, _, raw, _ = _plain(ARCHIVE_INDEX + quote(url, safe=""), 200_000)
        data = json.loads(_gunzip(raw).decode("utf-8", "replace"))
    except Exception:
        return None
    closest = (data.get("archived_snapshots") or {}).get("closest") or {}
    stamp = str(closest.get("timestamp") or "")
    if not closest.get("available") or len(stamp) < 8 or str(closest.get("status")) != "200":
        return None
    for candidate in (f"https://web.archive.org/web/{stamp}/{url}",
                      f"https://web.archive.org/web/{stamp}id_/{url}"):
        try:
            status, final, raw, ctype = _plain(candidate, limit)
        except Exception:
            continue
        page = _gunzip(raw).decode("utf-8", "replace")
        if status == 200 and "\"Recipe\"" in page and _ld_blocks(page):
            LAST_ARCHIVE = _stamp_date(stamp)
            return status, url, page.encode("utf-8"), ctype
    return None


def fetch(url: str, *, binary: bool = False, limit: int = 8_000_000):
    """Fetch a page, escalating past bot blocks only as far as it has to."""
    global LAST_TRANSPORT, LAST_ARCHIVE

    LAST_ARCHIVE = ""
    status, final, raw, ctype = _plain(url, limit)
    if not _blocked(status, raw[:6000].decode("utf-8", "replace")):
        LAST_TRANSPORT = "http"
        return _finish(final, raw, ctype, binary)

    attempts = []
    if FETCH_MODE != "http":
        for name, fn in (("curl_cffi", _impersonated), ("browser", _browser)):
            if binary and name == "browser":
                continue  # no point running an image through a browser
            try:
                got = fn(url, limit)
            except ImportError:
                attempts.append(f"{name} not installed")
                continue
            except Exception as e:  # a broken transport shouldn't hide the page
                attempts.append(f"{name} failed ({e.__class__.__name__})")
                continue
            status, final, raw, ctype = got
            if not _blocked(status, raw[:6000].decode("utf-8", "replace")):
                LAST_TRANSPORT = name
                return _finish(final, raw, ctype, binary)
            attempts.append(f"{name} still blocked ({status})")

        if status not in (404, 410) and not binary:
            got = _archive(url, limit)
            if got:
                LAST_TRANSPORT = "archive"
                return _finish(got[1], got[2], got[3], binary)
            attempts.append("no Internet Archive copy")

    if status in (404, 410):
        raise CleanError(f"That URL doesn't exist on the site ({status}).")
    if status in (401, 403, 429):
        if attempts:
            detail = "; ".join(attempts)
        else:
            detail = "no fallback tried (--fetch http)"
        raise CleanError(
            f"That site refused the request ({status}): it blocks automated visits. "
            f"Tried: {detail}. "
            "Nothing to do with your link: the site is deciding who gets in. "
            "Open the page in your browser, save it (Ctrl+S), and run recipeclean "
            "on the saved .html file, or drop that file on the web UI."
        )
    raise CleanError(f"The site answered {status} for that URL.")


def _finish(final: str, raw: bytes, ctype: str, binary: bool):
    if len(raw) > 8_000_000:
        raise CleanError("That page is too big to be a recipe.")
    if binary:
        return final, raw, (ctype or "").split(";")[0].strip()
    charset = "utf-8"
    match = re.search(r"charset=([\w-]+)", ctype or "", re.I)
    if match:
        charset = match.group(1)
    return final, raw.decode(charset, "replace"), ctype


def normalise_url(raw: str) -> str:
    raw = raw.strip()
    if not raw:
        raise CleanError("Give me a recipe URL.")
    if not re.match(r"^https?://", raw, re.I):
        if raw.startswith("//"):
            raw = "https:" + raw
        elif re.match(r"^[\w.-]+\.[a-z]{2,}(/|$)", raw, re.I):
            raw = "https://" + raw
        else:
            raise CleanError(f"That doesn't look like a URL: {raw}")
    return raw


# ---------------------------------------------------------------- extraction


@dataclass
class Recipe:
    title: str = ""
    description: str = ""
    image: str = ""
    source_url: str = ""
    site: str = ""
    author: str = ""
    cuisine: str = ""
    category: str = ""
    published: str = ""
    prep: str = ""
    cook: str = ""
    total: str = ""
    serves: str = ""
    ingredients: list[str] = field(default_factory=list)
    steps: list[str] = field(default_factory=list)
    nutrition: list[tuple[str, str]] = field(default_factory=list)
    rating: str = ""
    rating_count: str = ""
    keywords: list[str] = field(default_factory=list)
    archived: str = ""   # snapshot date, when the page came from the Internet Archive

    def as_dict(self) -> dict:
        d = dict(self.__dict__)
        d["nutrition"] = [{"label": k, "value": v} for k, v in self.nutrition]
        return d


def _ld_blocks(page: str) -> list:
    out = []
    for m in re.finditer(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        page,
        re.S | re.I,
    ):
        body = m.group(1).strip()
        body = re.sub(r"^\s*<!--|-->\s*$", "", body)
        try:
            out.append(json.loads(body))
        except json.JSONDecodeError:
            continue
    return out


def _walk(node):
    if isinstance(node, list):
        for item in node:
            yield from _walk(item)
    elif isinstance(node, dict):
        yield node
        for key in ("@graph", "mainEntity", "itemListElement"):
            if key in node:
                yield from _walk(node[key])


def _types(node: dict) -> list[str]:
    t = node.get("@type") or node.get("type") or []
    if isinstance(t, str):
        return [t]
    return [str(x) for x in t] if isinstance(t, list) else []


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        value = html.unescape(value)
        value = re.sub(r"<br\s*/?>", "\n", value, flags=re.I)
        value = re.sub(r"<[^>]+>", " ", value)
        return re.sub(r"\s+", " ", value).strip()
    if isinstance(value, dict):
        for key in ("text", "name", "value", "@value"):
            if key in value:
                return _text(value[key])
        return ""
    if isinstance(value, list):
        return next((t for t in (_text(v) for v in value) if t), "")
    return str(value).strip()


def _first(node: dict, *keys):
    for key in keys:
        if node.get(key) not in (None, "", [], {}):
            return node[key]
    return None


def iso_duration(value) -> str:
    """PT1H15M -> 1 hr 15 min"""
    if not value:
        return ""
    m = re.match(
        r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?$",
        str(value).strip(),
        re.I,
    )
    if not m:
        return _text(value)
    days, hours, mins, secs = (int(float(x)) if x else 0 for x in m.groups())
    hours += days * 24 + mins // 60
    mins %= 60
    bits = []
    if hours:
        bits.append(f"{hours} hr")
    if mins:
        bits.append(f"{mins} min")
    if not bits and secs:
        bits.append(f"{secs} sec")
    return " ".join(bits)


NUTRITION_LABELS = {
    "calories": "Calories",
    "fatContent": "Fat",
    "saturatedFatContent": "Saturates",
    "carbohydrateContent": "Carbs",
    "sugarContent": "Sugars",
    "fiberContent": "Fibre",
    "proteinContent": "Protein",
    "sodiumContent": "Salt",
    "saltContent": "Salt",
}


def trim_lede(text: str, limit: int = 420) -> str:
    """Some sites put a whole review in `description`; keep the first couple of
    sentences and stop at a word boundary."""
    text = re.sub(r"\s+", " ", text or "").strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    stop = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    if stop > 200:
        return cut[: stop + 1]
    return cut.rsplit(" ", 1)[0].rstrip(",;:") + "\u2026"


def _round_float(m: "re.Match[str]") -> str:
    """399.2222222222 -> 399, 10.666666 -> 10.7."""
    try:
        num = float(m.group(0))
    except ValueError:
        return m.group(0)
    if num >= 100:
        return str(int(round(num)))
    return f"{num:.1f}".rstrip("0").rstrip(".")


def tidy_value(value: str) -> str:
    """'52 grams fat' -> '52 g fat'. Display only; units and dross, not meaning."""
    v = re.sub(r"\d+\.\d+", _round_float, value)
    v = re.sub(r"\bmilligrams?\b", "mg", v, flags=re.I)
    v = re.sub(r"\bmicrograms?\b", "\u00b5g", v, flags=re.I)
    v = re.sub(r"\bgrams?\b", "g", v, flags=re.I)
    v = re.sub(r"\bof (sodium|salt)\b", r"\1", v, flags=re.I)
    return re.sub(r"\s+", " ", v).strip()


MACRO_WORDS = ("saturated fat", "carbohydrates", "protein", "fiber", "fibre", "sugar", "fat")


def _drop_label(value: str, label: str) -> str:
    """'52 g fat' under a label of 'Fat' -> '52 g', since the label already says it."""
    low = value.lower()
    for word in MACRO_WORDS + (label.lower(),):
        if low.endswith(" " + word):
            return value[: -len(word) - 1].strip()
    return value


def _image_url(value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return value.get("url") or value.get("contentUrl") or ""
    if isinstance(value, list) and value:
        # prefer the widest rendition on offer
        dicts = [v for v in value if isinstance(v, dict)]
        if dicts:
            def area(v):
                try:
                    return int(float(v.get("width") or 0)) * int(float(v.get("height") or 1))
                except (TypeError, ValueError):
                    return 0
            best = max(dicts, key=area)
            return best.get("url") or best.get("contentUrl") or ""
        return _image_url(value[-1])
    return ""


def upgrade_image(url: str) -> str:
    """Ask BBC Good Food's image CDN for a recipe-sized rendition, not the 440x400 thumb."""
    if "immediate.co.uk" in url:
        if re.search(r"[?&]resize=\d+,\d+", url):
            return re.sub(r"resize=\d+,\d+", "resize=1200,900", url)
        return url + ("&" if "?" in url else "?") + "resize=1200,900"
    return url


def _instructions(node: dict) -> list[str]:
    out: list[str] = []

    def add(value):
        if isinstance(value, str):
            t = _text(value)
            if t:
                out.append(t)
        elif isinstance(value, list):
            for v in value:
                add(v)
        elif isinstance(value, dict):
            t = _text(value)
            if t:
                out.append(t)
            elif value.get("itemListElement"):
                add(value["itemListElement"])

    add(node.get("recipeInstructions"))
    # de-dupe while keeping order (some sites repeat the list in @graph)
    seen, clean = set(), []
    for step in out:
        key = step.lower()
        if key not in seen:
            seen.add(key)
            clean.append(step)
    return clean


def _strip_tags(value: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", value)).strip()


def bbc_ingredients(page: str) -> list[str]:
    """
    BBC Good Food's own JSON-LD drops punctuation ("1 onion finely chopped").
    Its markup keeps quantity / ingredient / note apart, so recompose from that.
    """
    items = re.findall(
        r'<li[^>]*class="[^"]*\bingredients-list__item\b[^"]*"[^>]*>(.*?)</li>',
        page,
        re.S,
    )
    out = []
    for raw in items:
        qty = re.search(
            r'class="[^"]*ingredients-list__item-quantity[^"]*"[^>]*>(.*?)</(?:span|div)>',
            raw,
            re.S,
        )
        ing = re.search(
            r'class="[^"]*ingredients-list__item-ingredient[^"]*"[^>]*>(.*?)</(?:span|div|a)>',
            raw,
            re.S,
        )
        note = re.search(
            r'class="[^"]*ingredients-list__item-note[^"]*"[^>]*>(.*?)</(?:div|span)>',
            raw,
            re.S,
        )
        if not ing:
            plain = _strip_tags(raw)
            if plain:
                out.append(plain)
            continue
        line = _strip_tags(qty.group(1)) if qty else ""
        if line:
            line += " "
        line += _strip_tags(ing.group(1))
        if note:
            tail = _strip_tags(note.group(1))
            if tail:
                line += " " + tail
        line = re.sub(r"\s+", " ", line).strip()
        if line:
            out.append(line)
    return out


def from_json_ld(page: str, source_url: str) -> Recipe | None:
    blocks = _ld_blocks(page)
    recipe_node = None
    for block in blocks:
        for node in _walk(block):
            if "Recipe" in _types(node) and node.get("recipeIngredient"):
                recipe_node = node
                break
        if recipe_node:
            break
    if not recipe_node:
        return None

    r = Recipe()
    r.source_url = _text(recipe_node.get("url")) or source_url
    r.site = urlparse(source_url).netloc.replace("www.", "")
    r.title = _text(_first(recipe_node, "name", "headline"))
    r.description = trim_lede(_text(recipe_node.get("description")))
    r.image = upgrade_image(_image_url(recipe_node.get("image")))
    r.author = _text(recipe_node.get("author"))
    r.cuisine = _text(recipe_node.get("recipeCuisine"))
    r.category = _text(recipe_node.get("recipeCategory"))
    r.published = _text(recipe_node.get("datePublished"))[:10]
    r.prep = iso_duration(recipe_node.get("prepTime"))
    r.cook = iso_duration(recipe_node.get("cookTime"))
    total = iso_duration(recipe_node.get("totalTime"))
    r.total = total
    if not r.total and (r.prep or r.cook):
        r.total = ""
    r.serves = _text(_first(recipe_node, "recipeYield", "yield"))

    ing = recipe_node.get("recipeIngredient") or []
    if isinstance(ing, str):
        ing = [ing]
    r.ingredients = [_strip_cost(_text(i)) for i in ing if _text(i)]
    if any(h in source_url for h in SITE_HOSTS):
        dom_items = bbc_ingredients(page)
        if len(dom_items) == len(r.ingredients) and dom_items:
            r.ingredients = dom_items
    r.steps = _instructions(recipe_node)

    nut = recipe_node.get("nutrition")
    if isinstance(nut, dict):
        for key, label in NUTRITION_LABELS.items():
            if nut.get(key):
                r.nutrition.append((label, _drop_label(tidy_value(_text(nut[key])), label)))

    # rating usually sits in its own linked block
    for block in blocks:
        for node in _walk(block):
            rating = node.get("aggregateRating")
            if isinstance(rating, dict):
                r.rating = _text(rating.get("ratingValue"))
                r.rating_count = _text(rating.get("ratingCount") or rating.get("reviewCount"))
                break
        if r.rating:
            break

    kw = _text(recipe_node.get("keywords"))
    if kw:
        skip = {r.author.lower(), r.cuisine.lower(), r.category.lower(), r.title.lower()}
        seen: set[str] = set()
        for k in (x.strip() for x in re.split(r"[,|]", kw)):
            low = k.lower()
            if not k or low in skip or low in seen:
                continue
            seen.add(low)
            r.keywords.append(k)
        r.keywords = r.keywords[:5]
    return r


class _DomFallback(HTMLParser):
    """Last resort: pull ingredients and method out of the visible markup."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.ingredients: list[str] = []
        self.steps: list[str] = []
        self.title = ""
        self.image = ""
        self._stack: list[str] = []
        self._capture: str | None = None
        self._depth = 0
        self._buf: list[str] = []
        self._in_method_item = 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        cls = a.get("class") or ""
        if tag == "meta" and (a.get("property") or a.get("name")) == "og:image":
            self.image = self.image or a.get("content") or ""
        if tag == "h1" and not self.title and not self._capture:
            self._capture, self._depth, self._buf = "title", 1, []
        if tag in ("img", "br", "meta", "link", "input", "source"):
            if tag == "br" and self._capture:
                self._buf.append(" ")
            return
        self._stack.append(tag)
        if "ingredients-list__item" in cls.split() or cls.strip() == "ingredients-list__item":
            if not self._capture:
                self._capture, self._depth, self._buf = "ingredient", 1, []
            return
        if "method-steps__list-item" in cls.split():
            self._in_method_item += 1
        if self._in_method_item and "editor-content" in cls.split() and not self._capture:
            self._capture, self._depth, self._buf = "step", 1, []
            return
        if self._capture:
            self._depth += 1

    def handle_endtag(self, tag):
        if not self._stack:
            return
        if self._stack and self._stack[-1] == tag:
            self._stack.pop()
        if tag in ("img", "br", "meta", "link", "input", "source"):
            return
        if self._capture:
            self._depth -= 1
            if self._depth <= 0:
                text = re.sub(r"\s+", " ", "".join(self._buf)).strip(" ,;-")
                if self._capture == "ingredient" and text:
                    self.ingredients.append(text)
                elif self._capture == "step" and text:
                    self.steps.append(text)
                elif self._capture == "title" and text:
                    self.title = text
                self._capture, self._buf = None, []
                if self._in_method_item:
                    self._in_method_item = max(0, self._in_method_item - 1)

    def handle_data(self, data):
        if self._capture:
            self._buf.append(data)


def from_dom(page: str, source_url: str) -> Recipe | None:
    p = _DomFallback()
    try:
        p.feed(page)
    except Exception:
        return None
    if not (p.ingredients and p.steps):
        return None
    r = Recipe()
    r.source_url = source_url
    r.site = urlparse(source_url).netloc.replace("www.", "")
    r.title = p.title or _meta(page, "og:title")
    r.description = trim_lede(_meta(page, "og:description"))
    r.image = upgrade_image(p.image or _meta(page, "og:image"))
    r.ingredients, r.steps = p.ingredients, p.steps
    return r


def _meta(page: str, prop: str) -> str:
    m = re.search(
        r'<meta[^>]+(?:property|name)=["\']%s["\'][^>]+content=["\']([^"\']*)' % re.escape(prop),
        page,
        re.I,
    )
    return html.unescape(m.group(1)) if m else ""


SOFT_404 = ("page not found", "404", "page you", "can't find", "cannot be found")


COST_RE = re.compile(r"\s*\(\s*\$\s*[\d.,]+\s*\**\s*\)")
COST_INLINE = re.compile(r"\s*,?\s*\$\s*[\d.,]+\s*\**")


def _strip_cost(text: str) -> str:
    """Budget Bytes prints the price of every ingredient inline. Drop it."""
    if "$" not in text:
        return text
    out = COST_RE.sub("", text)          # "1 Tbsp butter ($0.09)" -> "1 Tbsp butter"
    out = COST_INLINE.sub("", out)       # "onion (diced, $0.95)"   -> "onion (diced)"
    out = re.sub(r"\(\s*[,;]?\s*\)", "", out)          # drop empty parens
    out = re.sub(r"\(([^()]*?)\s*[,;]\s*\)", r"(\1)", out)
    return re.sub(r"\s{2,}", " ", out).strip()


def _canonical(page: str) -> str:
    """The URL a saved page came from, so attribution survives the round trip."""
    for pattern in (
        r'<link[^>]+rel=["\']canonical["\'][^>]+href=["\']([^"\']+)',
        r'<link[^>]+href=["\']([^"\']+)["\'][^>]+rel=["\']canonical["\']',
        r'<meta[^>]+property=["\']og:url["\'][^>]+content=["\']([^"\']+)',
    ):
        match = re.search(pattern, page, re.I)
        if match:
            return html.unescape(match.group(1)).strip()
    return ""


def _soft_404(page: str) -> bool:
    match = re.search(r"<title[^>]*>(.*?)</title>", page or "", re.S | re.I)
    title = (match.group(1) if match else "").lower()
    return any(marker in title for marker in SOFT_404)


def extract_html(page: str, source_url: str) -> Recipe:
    """Pull a recipe out of page markup you already have."""
    recipe = from_json_ld(page, source_url) or from_dom(page, source_url)
    if not recipe and _soft_404(page):
        raise CleanError(
            "That URL doesn't lead to a recipe: the site answered with its "
            "'page not found' page. The recipe may have moved or been renamed."
        )
    if not recipe:
        raise CleanError(
            "No recipe found on that page. It needs to be a single recipe page that "
            "publishes schema.org recipe data. A homepage, a category page or a "
            "paywalled preview won't work."
        )
    if not recipe.title:
        recipe.title = _meta(page, "og:title") or "Recipe"
    if not recipe.image:
        recipe.image = upgrade_image(_meta(page, "og:image"))
    return recipe


def extract(url: str) -> Recipe:
    url = normalise_url(url)
    try:
        final, page, ctype = fetch(url)
    except (URLError, socket.timeout, TimeoutError, ConnectionError) as e:
        raise CleanError(f"Couldn't reach that page ({e.__class__.__name__}).") from e
    if "html" not in (ctype or "html"):
        raise CleanError(f"That URL isn't a web page ({ctype or 'unknown type'}).")
    recipe = extract_html(page, final)
    recipe.archived = LAST_ARCHIVE
    if LAST_ARCHIVE:  # the snapshot's links point back into the archive
        recipe.source_url = _unarchive(recipe.source_url)
        recipe.image = _unarchive(recipe.image)
    return recipe


# ---------------------------------------------------------------- rendering


CSS = """
:root{
  --paper:#f8f8f5; --card:#fffefb; --ink:#16190f; --ink-soft:#4a4f45;
  --ink-faint:#767c71; --rule:#dfdfd6; --accent:#1f5c3d; --accent-soft:#e7efe8;
  --radius:3px;
  --serif:"Iowan Old Style","Palatino Linotype","Book Antiqua",Georgia,serif;
  --sans:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
  --mono:ui-monospace,SFMono-Regular,"SF Mono",Menlo,Consolas,monospace;
}
@media (prefers-color-scheme:dark){
  :root{ --paper:#101310; --card:#171a16; --ink:#eceee6; --ink-soft:#b9bdb2;
    --ink-faint:#8b9184; --rule:#2b2f2a; --accent:#8fc3a2; --accent-soft:#1d2a22; }
}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--paper);color:var(--ink);font-family:var(--sans);
  font-size:17px;line-height:1.65;-webkit-font-smoothing:antialiased}
a{color:inherit;text-decoration:none;border-bottom:1px solid var(--rule)}
a:hover{border-bottom-color:var(--accent);color:var(--accent)}
.wrap{max-width:1120px;margin:0 auto;padding:0 28px}
.top{display:flex;align-items:center;justify-content:space-between;gap:16px;
  padding:22px 0 0;font-size:13px;color:var(--ink-faint)}
.top .mark{font-family:var(--mono);font-size:11.5px;letter-spacing:.09em;
  text-transform:uppercase;color:var(--ink-soft)}
.top .tools{display:flex;align-items:center;gap:14px}
.btn{font:inherit;font-size:13px;background:none;color:var(--ink-soft);cursor:pointer;
  border:1px solid var(--rule);border-radius:var(--radius);padding:6px 12px}
.btn:hover{border-color:var(--accent);color:var(--accent)}
.btn:active{transform:translateY(1px)}
.notice{margin:18px 0 0;padding:11px 14px;border:1px solid var(--rule);
  border-radius:var(--radius);background:var(--card);color:var(--ink-soft);
  font-size:13.5px;line-height:1.5;max-width:62ch}
.notice b{color:var(--ink)}
.hero{display:grid;grid-template-columns:1.02fr .98fr;gap:56px;align-items:end;
  padding:44px 0 34px}
.hero h1.title-long{font-size:clamp(1.75rem,3.1vw,2.55rem)}
.hero h1{font-family:var(--serif);font-weight:600;font-size:clamp(2.1rem,4.1vw,3.3rem);
  line-height:1.06;letter-spacing:-.015em;margin:0 0 18px;max-width:19ch}
.lede{font-size:17.5px;color:var(--ink-soft);margin:0 0 26px;max-width:46ch}
.facts{display:flex;flex-wrap:wrap;gap:26px;margin:0}
.fact{min-width:74px}
.fact dt{font-size:10.5px;letter-spacing:.13em;text-transform:uppercase;
  color:var(--ink-faint);margin-bottom:3px}
.fact dd{margin:0;font-size:15px;font-weight:600;font-variant-numeric:tabular-nums}
figure{margin:0}
figure img{display:block;width:100%;aspect-ratio:4/3;object-fit:cover;
  border-radius:var(--radius);background:var(--rule)}
.hair{border:0;border-top:1px solid var(--rule);margin:0}
.body-grid{display:grid;grid-template-columns:280px minmax(0,1fr);gap:64px;
  padding:38px 0 20px;align-items:start}
h2{font-family:var(--mono);font-size:11.5px;letter-spacing:.14em;text-transform:uppercase;
  color:var(--ink-faint);font-weight:500;margin:0 0 18px}
.ingredients{position:sticky;top:28px}
.ingredients ul{list-style:none;margin:0;padding:0}
.ingredients li{margin:0 0 2px}
.ingredients button{display:flex;gap:10px;align-items:flex-start;width:100%;text-align:left;
  font:inherit;font-size:15.5px;line-height:1.5;color:var(--ink);background:none;border:0;
  border-radius:var(--radius);padding:5px 6px 5px 0;cursor:pointer;transition:color .15s}
.ingredients button:hover{color:var(--accent)}
.ingredients button span{flex:1 1 auto;min-width:0}
.ingredients button:before{content:"";flex:0 0 auto;width:13px;height:13px;margin-top:6px;
  border:1px solid var(--ink-faint);border-radius:2px;transition:background .15s,border-color .15s}
.ingredients button[aria-pressed=true]{color:var(--ink-faint);text-decoration:line-through;
  text-decoration-thickness:1px}
.ingredients button[aria-pressed=true]:before{background:var(--accent);border-color:var(--accent)}
.serves-note{margin:16px 0 0;padding-top:14px;border-top:1px solid var(--rule);
  font-size:13.5px;color:var(--ink-faint)}
.steps{list-style:none;margin:0;padding:0;counter-reset:step}
.steps li{padding:0 0 26px;margin:0 0 26px;border-bottom:1px solid var(--rule);
  display:grid;grid-template-columns:40px minmax(0,1fr);gap:18px}
.steps li:last-child{border-bottom:0;margin-bottom:0;padding-bottom:0}
.steps li:before{counter-increment:step;content:counter(step);font-family:var(--mono);
  font-size:12.5px;font-weight:600;color:var(--accent);padding-top:4px;
  font-variant-numeric:tabular-nums}
.steps p{margin:0;max-width:62ch;font-size:17px;line-height:1.7}
.steps p + p{margin-top:10px}
.nutrition{padding:34px 0 8px}
.nut-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(132px,1fr));
  border:1px solid var(--rule);border-radius:var(--radius);overflow:hidden;background:var(--card)}
.nut-grid div{padding:14px 16px;box-shadow:inset -1px -1px 0 var(--rule)}
.nut-grid span{display:block;font-size:10.5px;letter-spacing:.11em;text-transform:uppercase;
  color:var(--ink-faint);margin-bottom:4px}
.nut-grid strong{font-family:var(--mono);font-size:13.5px;font-weight:500;overflow-wrap:anywhere;
  font-variant-numeric:tabular-nums;letter-spacing:-.01em}
footer{margin-top:40px;padding:24px 0 56px;border-top:1px solid var(--rule);
  font-size:13px;color:var(--ink-faint);display:flex;flex-wrap:wrap;gap:8px 26px;
  justify-content:space-between}
.tags{display:flex;flex-wrap:wrap;gap:6px 18px;margin:0;padding:0;list-style:none;
  font-size:13px;color:var(--ink-faint)}
.up{display:grid;gap:10px;margin-top:26px}
.up .line{display:flex;align-items:center;gap:14px;margin:0}
.up .line:before,.up .line:after{content:"";height:1px;background:var(--rule);flex:1}
.up .line span{font-size:11.5px;letter-spacing:.09em;text-transform:uppercase;
  color:var(--ink-faint);font-family:var(--mono)}
.up .drop{position:relative;display:flex;align-items:center;gap:12px;padding:15px 16px;
  border:1px dashed var(--rule);border-radius:var(--radius);background:var(--card);
  color:var(--ink-soft);font-size:14px;cursor:pointer;transition:border-color .15s,color .15s}
.up .drop:hover,.up .drop.over{border-color:var(--accent);color:var(--accent)}
.up .drop input{position:absolute;inset:0;width:100%;height:100%;opacity:0;cursor:pointer}
.up .drop .pick{flex:1 1 auto;min-width:0}
.up .drop .browse{flex:0 0 auto;font-size:13px;font-weight:600;color:var(--accent);
  border-bottom:1px solid currentColor;padding-bottom:1px}
.up button{font:inherit;font-size:14px;font-weight:600;background:var(--accent);color:#fff;
  border:0;border-radius:var(--radius);padding:9px 15px;cursor:pointer;justify-self:start}
.up small{color:var(--ink-faint);font-size:12.5px;line-height:1.5}
.error{max-width:560px;margin:16vh auto;padding:0 28px;font-size:17px}
.error h1{font-family:var(--serif);font-size:2rem;line-height:1.15;margin:0 0 14px;
  letter-spacing:-.01em}
.error p{color:var(--ink-soft)}
.error .why{font-family:var(--mono);font-size:13px;color:var(--ink-faint);
  background:var(--card);border:1px solid var(--rule);border-radius:var(--radius);
  padding:14px 16px;margin:20px 0}
@media (max-width:880px){
  .hero{grid-template-columns:1fr;gap:26px;padding:28px 0 26px}
  figure{grid-row:1}
  .hero h1{font-size:clamp(1.9rem,7vw,2.5rem)}
  .body-grid{grid-template-columns:1fr;gap:36px}
  .ingredients{position:static}
  .fact{gap:14px}
  .wrap{padding:0 20px}
  .top{font-size:12px}
}
@media (max-width:560px){
  .top{padding-top:16px}
  .top .mark{display:none}
  .top a{max-width:56vw;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .top .tools{gap:10px}
  .facts{gap:18px 22px}
  .steps li{grid-template-columns:26px minmax(0,1fr);gap:12px}
  .steps p{font-size:16.5px}
}
@media print{
  :root{--paper:#fff;--card:#fff;--ink:#000;--ink-soft:#222;--ink-faint:#555;--rule:#ccc;
    --accent:#000;--accent-soft:#fff}
  body{font-size:11pt}
  .top,.btn{display:none!important}
  .hero{padding:0 0 18pt;gap:26pt}
  .hero h1{font-size:26pt}
  figure img{aspect-ratio:auto;max-height:70mm;object-fit:cover}
  .body-grid{grid-template-columns:38% 1fr;gap:24pt;padding-top:18pt}
  .ingredients{position:static}
  .steps li{break-inside:avoid;page-break-inside:avoid}
  .ingredients button{padding:2px 0}
  .ingredients button:before{display:none}
  .serves-note{display:none}
  .nut-grid{border-color:#bbb}
  .nut-grid div{box-shadow:inset -1px -1px 0 #bbb}
  footer{border-top:1px solid #ccc}
  a{border:0}
}
"""

JS = """
document.querySelectorAll('.ingredients button').forEach(function(b){
  b.addEventListener('click',function(){
    b.setAttribute('aria-pressed', b.getAttribute('aria-pressed')==='true'?'false':'true');
  });
});
document.querySelectorAll('[data-print]').forEach(function(b){
  b.addEventListener('click',function(){window.print();});
});
"""


def esc(value: str) -> str:
    return html.escape(value or "", quote=True)


def _duration_line(r: Recipe) -> str:
    if r.total:
        return r.total
    bits = [b for b in (r.prep and f"{r.prep} prep", r.cook and f"{r.cook} cook") if b]
    return " + ".join(bits)


def home_page() -> str:
    """The front page. One place that knows HOME's placeholders."""
    return HOME.format(css=CSS, upload=UPLOAD_FORM)


def render(r: Recipe, image_uri: str | None = None) -> str:
    img_src = image_uri or r.image
    facts = []
    total = _duration_line(r)
    if total:
        facts.append(("Total", total))
    if r.prep and r.total:
        facts.append(("Prep", r.prep))
    if r.cook and r.total:
        facts.append(("Cook", r.cook))
    if r.serves:
        facts.append(("Serves", r.serves))
    if r.rating:
        rating = r.rating
        if r.rating_count:
            rating = f"{rating} ({r.rating_count})"
        facts.append(("Rated", rating))

    fact_html = "".join(
        f'<div class="fact"><dt>{esc(k)}</dt><dd>{esc(v)}</dd></div>' for k, v in facts
    )

    if img_src:
        figure = (
            f'<figure><img src="{esc(img_src)}" alt="{esc(r.title)}" '
            'fetchpriority="high"></figure>'
        )
    else:
        figure = ""

    title_class = ' class="title-long"' if len(r.title or "") > 44 else ""

    ingredients = "".join(
        f'<li><button type="button" aria-pressed="false"><span>{esc(i)}</span></button></li>'
        for i in r.ingredients
    )

    steps = "".join(
        "<li><p>%s</p></li>" % esc(s).replace("\n", "</p><p>") for s in r.steps
    )

    nutrition = ""
    if r.nutrition:
        cells = "".join(
            f"<div><span>{esc(k)}</span><strong>{esc(v)}</strong></div>"
            for k, v in r.nutrition
        )
        nutrition = (
            '<section class="nutrition"><h2>Per serving</h2>'
            f'<div class="nut-grid">{cells}</div></section>'
        )

    tags = ""
    if r.keywords:
        tags = '<ul class="tags">' + "".join(
            f"<li>{esc(k)}</li>" for k in r.keywords[:6]
        ) + "</ul>"

    source = urlparse(r.source_url)
    source_label = source.netloc.replace("www.", "") or r.site or "source"
    byline_bits = [b for b in (r.author and f"Recipe by {r.author}",
                               r.cuisine and r.cuisine,
                               r.category.split(",")[0].strip() if r.category else "") if b]

    notice = ""
    if r.archived:
        notice = (
            '<p class="notice">The live page blocks automated visits, so this was rebuilt '
            f'from the <b>Internet Archive copy taken {esc(r.archived)}</b>. '
            "Ingredients and method are as they were then.</p>"
        )

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(r.title)}</title>
<meta name="description" content="{esc(r.description)}">
<meta name="robots" content="noindex">
<style>{CSS}</style>
</head>
<body>
<div class="wrap">
  <header class="top">
    <span class="mark">recipe, cleaned</span>
    <span class="tools">
      <a href="{esc(r.source_url)}" rel="noopener">Original on {esc(source_label)}</a>
      <button class="btn" data-print type="button">Print</button>
    </span>
  </header>
  {notice}

  <article>
    <div class="hero">
      <div>
        <h1{title_class}>{esc(r.title)}</h1>
        {f'<p class="lede">{esc(r.description)}</p>' if r.description else ''}
        <dl class="facts">{fact_html}</dl>
      </div>
      {figure}
    </div>

    <hr class="hair">

    <div class="body-grid">
      <aside class="ingredients">
        <h2>Ingredients</h2>
        <ul>{ingredients}</ul>
        {f'<p class="serves-note">Serves {esc(r.serves)}. Tap an ingredient to tick it off.</p>' if r.serves else '<p class="serves-note">Tap an ingredient to tick it off.</p>'}
      </aside>
      <section>
        <h2>Method</h2>
        <ol class="steps">{steps}</ol>
      </section>
    </div>

    {nutrition}
  </article>

  <footer>
    <span>{' &middot; '.join(esc(b) for b in byline_bits) if byline_bits else 'Recipe'}</span>
    {tags}
  </footer>
</div>
<script>{JS}</script>
</body>
</html>
"""


def render_markdown(r: Recipe) -> str:
    out = [f"# {r.title}", ""]
    if r.description:
        out += [r.description, ""]
    meta = []
    if _duration_line(r):
        meta.append(f"**Total** {_duration_line(r)}")
    if r.serves:
        meta.append(f"**Serves** {r.serves}")
    if r.rating:
        meta.append(f"**Rated** {r.rating}")
    if meta:
        out += ["  ".join(meta), ""]
    out += ["## Ingredients", ""]
    out += [f"- {i}" for i in r.ingredients]
    out += ["", "## Method", ""]
    for n, step in enumerate(r.steps, 1):
        out += [f"{n}. {step}"]
    if r.nutrition:
        out += ["", "## Per serving", ""]
        out += [f"- **{k}**: {v}" for k, v in r.nutrition]
    if r.archived:
        out += ["", f"Rebuilt from the Internet Archive copy of {r.archived} (the live page blocks scripts)."]
    out += ["", f"Source: {r.source_url}"]
    return "\n".join(out) + "\n"


def shrink(data: bytes, ctype: str, cap: int = 240_000) -> tuple[bytes, str]:
    """Big sites serve 1-2 MB heroes, which bloats the page and can blow a
    serverless response limit. Re-encode with Pillow when it is there."""
    if len(data) <= cap:
        return data, ctype
    try:
        import io

        from PIL import Image
    except Exception:
        return data, ctype
    try:
        img = Image.open(io.BytesIO(data))
        img = img.convert("RGB") if img.mode not in ("RGB", "L") else img
        if img.width > 1120:
            img = img.resize((1120, round(img.height * 1120 / img.width)), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=80, optimize=True, progressive=True)
        out = buf.getvalue()
        if 0 < len(out) < len(data):
            return out, "image/jpeg"
    except Exception:
        pass
    return data, ctype


def inline_image(url: str) -> str | None:
    if not url:
        return None
    try:
        _, data, ctype = fetch(url, binary=True, limit=8_000_000)
    except Exception:
        return None
    if not data or not (ctype or "").startswith("image/"):
        return None
    data, ctype = shrink(data, ctype)
    if len(data) > 4_000_000:
        return None
    return f"data:{ctype};base64,{base64.b64encode(data).decode()}"


UPLOAD_FORM = """<form class="up" method="post" action="/" enctype="multipart/form-data">
  <p class="line"><span>or a saved page</span></p>
  <label class="drop">
    <input type="file" name="page" accept=".html,.htm,text/html" required>
    <span class="pick">Choose the saved .html page, or drop it here</span>
    <span class="browse">Browse</span>
  </label>
  <button type="submit">Clean this file</button>
  <small>In your browser: File &rarr; Save Page As &rarr; "Web page, HTML only".
  Nothing is uploaded anywhere; it is read by this page and thrown away.</small>
</form>
<script>
(function () {
  var drop = document.querySelector(".up .drop"), input = drop.querySelector("input");
  var pick = drop.querySelector(".pick"), browse = drop.querySelector(".browse");
  drop.addEventListener("dragover", function (e) { e.preventDefault(); drop.classList.add("over"); });
  drop.addEventListener("dragleave", function () { drop.classList.remove("over"); });
  drop.addEventListener("drop", function (e) {
    e.preventDefault(); drop.classList.remove("over");
    if (e.dataTransfer.files.length) { input.files = e.dataTransfer.files; input.dispatchEvent(new Event("change")); }
  });
  input.addEventListener("change", function () {
    if (input.files.length) {
      pick.textContent = input.files[0].name;
      browse.textContent = "Change";
    }
  });
})();
</script>"""


def render_error(message: str, detail: str = "") -> str:
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Recipe not cleaned</title><style>{CSS}</style></head><body>
<div class="error">
  <h1>That one didn't come out.</h1>
  <p>{esc(message)}</p>
  {f'<p class="why">{esc(detail)}</p>' if detail else ''}
  {UPLOAD_FORM}
  <p style="margin-top:26px"><a href="/">&larr; try another URL</a></p>
</div></body></html>"""


HOME = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>recipe, cleaned</title><style>{css}
input[type=url]{{width:100%;font:inherit;font-size:16px;padding:12px 14px;
  background:var(--card);color:var(--ink);border:1px solid var(--rule);
  border-radius:var(--radius)}}
input[type=url]:focus{{outline:2px solid var(--accent);outline-offset:1px;border-color:var(--accent)}}
form{{display:grid;gap:12px;margin-top:26px}}
.shell{{max-width:620px;margin:13vh auto;padding:0 28px}}
h1{{font-family:var(--serif);font-weight:600;font-size:clamp(2rem,6vw,2.9rem);
  line-height:1.08;letter-spacing:-.02em;margin:14px 0 10px}}
p.sub{{color:var(--ink-soft);margin:0 0 6px;max-width:44ch}}
small{{color:var(--ink-faint);font-size:13px}}
button.go{{font:inherit;font-size:15px;font-weight:600;background:var(--accent);
  color:#fff;border:0;border-radius:var(--radius);padding:11px 18px;cursor:pointer;
  justify-self:start}}
button.go:active{{transform:translateY(1px)}}
</style></head><body><div class="shell">
<span class="mark" style="font-family:var(--mono);font-size:11.5px;letter-spacing:.09em;
  text-transform:uppercase;color:var(--ink-faint)">recipe, cleaned</span>
<h1>Just the recipe.</h1>
<p class="sub">Paste a link to any recipe. You get the picture, the ingredients and the
method. No banners, no ads, no sign-in wall.</p>
<form method="get" action="/">
  <input type="url" name="u" required placeholder="https://example.com/recipes/roast-chicken"
         aria-label="Recipe URL" spellcheck="false">
  <button class="go" type="submit">Clean it</button>
</form>
<small style="margin-top:14px;display:block">Works on any site that publishes
schema.org recipe data: BBC Good Food, Jamie Oliver, NYT Cooking, most food blogs.</small>
{upload}
</div></body></html>"""


# ---------------------------------------------------------------- serving


MAX_UPLOAD = 40 * 1024 * 1024


def _multipart(body: bytes, boundary: bytes) -> dict:
    """Just enough multipart/form-data parsing to read one uploaded file."""
    parts: dict[str, tuple[bytes, str]] = {}
    for chunk in body.split(b"--" + boundary):
        head, sep, data = chunk.partition(b"\r\n\r\n")
        if not sep:
            continue
        head_text = head.decode("latin-1", "replace")
        name = re.search(r'name="([^"]*)"', head_text)
        if not name:
            continue
        filename = re.search(r'filename="([^"]*)"', head_text)
        if data.endswith(b"\r\n"):
            data = data[:-2]
        parts[name.group(1)] = (data, filename.group(1) if filename else "")
    return parts


def clean_upload(ctype: str, body: bytes) -> tuple[int, str]:
    """Turn an uploaded saved page into (status, html).

    Both servers call this, so the local UI and the deployed one can't drift.
    """
    if len(body) > MAX_UPLOAD:
        return 413, render_error("That file is far too big to be a recipe page.")
    match = re.search(r'boundary="?([^";]+)"?', ctype or "")
    if not match:
        return 400, render_error("That wasn't a file. Use the form on the front page.")
    raw, filename = _multipart(body, match.group(1).encode("latin-1")).get("page", (b"", ""))
    if not raw.strip():
        return 400, render_error("No file came through. Pick the saved .html page and try again.")
    page = raw.decode("utf-8", "replace")
    if "<html" not in page.lower() and "<!doctype" not in page.lower():
        return 422, render_error(
            "That file doesn't look like a saved web page.",
            f"{filename or 'upload'}: {len(raw)} bytes. "
            "In your browser use File > Save Page As, then pick 'Web page, HTML only'.",
        )
    source = _canonical(page) or f"file://{filename or 'saved-page.html'}"
    try:
        recipe = extract_html(page, source)
    except CleanError as e:
        return 422, render_error(str(e), filename)
    except Exception as e:  # noqa: BLE001
        return 500, render_error("Something broke while cleaning that file.", repr(e))
    sys.stderr.write("  cleaned a saved page: %s (%s)\n" % (recipe.title, filename))
    return 200, render(recipe, image_uri=inline_image(recipe.image))


class Handler(BaseHTTPRequestHandler):
    server_version = "recipeclean"

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path not in ("/", "/index.html"):
            self._send(404, render_error("Nothing at that address."))
            return
        query = parse_qs(parsed.query)
        url = (query.get("u") or [""])[0].strip()
        if not url:
            self._send(200, home_page())
            return
        try:
            recipe = extract(url)
            page = render(recipe, image_uri=inline_image(recipe.image))
            self._send(200, page)
        except CleanError as e:
            self._send(422, render_error(str(e), url))
        except Exception as e:  # noqa: BLE001 - a browser tab should never see a traceback
            self._send(500, render_error("Something broke while cleaning that page.", repr(e)))

    def do_POST(self) -> None:  # noqa: N802
        """A saved page instead of a URL: same pipeline, no network needed."""
        ctype = self.headers.get("Content-Type") or ""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        body = self.rfile.read(length) if length else b""
        code, page = clean_upload(ctype, body)
        self._send(code, page)

    def _send(self, code: int, body: str) -> None:
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("  %s\n" % (fmt % args))


def serve(port: int, open_browser: bool) -> None:
    try:
        httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError as e:
        raise SystemExit(f"Port {port} is busy: {e}") from e
    url = f"http://127.0.0.1:{port}/"
    print(f"recipeclean listening on {url}  (ctrl-c to stop)")
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


# ---------------------------------------------------------------- cli


def slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return (slug[:60] or "recipe").strip("-")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="recipeclean",
        description="Pull a recipe out of any recipe page and drop everything else.",
    )
    ap.add_argument("url", nargs="?", help="recipe URL, or a saved .html page (omit to run the local web UI)")
    ap.add_argument("-o", "--out", help="where to write the cleaned page")
    ap.add_argument("--no-image", action="store_true", help="don't inline the photo (keeps a remote link)")
    ap.add_argument("--markdown", action="store_true", help="print markdown to stdout instead of a page")
    ap.add_argument("--json", action="store_true", help="print the parsed recipe as JSON")
    ap.add_argument("--open", action="store_true", help="open the result in your browser")
    ap.add_argument("--serve", action="store_true", help="run the local web UI")
    ap.add_argument("--port", type=int, default=8765, help="port for the web UI (default 8765)")
    ap.add_argument(
        "--fetch",
        choices=("auto", "http", "browser"),
        default="auto",
        help="auto escalates past bot blocks with curl_cffi then Chromium; "
        "http stays a plain request; browser renders every page in Chromium",
    )
    args = ap.parse_args(argv)

    global FETCH_MODE
    FETCH_MODE = args.fetch

    if args.serve or not args.url:
        serve(args.port, open_browser=not args.url)
        return 0

    try:
        if args.url.lower().endswith((".html", ".htm")) and os.path.isfile(args.url):
            with open(args.url, encoding="utf-8", errors="replace") as fh:
                saved = fh.read()
            recipe = extract_html(saved, "file://" + os.path.abspath(args.url))
        else:
            recipe = extract(args.url)
    except CleanError as e:
        print(f"recipeclean: {e}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(recipe.as_dict(), indent=2, ensure_ascii=False))
        return 0
    if args.markdown:
        sys.stdout.write(render_markdown(recipe))
        return 0

    uri = None if args.no_image else inline_image(recipe.image)
    page = render(recipe, image_uri=uri)
    out = args.out or f"{slugify(recipe.title)}.html"
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(page)
    print(f"{recipe.title}  ->  {out}")
    print(f"  {len(recipe.ingredients)} ingredients, {len(recipe.steps)} steps, photo {'inlined' if uri else 'linked'}")
    if LAST_TRANSPORT != "http":
        how = {
            "browser": "a headless browser",
            "curl_cffi": "a browser-like TLS fingerprint",
            "archive": f"the Internet Archive copy of {LAST_ARCHIVE}",
        }.get(LAST_TRANSPORT, LAST_TRANSPORT)
        print(f"  (the site refused a plain request, so this came from {how})")
    if args.open:
        webbrowser.open("file://" + __import__("os").path.abspath(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
