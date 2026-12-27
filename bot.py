#!/usr/bin/env python3
"""Nusantara Option Desk - paper options bot for predicted.gg.

Long-only, defined-risk options across two venues:
  * Deribit USDC BTC/ETH options (24/7) - momentum entries, ATM/slightly OTM,
    expiry at least 3 days out (prefer 5-14 days to limit theta bleed).
  * US listed SPY options (NYSE regular session) - one small ATM call a day,
    closed before the session ends, so the window carries a US listed fill.

Sizing is premium-based: about 0.4% of equity per position, hard cap 2% of
equity premium and 25% of equity per order, at most 3 open positions.
Exits: take-profit +30% of premium, stop-loss -25%, trailing lock after
+20% (floor +8%), max hold 24h (crypto) / same-session (US), 6h cooldown,
daily profit lock / loss stop. A small fill-guarantee trade fires if no fill
has happened for 12 hours (15 minutes for the very first fill).

Scoring is MPPM(gamma=10): steady small gains beat lottery variance, so the
bot never sells options, never averages down, and keeps premium at risk tiny
relative to the $100k paper equity. Paper only: no real money moves.

All HTTP goes through curl subprocesses (reliable on this VM). The
client_order_id counter lives in the state file and only moves forward.
Every race order is tagged mf1.<commit8>.<n>.
"""
import json
import math
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

API = "https://api.predicted.gg"
DERIBIT = "https://www.deribit.com/api/v2/public"
CREDS_PATH = os.environ.get(
    "PREDICTED_CREDS",
    os.path.expanduser("~/.config/predicted/predicted-options-all-week-01.json"))
STATE_PATH = os.environ.get(
    "OPTIONS_STATE",
    os.path.expanduser(
        "~/workspace/makefun/predicted-races/options-week-state.json"))
COMMIT8 = os.environ.get("RACE_COMMIT8", "").strip()
FORCE_GUARANTEE = os.environ.get("OPTIONS_FORCE_GUARANTEE", "") == "1"

# underlying -> (deribit prefix, perp instrument, strike step, qty step, decimals)
CRYPTO = {
    "BTC": ("BTC_USDC", "BTC_USDC-PERPETUAL", 1000.0, 0.01, 2),
    "ETH": ("ETH_USDC", "ETH_USDC-PERPETUAL", 50.0, 0.1, 1),
}
# Deribit USDC expiries (08:00 UTC) spanning the race window.
EXPIRIES = [("1JAN27", "2027-01-01"), ("8JAN27", "2027-01-08"),
            ("29JAN27", "2027-01-29")]
MAX_POSITIONS = 3
PREMIUM_TARGET = 400.0        # ~0.4% of $100k equity; MPPM(gamma=10)
                              # punishes variance, so size down vs 0.6%
PREMIUM_CAP_FRAC = 0.02       # never pay more than 2% of equity premium
ORDER_CAP_FRAC = 0.25         # competition rule: one order <= 25% equity
GUARANTEE_PREMIUM = 200.0
TP_PCT = 0.30                 # bank gains early; theta eats slow winners
SL_PCT = -0.25                # cut losers before premium decay compounds
TRAIL_ARM = 0.20              # arm trailing lock at +20% premium
TRAIL_FLOOR = 0.08            # exit if it retraces to +8%: profit locked
MAX_HOLD_S = 24 * 3600
COOLDOWN_S = 6 * 3600         # fewer, better entries; still >=10 fills/week
DAILY_LOCK = 300.0            # a good day is banked, not given back
DAILY_STOP = -200.0
CYCLE_S = 120
US_LIMIT_PRICE = "12"         # 1 SPY contract, max $1,200 premium = 1.2%
NYSE_HOLIDAYS = {"2027-01-01"}


def log(msg):
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{ts}] {msg}", flush=True)


def curl_json(url, method="GET", body=None, api_key=None, timeout=30,
              extra_headers=None):
    args = ["curl", "-s", "-m", str(timeout), "-w", "\n%{http_code}",
            "-X", method]
    if api_key:
        args += ["-H", f"Authorization: Bearer {api_key}"]
    for h in extra_headers or []:
        args += ["-H", h]
    if body is not None:
        args += ["-H", "Content-Type: application/json",
                 "-d", json.dumps(body)]
    args.append(url)
    try:
        r = subprocess.run(args, capture_output=True, text=True,
                           timeout=timeout + 10)
    except Exception as e:
        log(f"curl error {method} {url}: {e}")
        return 0, None
    text, _, code = r.stdout.rpartition("\n")
    try:
        status = int(code)
    except ValueError:
        return 0, None
    try:
        return status, json.loads(text) if text.strip() else None
    except json.JSONDecodeError:
        log(f"non-json reply {method} {url} HTTP {status}: {text[:200]}")
        return status, None


def api(path, method="GET", body=None, api_key=None, retries=3):
    delay = 2
    status, data = 0, None
    for attempt in range(retries):
        status, data = curl_json(API + path, method, body, api_key)
        if status and status < 500:
            return status, data
        if attempt < retries - 1:
            time.sleep(delay)
            delay *= 2
    return status, data


def deribit(method, params):
    qs = "&".join(f"{k}={v}" for k, v in params.items())
    status, data = curl_json(f"{DERIBIT}/{method}?{qs}")
    if status == 200 and isinstance(data, dict):
        return data.get("result")
    return None


# ---------------------------------------------------------------- state
def load_state():
    try:
        with open(STATE_PATH) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(state):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2, sort_keys=True)
    os.replace(tmp, STATE_PATH)


def fresh_state(now):
    return {
        "counter": 0,
        "started_at": now,
        "last_fill_at": None,
        "fills_seen": 0,
        "positions_meta": {},
        "cooldowns": {},
        "day": {"date": None, "start_equity": None, "halted": False},
        "us_last_day": None,
        "us_fill_done": False,
    }


# ---------------------------------------------------------------- helpers
def ema(values, period):
    if len(values) < period:
        return None
    k = 2.0 / (period + 1)
    out = sum(values[:period]) / period
    for v in values[period:]:
        out = v * k + out * (1 - k)
    return out


def momentum_signal(underlying):
    """+1 uptrend, -1 downtrend, 0 flat/unknown, from 15m perp closes."""
    _, perp, _, _, _ = CRYPTO[underlying]
    now_ms = int(time.time() * 1000)
    res = deribit("get_tradingview_chart_data", {
        "instrument_name": perp,
        "start_timestamp": now_ms - 8 * 3600 * 1000,
        "end_timestamp": now_ms,
        "resolution": 15,
    })
    if not res or not res.get("close"):
        return 0, None
    closes = [float(c) for c in res["close"] if c]
    if len(closes) < 24:
        return 0, closes[-1] if closes else None
    fast, slow = ema(closes, 9), ema(closes, 21)
    mom = (closes[-1] - closes[-5]) / closes[-5] if closes[-5] else 0.0
    if fast > slow and mom > 0.0012:
        return 1, closes[-1]
    if fast < slow and mom < -0.0012:
        return -1, closes[-1]
    return 0, closes[-1]


def pick_expiry(now):
    """Nearest Deribit expiry 3-14 days out; else the first >=3 days."""
    today = now.date()
    cands = []
    for code, iso in EXPIRIES:
        days = (datetime.fromisoformat(iso).date() - today).days
        if days >= 3:
            cands.append((days, code))
    if not cands:
        return EXPIRIES[-1][0]
    for days, code in cands:
        if days <= 14:
            return code
    return cands[0][1]


def fmt_strike(x):
    return str(int(x)) if float(x).is_integer() else str(x)


def deribit_ticker(symbol):
    res = deribit("ticker", {"instrument_name": symbol})
    if not res:
        return None
    try:
        bid = float(res.get("best_bid_price") or 0)
        ask = float(res.get("best_ask_price") or 0)
        index = float(res.get("index_price") or 0)
    except (TypeError, ValueError):
        return None
    if ask <= 0 or index <= 0:
        return None
    return {"bid": bid, "ask": ask, "index": index,
            "mark": float(res.get("mark_price") or 0)}


def instrument_ok(api_key, symbol):
    status, data = api(f"/v1/instruments/{symbol}", api_key=api_key)
    return status == 200 and isinstance(data, dict) \
        and data.get("asset_class") == "option" \
        and not data.get("close_only")


def nyse_open(now):
    if now.weekday() >= 5 or now.strftime("%Y-%m-%d") in NYSE_HOLIDAYS:
        return False
    mins = now.hour * 60 + now.minute
    return 14 * 60 + 30 <= mins < 21 * 60  # 09:30-16:00 ET (EST)


def spy_spot():
    status, data = curl_json(
        "https://query1.finance.yahoo.com/v8/finance/chart/SPY"
        "?interval=1d&range=1d",
        extra_headers=["User-Agent: Mozilla/5.0"])
    try:
        return float(data["chart"]["result"][0]["meta"]["regularMarketPrice"])
    except Exception:
        return None


# ---------------------------------------------------------------- orders
def place_order(api_key, state, symbol, side, qty_text, limit_price=None):
    state["counter"] += 1
    n = state["counter"]
    save_state(state)  # persist counter before sending: never reuse an id
    cid = f"mf1.{COMMIT8}.{n}"
    body = {
        "client_order_id": cid,
        "symbol": symbol,
        "asset_class": "option",
        "side": side,
        "type": "limit" if limit_price else "market",
        "qty": qty_text,
        "time_in_force": "day",
    }
    if limit_price:
        body["limit_price"] = limit_price
    status, data = api("/v1/orders", "POST", body, api_key, retries=1)
    if status not in (200, 201, 202) or not isinstance(data, dict) \
            or "order" not in data:
        log(f"order refused {cid} {side} {qty_text} {symbol} "
            f"HTTP {status}: {str(data)[:250]}")
        return None
    order = data["order"]
    # Poll briefly for the fill (venue may answer 202 accepted first).
    for _ in range(6):
        if order.get("status") in ("filled", "rejected", "cancelled",
                                   "expired"):
            break
        time.sleep(2)
        s2, d2 = api(f"/v1/orders/{order.get('id')}", api_key=api_key)
        if s2 == 200 and isinstance(d2, dict):
            order = d2.get("order", d2)
    filled = float(order.get("filled_qty") or 0)
    log(f"order {cid} {side} {qty_text} {symbol} status="
        f"{order.get('status')} filled={filled} "
        f"avg={order.get('avg_fill_price')} fees={order.get('fees')}")
    if filled > 0:
        state["fills_seen"] += 1
        state["last_fill_at"] = time.time()
        save_state(state)
    return order


def get_account(api_key):
    status, data = api("/v1/account", api_key=api_key)
    if status != 200 or not isinstance(data, dict):
        log(f"account fetch failed HTTP {status}")
        return None
    return data


def get_positions(api_key):
    status, data = api("/v1/positions", api_key=api_key)
    if status != 200 or not isinstance(data, dict):
        log(f"positions fetch failed HTTP {status}")
        return None
    out = {}
    for item in data.get("items", []):
        try:
            qty = float(item.get("qty") or 0)
        except (TypeError, ValueError):
            continue
        if qty != 0:
            out[str(item["symbol"])] = item
    return out


def underlying_of(symbol):
    if symbol.startswith("BTC_USDC"):
        return "BTC"
    if symbol.startswith("ETH_USDC"):
        return "ETH"
    return "SPY"


def venue_of(symbol):
    return "DERIBIT" if "_USDC-" in symbol else "ALPACA_OPRA"


# ---------------------------------------------------------------- exits
def manage_positions(api_key, state, positions, now, force_flat):
    meta = state["positions_meta"]
    # Adopt positions we have no meta for (restart / manual fill).
    for sym, item in positions.items():
        if sym not in meta:
            entry = float(item.get("avg_cost") or item.get("mark_price") or 0)
            meta[sym] = {"entry_price": entry, "opened_at": time.time(),
                         "peak_pct": 0.0, "underlying": underlying_of(sym),
                         "venue": venue_of(sym)}
            log(f"adopted position {sym} qty={item.get('qty')} entry={entry}")
    for sym in list(meta):
        if sym not in positions:
            del meta[sym]
    save_state(state)

    for sym, item in list(positions.items()):
        m = meta[sym]
        qty = float(item.get("qty") or 0)
        if qty <= 0:
            continue  # long-only book; never touch a short we did not plan
        entry = m.get("entry_price") or 0
        if m["venue"] == "DERIBIT":
            tick = deribit_ticker(sym)
            value = tick["bid"] if tick and tick["bid"] > 0 else None
        else:
            value = float(item.get("mark_price") or 0) or None
        pct = (value / entry - 1.0) if (value and entry) else None
        if pct is not None:
            m["peak_pct"] = max(m.get("peak_pct", 0.0), pct)
        age = time.time() - m.get("opened_at", time.time())
        reason = None
        if force_flat:
            reason = "daily-lock"
        elif pct is not None and pct >= TP_PCT:
            reason = f"tp {pct:+.1%}"
        elif pct is not None and pct <= SL_PCT:
            reason = f"sl {pct:+.1%}"
        elif m.get("peak_pct", 0) >= TRAIL_ARM and pct is not None \
                and pct <= TRAIL_FLOOR:
            reason = f"trail peak {m['peak_pct']:+.1%} now {pct:+.1%}"
        elif m["venue"] == "DERIBIT" and age > MAX_HOLD_S:
            reason = f"max-hold {age/3600:.1f}h pct={pct}"
        elif m["venue"] != "DERIBIT" and (
                not nyse_open(now) or now.hour * 60 + now.minute >= 20 * 60 + 45):
            reason = "us-session-end"
        if reason:
            qty_text = str(item.get("qty"))
            order = place_order(api_key, state, sym, "sell", qty_text)
            if order and float(order.get("filled_qty") or 0) > 0:
                state["cooldowns"][m["underlying"]] = time.time() + COOLDOWN_S
                meta.pop(sym, None)
                save_state(state)
                log(f"closed {sym} ({reason})")
    save_state(state)


# ---------------------------------------------------------------- entries
def open_crypto(api_key, state, positions, equity, underlying, direction,
                premium_target):
    prefix, _, step, qty_step, decimals = CRYPTO[underlying]
    expiry = pick_expiry(datetime.now(timezone.utc))
    # Probe an ATM contract to learn the index, then pick the strike.
    probe = deribit_ticker(f"{prefix}-{expiry}-{fmt_strike(step * 50)}-C") \
        if underlying == "BTC" else None
    sig, spot = momentum_signal(underlying)
    if spot is None and probe:
        spot = probe["index"]
    if spot is None:
        # Fall back to index price endpoint.
        res = deribit("get_index_price",
                      {"index_name": f"{underlying.lower()}_usdc"})
        spot = float(res["index_price"]) if res else None
    if not spot:
        log(f"{underlying}: no spot price, skip entry")
        return False
    if direction > 0:   # call: nearest strike at/above spot
        strike = math.ceil(spot / step) * step
        kind = "C"
    else:               # put: nearest strike at/below spot
        strike = math.floor(spot / step) * step
        kind = "P"
    symbol = f"{prefix}-{expiry}-{fmt_strike(strike)}-{kind}"
    tick = deribit_ticker(symbol)
    if not tick:
        log(f"{symbol}: no Deribit quote, skip")
        return False
    mid = (tick["bid"] + tick["ask"]) / 2 if tick["bid"] > 0 else tick["ask"]
    if tick["bid"] <= 0 or (tick["ask"] - tick["bid"]) / mid > 0.06:
        log(f"{symbol}: spread too wide bid={tick['bid']} ask={tick['ask']}")
        return False
    if not instrument_ok(api_key, symbol):
        log(f"{symbol}: not a tradable predicted.gg option, skip")
        return False
    premium_cap = min(equity * PREMIUM_CAP_FRAC, equity * ORDER_CAP_FRAC)
    target = min(premium_target, premium_cap)
    qty = math.floor((target / tick["ask"]) / qty_step) * qty_step
    if qty < qty_step:
        qty = qty_step
    if qty * tick["ask"] > premium_cap:
        log(f"{symbol}: min qty premium {qty*tick['ask']:.0f} over cap")
        return False
    qty_text = f"{qty:.{decimals}f}"
    order = place_order(api_key, state, symbol, "buy", qty_text)
    if order and float(order.get("filled_qty") or 0) > 0:
        entry = float(order.get("avg_fill_price") or tick["ask"])
        state["positions_meta"][symbol] = {
            "entry_price": entry, "opened_at": time.time(), "peak_pct": 0.0,
            "underlying": underlying, "venue": "DERIBIT"}
        save_state(state)
        log(f"opened {symbol} qty={qty_text} entry={entry} "
            f"premium~{qty*entry:.0f}")
        return True
    return False


def open_us(api_key, state, equity, now):
    spot = spy_spot()
    if not spot:
        log("SPY: no spot quote, skip US entry")
        return False
    strike = round(spot / 5) * 5
    # Nearest Friday expiry at least 3 days out.
    day = now.date() + timedelta(days=3)
    while day.weekday() != 4:
        day += timedelta(days=1)
    symbol = f"SPY{day.strftime('%y%m%d')}C{int(strike*1000):08d}"
    if not instrument_ok(api_key, symbol):
        log(f"{symbol}: not a tradable predicted.gg option, skip US entry")
        return False
    order = place_order(api_key, state, symbol, "buy", "1",
                        limit_price=US_LIMIT_PRICE)
    if order and float(order.get("filled_qty") or 0) > 0:
        entry = float(order.get("avg_fill_price") or 0)
        state["positions_meta"][symbol] = {
            "entry_price": entry, "opened_at": time.time(), "peak_pct": 0.0,
            "underlying": "SPY", "venue": "ALPACA_OPRA"}
        state["us_fill_done"] = True
        save_state(state)
        log(f"opened US {symbol} entry={entry} premium~{entry*100:.0f}")
        return True
    return False


# ---------------------------------------------------------------- cycle
def run_cycle(api_key, state, dry=False):
    now = datetime.now(timezone.utc)
    account = get_account(api_key)
    if account is None:
        return
    equity = float(account.get("equity") or 0)
    positions = get_positions(api_key)
    if positions is None:
        return

    day = state["day"]
    today = now.strftime("%Y-%m-%d")
    if day.get("date") != today:
        day.update({"date": today, "start_equity": equity, "halted": False})
        save_state(state)
    day_pnl = equity - (day.get("start_equity") or equity)
    if not day.get("halted") and (day_pnl >= DAILY_LOCK
                                  or day_pnl <= DAILY_STOP):
        day["halted"] = True
        save_state(state)
        log(f"daily lock: day_pnl={day_pnl:.2f}, flattening + halt entries")

    log(f"equity {equity:.2f} day_pnl {day_pnl:+.2f} positions "
        f"{sorted(positions)} fills_seen={state['fills_seen']} "
        f"counter={state['counter']}")
    if dry:
        return

    manage_positions(api_key, state, positions, now,
                     force_flat=bool(day.get("halted")))
    positions = get_positions(api_key) or positions
    if day.get("halted") or len(positions) >= MAX_POSITIONS:
        return

    held = {underlying_of(s) for s in positions}
    now_ts = time.time()

    # US listed leg: one SPY call per NYSE session, entered mid-session.
    if nyse_open(now) and "SPY" not in held \
            and state.get("us_last_day") != today \
            and now.hour * 60 + now.minute >= 15 * 60 \
            and state["cooldowns"].get("SPY", 0) < now_ts:
        state["us_last_day"] = today
        save_state(state)
        if open_us(api_key, state, equity, now):
            positions = get_positions(api_key) or positions
            held = {underlying_of(s) for s in positions}
            if len(positions) >= MAX_POSITIONS:
                return

    # Crypto momentum entries.
    with ThreadPoolExecutor(max_workers=2) as ex:
        signals = dict(zip(CRYPTO, ex.map(momentum_signal, CRYPTO)))
    for underlying, (sig, spot) in signals.items():
        if len(positions) >= MAX_POSITIONS:
            break
        if underlying in held or sig == 0:
            continue
        if state["cooldowns"].get(underlying, 0) > now_ts:
            continue
        log(f"{underlying} signal={sig} spot={spot}")
        if open_crypto(api_key, state, positions, equity, underlying, sig,
                       PREMIUM_TARGET):
            positions = get_positions(api_key) or positions
            held = {underlying_of(s) for s in positions}

    # Fill guarantee: steady activity for the >=10 fills gate.
    last = state.get("last_fill_at") or state.get("started_at") or now_ts
    threshold = 15 * 60 if state["fills_seen"] == 0 else 12 * 3600
    if (FORCE_GUARANTEE or now_ts - last > threshold) \
            and len(positions) < MAX_POSITIONS:
        for underlying in ("BTC", "ETH"):
            if underlying not in held \
                    and state["cooldowns"].get(underlying, 0) < now_ts:
                sig = signals.get(underlying, (1, None))[0] or 1
                log(f"fill-guarantee entry {underlying} dir={sig}")
                if open_crypto(api_key, state, positions, equity,
                               underlying, sig, GUARANTEE_PREMIUM):
                    break


def main():
    if not COMMIT8 or len(COMMIT8) != 8:
        print("RACE_COMMIT8 (8 hex chars) is required", file=sys.stderr)
        return 2
    with open(CREDS_PATH) as f:
        creds = json.load(f)
    api_key = creds["api_key"]
    state = load_state()
    if not state:
        state = fresh_state(time.time())
        save_state(state)
    dry = "--dry" in sys.argv
    once = "--once" in sys.argv
    log(f"start handle={creds.get('handle')} commit8={COMMIT8} "
        f"counter={state['counter']} fills_seen={state['fills_seen']} "
        f"dry={dry} once={once}")
    while True:
        try:
            run_cycle(api_key, state, dry=dry)
        except Exception as e:
            log(f"cycle error: {e!r}")
        if once:
            break
        time.sleep(CYCLE_S)
    return 0


if __name__ == "__main__":
    sys.exit(main())
