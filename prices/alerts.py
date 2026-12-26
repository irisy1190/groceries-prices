"""
Price alerts: after today's prices are ready, tell each household about sales and price drops on the
products it keeps looking up (and the ones on its list right now), with a notification from the app.

Runs in the GitHub job right after update_prices.py:  python prices/alerts.py
Needs the secret FIREBASE_SERVICE_ACCOUNT (the Firebase service-account key, the whole JSON).
Without it, it says so and does nothing. A problem here never stops the prices from being published.

What it reads and writes in Firestore, under lists/{household}:
  lookups/{barcode}   {name, count, lastAt, watch}    – counted by the app; watch: true = saved for good, false = removed
  alertPhones/{id}    {token, uid, name}               – phones that turned "Send me price alerts" on
  alertState/main     {sent, history, lastSent}        – what was announced, and 30 days of prices
  alertLog/{id}       {sent, title, deals}             – every alert sent, for the app's Notifications page (30 days)
                                                         history = {barcode: {store: {YYYY-MM-DD: price}}}
  (list doc) alerts   {after, sales, drops}            – the household's settings; clubs = store clubs
"""
import json
import os
import re
import sys
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
APP_URL = os.environ.get("APP_URL", "https://irisy1190.github.io/our-groceries/")

DEFAULTS = {"after": 2, "sales": True, "drops": True}
DROP = 0.05            # a drop is at least 5% below the lowest price of the last 30 days
REAL_SALE = 0.97       # a sale must bring the price per item below 97% of the shelf price
HISTORY_DAYS = 30
HOLD_UNTIL = (11, 30)  # the morning run waits for the Mac's stores until 11:30 Israel time
LOG_DAYS = 30          # alerts stay on the app's Notifications page this long


def log(msg):
    print(msg, flush=True)


# ---------------------------------------------------------------------------
# Deals (the same rules as dealEach() in the app)
# ---------------------------------------------------------------------------

def deal_each(price, text):
    """Price per item with a deal: "2 for ₪10" → 5.0, "1+1" → half, "20% off" → 80%… None if it can't be worked out."""
    text = str(text or "")
    m = re.search(r"(\d+) for ₪([\d.]+)", text)
    if not m:
        m2 = re.search(r"(\d+)\s*ב\s*-?\s*(\d+(?:\.\d+)?)", text)
        m = m2 if m2 and int(m2.group(1)) > 1 else None
    if m:
        try:
            return float(m.group(2)) / int(m.group(1))
        except (ValueError, ZeroDivisionError):
            return None
    if price is None:
        return None
    m = re.search(r"2nd for ₪([\d.]+)", text) or re.search(r"שני\s*ב\s*-?\s*(\d+(?:\.\d+)?)(?![\d.])(?!\s*%)", text)
    if m:
        v = float(m.group(1))
        return (price + v) / 2 if v < price else None
    m = re.search(r"(?:^|[^\d.])(\d)\s*\+\s*(\d)(?![\d.])", text)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        return price * a / (a + b) if a + b else None
    m = re.search(r"([\d.]+)\s*%", text)
    if m:
        try:
            pct = float(m.group(1)) / 100
        except ValueError:
            return None
        if not 0 < pct < 1:
            return None
        return price * (2 - pct) / 2 if re.search(r"2nd|שני", text) else price * (1 - pct)
    m = re.match(r"^₪?(\d+(?:\.\d+)?)(?![\d.])", text)
    if m:
        single = float(m.group(1))
    else:
        found = re.findall(r"(\d+(?:\.\d+)?)\s*(?:₪|ש\"ח|ש״ח|שח)", text)
        single = float(found[-1]) if found else None
    if single and 0 < single < price - 0.005 and single >= price * 0.2:
        return single
    return None


def money(v):
    return f"₪{v:.2f}"


def end_label(end, today):
    """'2026-12-28' → '28.12' – only for a real end date (chains write 2027-12-31 for "no end")."""
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", end or "")
    if not m:
        return ""
    try:
        day = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).date()
        if (day - datetime.strptime(today, "%Y-%m-%d").date()).days > 60:
            return ""
    except ValueError:
        return ""
    return f"{int(m.group(3))}.{int(m.group(2))}"


def pct_off(new, old):
    return round((1 - new / old) * 100) if old else 0


def sale_line(store, text, each, price, end, club, today):
    """'Victory: 2 for ₪10 (₪5.00 each, usually ₪6.90) · until 28.12'."""
    if re.match(r"^₪[\d.]+$", text.strip()):
        line = f"{store}: {money(each)}, usually {money(price)} (−{pct_off(each, price)}%)"
    else:
        line = f"{store}: {text} ({money(each)} each, usually {money(price)})"
    until = end_label(end, today)
    if until:
        line += f" · until {until}"
    if club:
        line += " · club"
    return line


def lowest_before(history_store, today):
    """Lowest price in the 30 days before today, from {YYYY-MM-DD: price} (Firestore can't keep lists of lists)."""
    start = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=HISTORY_DAYS)).strftime("%Y-%m-%d")
    prices = [p for d, p in (history_store or {}).items() if start <= d < today and p]
    return min(prices) if prices else None


def find_deals(code, name, prices, promos, history, yesterday, settings, clubs, sent, today):
    """
    Today's sales and drops for one product.
      prices    {store: shelf price today}        – only stores with fresh prices
      promos    [(store, text, end, club), ...]   – today's sales for this product
      history   {store: {day: price}}             – earlier prices (for the 30-day low)
      yesterday {store: price}                    – the last published prices (before history exists)
      sent      {key: {...}}                      – what was already announced
    Returns new deals: [{kind, code, name, store, line, key, each, off, price}] – best first.
    """
    deals = []
    if settings.get("sales", True):
        for store, text, end, club in promos:
            price = prices.get(store)
            if price is None:
                continue
            if club and store not in clubs:
                continue
            each = deal_each(price, text)
            if each is None or each <= 0 or each >= price * REAL_SALE:
                continue
            key = f"s|{code}|{store}|{text}|{end or ''}"
            if key in sent:
                continue
            deals.append({"kind": "Sale", "code": code, "name": name, "store": store, "key": key, "each": each,
                          "price": each, "off": 1 - each / price,
                          "line": sale_line(store, text, each, price, end, club, today)})
    if settings.get("drops", True):
        for store, price in prices.items():
            base = lowest_before((history or {}).get(store), today)
            if base is None:
                base = (yesterday or {}).get(store)
            if not base or price > base * (1 - DROP):
                continue
            key = f"d|{code}|{store}"
            before = sent.get(key)
            if before and price >= before.get("price", 0) - 0.005:
                continue  # already told about this price (or a lower one)
            deals.append({"kind": "Price drop", "code": code, "name": name, "store": store, "key": key,
                          "each": price, "price": price, "off": 1 - price / base,
                          "line": f"{store}: {money(price)}, was {money(base)} (−{pct_off(price, base)}%)"})
    deals.sort(key=lambda d: -d["off"])
    return deals


def build_message(best):
    """One notification for the household. best = one deal per product, biggest saving first."""
    if len(best) == 1:
        d = best[0]
        return f"🔔 {d['kind']}: {d['name']}", d["line"], d["code"]
    title = f"🔔 {len(best)} deals on products you look up"
    body = "\n".join(f"{d['kind']} · {d['name']}\n{d['line']}" for d in best)
    return title, body, ""


def update_history(history, code, prices, today):
    """Adds today's prices and keeps 30 days."""
    start = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=HISTORY_DAYS)).strftime("%Y-%m-%d")
    per_store = history.setdefault(code, {})
    for store, price in prices.items():
        per_store.setdefault(store, {})[today] = price
    for store in list(per_store):
        per_store[store] = {d: p for d, p in per_store[store].items() if d >= start}
        if not per_store[store]:
            del per_store[store]


# ---------------------------------------------------------------------------
# One run for all households
# ---------------------------------------------------------------------------

def fresh_stores(out, today):
    """Stores whose prices are new (not kept from an earlier run): label → column index."""
    day = datetime.strptime(today, "%Y-%m-%d")
    ok = {(day - timedelta(days=k)).strftime("%Y%m%d") for k in (0, 1)}
    return {s["label"]: i for i, s in enumerate(out.get("stores", []))
            if not s.get("stale") and str(s.get("date", ""))[:8] in ok}


def should_hold(mac_updated, now):
    """The morning run waits for the Mac's stores, if the Mac sent yesterday but not yet today."""
    if (now.hour, now.minute) >= HOLD_UNTIL or not mac_updated:
        return False
    try:
        from zoneinfo import ZoneInfo
        mac_day = datetime.fromisoformat(mac_updated).astimezone(ZoneInfo("Asia/Jerusalem")).date()
    except Exception:  # noqa: BLE001
        return False
    today = now.date()
    return mac_day == today - timedelta(days=1)


def product_view(out, prev, code, fresh):
    """Today's prices and sales for one barcode, and the last published prices."""
    row = out.get("items", {}).get(code)
    if not row:
        return None, {}, [], {}
    stores = out.get("stores", [])
    prices = {stores[i]["label"]: p for i, p in enumerate(row[1])
              if p is not None and stores[i]["label"] in fresh}
    table = out.get("promos", [])
    promos = []
    for i in out.get("itemPromos", {}).get(code, []):
        if i < len(table):
            idx, text, end, club = table[i]
            label = stores[idx]["label"] if idx < len(stores) else ""
            if label in fresh:
                promos.append((label, text, end, bool(club)))
    yesterday = {}
    prow = (prev or {}).get("items", {}).get(code)
    if prow:
        pstores = prev.get("stores", [])
        yesterday = {pstores[i]["label"]: p for i, p in enumerate(prow[1]) if p is not None and i < len(pstores)}
    return row[0], prices, promos, yesterday


def run(db, send, out, prev, mac_updated, now):
    """db: the Firestore adapter (see FirestoreDb). send(token, title, body, url) → True, or False if the token is dead."""
    today = now.strftime("%Y-%m-%d")
    if should_hold(mac_updated, now):
        log("Waiting for the Mac's prices (Victory, Super-Pharm) – the next run sends today's alerts.")
        return {"held": True}
    fresh = fresh_stores(out, today)
    log(f"Stores with today's prices: {', '.join(fresh) or 'none'}")
    summary = {"households": 0, "sent": 0}
    for hid, list_data in db.households_with_phones():
        summary["households"] += 1
        phones = db.phones(hid)
        if not phones:
            continue
        state = db.get_state(hid) or {}
        if state.get("lastSent") == today:
            log(f"[{hid[:6]}] already got today's alert")
            continue
        settings = {**DEFAULTS, **(list_data.get("alerts") or {})}
        clubs = set(list_data.get("clubs") or [])
        lookups = db.lookups(hid)
        removed = {c for c, d in lookups.items() if d.get("watch") is False}
        watched = {c for c, d in lookups.items()
                   if d.get("watch") is True or (d.get("watch") is not False and (d.get("count") or 0) >= settings["after"])}
        watched |= {c for c in db.list_codes(hid) if c not in removed}
        sent = state.get("sent") or {}
        history = state.get("history") or {}
        best, all_keys = [], []
        for code in sorted(watched):
            name, prices, promos, yesterday = product_view(out, prev, code, fresh)
            if not name:
                continue
            deals = find_deals(code, name, prices, promos, history.get(code), yesterday, settings, clubs, sent, today)
            if deals:
                best.append(deals[0])
                all_keys += [(d["key"], d["price"]) for d in deals]
            update_history(history, code, prices, today)
        for code in list(history):
            if code not in watched:
                del history[code]
        cutoff = (now - timedelta(days=45)).strftime("%Y-%m-%d")
        sent = {k: v for k, v in sent.items() if v.get("day", "") >= cutoff}
        log(f"[{hid[:6]}] watching {len(watched)} products, {len(best)} with news")
        if best:
            best.sort(key=lambda d: -d["off"])
            title, body, code = build_message(best)
            # One product opens its prices; several open the app's Notifications page.
            url = APP_URL + (f"?prices={code}" if code else "?alerts=1")
            delivered = 0
            for pid, phone in phones.items():
                ok = send(phone.get("token", ""), title, body, url)
                if ok:
                    delivered += 1
                elif ok is False:
                    log(f"[{hid[:6]}] removing a phone that no longer gets notifications")
                    db.delete_phone(hid, pid)
            if delivered:
                db.add_log(hid, {"sent": now.isoformat(timespec="seconds"), "title": title,
                                 "deals": [{"code": d["code"], "name": d["name"], "kind": d["kind"],
                                            "store": d["store"], "line": d["line"]} for d in best]})
                for key, price in all_keys:
                    sent[key] = {"day": today, "price": round(price, 2)}
                state["lastSent"] = today
                summary["sent"] += 1
                log(f"[{hid[:6]}] sent: {title}")
        db.prune_log(hid, (now - timedelta(days=LOG_DAYS)).isoformat(timespec="seconds"))
        state["sent"] = sent
        state["history"] = history
        state["updated"] = now.isoformat(timespec="minutes")
        db.set_state(hid, state)
    log(f"Price alerts: {summary['sent']} notifications to {summary['households']} households")
    return summary


# ---------------------------------------------------------------------------
# Firestore and Firebase Cloud Messaging
# ---------------------------------------------------------------------------

class FirestoreDb:
    def __init__(self, client):
        self.c = client

    def households_with_phones(self):
        hids = {p.reference.parent.parent.id for p in self.c.collection_group("alertPhones").stream()}
        for hid in sorted(hids):
            snap = self.c.collection("lists").document(hid).get()
            if snap.exists:
                yield hid, snap.to_dict() or {}

    def phones(self, hid):
        return {d.id: d.to_dict() for d in self.c.collection("lists").document(hid).collection("alertPhones").stream()}

    def lookups(self, hid):
        return {d.id: d.to_dict() for d in self.c.collection("lists").document(hid).collection("lookups").stream()}

    def list_codes(self, hid):
        codes = set()
        for d in self.c.collection("lists").document(hid).collection("items").stream():
            it = d.to_dict() or {}
            if it.get("isChecked"):
                continue
            if it.get("barcode"):
                codes.add(str(it["barcode"]))
            for o in it.get("options") or []:
                if isinstance(o, dict) and o.get("code"):
                    codes.add(str(o["code"]))
        return codes

    def get_state(self, hid):
        snap = self.c.collection("lists").document(hid).collection("alertState").document("main").get()
        return snap.to_dict() if snap.exists else {}

    def set_state(self, hid, state):
        self.c.collection("lists").document(hid).collection("alertState").document("main").set(state)

    def delete_phone(self, hid, pid):
        self.c.collection("lists").document(hid).collection("alertPhones").document(pid).delete()

    def add_log(self, hid, entry):
        self.c.collection("lists").document(hid).collection("alertLog").add(entry)

    def prune_log(self, hid, before):
        for d in self.c.collection("lists").document(hid).collection("alertLog").stream():
            if str((d.to_dict() or {}).get("sent", "")) < before:
                d.reference.delete()


def fcm_sender():
    from firebase_admin import messaging

    def send(token, title, body, url):
        if not token:
            return False
        msg = messaging.Message(
            token=token,
            data={"title": title, "body": body, "url": url},
            webpush=messaging.WebpushConfig(headers={"Urgency": "high", "TTL": "86400"}),
        )
        try:
            messaging.send(msg)
            return True
        except (messaging.UnregisteredError, messaging.SenderIdMismatchError):
            return False
        except Exception as err:  # noqa: BLE001
            log(f"   sending failed: {err!r}")
            return None
    return send


def load_json_url(url):
    import urllib.request
    try:
        with urllib.request.urlopen(url, timeout=30) as res:
            return json.loads(res.read().decode("utf-8"))
    except Exception as err:  # noqa: BLE001
        log(f"Could not load {url}: {err}")
        return None


def main():
    key = os.environ.get("FIREBASE_SERVICE_ACCOUNT", "").strip()
    if not key:
        log("Price alerts are off: the FIREBASE_SERVICE_ACCOUNT secret isn't set.")
        return
    out_path = os.path.join(ROOT, "site", "prices.json")
    if not os.path.exists(out_path) and not os.environ.get("ALERTS_TEST"):
        log("No prices.json from today – nothing to check.")
        return
    out = json.load(open(out_path, encoding="utf-8")) if os.path.exists(out_path) else {}
    pages = os.environ.get("PAGES_URL", "").strip()
    prev = load_json_url(pages.rstrip("/") + "/prices.json") if pages else None
    mac_updated = None
    mac_file = os.path.join(ROOT, "extra", "mac-prices.json")
    if os.path.exists(mac_file):
        try:
            mac_updated = json.load(open(mac_file, encoding="utf-8")).get("updated")
        except Exception:  # noqa: BLE001
            pass
    import firebase_admin
    from firebase_admin import credentials, firestore
    firebase_admin.initialize_app(credentials.Certificate(json.loads(key)))
    from zoneinfo import ZoneInfo
    now = datetime.now(ZoneInfo("Asia/Jerusalem"))
    db, send = FirestoreDb(firestore.client()), fcm_sender()
    if os.environ.get("ALERTS_TEST", "").lower() in ("1", "true", "yes"):
        send_test(db, send)
        return
    run(db, send, out, prev, mac_updated, now)


def send_test(db, send):
    """Run by hand (Actions → Update prices → Run workflow → "Send a test price alert")."""
    for hid, _ in db.households_with_phones():
        for pid, phone in db.phones(hid).items():
            ok = send(phone.get("token", ""), "🔔 Price alerts work",
                      "This is a test. Real alerts come in the morning, after the stores' prices arrive.", APP_URL)
            log(f"[{hid[:6]}] test to {phone.get('name') or 'a phone'}: {'sent' if ok else 'FAILED'}")


if __name__ == "__main__":
    try:
        main()
    except Exception as err:  # noqa: BLE001
        import traceback
        log(f"Price alerts failed: {err!r}")
        traceback.print_exc()
        sys.exit(1)
