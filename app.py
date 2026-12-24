# Окремий тестовий сайт: лише пошук АТБ, без бази. Показує, з якого регіону Vercel іде запит
# і чи віддає АТБ товари кожним способом завантаження.
import os, re, time
from urllib.parse import quote, urljoin
import requests
from bs4 import BeautifulSoup
from flask import Flask, jsonify, request, send_file
from v2 import bp as v2_bp

app = Flask(__name__)
app.register_blueprint(v2_bp)          # версія 2: /api/v2/promo
ATB = "https://www.atbmarket.com"
LOCATION = "1154"
HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
           "Accept-Language": "uk-UA,uk;q=0.9,en;q=0.8", "Accept": "text/html,application/xhtml+xml,*/*;q=0.8", "Referer": ATB + "/"}
MS = {"id": "11280", "key": "8a3d26adf4277edad53bff5b966f445c"}   # публічний ключ пошуку з сайту АТБ


def f(x):
    try:
        return float(str(x).replace(",", ".").replace(" ", ""))
    except Exception:
        return None


def parse(html):
    out = []
    for c in BeautifulSoup(html, "html.parser").select("article.catalog-item"):
        a = c.select_one(".catalog-item__title a")
        img = c.select_one(".catalog-item__photo img")
        new, old = c.select_one("data.product-price__top"), c.select_one("data.product-price__bottom")
        name = " ".join((a.get_text(" ") if a else (img.get("alt", "") if img else "")).split())
        pn = f(new.get("value")) if new else None
        if not name or not pn:
            continue
        po = f(old.get("value")) if old else None
        src = (img.get("data-src") or img.get("src") or "") if img else ""
        out.append({"name": name, "price": pn, "old": po if po and po > pn else None,
                    "url": urljoin(ATB, a["href"]) if a and a.get("href") else ATB, "img": urljoin(ATB, src) if src else ""})
    return out


def sessions():
    yield "requests", lambda: requests.Session()
    try:
        from curl_cffi import requests as cr
        for imp in ("chrome", "safari15_5"):
            yield f"curl_cffi:{imp}", (lambda imp=imp: cr.Session(impersonate=imp))
    except Exception:
        pass


@app.route("/")
def index():
    return send_file(os.path.join(os.path.dirname(__file__), "index.html"))


@app.route("/api/search")
def search():
    q = " ".join(request.args.get("q", "").split())[:80]
    store = request.args.get("store", "atb")
    if len(q) < 2:
        return jsonify({"error": "введи запит"}), 400
    if store in STORES and store != "atb":
        tries, rows = generic(store, q)
        return jsonify({"q": q, "store": STORES[store]["n"], "region": os.environ.get("VERCEL_REGION") or "локально", "server_ip": server_ip(), "tries": tries, "rows": rows})
    url = f"{ATB}/sch?lang=uk&location={LOCATION}&query={quote(q)}"
    tries, rows = [], []
    for name, make in sessions():
        t = time.time()
        try:
            s = make()
            s.headers.update(HEADERS)
            r = s.get(url, timeout=20)
            got = parse(r.text) if r.status_code == 200 else []
            tries.append({"how": name, "status": r.status_code, "found": len(got), "ms": int((time.time() - t) * 1000),
                          "cloudflare": "Just a moment" in r.text[:3000] or "cf-mitigated" in r.headers})
            if got and not rows:
                rows = got
        except Exception as e:
            tries.append({"how": name, "error": str(e)[:150], "ms": int((time.time() - t) * 1000)})
    t = time.time()
    try:
        r = requests.get("https://api.multisearch.io/", timeout=15, headers={**HEADERS, "Accept": "application/json", "Origin": ATB},
                         params={**MS, "query": q, "uid": "guest", "lang": "uk", "location": LOCATION, "limit": 60, "offset": 0,
                                 "categories": 0, "fields": "name,price,oldprice,picture,url"})
        items = ((r.json().get("results") or {}).get("items") or []) if r.status_code == 200 else []
        ms_rows = [{"name": i["name"], "price": f(i.get("price")), "old": f(i.get("oldprice")), "url": i.get("url"), "img": i.get("picture")}
                   for i in items if i.get("name") and f(i.get("price"))]
        tries.append({"how": "multisearch.io", "status": r.status_code, "found": len(ms_rows), "ms": int((time.time() - t) * 1000)})
        if ms_rows and not rows:
            rows = ms_rows
    except Exception as e:
        tries.append({"how": "multisearch.io", "error": str(e)[:150], "ms": int((time.time() - t) * 1000)})
    return jsonify({"q": q, "store": "АТБ", "region": os.environ.get("VERCEL_REGION") or "локально", "server_ip": server_ip(), "tries": tries, "rows": rows})


def server_ip():
    try:
        ip = requests.get("https://ipinfo.io/json", timeout=5).json()
        return {"ip": ip.get("ip"), "city": ip.get("city"), "country": ip.get("country"), "org": ip.get("org")}
    except Exception:
        return None


# ── інші магазини, які на основному сайті з Vercel не працюють ──
STORES = {
    "atb": {"n": "АТБ"},
    "avrora": {"n": "Аврора", "url": lambda q: "https://avrora.ua/?subcats=Y&status=A&pshort=Y&pfull=Y&pname=Y&pkeywords=Y&pcode_from_q=Y&search_performed=Y&q=" + quote(q) + "&dispatch=products.search",
               "sel": ".ty-grid-list__item, .ty-product-list, .ty-compact-list__item", "name": "a.product-title", "price": ".ty-price-num"},
    "eva": {"n": "Ева", "url": lambda q: "https://eva.ua/ua/search/?q=" + quote(q),
            "sel": '[data-testid="product-card-simple"], [data-testid="o-listing-product"]', "name": '[data-testid="product-name"], a.product__title',
            "ms": {"id": "10779", "uid": "f17b96b1", "ref": "https://eva.ua/"}},
    "jysk": {"n": "JYSK", "url": lambda q: "https://jysk.ua/search?query=" + quote(q),
             "sel": "[data-search-product-id], .product-card-wrapper, .product-teaser", "name": ".product-teaser-title, a[href]"},
}


def generic(store, q):
    st = STORES[store]
    url = st["url"](q)
    tries, rows = [], []
    for name, make in sessions():
        t = time.time()
        try:
            s = make()
            s.headers.update({**HEADERS, "Referer": url.split("/", 3)[0] + "//" + url.split("/")[2] + "/"})
            r = s.get(url, timeout=20)
            soup = BeautifulSoup(r.text, "html.parser")
            cards = soup.select(st["sel"]) if r.status_code == 200 else []
            got = []
            for c in cards:
                a = c.select_one(st["name"])
                nm = " ".join((a.get_text(" ") if a else "").split())
                if nm:
                    pr = c.select_one(st.get("price") or ".nothing")
                    img = c.select_one("img")
                    got.append({"name": nm, "price": f(pr.get_text()) if pr else None, "old": None,
                                "url": urljoin(url, a.get("href") or "") if a and a.get("href") else url,
                                "img": urljoin(url, (img.get("data-src") or img.get("src") or "")) if img else ""})
            title = re.search(r"<title[^>]*>(.*?)</title>", r.text, re.S | re.I)
            tries.append({"how": name, "status": r.status_code, "found": len(got), "ms": int((time.time() - t) * 1000),
                          "cloudflare": "Just a moment" in r.text[:3000] or "Attention Required" in r.text[:3000] or "cf-mitigated" in r.headers,
                          "title": (title.group(1).strip()[:60] if title else "")})
            if got and not rows:
                rows = got
        except Exception as e:
            tries.append({"how": name, "error": str(e)[:150], "ms": int((time.time() - t) * 1000)})
    if store == "jysk":                          # JYSK малює товари JavaScript-ом, а бере їх з цього API
        t = time.time()
        try:
            r = requests.post("https://jysk.ua/service/search/search", timeout=15, json={"locale": "uk-UA", "type": "products", "q": q},
                              headers={**HEADERS, "Accept": "application/json", "Origin": "https://jysk.ua", "Referer": "https://jysk.ua/search?query=" + quote(q)})
            hits = ((r.json().get("products") or {}).get("hits") or []) if r.status_code == 200 else []
            api_rows = []
            for h in hits:
                pr = (h.get("price") or {}).get("unformatted") or {}
                new, old = f(pr.get("minSingle")), f(pr.get("gross"))
                imgs = (h.get("media") or {}).get("images") or []
                if h.get("title") and new:
                    api_rows.append({"name": h["title"], "price": new, "old": old if old and old > new else None,
                                     "url": "https://jysk.ua" + (h.get("url") or ""), "img": imgs[0]["url"] if imgs else ""})
            tries.append({"how": "jysk API", "status": r.status_code, "found": len(api_rows), "ms": int((time.time() - t) * 1000)})
            if api_rows:
                rows = api_rows
        except Exception as e:
            tries.append({"how": "jysk API", "error": str(e)[:150], "ms": int((time.time() - t) * 1000)})
    if st.get("ms"):
        c, t = st["ms"], time.time()
        try:
            r = requests.get("https://api.multisearch.io/", timeout=15, headers={**HEADERS, "Accept": "application/json", "Origin": c["ref"].rstrip("/"), "Referer": c["ref"]},
                             params={"id": c["id"], "uid": c["uid"], "query": q, "lang": "uk", "limit": 60, "offset": 0, "categories": 0,
                                     "fields": "name,price,oldprice,picture,url"})
            items = ((r.json().get("results") or {}).get("items") or []) if r.status_code == 200 else []
            ms_rows = [{"name": i["name"], "price": f(i.get("price")), "old": f(i.get("oldprice")), "url": i.get("url"), "img": i.get("picture")}
                       for i in items if i.get("name") and f(i.get("price"))]
            tries.append({"how": "multisearch.io", "status": r.status_code, "found": len(ms_rows), "ms": int((time.time() - t) * 1000)})
            if ms_rows and not rows:
                rows = ms_rows
        except Exception as e:
            tries.append({"how": "multisearch.io", "error": str(e)[:150], "ms": int((time.time() - t) * 1000)})
    return tries, rows


@app.route("/api/fast")
def fast():
    """Швидкий пошук для основного сайту: спершу multisearch.io, якщо порожньо — сторінка пошуку АТБ."""
    q = " ".join(request.args.get("q", "").split())[:80]
    if len(q) < 2:
        return jsonify({"rows": [], "error": "введи запит"}), 400
    t = time.time()
    rows, how = [], None
    try:
        r = requests.get("https://api.multisearch.io/", timeout=12, headers={**HEADERS, "Accept": "application/json", "Origin": ATB},
                         params={**MS, "query": q, "uid": "guest", "lang": "uk", "location": LOCATION, "limit": 80, "offset": 0,
                                 "categories": 0, "fields": "name,price,oldprice,picture,url"})
        if r.status_code == 200:
            rows = [{"name": i["name"], "price": f(i.get("price")), "old": f(i.get("oldprice")), "url": i.get("url"), "img": i.get("picture")}
                    for i in ((r.json().get("results") or {}).get("items") or []) if i.get("name") and f(i.get("price"))]
            how = "multisearch"
    except Exception:
        pass
    if not rows:
        try:
            s = requests.Session()
            s.headers.update(HEADERS)
            rows = parse(s.get(f"{ATB}/sch?lang=uk&location={LOCATION}&query={quote(q)}", timeout=15).text)
            how = "html"
        except Exception as e:
            return jsonify({"rows": [], "error": str(e)[:150], "region": os.environ.get("VERCEL_REGION")})
    return jsonify({"rows": rows, "via": how, "region": os.environ.get("VERCEL_REGION"), "s": round(time.time() - t, 2)})
