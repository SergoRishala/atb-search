"""Версія 2: акційні товари напряму з API магазинів і автоматичний розбір будь-якого магазину за посиланням.

Запити йдуть під чесною назвою бота. Якщо сайт відмовляє (403, 429, перевірка Cloudflare),
показуємо це користувачу і захист не обходимо.
"""
import html as html_lib
import ipaddress
import json
import os
import re
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup, NavigableString
from flask import Blueprint, jsonify, request

bp = Blueprint("v2", __name__)
UA = "Mozilla/5.0 (compatible; AkciiTestBot/1.0; +https://atb-search.vercel.app)"
MAX_BYTES = 6 * 1024 * 1024
BUDGET = 35             # секунд на один розбір незнайомого сайту
CACHE_TTL = 300
KYIV = ZoneInfo("Europe/Kyiv")
_cache, _hits = {}, {}


class SiteError(Exception):
    """Зрозуміле користувачу пояснення, чому не вийшло."""


class Blocked(SiteError):
    """Сайт відмовив саме цьому серверу."""


# ───────────── безпечне завантаження ─────────────
def _public(ip):
    a = ipaddress.ip_address(ip)
    a = getattr(a, "ipv4_mapped", None) or a
    return a.is_global and not a.is_multicast


def check_url(url):
    """Адресу вводить хто завгодно, тому пускаємо лише на звичайні публічні сайти."""
    p = urlsplit(url)
    try:
        port = p.port
    except ValueError:
        raise SiteError("Неправильна адреса")
    if p.scheme not in ("http", "https") or not p.hostname or p.username or port not in (None, 80, 443):
        raise SiteError("Потрібна звичайна адреса сайту, наприклад https://shop.ua")
    try:
        ips = {i[4][0] for i in socket.getaddrinfo(p.hostname, port or 443, type=socket.SOCK_STREAM)}
    except (socket.gaierror, UnicodeError):
        raise SiteError(f"Сайт {p.hostname} не знайдено. Перевір адресу")
    if not ips or not all(_public(i) for i in ips):
        raise SiteError("Ця адреса не є публічним сайтом")


def _check_peer(r):
    """Ще раз перевіряємо, куди справді під'єдналися (DNS міг змінитися після перевірки)."""
    sock = getattr(getattr(r.raw, "_connection", None), "sock", None)
    if sock is not None and not os.environ.get("HTTPS_PROXY"):
        try:
            peer = sock.getpeername()[0]
        except OSError:
            return
        if not _public(peer):
            raise SiteError("Ця адреса не є публічним сайтом")


def fetch(url, params=None, body=None, accept="text/html,application/xhtml+xml,*/*;q=0.8", timeout=15):
    """Повертає (кінцева адреса, текст)."""
    for _ in range(6):
        check_url(url)
        host = urlsplit(url).hostname
        try:
            with requests.request("POST" if body is not None else "GET", url, params=params, json=body, timeout=timeout,
                                  stream=True, allow_redirects=False,
                                  headers={"User-Agent": UA, "Accept": accept, "Accept-Language": "uk-UA,uk;q=0.9"}) as r:
                _check_peer(r)
                if r.is_redirect:
                    url, params = urljoin(r.url, r.headers["location"]), None
                    continue
                if r.status_code in (401, 403, 429, 503) or "cf-mitigated" in r.headers:
                    raise Blocked(f"{host} не пускає автоматичні запити (код {r.status_code})")
                if r.status_code != 200:
                    raise SiteError(f"{host} відповів кодом {r.status_code}")
                data, stop = bytearray(), time.time() + timeout
                for chunk in r.iter_content(65536):
                    data += chunk
                    if len(data) > MAX_BYTES or time.time() > stop:
                        raise SiteError(f"Сторінка {host} завелика або вантажиться надто довго")
                charset = re.search(r"charset=[\"']?([\w-]+)", r.headers.get("content-type", ""), re.I) or \
                    re.search(r"<meta[^>]+charset=[\"']?([\w-]+)", data[:3000].decode("ascii", "ignore"), re.I)
                try:
                    return r.url, data.decode(charset.group(1) if charset else "utf-8", "replace")
                except LookupError:
                    return r.url, data.decode("utf-8", "replace")
        except requests.RequestException as e:
            raise SiteError(f"{host} не відповідає ({type(e).__name__})")
    raise SiteError("Забагато перенаправлень")


def fetch_json(url, params=None, body=None):
    try:
        return json.loads(fetch(url, params, body, "application/json")[1])
    except ValueError:
        raise SiteError(f"{urlsplit(url).hostname} відповів не у форматі JSON")


def cached(key, fn):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < CACHE_TTL:
        return hit[1]
    value = fn()
    if len(_cache) > 200:
        _cache.clear()
    _cache[key] = (time.time(), value)
    return value


# ───────────── товари ─────────────
def number(v):
    """«1 250,50 грн» → 1250.5; «1.250 грн» → 1250.0"""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    m = re.search(r"\d(?:[\d\s.,]*\d)?", str(v))
    if not m:
        return None
    s = re.sub(r"\s", "", m.group(0))
    tail = re.search(r"[.,](\d{1,2})$", s)
    whole = re.sub(r"\D", "", s[:tail.start()] if tail else s)
    return float((whole or "0") + ("." + tail.group(1) if tail else ""))


def web(url, base):
    try:
        u = urljoin(base, str(url or "").strip())
        return u if urlsplit(u).scheme in ("http", "https") else ""
    except ValueError:
        return ""


def row(name, new, old, url, img, base):
    name = " ".join(html_lib.unescape(str(name or "")).split())[:200]
    new, old = number(new), number(old)
    if not name or not new:
        return None
    if not old or old <= new or new < old * 0.04:
        old = None
    return {"name": name, "price": new, "old": old, "off": round((1 - new / old) * 100) if old else 0,
            "url": web(url, base) if url else "", "img": web(img, base) if img else ""}


def compact(rows):
    out = {}
    for r in rows:
        if r:
            out.setdefault(r["url"] or r["name"], r)
    return list(out.values())


def soup_of(text):
    return BeautifulSoup(text, "lxml")


def img_of(tag):
    for k in ("data-src", "data-lazy-src", "data-lazy", "data-original", "src", "data-srcset", "srcset"):
        v = (tag.get(k) or "").strip() if tag else ""
        if v and not v.startswith("data:") and "lazyimage" not in v:
            return re.split(r",\s+", v)[0].split(" ")[0] if "srcset" in k else v
    return ""


NOT_PHOTO = re.compile(r"badge|icon|label|sticker|logo|\.svg|placeholder|blank|loader|spacer|no-?image|\.gif", re.I)


def picture(card):
    """Фото товару, зокрема коли сайт підвантажує його скриптом із нестандартного атрибута чи <noscript>."""
    found = [img_of(t) for t in card.find_all(["img", "source"])]
    for t in card.find_all(True):
        for v in t.attrs.values():
            if isinstance(v, str) and t.name not in ("a", "script"):
                found += re.findall(r"(?:https?:)?/[^\s\"'()<>,]+?\.(?:jpe?g|png|webp|avif)(?:\?[^\s\"'()<>,]*)?", v)
    for t in card.find_all("noscript"):
        found += re.findall(r"src=[\"']([^\"']+)", str(t))
    return next((i for i in found if i and not NOT_PHOTO.search(i)), "")


def with_param(url, key, value):
    p = urlsplit(url)
    q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if k != key] + [(key, str(value))]
    return urlunsplit(p._replace(query=urlencode(q), fragment=""))


def next_link(soup, url):
    """Посилання на наступну сторінку списку або None."""
    cur = re.search(r"(?:[?&](?:page|p|PAGEN_\d+)=|/page[-/])(\d+)", url)
    want = (int(cur.group(1)) if cur else 1) + 1
    host = urlsplit(url).hostname
    for a in soup.select("link[rel=next][href], a[rel=next][href], a[class*=next][href]"):
        u = web(a["href"], url)
        if u and u.split("#")[0] != url and urlsplit(u).hostname == host and re.search(rf"(?<!\d){want}(?!\d)", u):
            return u
    for a in soup.select("a[href]"):
        u = web(a["href"], url)
        if u and urlsplit(u).hostname == host and urlsplit(u).path.split("/page")[0].rstrip("/") == \
                urlsplit(url).path.split("/page")[0].rstrip("/") and \
                re.search(rf"(?:[?&](?:page|p|PAGEN_\d+)=|/page[-/]){want}(?!\d)", u):
            return u
    return None


# ───────────── JYSK ─────────────
def jysk(cursor, promo):
    start = int(cursor or 0)
    p = fetch_json("https://jysk.ua/service/search/search", body={
        "locale": "uk-ua", "q": "", "size": 36, "from": start, "type": "products", "filters": [],
        "showTotalHitsForTypes": ["products"], "sort": "score", "staticFilters": [{"name": "onSale"}]}).get("products") or {}
    hits, rows = p.get("hits") or [], []
    for h in hits:
        price = h.get("price") or {}
        shown, raw = price.get("formatted") or {}, price.get("unformatted") or {}
        images = (h.get("media") or {}).get("images") or [{}]
        rows.append(row(h.get("title"), shown.get("gross") or raw.get("campaign") or raw.get("minSingle"),
                        shown.get("beforePrice"), h.get("url"), images[0].get("url"), "https://jysk.ua"))
    total = p.get("totalHits")
    total = total.get("value") if isinstance(total, dict) else total
    start += len(hits)
    return {"rows": rows, "total": total, "next": str(start) if hits and start < (total or 0) else None}


# ───────────── магазини, де товари розкладені по акціях (Ева, АТБ) ─────────────
def by_promos(promos, goods, cursor, promo):
    """cursor «адреса~сторінка». Коли акція закінчилась, переходимо до наступної."""
    slugs = [p["id"] for p in promos]
    if promo and promo not in slugs:
        raise SiteError("Ця акція вже закінчилася")
    slug, _, page = (cursor or "").rpartition("~")
    slug, page = (slug, int(page)) if slug else (promo or (slugs[0] if slugs else ""), 1)
    if slug not in slugs:
        raise SiteError("Чинних акцій не знайдено" if not slugs else "Список акцій оновився, почни спочатку")
    rows = []
    for _ in range(4):                      # маленькі акції збираємо разом, порожні пропускаємо
        got, total, more = goods(slug, page)
        rows += got
        title = next(p["title"] for p in promos if p["id"] == slug)
        if more:
            nxt = f"{slug}~{page + 1}"
        else:
            i = slugs.index(slug) + 1
            nxt = f"{slugs[i]}~1" if not promo and i < len(slugs) else None
        if len(rows) >= 20 or not nxt:
            break
        slug, page = nxt.rpartition("~")[0], int(nxt.rpartition("~")[2])
    return {"rows": rows, "total": total if promo else None, "promo": title, "next": nxt,
            "promos": None if cursor else promos}


EVA = "https://api.eva.ua/v1/ua/api/promotions"


def eva_promos():
    def page(n):
        d = fetch_json(EVA, {"page": n, "sort": "promotion_datetime_from", "order": "desc"}).get("data") or {}
        return (d.get("items") or {}).get("hits") or []
    with ThreadPoolExecutor(3) as pool:     # найновіші 6 сторінок: старіші акції здебільшого вже закінчилися
        found = [p for hits in pool.map(page, range(1, 7)) for p in hits]
    now, out = datetime.now(KYIV).strftime("%Y-%m-%d %H:%M:%S"), {}
    for p in found:
        m = re.search(r"promotion/([\w-]+)", str(p.get("promotion_url") or ""))
        online = "online" in (p.get("promotion_type_area") or ["online"])
        if m and online and not p.get("promotion_is_only_for_mobile_app") and \
                (p.get("promotion_datetime_from") or "") <= now <= (p.get("promotion_datetime_to") or "9"):
            out[m.group(1)] = {"id": m.group(1), "title": " ".join(str(p.get("promotion_title") or m.group(1)).split()),
                               "until": (p.get("promotion_datetime_to") or "")[:10]}
    return list(out.values())


def eva(cursor, promo):
    def goods(slug, page):
        d = fetch_json(f"{EVA}/{slug}", {"page": page}).get("data") or {}
        rows = [row(h.get("name"), h.get("final_price"), h.get("price"), f"/ua/pr{h.get('id')}/",
                    "https://cdn-prod.eva.ua/img/300/300/resize" + h["image"] if h.get("image") else "", "https://eva.ua")
                for h in d.get("hits") or []]
        return rows, d.get("total"), page < ((d.get("pageable") or {}).get("count_pages") or 0)
    return by_promos(cached("eva", eva_promos), goods, cursor, promo)


ATB = "https://www.atbmarket.com"


def atb_promos():
    url, text = fetch(ATB + "/promo/all")
    out = {}
    for item in soup_of(text).select(".actions-list__item"):
        a = item.select_one("a[href*='/promo/']")
        m = re.search(r"/promo/([\w-]+)", a["href"]) if a else None
        if m and m.group(1) != "all":
            img = item.select_one("img")
            t = item.select_one("[class*='title'], h2, h3, h4")
            title = (t.get_text(" ", strip=True) if t else "") or (img.get("alt", "") if img else "") or m.group(1)
            out.setdefault(m.group(1), {"id": m.group(1), "title": " ".join(title.split())})
    return list(out.values())


def atb(cursor, promo):
    def goods(slug, page):
        url, text = fetch(f"{ATB}/promo/{slug}", {"page": page} if page > 1 else None)
        soup, rows = soup_of(text), []
        for c in soup.select("article.catalog-item"):
            a, img = c.select_one(".catalog-item__title a"), c.select_one(".catalog-item__photo img, img")
            new, old = c.select_one("data.product-price__top"), c.select_one("data.product-price__bottom")
            if a and new:
                rows.append(row(a.get_text(" "), new.get("value"), old.get("value") if old else None,
                                a.get("href"), img_of(img), ATB))
        pages = [int(n) for a in soup.select(".product-pagination a[href]") for n in re.findall(r"[?&]page=(\d+)", a["href"])]
        return rows, None, page < max(pages, default=1)
    return by_promos(cached("atb", atb_promos), goods, cursor, promo)


# ───────────── Аврора ─────────────
def avrora(cursor, promo):
    start = "https://avrora.ua/vsi-tovary/?features_hash=92-Y"      # розділ «Товари зі знижками»
    url = cursor or start
    if urlsplit(url).hostname != "avrora.ua":
        raise SiteError("Неправильна сторінка")
    url, text = fetch(url)
    soup, rows = soup_of(text), []
    for c in soup.select(".ty-grid-list__item, .ty-product-list, .ty-compact-list__item"):
        a = c.select_one("a.product-title")
        new = c.select_one("[id^='sec_discounted_price_'], .ty-price .ty-price-num, .ty-price")
        old = c.select_one("[id^='sec_list_price_'], [id^='sec_old_price_'], .ty-strike, .ty-list-price")
        if a and new:
            rows.append(row(a.get("title") or a.get_text(" "), new.get_text(" "), old.get_text(" ") if old else None,
                            a.get("href"), img_of(c.select_one("img.ty-pict, .ty-grid-list__image img, img")), url))
    return {"rows": rows, "next": next_link(soup, url)}


# ───────────── запасний варіант: наша база ─────────────
# Публічний ключ лише для читання, той самий, що й у коді основного сайту
DB = "https://juxscgcipxuaedbnzhbn.supabase.co/rest/v1/products"
DB_KEY = "sb_publishable_z1FKAb2RPlCtftjd3snP5w_iobTigJk"


def from_db(name, start, reason):
    """Ева й Аврора не пускають сервери Vercel, тож показуємо товари, які зібрав домашній комп'ютер."""
    try:
        r = requests.get(DB, timeout=12, headers={"apikey": DB_KEY, "Prefer": "count=estimated"},
                         params={"select": "name,new_price,old_price,url,image,updated_at", "store": "eq." + name,
                                 "discount": "gt.0", "order": "discount.desc,key.asc", "limit": 36, "offset": start})
        items = r.json() if r.ok else []
    except (requests.RequestException, ValueError):
        items = []
    if not items:
        if start:
            return {"rows": [], "next": None}
        raise SiteError(reason)
    total = (r.headers.get("content-range") or "").rpartition("/")[2]
    day = max(str(i.get("updated_at") or "")[:10] for i in items)
    return {"rows": [row(i["name"], i["new_price"], i["old_price"], i["url"], i["image"], "https://" + name) for i in items],
            "total": int(total) if total.isdigit() else None, "next": f"db:{start + 36}" if len(items) == 36 else None,
            "how": "твоя база", "steps": [f"{reason}, тому це товари з бази основного сайту, оновлено {'.'.join(day.split('-')[::-1])}"]}


# ───────────── будь-який магазин ─────────────
CUR = re.compile(r"грн|₴|\buah\b", re.I)
PRICE = re.compile(r"^(?:від\s+)?(?:(?:грн|₴|uah)\.?\s*)?(\d[\d\s]*(?:[.,]\d{1,2})?)\s*(?:грн|₴|uah)?\.?(?:\s*/\s*(?:шт|уп|кг|л)\.?)?$", re.I)
OLD = re.compile(r"old|cross|prev|strike|through|regular|before|was", re.I)
TITLE = re.compile(r"name|title", re.I)
PROMO = re.compile(r"акці|акци|знижк|скидк|розпродаж|распродаж|суперцін|\boutlet\b|aktsi|\bakci|\bakts|znizhk|znyzhk|skidk|rozprodazh|r[ao]sprodazh|\bpromo|\bsales?\b|discount|\bactions?\b", re.I)
NOT_PROMO = re.compile(r"polic|umov|правил|умови|blog|новин|news|career|вакан|login|account|cart|instagram|facebook|\.pdf|promokod", re.I)


def txt(el):
    return " ".join(el.get_text(" ").split())


def marks(el):
    return " ".join(el.get("class") or []) + " " + " ".join(k + " " + str(v) for k, v in el.attrs.items()
                                                                  if k.startswith(("data-", "itemprop", "aria")))


def is_old(el, card):
    while el is not None and el is not card:
        if el.name in ("s", "del", "strike") or OLD.search(marks(el)) or "line-through" in str(el.get("style")):
            return True
        el = el.parent
    return False


def price_tags(root):
    """Найменші елементи, увесь текст яких це ціна з валютою."""
    out = {}
    for s in root.find_all(string=CUR):
        el = s.parent
        if len(s) > 60 or el is None or el.name in ("script", "style", "noscript", "option"):
            continue
        for _ in range(4):
            if el is None or el.name in ("body", "html", "[document]"):
                break
            t = txt(el)
            if len(t) > 30:
                break
            m = PRICE.match(t)
            if m:
                out[id(el)] = (el, number(m.group(1)))
                break
            el = el.parent
    return list(out.values())


def title_of(card):
    best = None
    for t in card.find_all(True):
        s = txt(t) if t.name in ("a", "div", "span", "p", "h2", "h3", "h4", "h5") else ""
        if 5 <= len(s) <= 220 and not CUR.search(s) and re.search(r"[^\W\d_]{3}", s):
            score = (2 if TITLE.search(marks(t)) else 0) + (1 if t.name in ("a", "h2", "h3", "h4", "h5") else 0) + min(len(s), 60) / 100
            if best is None or score > best[0]:
                best = (score, t, s)
    return best


def html_goods(soup, base):
    cards = {}
    for el, _ in price_tags(soup):
        p = el.parent
        for _ in range(9):
            if p is None or p.name in ("body", "html", "[document]"):
                break
            if p.find("img") and p.find("a", href=True) and title_of(p):
                cards[id(p)] = p
                break
            p = p.parent
    rows = []
    for card in cards.values():
        if any(id(d) in cards for d in card.find_all(True)):
            continue
        tags = price_tags(card)
        if len(tags) > 8:
            continue
        _, el, name = title_of(card)
        old = [v for e, v in tags if v and is_old(e, card)]
        new = [(v, bool(re.search(r"/\s*(?:за|100)|за\s+1", txt(e.parent)))) for e, v in tags if v and not is_old(e, card)]
        if not old:                         # «<del>33.99</del>» без валюти теж стара ціна
            old = [number(txt(d)) for d in card.find_all(["del", "s", "strike"]) if re.fullmatch(r"\d[\d\s]*(?:[.,]\d{1,2})?", txt(d))]
        main = [v for v, unit in new if not unit] or [v for v, _ in new]
        if not main and len(old) > 1:
            main = [min(old)]
        if not main:
            continue
        o = max(old) if old else (max(main) if len(set(main)) == 2 else None)
        off = re.search(r"[-−–]\s?(\d{1,2})\s?%", txt(card))
        price = min(main, key=lambda v: abs(v - o * (1 - int(off.group(1)) / 100))) if off and o else min(main)
        link = el if el.name == "a" and el.get("href") else el.find_parent("a", href=True) or el.find("a", href=True) or card.find("a", href=True)
        if link["href"].startswith(("#", "javascript")):
            link = next((a for a in card.find_all("a", href=True) if not a["href"].startswith(("#", "javascript"))), link)
        img = picture(card)
        rows.append(row(name, price, o, link["href"], img, base))
    return compact(rows)


NAME_K = ("name", "title", "productName", "product_name", "displayName")
OLD_K = ("old_price", "oldPrice", "priceOld", "price_old", "oldprice", "regular_price", "regularPrice", "compareAtPrice",
         "compare_at_price", "beforePrice", "listPrice", "fullPrice", "basePrice", "base_price", "priceBeforeDiscount")
NEW_K = ("final_price", "finalPrice", "special_price", "specialPrice", "sale_price", "salePrice", "discountPrice", "discount_price",
         "promoPrice", "currentPrice", "current_price", "newPrice", "price", "lowPrice")
URL_K = ("url", "link", "href", "productUrl", "product_url", "canonicalUrl", "path")
IMG_K = ("image", "img", "imageUrl", "image_url", "picture", "photo", "thumbnail", "mainImage", "images")


def first(d, keys, deep=("value", "amount", "url", "src", "price", "original", "path")):
    for k in keys:
        v = d.get(k)
        for _ in range(3):
            v = v[0] if isinstance(v, list) and v else v
            if isinstance(v, dict):
                v = next((v[x] for x in deep if v.get(x)), None)
        if isinstance(v, (str, int, float)) and not isinstance(v, bool) and v != "":
            return v
    return None


def json_goods(soup, base):
    """Товари, які магазин поклав у код сторінки: schema.org та дані для скриптів."""
    out = []

    def walk(o, depth=0):
        if depth > 14 or len(out) > 600:
            return
        if isinstance(o, list):
            for x in o:
                walk(x, depth + 1)
        elif isinstance(o, dict):
            src = {**o, **o["offers"]} if isinstance(o.get("offers"), dict) else \
                {**o, **o["offers"][0]} if isinstance(o.get("offers"), list) and o["offers"] and isinstance(o["offers"][0], dict) else o
            name, new, url = first(o, NAME_K, ("uk", "ua", "value")), first(src, NEW_K), first(o, URL_K) or first(src, URL_K)
            if isinstance(name, str) and number(new) and isinstance(url, str) and len(name) > 4:
                old = first(src, OLD_K)
                if old is None and src.get("price") is not None:
                    old = first(src, ("price",))
                out.append(row(name, new, old, url, first(o, IMG_K), base))
                return
            for v in o.values():
                if isinstance(v, (dict, list)):
                    walk(v, depth + 1)
    for s in soup.find_all("script"):
        t = s.string or ""
        if "json" in (s.get("type") or "") and len(t) > 40:
            try:
                walk(json.loads(t))
            except (ValueError, RecursionError):
                pass
    return compact(out)


def extract(url, text):
    soup = soup_of(text)
    options = [("дані в коді сторінки", json_goods(soup, url)), ("картки на сторінці", html_goods(soup, url))]
    how, rows = max(options, key=lambda o: (sum(1 for r in o[1] if r["old"]) * 3 + len(o[1])))
    photos = {k: r["img"] for _, found in options for r in found if r["img"] for k in (r["url"], r["name"]) if k}
    for r in rows:                          # фото, якого немає в картці, часто є в даних сторінки
        r["img"] = r["img"] or photos.get(r["url"]) or photos.get(r["name"], "")
    return soup, rows, how


def woo(base, page):
    """WooCommerce має відкритий API з фільтром «зі знижкою»."""
    items = fetch_json(base + "/wp-json/wc/store/v1/products", {"on_sale": "true", "per_page": 48, "page": page})
    rows = []
    for i in items if isinstance(items, list) else []:
        p = i.get("prices") or {}
        k = 10 ** int(p.get("currency_minor_unit") or 0)
        new, old = number(p.get("price")), number(p.get("regular_price"))
        rows.append(row(i.get("name"), new and new / k, old and old / k, i.get("permalink"), first(i, ("images",), ("src",)), base))
    return {"rows": rows, "next": f"woo:{page + 1}:{base}" if len(rows) == 48 else None}


def shopify(base, page):
    items = fetch_json(base + "/products.json", {"limit": 250, "page": page}).get("products") or []
    rows = []
    for i in items:
        v = min(i.get("variants") or [{}], key=lambda x: number(x.get("price")) or 1e12)
        rows.append(row(i.get("title"), v.get("price"), v.get("compare_at_price"), f"/products/{i.get('handle')}", first(i, ("images",), ("src",)), base))
    return {"rows": [r for r in rows if r and r["old"]], "next": f"shopify:{page + 1}:{base}" if len(items) == 250 else None}


def bare(host):
    return re.sub(r"^www\.", "", host or "")


def promo_links(soup, url, inside=None):
    """Посилання, схожі на розділ акцій, від найкращих."""
    found = {}
    for a in soup.find_all("a", href=True):
        u = web(a["href"], url).split("#")[0]
        p = urlsplit(u)
        if not u or bare(p.hostname) != bare(urlsplit(url).hostname) or u.rstrip("/") == url.rstrip("/") or NOT_PROMO.search(u):
            continue
        t = txt(a) or a.get("title") or (a.find("img") or {}).get("alt") or ""
        path = p.path + "?" + p.query
        if inside:
            score = 3 if p.path.startswith(inside) and len(p.path.rstrip("/")) > len(inside.rstrip("/")) and not re.search(r"[?&]p(?:age)?=|/page", path) else 0
        else:
            score = (4 if PROMO.search(t) and len(t) < 45 else 0) + (3 if PROMO.search(path) else 0) - path.strip("/").count("/")
        if score > 0:
            found[u] = max(score, found.get(u, 0))
    return sorted(found, key=lambda u: (-found[u], len(u)))


def scan(urls):
    """Відкриває кілька сторінок одночасно і повертає розібрані."""
    def one(u):
        try:
            final, text = fetch(u, timeout=12)
            return (final, *extract(final, text))
        except SiteError:
            return None
    with ThreadPoolExecutor(4) as pool:
        return [x for x in pool.map(one, urls) if x]


def good(page):
    return sum(3 if r["old"] else 1 for r in page[2])


def custom(cursor, site):
    if cursor:
        kind, _, rest = cursor.partition(":")
        if kind in ("woo", "shopify"):
            page, _, base = rest.partition(":")
            return (woo if kind == "woo" else shopify)(base, int(page))
        if kind == "guess":                 # посилання на сторінку 2 не видно, тож пробуємо типові адреси
            seen = {r["url"] for r in compact(extract(*fetch(rest))[1])}
            for key in ("page", "p"):
                for url, soup, rows, _ in scan([with_param(rest, key, 2)]):
                    if rows and len({r["url"] for r in rows} - seen) > len(rows) / 2:
                        nxt = next_link(soup, url)
                        return {"rows": rows, "next": "url:" + nxt if nxt else f"more:{key}:3:{rest}"}
            return {"rows": [], "next": None}
        if kind == "more":
            key, n, base = rest.split(":", 2)
            url, text = fetch(with_param(base, key, int(n)))
            rows = extract(url, text)[1]
            return {"rows": rows, "next": f"more:{key}:{int(n) + 1}:{base}" if rows else None}
        url, text = fetch(rest)
        soup, rows, _ = extract(url, text)
        nxt = next_link(soup, url) if rows else None
        return {"rows": rows, "next": "url:" + nxt if nxt else None}

    steps, started = [], time.time()
    url, text = fetch(site)
    soup, rows, how = extract(url, text)
    base = "{0.scheme}://{0.netloc}".format(urlsplit(url))
    host = urlsplit(url).hostname
    steps.append(f"Відкрив {host}")
    for mark, name, api in (("wp-content", "WooCommerce", woo), ("cdn.shopify", "Shopify", shopify)):
        if mark in text:
            try:
                got = api(base, 1)
                if compact(got["rows"]):
                    return {**got, "steps": steps + [f"Знайшов відкритий API {name} з товарами"], "how": f"API {name}", "name": host}
            except (SiteError, AttributeError, TypeError, ValueError):
                pass
    start = (url, soup, rows, how)
    deep = urlsplit(url).path.strip("/").count("/") > 0 or bool(PROMO.search(urlsplit(url).path))
    best = start if deep and good(start) >= 6 else None
    if best is None:
        links = promo_links(soup, url)[:6]
        if links:
            steps.append(f"Знайшов розділів, схожих на акції: {len(links)}")
        else:
            links = [base + p for p in ("/promo", "/sale", "/aktsii", "/akcii", "/promotions", "/discounts")]
            steps.append("Посилання на акції не видно, пробую типові адреси")
        pages = scan(links)
        best = max(pages, key=good, default=None)
        if (best is None or good(best) < 6) and time.time() - started < BUDGET / 2:
            inner = []                      # розділ може бути списком акцій, а товари всередині кожної
            for p in pages:
                inner += promo_links(p[1], p[0], urlsplit(p[0]).path)[:4]
            if inner:
                steps.append("Товарів там мало, відкриваю окремі акції")
                pages += scan(list(dict.fromkeys(inner))[:8])
                best = max(pages, key=good, default=None)
        if best is None or good(start) > good(best):
            best = start
    url, soup, rows, how = best
    if not rows:
        raise SiteError(f"На {host} не вдалося знайти товари. Можливо, сайт показує їх лише через скрипти. "
                        "Спробуй вставити посилання прямо на сторінку акцій")
    if sum(1 for r in rows if r["old"]) < 3:
        if not PROMO.search(urlsplit(url).path):
            raise SiteError(f"На {bare(host)} є товари, але акційних не видно. Встав посилання прямо на сторінку акцій цього магазину")
        steps.append("Увага: старих цін на сторінці немає, тому знижку перевірити не можна")
    steps.append(f"Взяв товари зі сторінки {urlsplit(url).path or '/'} ({how})")
    nxt = next_link(soup, url)
    return {"rows": rows, "next": "url:" + nxt if nxt else "guess:" + url if len(rows) >= 12 else None,
            "steps": steps, "how": how, "name": bare(host), "source": url}


STORES = {
    "atb": ("АТБ", "сторінки акцій", atb, "atbmarket.com"),
    "avrora": ("Аврора", "сторінки знижок", avrora, "avrora.ua"),
    "eva": ("Ева", "API", eva, "eva.ua"),
    "jysk": ("JYSK", "API", jysk, "jysk.ua"),
}


def too_many(ip):
    now = time.time()
    if len(_hits) > 2000:
        _hits.clear()
    recent = [t for t in _hits.get(ip, []) if now - t < 60]
    _hits[ip] = recent + [now]
    return len(recent) >= 40


@bp.get("/api/v2/promo")
def promo():
    if too_many(request.headers.get("x-real-ip") or request.remote_addr):
        return jsonify(error="Забагато запитів, зачекай хвилину"), 429
    store, cursor = request.args.get("store", ""), request.args.get("cursor", "")[:1500]
    site, choice = " ".join(request.args.get("site", "").split())[:500], request.args.get("promo", "")[:200]
    started = time.time()
    try:
        if site:
            site = site if "://" in site else "https://" + site
            host = bare(urlsplit(site).hostname)
            store = next((k for k, s in STORES.items() if s[3] == host), "")
        if store in STORES:
            name, how, fn, _ = STORES[store]
            if cursor.startswith("db:"):
                data = {"name": name, **from_db(name, int(cursor[3:]), "")}
            else:
                try:
                    data = {"name": name, "how": how, **fn(cursor, choice)}
                except Blocked as e:
                    data = {"name": name, **from_db(name, 0, str(e))}
        elif site:
            data = custom(cursor, site)
        else:
            return jsonify(error="Обери магазин або встав посилання"), 400
        rows = compact(data.pop("rows"))
        sale = [r for r in rows if r["old"]]
        if store not in STORES and len(sale) >= 3:
            rows = sale                     # на чужих сайтах прибираємо товари без знижки
        return jsonify(**data, store=store, rows=rows, region=os.environ.get("VERCEL_REGION") or "локально",
                       s=round(time.time() - started, 1))
    except SiteError as e:
        return jsonify(error=str(e)), 502
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        print("v2:", store or site, type(e).__name__, e)
        return jsonify(error="Сайт відповів незвично, товари не розпізнано"), 502
