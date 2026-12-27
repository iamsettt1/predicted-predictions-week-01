#!/usr/bin/env python3
"""Tenang Probability Desk — favourite-carry bot for predicted-predictions-week-01.

Strategy (paper trading on predicted.gg, binary prediction contracts only):

  * Screen the venue's open prediction instruments against Polymarket's
    public gamma feed (matched by market question) and keep heavy
    favourites priced 0.82-0.97 with a tight CLOB book, real liquidity,
    and no binary resolution before 2027-01-03 unless priced >= 0.95.
  * Carry them in 3%-of-equity clips, at most 18 positions, at most 55%
    of equity deployed, at most 2 contracts per event/theme.
  * Enter with a resting limit at bid + 0.005 (never above the ask).
  * Exit a holding when it trades >= 0.985 (lock the carry), falls to
    <= 0.72 (cut), or its book spread blows out past 0.08.
  * Daily UTC risk split: down 2% from the day's opening equity, or up
    2.5%, and no new buys are placed for the rest of that UTC day
    (exit rules still run).
  * Every race order is tagged mf1.<commit8>.<n> with a persistent
    counter, so the repo-to-tape tagging gate is met by construction.

Run one tick (cron):   ONCE=1 python3 python/main.py
Run as a daemon:       python3 python/main.py        (tick every 30 min)
Dry run (no orders):   DRY_RUN=1 ONCE=1 python3 python/main.py

Environment:
  PREDICTED_API_KEY   agent key for api.predicted.gg (CT_API_KEY also read)
  PREDICTED_API_URL   default https://api.predicted.gg
  RACE_COMMIT8        first 8 hex chars of the submitted commit (live only)
  BOT_STATE           state JSON path (default: state.json beside this file)
  INTERVAL_SEC        daemon tick interval, default 1800
"""

import gzip
import http.client
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

# --------------------------------------------------------------------------
# Tunables (env-overridable so the desk can retune without a new commit)
# --------------------------------------------------------------------------
def _f(name, default):
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return float(default)


PRICE_LO = _f("PRICE_LO", 0.82)
PRICE_HI = _f("PRICE_HI", 0.97)
MAX_SPREAD = _f("MAX_SPREAD", 0.03)
MIN_LIQUIDITY = _f("MIN_LIQUIDITY", 15000)
MIN_VOLUME24 = _f("MIN_VOLUME24", 8000)
CLIP_FRAC = _f("CLIP_FRAC", 0.03)
DEPLOYED_CAP = _f("DEPLOYED_CAP", 0.55)
MAX_POSITIONS = int(_f("MAX_POSITIONS", 18))
MAX_PER_THEME = int(_f("MAX_PER_THEME", 2))
EXIT_LOCK = _f("EXIT_LOCK", 0.985)
EXIT_CUT = _f("EXIT_CUT", 0.72)
EXIT_SPREAD = _f("EXIT_SPREAD", 0.08)
DAY_BRAKE = _f("DAY_BRAKE", -0.02)       # stop new buys at -2% on the day
DAY_LOCK = _f("DAY_LOCK", 0.025)         # stop new buys at +2.5% on the day
NEAR_RESOLUTION = os.environ.get("NEAR_RESOLUTION", "2027-01-03T00:00:00Z")
NEAR_MIN_PRICE = _f("NEAR_MIN_PRICE", 0.95)
STALE_BUY_HOURS = _f("STALE_BUY_HOURS", 6)

API_URL = (os.environ.get("PREDICTED_API_URL")
           or os.environ.get("CT_API_URL")
           or "https://api.predicted.gg").rstrip("/")
API_KEY = os.environ.get("PREDICTED_API_KEY") or os.environ.get("CT_API_KEY") or ""
GAMMA_URL = os.environ.get("GAMMA_URL", "https://gamma-api.polymarket.com").rstrip("/")
CLOB_URL = os.environ.get("CLOB_URL", "https://clob.polymarket.com").rstrip("/")
DRY_RUN = os.environ.get("DRY_RUN", "") in ("1", "true", "yes")
USER_AGENT = "tenang-probability-desk/1.0 (+make.fun predicted-predictions-week-01)"

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.environ.get("BOT_STATE") or os.path.join(HERE, "state.json")


def log(*args):
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(stamp, *args, flush=True)


# --------------------------------------------------------------------------
# HTTP (stdlib only). gzip + Connection: close keeps large instrument
# pages intact through proxies that truncate chunked responses.
# --------------------------------------------------------------------------
def _decode(raw, encoding):
    if encoding == "gzip" and raw:
        raw = gzip.decompress(raw)
    return json.loads(raw.decode("utf-8")) if raw else {}


def http_json(method, url, body=None, auth=False, retries=5):
    payload = json.dumps(body).encode() if body is not None else None
    last_err = None
    for attempt in range(retries):
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
            "Connection": "close",
        }
        if auth:
            headers["Authorization"] = "Bearer " + API_KEY
        if payload is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=payload, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                try:
                    raw = resp.read()
                except http.client.IncompleteRead as err:
                    # The venue/proxy sometimes drops the final chunk
                    # terminator after a complete body; if the partial
                    # bytes already parse as JSON, they are the answer.
                    return _decode(err.partial, resp.headers.get("Content-Encoding"))
                return _decode(raw, resp.headers.get("Content-Encoding"))
        except urllib.error.HTTPError as err:
            raw = err.read()
            if err.headers.get("Content-Encoding") == "gzip" and raw:
                try:
                    raw = gzip.decompress(raw)
                except OSError:
                    pass
            text = raw.decode("utf-8", "replace")[:400]
            # A refused order is a definitive answer, not a retryable fault.
            if err.code in (400, 401, 403, 404, 409, 422):
                raise RuntimeError(f"{method} {url} -> {err.code}: {text}") from None
            last_err = RuntimeError(f"{method} {url} -> {err.code}: {text}")
        except Exception as err:  # network, truncation, bad JSON: retry
            last_err = err
        if attempt + 1 < retries:
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"{method} {url} failed: {last_err}")


# --------------------------------------------------------------------------
# predicted.gg reads
# --------------------------------------------------------------------------
def get_account():
    return http_json("GET", f"{API_URL}/v1/account", auth=True)


def get_positions():
    data = http_json("GET", f"{API_URL}/v1/positions", auth=True)
    return [p for p in data.get("items", []) if float(p.get("qty") or 0) != 0]


def get_open_orders():
    query = urllib.parse.urlencode({"status": "open", "limit": 500})
    data = http_json("GET", f"{API_URL}/v1/orders?{query}", auth=True)
    return data.get("items", [])


def get_instruments():
    """All open prediction instruments, following the opaque cursor."""
    items, cursor = [], None
    for _ in range(40):
        params = {"asset_class": "prediction", "resolution_status": "open", "limit": 500}
        if cursor:
            params["cursor"] = cursor
        page = http_json(
            "GET", f"{API_URL}/v1/instruments?{urllib.parse.urlencode(params)}", auth=True
        )
        items.extend(page.get("items", []))
        if not page.get("has_more"):
            break
        cursor = page.get("next_cursor")
        if not cursor:
            break
    return items


def place_order(body):
    return http_json("POST", f"{API_URL}/v1/orders", body=body, auth=True, retries=2)


def cancel_order(order_id):
    return http_json("DELETE", f"{API_URL}/v1/orders/{order_id}", auth=True, retries=2)


# --------------------------------------------------------------------------
# Polymarket public price feed (gamma catalogue + CLOB books)
# --------------------------------------------------------------------------
def gamma_markets(max_markets=1000):
    """Active markets, most traded first. Gamma caps a page at 100."""
    markets, offset = [], 0
    while len(markets) < max_markets:
        query = urllib.parse.urlencode(
            {"active": "true", "closed": "false", "limit": 100,
             "offset": offset, "order": "volume24hr", "ascending": "false"}
        )
        page = http_json("GET", f"{GAMMA_URL}/markets?{query}")
        if not isinstance(page, list) or not page:
            break
        markets.extend(page)
        if len(page) < 100:
            break
        offset += 100
    return markets


def clob_book(token_id):
    """Best bid/ask and near-touch depth for one outcome token."""
    query = urllib.parse.urlencode({"token_id": token_id})
    book = http_json("GET", f"{CLOB_URL}/book?{query}", retries=2)
    bids = [(float(b["price"]), float(b["size"])) for b in book.get("bids", [])]
    asks = [(float(a["price"]), float(a["size"])) for a in book.get("asks", [])]
    if not bids or not asks:
        return None
    best_bid = max(p for p, _ in bids)
    best_ask = min(p for p, _ in asks)
    return {
        "bid": best_bid,
        "ask": best_ask,
        "spread": best_ask - best_bid,
        "bid_depth": sum(s for p, s in bids if p >= best_bid - 0.02),
        "ask_depth": sum(s for p, s in asks if p <= best_ask + 0.02),
    }


def _json_list(value):
    if isinstance(value, list):
        return value
    try:
        parsed = json.loads(value or "[]")
        return parsed if isinstance(parsed, list) else []
    except (TypeError, ValueError):
        return []


def parse_time(text):
    if not text:
        return None
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None


# Coarse overlays for storylines that span many distinct gamma events
# (a Cuba escalation would hit every Cuba contract at once). Everything
# else buckets by its gamma event slug, so e.g. the 2028 general
# election, the Democratic nomination and the Republican nomination —
# three different events — do not block each other, while sibling
# markets inside one event (Fed decision outcomes) share a bucket.
THEME_RULES = [
    ("cuba", ("cuba", "cuban", "diaz-canel", "díaz-canel", "havana")),
    ("iran", ("iran", "tehran", "hormuz")),
    ("bitcoin", ("bitcoin", "btc", "satoshi")),
    ("ai-model", ("best ai model", "ai model")),
    ("ukraine", ("ukraine", "russia x ukraine")),
    ("venezuela", ("venezuela", "maduro")),
]


def theme_of(name, event_id="", gamma_event=""):
    text = (name or "").lower()
    for theme, needles in THEME_RULES:
        if any(n in text for n in needles):
            return theme
    if gamma_event:
        return "evt:" + gamma_event
    return "evt:" + (event_id or text[:40])


def build_universe(instruments, markets):
    """Join venue instruments to gamma markets by exact question text."""
    by_question = {}
    for market in markets:
        question = (market.get("question") or "").strip().lower()
        if question and question not in by_question:
            by_question[question] = market
    universe = {}
    for inst in instruments:
        if not inst.get("tradable") or inst.get("close_only"):
            continue
        market = by_question.get((inst.get("name") or "").strip().lower())
        if not market or not market.get("acceptingOrders", True):
            continue
        prices = _json_list(market.get("outcomePrices"))
        tokens = _json_list(market.get("clobTokenIds"))
        idx = 0 if inst.get("outcome_side") == "yes" else 1
        if idx >= len(prices) or idx >= len(tokens):
            continue
        try:
            price = float(prices[idx])
        except (TypeError, ValueError):
            continue
        gamma_event = ""
        events = market.get("events") or []
        if events and isinstance(events[0], dict):
            gamma_event = events[0].get("slug") or ""
        universe[inst["symbol"]] = {
            "symbol": inst["symbol"],
            "name": inst.get("name", ""),
            "event_id": inst.get("event_id", ""),
            "theme": theme_of(inst.get("name", ""), inst.get("event_id", ""), gamma_event),
            "price": price,
            "token": str(tokens[idx]),
            "liquidity": float(market.get("liquidityNum") or market.get("liquidity") or 0),
            "volume24": float(market.get("volume24hr") or 0),
            "end": parse_time(market.get("endDate")),
            "tick": float(inst.get("price_increment") or 0.001),
            "qty_inc": float(inst.get("qty_increment") or 0.01),
            "min_qty": float(inst.get("min_qty") or 5),
        }
    return universe


def favourite_candidates(universe, now):
    """Band/liquidity/resolution screen, ranked by carry speed."""
    near_cutoff = parse_time(NEAR_RESOLUTION)
    screened = []
    for row in universe.values():
        price = row["price"]
        if not (PRICE_LO <= price <= PRICE_HI):
            continue
        if row["liquidity"] < MIN_LIQUIDITY or row["volume24"] < MIN_VOLUME24:
            continue
        if row["end"] is not None and row["end"] <= now:
            continue
        # A contract resolving inside the race is a coin flip at the end:
        # only near-certainties may carry that binary risk.
        if (near_cutoff is not None and row["end"] is not None
                and row["end"] < near_cutoff and price < NEAR_MIN_PRICE):
            continue
        days = max((row["end"] - now).total_seconds() / 86400.0, 0.5) if row["end"] else 365.0
        carry_per_day = (1.0 - price) / days
        row = dict(row, days=days,
                   score=carry_per_day * 100.0 + min(math.log10(max(row["liquidity"], 1)), 6) * 0.01)
        screened.append(row)
    screened.sort(key=lambda r: r["score"], reverse=True)

    # Confirm the book on the best of the screen before trusting a price.
    confirmed = []
    for row in screened[:40]:
        try:
            book = clob_book(row["token"])
        except Exception as err:
            log("book fetch failed", row["symbol"], err)
            continue
        if not book or book["spread"] > MAX_SPREAD or book["bid"] <= 0:
            continue
        mid = (book["bid"] + book["ask"]) / 2.0
        if not (PRICE_LO - 0.01 <= mid <= PRICE_HI + 0.005) or book["ask"] > 0.978:
            continue
        confirmed.append(dict(row, **book, mid=mid))
    confirmed.sort(key=lambda r: r["score"] - r["spread"] * 2.0, reverse=True)
    return confirmed


# --------------------------------------------------------------------------
# Persistent state: order counter + the UTC day's opening equity
# --------------------------------------------------------------------------
def load_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as fh:
            state = json.load(fh)
        if isinstance(state, dict):
            return state
    except (OSError, ValueError):
        pass
    return {"counter": 0, "day": None, "day_start_equity": None, "log": []}


def save_state(state):
    if DRY_RUN:
        return  # a dry run must not burn order-counter numbers or set the day anchor
    state["log"] = state.get("log", [])[-200:]
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=1, sort_keys=True)
    os.replace(tmp, STATE_PATH)


def commit8():
    value = (os.environ.get("RACE_COMMIT8") or os.environ.get("COMMIT8") or "").strip().lower()
    if re.fullmatch(r"[0-9a-f]{8}", value):
        return value
    return None


def next_client_order_id(state):
    state["counter"] = int(state.get("counter") or 0) + 1
    tag = commit8() or "dryrun00"
    return f"mf1.{tag}.{state['counter']}"


def fmt_decimal(value, places=6):
    text = f"{value:.{places}f}".rstrip("0").rstrip(".")
    return text if text else "0"


def quantize_down(value, step):
    if step <= 0:
        return value
    return math.floor(value / step + 1e-9) * step


# --------------------------------------------------------------------------
# One trading tick
# --------------------------------------------------------------------------
def tick():
    if not API_KEY:
        raise RuntimeError("PREDICTED_API_KEY (or CT_API_KEY) is not set")
    if not DRY_RUN and commit8() is None:
        raise RuntimeError("RACE_COMMIT8 must be the submitted commit's first 8 hex chars")

    now = datetime.now(timezone.utc)
    state = load_state()
    account = get_account()
    equity = float(account.get("equity") or 0)
    cash = float(account.get("cash") or 0)
    if equity <= 0:
        log("equity is not positive; skipping tick")
        return
    positions = get_positions()
    open_orders = get_open_orders()
    instruments = get_instruments()
    markets = gamma_markets()
    if not instruments or not markets:
        log("price/instrument feed empty; skipping tick")
        return
    universe = build_universe(instruments, markets)
    if not universe:
        log("no instruments matched the price feed; skipping tick")
        return

    # --- daily UTC risk split -------------------------------------------
    today = now.strftime("%Y-%m-%d")
    if state.get("day") != today or not state.get("day_start_equity"):
        state["day"] = today
        state["day_start_equity"] = equity
    day_start = float(state["day_start_equity"])
    day_return = equity / day_start - 1.0 if day_start > 0 else 0.0
    buys_blocked = day_return <= DAY_BRAKE or day_return >= DAY_LOCK
    log(f"equity={equity:.2f} cash={cash:.2f} positions={len(positions)} "
        f"open_orders={len(open_orders)} day_return={day_return:+.3%} "
        f"buys={'BLOCKED' if buys_blocked else 'open'}{' DRY_RUN' if DRY_RUN else ''}")

    held = {p["symbol"]: p for p in positions}
    open_buys = {o["symbol"]: o for o in open_orders
                 if o.get("side") == "buy" and o.get("asset_class") == "prediction"}
    open_sells = {o["symbol"] for o in open_orders if o.get("side") == "sell"}

    def send(body, why):
        if DRY_RUN:
            log("DRY order", why, json.dumps(body, sort_keys=True))
            state["log"].append({"dry": True, "why": why, "body": body})
            return None
        result = place_order(body)
        order = result.get("order", {})
        log("order", why, body["client_order_id"], body["side"], body["symbol"],
            "qty", body["qty"], "@", body["limit_price"], "->", order.get("status"))
        state["log"].append({"why": why, "body": body, "status": order.get("status"),
                              "id": order.get("id")})
        return result

    # --- exits first: lock, cut, or blown-out spread ---------------------
    for symbol, pos in sorted(held.items()):
        row = universe.get(symbol)
        if row is None or symbol in open_sells:
            continue
        try:
            book = clob_book(row["token"])
        except Exception as err:
            log("exit book fetch failed", symbol, err)
            continue
        if not book:
            continue
        mid = (book["bid"] + book["ask"]) / 2.0
        reason = None
        if mid >= EXIT_LOCK:
            reason = "lock"
        elif mid <= EXIT_CUT:
            reason = "cut"
        elif book["spread"] > EXIT_SPREAD:
            reason = "spread"
        if not reason:
            continue
        qty = abs(float(pos.get("qty") or 0))
        limit = max(quantize_down(book["bid"], row["tick"]), row["tick"])
        send({
            "client_order_id": next_client_order_id(state),
            "symbol": symbol,
            "asset_class": "prediction",
            "side": "sell",
            "type": "limit",
            "time_in_force": "gtc",
            "qty": fmt_decimal(qty),
            "limit_price": fmt_decimal(limit),
            "position_effect": "close",
        }, f"exit-{reason} mid={mid:.3f} spread={book['spread']:.3f}")

    # --- cancel stale resting buys so slots can be reused ----------------
    for symbol, order in sorted(open_buys.items()):
        accepted = parse_time(order.get("accepted_at"))
        age_hours = (now - accepted).total_seconds() / 3600.0 if accepted else 0.0
        row = universe.get(symbol)
        stale_price = row is None or not (PRICE_LO - 0.02 <= row["price"] <= PRICE_HI + 0.01)
        if age_hours < STALE_BUY_HOURS and not stale_price:
            continue
        if DRY_RUN:
            log("DRY cancel stale buy", symbol, order.get("client_order_id"))
        else:
            try:
                cancel_order(order["id"])
                log("cancelled stale buy", symbol, order.get("client_order_id"))
            except Exception as err:
                log("cancel failed", symbol, err)
                continue
        open_buys.pop(symbol, None)

    # --- entries: fill empty slots with the best unheld favourites -------
    candidates = favourite_candidates(universe, now)
    log(f"favourite candidates: {len(candidates)}")
    for row in candidates[:20]:
        log(f"  cand {row['symbol']} price={row['price']:.3f} bid={row['bid']:.3f} "
            f"ask={row['ask']:.3f} spread={row['spread']:.3f} theme={row['theme']} "
            f"end={row['end'].date() if row['end'] else '?'} liq={row['liquidity']:.0f} "
            f"vol24={row['volume24']:.0f} score={row['score']:.4f}")

    deployed = 0.0
    for pos in positions:
        value = pos.get("market_value") or pos.get("cost_basis")
        if value is not None:
            deployed += abs(float(value))
        else:
            deployed += abs(float(pos.get("qty") or 0)) * float(pos.get("avg_cost") or 0)
    for order in open_buys.values():
        remaining = float(order.get("qty") or 0) - float(order.get("filled_qty") or 0)
        deployed += max(remaining, 0.0) * float(order.get("limit_price") or 0)
    slots_used = len(set(held) | set(open_buys))
    theme_counts = {}
    for symbol in set(held) | set(open_buys):
        row = universe.get(symbol)
        theme = row["theme"] if row else theme_of(symbol)
        theme_counts[theme] = theme_counts.get(theme, 0) + 1

    clip_usd = CLIP_FRAC * equity
    log(f"deployed={deployed:.2f} ({deployed / equity:.1%} of equity, cap {DEPLOYED_CAP:.0%}) "
        f"slots={slots_used}/{MAX_POSITIONS} clip=${clip_usd:.2f}")

    if buys_blocked:
        log("daily brake/lock active; no new buys this tick")
        save_state(state)
        return

    for row in candidates:
        if slots_used >= MAX_POSITIONS:
            break
        symbol = row["symbol"]
        if symbol in held or symbol in open_buys:
            continue
        if theme_counts.get(row["theme"], 0) >= MAX_PER_THEME:
            continue
        limit = min(row["bid"] + 0.005, row["ask"])
        limit = quantize_down(limit, row["tick"])
        if limit < row["bid"]:
            limit = row["bid"]
        if limit <= 0 or limit >= 1:
            continue
        budget = min(clip_usd, DEPLOYED_CAP * equity - deployed, cash)
        if budget < clip_usd * 0.5:
            log("deployed cap / cash leaves less than half a clip; stopping entries")
            break
        qty = quantize_down(budget / limit, row["qty_inc"])
        if qty < max(row["min_qty"], 5):
            continue
        body = {
            "client_order_id": next_client_order_id(state),
            "symbol": symbol,
            "asset_class": "prediction",
            "side": "buy",
            "type": "limit",
            "time_in_force": "gtc",
            "qty": fmt_decimal(qty),
            "limit_price": fmt_decimal(limit),
            "position_effect": "open",
        }
        try:
            send(body, f"entry theme={row['theme']} mid={row['mid']:.3f}")
        except Exception as err:
            log("entry refused/failed", symbol, err)
            continue
        deployed += qty * limit
        cash -= qty * limit
        slots_used += 1
        theme_counts[row["theme"]] = theme_counts.get(row["theme"], 0) + 1
        open_buys[symbol] = {"symbol": symbol}

    save_state(state)
    log(f"tick done: slots={slots_used}/{MAX_POSITIONS} deployed~{deployed:.2f} "
        f"counter={state['counter']}")


def main():
    once = os.environ.get("ONCE", "") in ("1", "true", "yes")
    interval = int(_f("INTERVAL_SEC", 1800))
    while True:
        try:
            tick()
        except Exception as err:
            log("tick failed; will retry next interval:", err)
            if once:
                return 1
        if once:
            return 0
        time.sleep(max(interval, 60))


if __name__ == "__main__":
    sys.exit(main())
