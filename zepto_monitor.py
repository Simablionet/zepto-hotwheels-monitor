#!/usr/bin/env python3
"""
Zepto Hot Wheels Monitor.

Checks Zepto for Hot Wheels at your delivery addresses (search + optional watch URLs)
and sends Telegram / WhatsApp / call alerts when a car newly arrives or restocks.
Reuses your existing config.yaml - see README.md.

Usage:
  python zepto_monitor.py                 # run forever
  python zepto_monitor.py --once          # one check of every address, print results, exit
  python zepto_monitor.py --once --dump   # same, and save raw Zepto responses + screenshots to ./dumps
  python zepto_monitor.py --test-alert    # send a test alert on every enabled channel
  python zepto_monitor.py --show          # run with a visible browser window (debugging)
"""
import argparse
import asyncio
import json
import logging
import random
import re
import sys
import time
from pathlib import Path
from urllib.parse import quote

import requests
import yaml
from playwright.async_api import async_playwright

HERE = Path(__file__).resolve().parent
STATE_FILE = HERE / "zepto_state.json"
DUMP_DIR = HERE / "dumps"
ZEPTO = "https://www.zepto.com"

# Fallback search terms for nicknamed addresses in config.yaml
ADDRESS_QUERY_MAP = {
    "home": "Ibrahim Bagh, Hyderabad",
    "cozy bear": "Anantapur, Andhra Pradesh",
}

log = logging.getLogger("zepto_hotwheels")


# --------------------------------------------------------------------------
# Config / state
# --------------------------------------------------------------------------

def load_config():
    path = HERE / "config.yaml"
    if not path.exists():
        sys.exit("config.yaml not found. Copy config.example.yaml to config.yaml and fill it in.")
    cfg = yaml.safe_load(path.read_text()) or {}
    problems = []
    addrs = cfg.get("addresses") or []
    if not addrs:
        problems.append("add at least one address under 'addresses:'")
    for a in addrs:
        try:
            lat, lon = float(a.get("lat")), float(a.get("lon") or a.get("lng"))
        except (TypeError, ValueError):
            problems.append(f"address '{a.get('name')}' needs numeric lat and lon")
            continue
        if lat == 0 or lon == 0:
            problems.append(f"address '{a.get('name')}' still has placeholder coordinates (0, 0)")
    al = cfg.get("alerts") or {}
    if not any((al.get(c) or {}).get("enabled") for c in ("telegram", "twilio", "callmebot")):
        problems.append("turn on at least one alert channel under 'alerts:' (Telegram is easiest)")
    tg = al.get("telegram") or {}
    if tg.get("enabled") and (not tg.get("bot_token") or "PASTE" in str(tg.get("bot_token"))
                              or not tg.get("chat_id") or "PASTE" in str(tg.get("chat_id"))):
        problems.append("Telegram is enabled but bot_token / chat_id are not filled in")
    if problems:
        sys.exit("config.yaml needs fixing:\n  - " + "\n  - ".join(problems))
    return cfg


def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except Exception:
            pass
    return {}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2))


# --------------------------------------------------------------------------
# Product extraction (JSON + DOM fallback for Zepto)
# --------------------------------------------------------------------------
NAME_KEYS = ("name", "productName", "displayName", "title")
ID_KEYS = ("productVariantId", "productId", "id", "pvid", "sku")


def _text(v):
    if isinstance(v, str):
        return v
    if isinstance(v, dict):
        for k in ("text", "title", "value", "name"):
            if isinstance(v.get(k), str):
                return v[k]
    return None


def _ident(d):
    for k in ID_KEYS:
        v = d.get(k)
        if isinstance(v, (int, str)) and str(v).strip():
            return str(v)
    return None


def _in_stock(d):
    for k in ("availableQuantity", "inventory", "stockCount", "quantityAvailable"):
        v = d.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return v > 0
    for k in ("outOfStock", "isOutOfStock", "is_out_of_stock", "isSoldOut", "sold_out"):
        v = d.get(k)
        if isinstance(v, bool):
            return not v
    for k in ("inStock", "isInStock", "available", "isAvailable"):
        v = d.get(k)
        if isinstance(v, bool):
            return v
    return None


def _clean_price(val):
    if not val:
        return ""
    return re.sub(r"\s+", "", str(val)).strip()


def _price(d):
    for k in ("discountedSellingPrice", "sellingPrice", "mrp", "price"):
        v = d.get(k)
        if isinstance(v, (int, float)) and v > 0:
            rupees = int(v // 100) if v >= 10000 else int(v)
            return f"₹{rupees}"
        t = _text(v)
        if t:
            return _clean_price(t)
    return ""


def extract_products(obj, terms, out):
    if isinstance(obj, dict):
        name = None
        for k in NAME_KEYS:
            name = _text(obj.get(k))
            if name:
                break
        pid = _ident(obj)
        if name and pid and any(t in name.lower() for t in terms):
            stock = _in_stock(obj)
            prev = out.get(pid)
            if prev is None or (prev["in_stock"] is None and stock is not None):
                out[pid] = {
                    "id": pid,
                    "name": name.strip(),
                    "in_stock": stock,
                    "price": _price(obj),
                }
        for v in obj.values():
            extract_products(v, terms, out)
    elif isinstance(obj, list):
        for v in obj:
            extract_products(v, terms, out)


DOM_SCRAPE_JS = r"""
(terms) => {
  const res = [];
  const seen = new Set();
  const cards = Array.from(document.querySelectorAll('a[href*="/pn/"], [data-testid="product-card"]'));
  for (const card of cards) {
    const ct = (card.innerText || '').trim();
    if (!ct) continue;
    const low = ct.toLowerCase();
    if (!terms.some(x => low.includes(x))) continue;
    const lines = ct.split('\n').map(l => l.trim()).filter(Boolean);
    const nameLine = lines.find(l => terms.some(x => l.toLowerCase().includes(x))) || lines[0];
    if (!nameLine || seen.has(nameLine.toLowerCase())) continue;
    seen.add(nameLine.toLowerCase());
    const oos = /out of stock|notify|sold out|coming soon|currently unavailable/i.test(ct);
    const add = /\bADD\b|add to cart/i.test(ct);
    const price = ((ct.match(/₹\s*\d[\d,]*/) || [''])[0]).replace(/\s+/g, '');
    const href = card.tagName === 'A' ? card.href : (card.querySelector('a[href*="/pn/"]')?.href || '');
    res.push({ name: nameLine, in_stock: oos ? false : (add ? true : null), price, url: href });
  }
  return res;
}
"""


PRODUCT_PAGE_JS = r"""
() => {
  const h = document.querySelector('h1');
  const name = h ? h.innerText.trim() : '';

  const clickables = Array.from(document.querySelectorAll('button, [role="button"]'));
  let hasAddToCartBtn = false;
  let hasOosBtn = false;
  const seenBtns = [];

  for (const el of clickables) {
    const raw = (el.innerText || el.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim();
    if (!raw || raw.length > 40) continue;
    seenBtns.push(raw);
    const bt = raw.toLowerCase();
    // Main product page uses "Add to Cart" (related product cards below only say "ADD")
    if (bt === 'add to cart' || bt.includes('add to bag')) {
      hasAddToCartBtn = true;
    } else if (/notify me|sold out|out of stock|currently unavailable/.test(bt)) {
      hasOosBtn = true;
    }
  }

  let in_stock = null;
  let reason = 'unknown';
  if (hasOosBtn) {
    in_stock = false;
    reason = 'button:oos';
  } else if (hasAddToCartBtn) {
    in_stock = true;
    reason = 'button:add_to_cart';
  } else {
    const body = document.body.innerText || '';
    let start = name ? body.indexOf(name) : 0;
    if (start < 0) start = 0;
    const seg = body.slice(start, start + 400);
    const add = /add to cart/i.test(seg);
    const oos = /out of stock|notify me|sold out|coming soon|currently unavailable/i.test(seg);
    if (oos) {
      in_stock = false;
      reason = 'text:oos';
    } else if (add) {
      in_stock = true;
      reason = 'text:add_to_cart';
    }
  }

  const body = document.body.innerText || '';
  let start = name ? body.indexOf(name) : 0;
  if (start < 0) start = 0;
  const priceSeg = body.slice(start, start + 400);
  const price = ((priceSeg.match(/₹\s*\d[\d,]*/) || [''])[0]).replace(/\s+/g, '');

  return { name, in_stock, price, reason, debug_btns: seenBtns.slice(0, 12) };
}
"""


# --------------------------------------------------------------------------
# Zepto checker
# --------------------------------------------------------------------------
class ZeptoChecker:
    def __init__(self, cfg, headless=True, dump=False):
        self.cfg = cfg
        self.headless = headless
        self.dump = dump
        self.terms = [t.lower() for t in cfg.get("must_contain", ["hot wheels", "hotwheels"])]
        self.pw = self.browser = None

    async def start(self):
        self.pw = await async_playwright().start()
        args = ["--disable-blink-features=AutomationControlled"]
        if self.headless:
            args.append("--headless=new")
        self.browser = await self.pw.chromium.launch(
            headless=False,
            args=args,
        )

    async def stop(self):
        if self.browser:
            await self.browser.close()
        if self.pw:
            await self.pw.stop()

    async def set_location(self, page, addr):
        """Locks Zepto to the dark store using the 'Search a new address' modal input."""
        name = addr["name"]
        try:
            await page.goto(ZEPTO, wait_until="domcontentloaded", timeout=45000)
            await page.wait_for_timeout(3000)

            loc_btn = page.locator("button:has-text('Select Location'), [aria-label='Select Location']").first
            if await loc_btn.count() > 0 and await loc_btn.is_visible():
                await loc_btn.click()
                await page.wait_for_timeout(1500)

                inp = page.locator("input[placeholder='Search a new address']").first
                if await inp.count() > 0 and await inp.is_visible():
                    search_label = addr.get("query") or ADDRESS_QUERY_MAP.get(name.lower()) or f"{name}, Hyderabad"
                    await inp.click()
                    await inp.fill("")
                    await inp.press_sequentially(search_label, delay=40)
                    await page.wait_for_timeout(2500)

                    modal = page.locator("[id^='zui-modal']").last
                    opt = modal.locator("[data-testid*='address-search-item'], [role='option'], ul li").first
                    if await opt.count() > 0 and await opt.is_visible():
                        await opt.click(timeout=5000)
                        await page.wait_for_timeout(2500)
                    else:
                        await inp.press("ArrowDown")
                        await page.wait_for_timeout(500)
                        await inp.press("Enter")
                        await page.wait_for_timeout(2500)

                    confirm_btn = page.locator(
                        "button:has-text('Confirm & Continue'), "
                        "button:has-text('Confirm Location'), "
                        "button:has-text('Confirm')"
                    ).first
                    if await confirm_btn.count() > 0 and await confirm_btn.is_visible():
                        await confirm_btn.click()
                        await page.wait_for_timeout(2500)

            hdr_text = await page.evaluate(r"""() => {
                const hdr = document.querySelector('header') || document.body;
                return (hdr.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 140);
            }""")
            log.info("[%s] LOC DEBUG: header='%s'", name, hdr_text)
        except Exception as e:
            log.warning("[%s] set_location warning: %s", name, e)

    async def check_address(self, addr):
        lat, lon = float(addr["lat"]), float(addr.get("lon") or addr.get("lng"))
        ctx = await self.browser.new_context(
            user_agent=("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
            locale="en-IN",
            timezone_id="Asia/Kolkata",
            geolocation={"latitude": lat, "longitude": lon},
            permissions=["geolocation"],
            viewport={"width": 1366, "height": 900},
        )
        await ctx.add_init_script(
            "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
        )

        products = {}
        raw = []
        page = await ctx.new_page()

        async def on_response(resp):
            url = resp.url
            if "zepto" not in url:
                return
            if "json" not in (resp.headers.get("content-type") or ""):
                return
            if not any(k in url for k in ("search", "product", "store", "catalog", "page")):
                return
            try:
                data = await resp.json()
            except Exception:
                return
            raw.append({"url": url, "data": data})
            extract_products(data, self.terms, products)

        page.on("response", lambda r: asyncio.ensure_future(on_response(r)))

        try:
            await self.set_location(page, addr)

            for q in self.cfg.get("search_queries", ["hot wheels"]):
                await page.goto(f"{ZEPTO}/search?query={quote(q)}", wait_until="domcontentloaded", timeout=45000)
                await page.wait_for_timeout(4000)
                last_h, same = 0, 0
                for _ in range(10):
                    await page.mouse.wheel(0, 2500)
                    await page.wait_for_timeout(1200)
                    h = await page.evaluate("document.body.scrollHeight")
                    same = same + 1 if h == last_h else 0
                    if same >= 2:
                        break
                    last_h = h

                dom = await page.evaluate(DOM_SCRAPE_JS, self.terms)
                for item in dom:
                    key = "dom:" + item["name"].lower()
                    item["price"] = _clean_price(item.get("price"))
                    if not any(p["name"].lower() == item["name"].lower() for p in products.values()):
                        products[key] = {"id": key, **item}
                    else:
                        for p in products.values():
                            if p["name"].lower() == item["name"].lower():
                                if p["in_stock"] is None:
                                    p["in_stock"] = item["in_stock"]
                                if not p.get("url") and item.get("url"):
                                    p["url"] = item["url"]

            watch_urls = list(self.cfg.get("zepto_watch_urls") or [])
            for u in (self.cfg.get("watch_urls") or []):
                if "zepto.com" in u and u not in watch_urls:
                    watch_urls.append(u)

            for url in watch_urls:
                await page.goto(url, wait_until="domcontentloaded", timeout=45000)
                await page.wait_for_timeout(5000)
                info = await page.evaluate(PRODUCT_PAGE_JS)
                info["price"] = _clean_price(info.get("price"))
                if not info["name"]:
                    slug = re.search(r"/pn/([^/]+)/", url)
                    info["name"] = slug.group(1).replace("-", " ").title() if slug else url
                log.info("[%s] WATCH DEBUG: stock=%s reason=%s price=%s btns=%s",
                         addr["name"], info.get("in_stock"), info.get("reason"),
                         info.get("price"), info.get("debug_btns"))
                key = "url:" + url
                products[key] = {
                    "id": key,
                    "watched": True,
                    "url": url,
                    "name": info["name"],
                    "in_stock": info["in_stock"],
                    "price": info["price"],
                }

            text = (await page.inner_text("body"))[:2000].lower()
            if "access denied" in text or "you have been blocked" in text:
                raise RuntimeError("Zepto blocked this request (access denied). Try --show once or slow down polling.")
        finally:
            if self.dump:
                try:
                    DUMP_DIR.mkdir(exist_ok=True)
                    stamp = time.strftime("%Y%m%d-%H%M%S")
                    safe = re.sub(r"\W+", "_", addr["name"])
                    (DUMP_DIR / f"zepto_{stamp}_{safe}.json").write_text(json.dumps(raw, indent=1)[:20_000_000])
                    if not page.is_closed():
                        await page.screenshot(path=str(DUMP_DIR / f"zepto_{stamp}_{safe}.png"), full_page=True)
                except Exception as e:
                    log.warning("[%s] dump skipped: %s", addr["name"], e)
            await ctx.close()
        return products


# --------------------------------------------------------------------------
# Alerts
# --------------------------------------------------------------------------
def send_alerts(cfg, title, lines, call=True):
    a = cfg.get("alerts", {})
    body = title + "\n" + "\n".join(lines)
    ok_any = False

    tg = a.get("telegram", {})
    if tg.get("enabled"):
        url = f"https://api.telegram.org/bot{tg['bot_token']}/sendMessage"
        data = {"chat_id": tg["chat_id"], "text": body, "disable_web_page_preview": "true"}
        for attempt in (1, 2, 3):
            try:
                r = requests.post(url, data=data, timeout=(10, 60))
                r.raise_for_status()
                ok_any = True
                log.info("Telegram alert sent")
                break
            except requests.exceptions.ReadTimeout:
                ok_any = True
                log.warning("Telegram was slow to reply; message most likely delivered")
                break
            except Exception as e:
                log.error("Telegram failed (try %d/3): %s", attempt, e)
                time.sleep(5)

    if not ok_any:
        log.warning("No alert channel succeeded (check config.yaml)")
    return ok_any


def fmt(p):
    s = {True: "IN STOCK", False: "out of stock", None: "stock unknown"}[p["in_stock"]]
    return f"{p['name']}  {_clean_price(p.get('price', ''))}  [{s}]"


def clean_products(cfg, prods):
    prods = {p["name"].strip().lower(): p for p in prods.values()
             if p.get("name") and not p["name"].strip().lower().startswith(
                 ("showing results", "results for", "search results"))}
    only = [w.lower() for w in cfg.get("only_if_name_has") or []]
    if only:
        prods = {k: p for k, p in prods.items()
                 if p.get("watched") or any(w in k.replace("-", " ") for w in only)}
    return prods


def decide_alerts(cfg, state, name, prods, in_stock_now, now):
    gone = float(cfg.get("gone_minutes", 180)) * 60
    warmup = float(cfg.get("warmup_minutes", 10)) * 60
    min_oos = float(cfg.get("min_out_of_stock_minutes", 15)) * 60
    s = state.get(name)
    if not isinstance(s, dict) or "cars" not in s:
        s = state[name] = {"cars": {}}
    cars = s["cars"]
    last = s.get("last_check")
    if last is None or now - last > 20 * 60:
        s["warm_until"] = now + warmup
        log.info("[%s] learning Zepto stock for %d min, no alerts until then", name, warmup // 60)
    warming = now < s.get("warm_until", 0)
    s["last_check"] = now

    out = []
    for k, p in prods.items():
        rec = cars.get(k)
        nm = p["name"]
        if k in in_stock_now:
            why = None
            was_oos = rec and rec.get("oos_at") and rec["oos_at"] > rec.get("in_stock_at", 0)
            if rec is None:
                why = "new arrival"
            elif was_oos and now - rec["oos_at"] >= min_oos:
                why = "back in stock"
            elif rec.get("in_stock_at") and now - rec["in_stock_at"] > gone:
                why = "back in stock"
            if why and not warming:
                out.append((p, why))
                log.info("[%s] ALERT (%s): %s", name, why, nm)
            first = rec.get("first_seen", now) if rec else now
            cars[k] = {"name": nm, "in_stock_at": now, "oos_at": None, "first_seen": first}
        elif p["in_stock"] is False:
            rec = cars.setdefault(k, {"name": nm, "in_stock_at": 0, "oos_at": None, "first_seen": now})
            if not rec.get("oos_at") or rec.get("in_stock_at", 0) > rec["oos_at"]:
                rec["oos_at"] = now
    return out


async def watch_address(cfg, checker, state, addr, once, interval, jitter, start_delay, sem):
    name = addr["name"]
    failures = 0
    if not once and start_delay:
        await asyncio.sleep(start_delay)
    while True:
        t0 = time.time()
        try:
            async with sem:
                prods = clean_products(cfg, await checker.check_address(addr))
            failures = 0
        except Exception as e:
            failures += 1
            log.error("[%s] Zepto check failed: %s", name, e)
            if failures == 10:
                send_alerts(cfg, f"Zepto HW monitor: 10 checks in a row failed at {name}",
                            ["Check logs or run with --show."], call=False)
            if once:
                return
            await asyncio.sleep(interval + random.uniform(0, jitter))
            continue

        in_stock_now = {k: p for k, p in prods.items()
                        if p["in_stock"] is True or (p["in_stock"] is None and not p.get("watched"))}
        log.info("[%s] %d Zepto Hot Wheels listed, %d in stock (%.1fs)",
                 name, len(prods), len(in_stock_now), time.time() - t0)
        if once:
            print("\n".join([f"== {name} (Zepto) =="] + [f"   {fmt(p)}" for p in
                             sorted(prods.values(), key=lambda x: x["name"])]))

        if prods:
            new = decide_alerts(cfg, state, name, prods, in_stock_now, time.time())
            if new and not once:
                lines = [f"- {p['name']} {_clean_price(p.get('price', ''))} ({why})"
                         + (f"\n  {p['url']}" if p.get("url") else "")
                         for p, why in new][:15]
                title = f"Hot Wheels in stock on Zepto at {name}! {len(new)} new"
                send_alerts(cfg, title, lines + [f"{ZEPTO}/search?query=hot%20wheels"])
            save_state(state)
        if once:
            return
        await asyncio.sleep(max(0, interval - (time.time() - t0)) + random.uniform(0, jitter))


async def run(cfg, once=False, headless=True, dump=False):
    checker = ZeptoChecker(cfg, headless=headless, dump=dump)
    await checker.start()
    state = load_state()
    interval = max(30, int(cfg.get("poll_interval_seconds", 45)))
    jitter = int(cfg.get("jitter_seconds", 10))
    addrs = cfg["addresses"]
    sem = asyncio.Semaphore(2)
    try:
        await asyncio.gather(*[
            watch_address(cfg, checker, state, a, once, interval, jitter, i * interval / len(addrs), sem)
            for i, a in enumerate(addrs)])
    finally:
        await checker.stop()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--dump", action="store_true")
    ap.add_argument("--show", action="store_true", help="show the browser window")
    ap.add_argument("--test-alert", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S",
                        handlers=[logging.StreamHandler(), logging.FileHandler(HERE / "zepto_monitor.log")])
    cfg = load_config()
    if args.test_alert:
        send_alerts(cfg, "Test alert from your Zepto Hot Wheels monitor", ["If you got this, alerts work."])
        return
    asyncio.run(run(cfg, once=args.once, headless=not args.show, dump=args.dump))


if __name__ == "__main__":
    main()
