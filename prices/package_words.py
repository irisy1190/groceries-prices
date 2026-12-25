"""
Package words: the names printed on the product itself, added to the search tags.

Store files give a short generic name ("ירקות מוקפאים מעורבים") while the bag says "סנפרוסט חגיגה ירוקה להקפצה".
Two sources, kept by barcode in site/tags.json ("package"):
  1. Open Food Facts – the Hebrew product name and brand people entered from the package. Fetched in bulk
     (all Israeli products, a few dozen pages), a little each run, and refreshed every 30 days.
  2. The product photo, read by Gemini – for products Open Food Facts doesn't know. Photos come from the
     supermarket site the app already uses. A few hundred a run, within the free tier.
Products the household looked up or has on the list go first (if FIREBASE_SERVICE_ACCOUNT is set),
then the ones sold in most of your stores.
Nothing here can stop the prices from being published: every step has a time budget and catches its errors.
"""
import base64
import json
import os
import re
import time
import urllib.error
import urllib.request
from datetime import date, timedelta

OFF_SEARCH = "https://il.openfoodfacts.org/api/v2/search?fields=code,product_name_he,product_name,brands&page_size=100&page={page}"
PHOTO = "https://img.rami-levy.co.il/product/{code}/medium.jpg"
GEMINI = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
MODELS = ["gemini-flash-lite-latest", "gemini-flash-latest", "gemini-2.5-flash-lite", "gemini-2.5-flash"]
UA = "OurGroceries/1.0 (a personal grocery list app)"

OFF_MINUTES = float(os.environ.get("PACKAGE_OFF_MINUTES", "6"))
OFF_PAUSE = 6.5            # Open Food Facts allows 10 searches a minute
OFF_REFRESH_DAYS = 30
PHOTO_MINUTES = float(os.environ.get("PACKAGE_PHOTO_MINUTES", "10"))
PHOTO_CALLS = int(os.environ.get("PACKAGE_PHOTO_CALLS", "60"))
PHOTO_BATCH = 8            # photos per Gemini request
PHOTO_PAUSE = 13           # free tier: ~5 requests a minute

HEBREW = re.compile(r"[\u0590-\u05FF]")
UNITS = {"גר", "גרם", "מל", "קג", "יח", "g", "gr", "ml", "kg"}

PROMPT = """Each image is a product photo from an Israeli supermarket website.
For each image, write the text printed prominently on the front of the package that a shopper would use to find it:
the product's own name and product line (e.g. חגיגה ירוקה, פרו, בית השיטה), the brand, the variant or flavor,
and key claims (e.g. ללא גלוטן, 0% שומן). Copy Hebrew exactly as printed; keep English words as printed.
Skip weights, barcodes, nutrition tables and small print. If an image shows no readable product text, answer "".
Answer with up to 12 words per image."""

SCHEMA = {"type": "ARRAY", "items": {"type": "OBJECT",
          "properties": {"i": {"type": "INTEGER"}, "t": {"type": "STRING"}}, "required": ["i", "t"]}}


def clean(text, limit=16):
    text = re.sub(r"[^\w\s%\-]", " ", str(text or ""), flags=re.U)
    seen, out = set(), []
    for w in text.split():
        w = w.lower()
        if len(w) > 1 and w not in seen and w not in UNITS and not re.fullmatch(r"\d+(\.\d+)?(גר|גרם|מל|ג|g|ml|kg|קג)?", w):
            seen.add(w)
            out.append(w)
    return " ".join(out[:limit])


def merge(name_tags, package):
    """Search tags published for the app: the name-based tags plus the package words."""
    out = dict(name_tags)
    for code, words in package.items():
        if words:
            out[code] = clean(f"{out.get(code, '')} {words}", 30)
    return out


# ---------------------------------------------------------------------------
# 1. Open Food Facts
# ---------------------------------------------------------------------------

def off_words(product):
    """'חגיגה ירוקה (ירקות מוקפאים מעורבים)' + brand → search words. Only Hebrew names are worth it."""
    name = product.get("product_name_he") or ""
    if not HEBREW.search(name):
        name = product.get("product_name") or ""
        if not HEBREW.search(name):
            return ""
    return clean(f"{name} {product.get('brands') or ''}")


def get_json(url, timeout=40):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return json.loads(res.read().decode("utf-8"))


def fetch_off(state, combined, log, today, fetch=get_json, sleep=time.sleep, clock=time.time):
    """Reads a few pages of Israeli products per run; picks up where the last run stopped."""
    off = state.setdefault("off", {})
    if off.get("done") and off.get("started", "") > (today - timedelta(days=OFF_REFRESH_DAYS)).isoformat():
        return 0
    if off.get("done"):
        off.clear()
    off.setdefault("started", today.isoformat())
    page = off.get("page", 1)
    words = state.setdefault("words", {})
    added, fails = 0, 0
    deadline = clock() + OFF_MINUTES * 60
    while clock() < deadline:
        try:
            data = fetch(OFF_SEARCH.format(page=page))
        except Exception as err:  # noqa: BLE001  (their search often answers 503 – wait and retry)
            fails += 1
            if fails >= 6:
                log(f"   Open Food Facts keeps failing ({err}) – continuing next run.")
                break
            sleep(OFF_PAUSE * 2)
            continue
        products = data.get("products") or []
        for p in products:
            code = str(p.get("code") or "")
            if code in combined:
                w = off_words(p)
                if w and words.get(code) != w:
                    words[code] = w
                    state.setdefault("source", {})[code] = "off"
                    added += 1
        page += 1
        off["page"] = page
        if not products or page > int(data.get("page_count") or 0):
            off["done"] = True
            break
        sleep(OFF_PAUSE)
    log(f"Package words: Open Food Facts gave {added} product names (up to page {page - 1}"
        f"{', all done' if off.get('done') else ''}).")
    return added


# ---------------------------------------------------------------------------
# 2. Photos read by Gemini
# ---------------------------------------------------------------------------

def get_photo(code):
    req = urllib.request.Request(PHOTO.format(code=code), headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=20) as res:
            data = res.read()
            return data if len(data) > 2000 else None
    except Exception:  # noqa: BLE001
        return None


class RateLimited(Exception):
    pass


def ask_gemini(model, key, photos):
    parts = [{"text": PROMPT}]
    for i, data in enumerate(photos):
        parts += [{"text": f"Image {i}:"}, {"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(data).decode()}}]
    body = {"contents": [{"role": "user", "parts": parts}],
            "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json", "responseSchema": SCHEMA}}
    req = urllib.request.Request(GEMINI.format(model=model), data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "x-goog-api-key": key}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=90) as res:
            reply = json.loads(res.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", "replace")[:300]
        if err.code == 429:
            raise RateLimited(detail) from err
        raise RuntimeError(f"HTTP {err.code}: {detail}") from err
    text = "".join(p.get("text", "") for p in reply["candidates"][0]["content"]["parts"])
    return json.loads(text)


def photo_order(combined, state, wanted, name_tags):
    """Products still to read: yours first, then the ones in most stores, branded packaged food before the rest."""
    words, tried = state.get("words", {}), state.get("photoTried", {})
    packaged = re.compile(r"קפוא|מוצרי חלב|חטיף|ממתק|דגני|שימורים|משקה|רטב|ממרח|מאפה|עוגי|תינוק")
    todo = [c for c in combined if c not in words and c not in tried]
    stores = lambda c: sum(1 for p in combined[c][1] if p is not None)  # noqa: E731
    todo.sort(key=lambda c: (c not in wanted, -stores(c), not packaged.search(name_tags.get(c, ""))))
    return todo


def read_photos(state, combined, name_tags, wanted, key, log, today,
                photo=get_photo, ask=ask_gemini, sleep=time.sleep, clock=time.time):
    if not key:
        return 0
    words, tried = state.setdefault("words", {}), state.setdefault("photoTried", {})
    todo = photo_order(combined, state, wanted, name_tags)
    if not todo:
        return 0
    models = [os.environ["GEMINI_MODEL"]] if os.environ.get("GEMINI_MODEL") else list(MODELS)
    deadline = clock() + PHOTO_MINUTES * 60
    calls, added, pos = 0, 0, 0
    got, missed = 0, []  # photos found this run, and codes with none
    pending = None  # photos to retry with the next model
    while calls < PHOTO_CALLS and clock() < deadline and models and (pending or pos < len(todo)):
        if pending:
            batch, photos = pending
            pending = None
        else:
            batch, photos = [], []
            while pos < len(todo) and len(batch) < PHOTO_BATCH:
                code = todo[pos]
                pos += 1
                data = photo(code)
                if data:
                    got += 1
                    batch.append(code)
                    photos.append(data)
                else:
                    tried[code] = today.isoformat()  # no photo to read
                    missed.append(code)
            if not got and len(missed) >= 25:
                # Not a single photo: the photo site is probably unreachable from here, not 25 missing photos.
                for code in missed:
                    tried.pop(code, None)
                log("   the photo site isn't answering – trying again next run.")
                break
            if not batch:
                continue
        try:
            calls += 1
            result = ask(models[0], key, photos)
        except RateLimited as err:
            log(f"   Gemini daily limit reached ({str(err)[:80]}) – continuing tomorrow.")
            break
        except RuntimeError as err:
            msg = str(err)
            if "HTTP 404" in msg or ("HTTP 400" in msg and "model" in msg.lower()):
                models.pop(0)
                pending = (batch, photos)
                continue
            log(f"   reading photos failed: {msg[:150]}")
            sleep(PHOTO_PAUSE)
            continue
        except Exception as err:  # noqa: BLE001
            log(f"   photo answer could not be read: {err!r}")
            result = []
        for code in batch:
            tried[code] = today.isoformat()
        for row in result or []:
            try:
                i, text = int(row["i"]), clean(row["t"])
            except Exception:  # noqa: BLE001
                continue
            if 0 <= i < len(batch) and text:
                words[batch[i]] = text
                state.setdefault("source", {})[batch[i]] = "photo"
                added += 1
        sleep(PHOTO_PAUSE)
    left = len(todo) - pos
    log(f"Package words: read {added} product photos ({calls} requests); about {left} products still to go.")
    return added


# ---------------------------------------------------------------------------
# The household's products (to read those first)
# ---------------------------------------------------------------------------

def household_codes(log):
    key = os.environ.get("FIREBASE_SERVICE_ACCOUNT", "").strip()
    if not key:
        return set()
    try:
        import firebase_admin
        from firebase_admin import credentials, firestore
        if not firebase_admin._apps:
            firebase_admin.initialize_app(credentials.Certificate(json.loads(key)))
        db = firestore.client()
        codes = {d.id for d in db.collection_group("lookups").stream()}
        for d in db.collection_group("items").stream():
            it = d.to_dict() or {}
            if it.get("barcode"):
                codes.add(str(it["barcode"]))
            for o in it.get("options") or []:
                if isinstance(o, dict) and o.get("code"):
                    codes.add(str(o["code"]))
        log(f"Package words: {len(codes)} products from your lists and lookups go first.")
        return codes
    except Exception as err:  # noqa: BLE001
        log(f"   couldn't read your lists for priorities ({err!r}) – going by popularity.")
        return set()


def update(state, combined, name_tags, log, today=None):
    """Runs both steps on state (tags.json's "package" part, changed in place); returns the merged search tags."""
    today = today or date.today()
    try:
        fetch_off(state, combined, log, today)
    except Exception as err:  # noqa: BLE001
        log(f"Package words (Open Food Facts) skipped: {err!r}")
    try:
        key = os.environ.get("GEMINI_API_KEY", "").strip()
        if key:
            read_photos(state, combined, name_tags, household_codes(log), key, log, today)
    except Exception as err:  # noqa: BLE001
        log(f"Package words (photos) skipped: {err!r}")
    return merge(name_tags, state.get("words", {}))
