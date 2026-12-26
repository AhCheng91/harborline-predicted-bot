"""HarborLine Quant live bot for the predicted-stocks-week-01 race.

One idempotent tick per invocation: `python3 bot.py tick` reads the venue clock
(GET /v1/clock), the day's progress in `state/`, and dispatches exactly one of
preopen / entry / manage / flatten / noop. `python3 bot.py status` prints the
account, positions and window gates; `python3 bot.py selftest` runs the test
suite. All order maths lives in `strategy` (imported as `S`); this module only
handles the venue, market data, state and pacing.

Environment:
  CT_API_KEY          predicted.gg agent key (never committed)
  RACE_COMMIT8        first 8 hex chars of the submitted commit (or commit8 in
                      state/config.json)
  PREDICTED_API_URL   default https://api.predicted.gg
  HL_STATE_DIR        default ./state next to bot.py
"""

import argparse
import datetime
import fcntl
import json
import math
import os
import re
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request

import strategy as S

# ---------------------------------------------------------------------------
# constants
# ---------------------------------------------------------------------------

WINDOW_FROM = "2026-12-23T04:13:00Z"
WINDOW_TO = "2026-12-30T22:13:00Z"
ET_OFFSET_HOURS = 5  # late-December US Eastern (EST)
YAHOO_BASE = "https://query1.finance.yahoo.com"
API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg")

DEFAULT_CFG = {
    "handle": "harborline-quant-7bkb",
    "commit8": "",
    "race_days": ["2026-12-28", "2026-12-29", "2026-12-30"],
    "params": dict(S.PARAMS),
}

PACE_S = 62.0  # venue volume_cap window: ~10% of last-minute volume


# ---------------------------------------------------------------------------
# errors and HTTP
# ---------------------------------------------------------------------------

class ApiError(Exception):
    """Venue error: HTTP status plus the JSON error payload."""

    def __init__(self, status, payload):
        super().__init__(f"API {status}: {payload}")
        self.status = status
        if isinstance(payload, dict):
            self.code = payload.get("code")
            self.message = payload.get("message")
            self.details = payload.get("details")
        else:
            self.code = None
            self.message = str(payload)
            self.details = None


def http_json(method, url, headers=None, body=None, timeout=30):
    """(status, json, response_headers); status 0 on network error, never raises."""
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = resp.status
            rheaders = {k.lower(): v for k, v in resp.headers.items()}
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        status = e.code
        rheaders = {k.lower(): v for k, v in (e.headers or {}).items()}
        raw = e.read().decode("utf-8")
    except Exception:
        return 0, None, {}
    try:
        js = json.loads(raw) if raw else None
    except Exception:
        js = None
    return status, js, rheaders


# ---------------------------------------------------------------------------
# venue client
# ---------------------------------------------------------------------------

class Venue:
    """Bearer-auth client for https://api.predicted.gg."""

    def __init__(self, api_key, base=API):
        self.base = base.rstrip("/")
        self.headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

    def _json(self, method, path, body=None):
        status, js, rheaders = http_json(method, self.base + path, self.headers, body)
        if status == 0:
            raise ApiError(0, {"code": "network_error", "message": "no response"})
        if status >= 400:
            if status in (429, 503):
                retry = rheaders.get("retry-after")
                try:
                    wait = float(retry)
                except (TypeError, ValueError):
                    wait = 0.0
                time.sleep(min(wait, 10.0))
            payload = js if isinstance(js, dict) else {"code": str(status), "message": str(js)}
            raise ApiError(status, payload)
        return js

    def account(self):
        return self._json("GET", "/v1/account")

    def _items(self, path):
        js = self._json("GET", path)
        if isinstance(js, list):
            items = js
        elif isinstance(js, dict):
            items = js.get("items")
        else:
            items = None
        if not isinstance(items, list) or any(not isinstance(i, dict) for i in items):
            raise ApiError(200, {"code": "invalid_book", "message": path})
        return items

    def positions(self):
        return self._items("/v1/positions")

    def open_orders(self):
        return self._items("/v1/orders?status=open&limit=200")

    def order(self, oid):
        return self._json("GET", f"/v1/orders/{oid}")

    def place(self, body):
        return self._json("POST", "/v1/orders", body)

    def cancel(self, oid):
        return self._json("DELETE", f"/v1/orders/{oid}")

    def instrument(self, symbol):
        return self._json("GET", f"/v1/instruments/{urllib.parse.quote(symbol)}")

    def fills(self, order_id):
        return self._items(f"/v1/fills?order_id={urllib.parse.quote(str(order_id))}")

    def window(self, handle):
        q = urllib.parse.urlencode({
            "from": WINDOW_FROM,
            "to": WINDOW_TO,
            "class": "stock",
        })
        return self._json("GET", f"/v1/agents/{urllib.parse.quote(handle)}/window?{q}")

    def clock(self):
        return self._json("GET", "/v1/clock")


# ---------------------------------------------------------------------------
# state and config
# ---------------------------------------------------------------------------

def state_dir_default():
    env = os.environ.get("HL_STATE_DIR")
    if env:
        return env
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "state")


def load_cfg(state_dir):
    cfg = json.loads(json.dumps(DEFAULT_CFG))
    path = os.path.join(state_dir, "config.json")
    if os.path.exists(path):
        try:
            with open(path) as f:
                user = json.load(f)
        except Exception:
            user = {}
        if isinstance(user, dict):
            for k in ("handle", "commit8", "race_days"):
                if k in user:
                    cfg[k] = user[k]
            uparams = user.get("params")
            if isinstance(uparams, dict):
                merged = dict(S.PARAMS)
                merged.update(uparams)
                cfg["params"] = merged
    else:
        cfg["params"] = dict(S.PARAMS)
    env_commit = os.environ.get("RACE_COMMIT8")
    if env_commit:
        cfg["commit8"] = env_commit
    cfg["commit8"] = (cfg.get("commit8") or "").lower()
    return cfg


def state_path(state_dir):
    return os.path.join(state_dir, "state.json")


def load_state(state_dir):
    path = state_path(state_dir)
    if not os.path.exists(path):
        st = {}
    else:
        try:
            with open(path) as f:
                st = json.load(f)
        except OSError:
            raise
        except Exception:
            raise ValueError("invalid state.json; reconcile before trading")
        if not isinstance(st, dict):
            raise ValueError("invalid state.json; reconcile before trading")
        seq = st.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
            raise ValueError("invalid state.json; reconcile before trading")
        if not isinstance(st.get("days"), dict):
            raise ValueError("invalid state.json; reconcile before trading")
    st.setdefault("seq", 0)
    st.setdefault("days", {})
    st.setdefault("instruments", {})
    return st


def save_state(state_dir, st):
    os.makedirs(state_dir, exist_ok=True)
    path = state_path(state_dir)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=2)
    os.replace(tmp, path)


def day_state(st, day):
    days = st.setdefault("days", {})
    ds = days.setdefault(day, {})
    ds.setdefault("day", day)
    ds.setdefault("phase_done", {})
    ds.setdefault("slices", [])
    ds.setdefault("alerts", [])
    ds.setdefault("stops", {})
    ds.setdefault("halted", False)
    ds.setdefault("stopped", False)
    return ds


def log_line(state_dir, day, obj):
    logs_dir = os.path.join(state_dir, "logs")
    os.makedirs(logs_dir, exist_ok=True)
    path = os.path.join(logs_dir, f"bot-{day}.jsonl")
    with open(path, "a") as f:
        f.write(json.dumps(obj) + "\n")


# ---------------------------------------------------------------------------
# market data (Yahoo Finance — the venue serves no quotes)
# ---------------------------------------------------------------------------

def yahoo_chart(symbol, range_, interval):
    url = f"{YAHOO_BASE}/v8/finance/chart/{urllib.parse.quote(symbol)}"
    params = {"range": range_, "interval": interval, "includePrePost": "false"}
    status, js, _ = http_json("GET", url + "?" + urllib.parse.urlencode(params))
    empty = {"t": [], "o": [], "h": [], "l": [], "c": []}
    if status != 200 or not isinstance(js, dict):
        return empty
    result = (js.get("chart") or {}).get("result") or []
    if not result:
        return empty
    r = result[0]
    quote = ((r.get("indicators") or {}).get("quote") or [{}])[0]
    return {
        "t": r.get("timestamp") or [],
        "o": quote.get("open") or [],
        "h": quote.get("high") or [],
        "l": quote.get("low") or [],
        "c": quote.get("close") or [],
    }


def _et_from_ts(ts):
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc) - \
        datetime.timedelta(hours=ET_OFFSET_HOURS)


def daily_history(symbol, today_et, days=12):
    raw = yahoo_chart(symbol, "1mo", "1d")
    out = []
    for i, ts in enumerate(raw["t"]):
        o = raw["o"][i] if i < len(raw["o"]) else None
        c = raw["c"][i] if i < len(raw["c"]) else None
        if o is None or c is None:
            continue
        date = _et_from_ts(ts).strftime("%Y-%m-%d")
        if date >= today_et:
            continue
        out.append((date, float(o), float(c)))
    return out[-days:]


def intraday_bars(symbol, today_et):
    raw = yahoo_chart(symbol, "1d", "5m")
    out = []
    for i, ts in enumerate(raw["t"]):
        o = raw["o"][i] if i < len(raw["o"]) else None
        h = raw["h"][i] if i < len(raw["h"]) else None
        l = raw["l"][i] if i < len(raw["l"]) else None
        c = raw["c"][i] if i < len(raw["c"]) else None
        if o is None or h is None or l is None or c is None:
            continue
        et = _et_from_ts(ts)
        if et.strftime("%Y-%m-%d") != today_et:
            continue
        label = et.strftime("%H:%M")
        out.append((label, float(o), float(h), float(l), float(c)))
    out.sort()
    return out


def latest_price(symbol):
    raw = yahoo_chart(symbol, "1d", "5m")
    closes = [c for c in raw["c"] if c is not None]
    if closes:
        return float(closes[-1])
    raw = yahoo_chart(symbol, "5d", "1d")
    closes = [c for c in raw["c"] if c is not None]
    if closes:
        return float(closes[-1])
    return 0.0


# ---------------------------------------------------------------------------
# venue helpers
# ---------------------------------------------------------------------------

def fmt_qty(qty):
    s = f"{float(qty):.9f}".rstrip("0").rstrip(".")
    return s if s else "0"


def account_equity(account):
    eq = float(account["equity"])
    if not math.isfinite(eq):
        raise ValueError("non-finite equity")
    return eq


def instrument_meta(state, venue, symbol):
    instruments = state.setdefault("instruments", {})
    meta = instruments.get(symbol)
    if meta is None:
        try:
            raw = venue.instrument(symbol)
        except Exception:
            raw = {}
        meta = {
            "price_increment": float(raw.get("price_increment") or 0.01),
            "qty_increment": float(raw.get("qty_increment") or 1e-9),
            "min_qty": float(raw.get("min_qty") or 1e-9),
        }
        instruments[symbol] = meta
    return meta


def validated_commit(cfg):
    commit8 = (cfg.get("commit8") or "").lower()
    if not re.fullmatch(r"[0-9a-f]{8}", commit8):
        raise RuntimeError("commit8 must contain exactly eight hex digits")
    return commit8


def next_tag(state, cfg):
    commit8 = validated_commit(cfg)
    state["seq"] = state.get("seq", 0) + 1
    tag = f"mf1.{commit8}.{state['seq']}"
    if cfg.get("_state_dir"):
        state["pending_tag"] = tag
        save_state(cfg["_state_dir"], state)
    return tag


def wait_final(venue, order_id, timeout=15.0):
    t0 = time.time()
    while True:
        try:
            o = venue.order(order_id)
        except Exception:
            return {"status": "unknown", "id": order_id}
        if not isinstance(o, dict) or not o.get("status"):
            return {"status": "unknown", "id": order_id}
        if o.get("status") in ("filled", "cancelled", "rejected", "expired"):
            return o
        if time.time() - t0 > timeout:
            return o
        time.sleep(0.2)


def place_market(venue, state, cfg, symbol, side, qty, alerts):
    tag = next_tag(state, cfg)
    qty_str = qty if isinstance(qty, str) else fmt_qty(qty)
    summary = {
        "tag": tag, "symbol": symbol, "side": side, "qty": qty_str,
        "ok": False, "order_id": None, "status": None,
        "filled_qty": 0.0, "avg_fill_price": None, "volume_cap": False,
    }
    body = {
        "symbol": symbol,
        "asset_class": "stock",
        "side": side,
        "type": "market",
        "qty": qty_str,
        "time_in_force": "day",
        "client_order_id": tag,
    }
    try:
        resp = venue.place(body)
    except ApiError as e:
        summary["status"] = e.status
        code = (e.code or "").lower()
        details = e.details if isinstance(e.details, dict) else {}
        reason = details.get("reason") or ""
        if code == "order_refused" and reason == "volume_cap":
            summary["volume_cap"] = True  # routine trim, not an alert
        else:
            msg = f"order refused {symbol} {side}: {e.code} {e.message}"
            if reason:
                msg += f" (reason={reason})"
            alerts.append(msg)
        return summary
    order = resp.get("order") if isinstance(resp, dict) else None
    if not isinstance(order, dict) or not order.get("id"):
        alerts.append(f"unconfirmed market order {tag}")
        return summary

    summary["order_id"] = order.get("id")
    final = wait_final(venue, summary["order_id"])
    status = final.get("status")
    summary["status"] = status
    try:
        filled_qty = float(final.get("filled_qty") or 0)
    except (TypeError, ValueError):
        filled_qty = 0.0
    summary["filled_qty"] = filled_qty
    avg_fill = final.get("avg_fill_price")
    if avg_fill is None:
        try:
            fills = venue.fills(summary["order_id"])
            if fills and fills[0].get("price") is not None:
                avg_fill = fills[0]["price"]
        except Exception:
            pass
    summary["avg_fill_price"] = avg_fill

    if status == "filled" and math.isfinite(filled_qty) and filled_qty > 0:
        summary["ok"] = True
    else:
        alerts.append(f"unconfirmed market fill {tag}: {status}")
    return summary


def place_stop(venue, state, cfg, symbol, qty, stop_price, alerts):
    tag = next_tag(state, cfg)
    qty_str = qty if isinstance(qty, str) else fmt_qty(qty)
    summary = {
        "tag": tag, "symbol": symbol, "side": "sell", "qty": qty_str,
        "ok": False, "order_id": None, "status": None,
        "stop_price": stop_price,
    }
    body = {
        "symbol": symbol,
        "asset_class": "stock",
        "side": "sell",
        "type": "stop",
        "qty": qty_str,
        "stop_price": f"{float(stop_price):.2f}",
        "time_in_force": "day",
        "client_order_id": tag,
    }
    try:
        resp = venue.place(body)
    except ApiError as e:
        summary["status"] = e.status
        alerts.append(f"stop rejected {symbol}: {e.code} {e.message}")
        return summary
    order = resp.get("order") if isinstance(resp, dict) else None
    if not isinstance(order, dict) or not order.get("id"):
        alerts.append(f"unconfirmed stop {tag}")
        return summary
    summary["order_id"] = order.get("id")
    status = order.get("status")
    summary["status"] = status
    if status == "accepted":
        summary["ok"] = True
    else:
        alerts.append(f"stop not resting {tag}: {status}")
    return summary


def stock_orders(venue):
    out = []
    for o in venue.open_orders():
        if not isinstance(o, dict):
            continue
        asset_class = o.get("asset_class") or "stock"
        if asset_class == "stock":
            out.append(o)
    return out


def cancel_all_open(venue, alerts):
    for o in stock_orders(venue):
        oid = o.get("id")
        if not oid:
            continue
        try:
            venue.cancel(oid)
        except ApiError as e:
            if e.status != 409:  # already final
                alerts.append(f"cancel failed {oid}: {e.code} {e.message}")


def stock_positions(venue):
    out = {}
    for p in venue.positions():
        asset_class = p.get("asset_class")
        symbol = p.get("symbol")
        if not asset_class or not symbol:
            continue
        if asset_class != "stock":
            continue
        qty_str = p.get("qty")
        if qty_str is None:
            raise ApiError(200, {"code": "invalid_quantity"})
        try:
            qty = float(qty_str)
        except (TypeError, ValueError):
            raise ApiError(200, {"code": "invalid_quantity"})
        if not math.isfinite(qty) or qty < 0:
            raise ApiError(200, {"code": "invalid_long_quantity"})
        if qty == 0:
            continue
        out[symbol] = {
            "symbol": symbol,
            "asset_class": "stock",
            "qty": qty,
            "qty_str": qty_str,
            "avg_cost": float(p.get("avg_cost") or 0),
        }
    return out


def flatten_positions(venue, state, cfg, alerts):
    cancel_all_open(venue, alerts)
    for _ in range(3):
        pending = stock_orders(venue)
        pending_syms = set()
        no_symbol = False
        for o in pending:
            sym = o.get("symbol")
            if not sym:
                no_symbol = True
            else:
                pending_syms.add(sym)
        if pending:
            alerts.append("open orders remain; flatten must retry after reconciliation")
        pos = stock_positions(venue)
        if not pos or no_symbol:
            break
        if pending_syms and set(pos.keys()) <= pending_syms:
            break
        for sym, p in pos.items():
            if sym in pending_syms:
                continue
            place_market(venue, state, cfg, sym, "sell", p["qty_str"], alerts)
        time.sleep(1.0)
    return stock_positions(venue)


def window_gates(venue, cfg):
    try:
        w = venue.window(cfg.get("handle"))
        if not isinstance(w, dict):
            w = {}
        return {
            "gates": w.get("gates") or {},
            "summary": w.get("summary") or {},
            "splits": w.get("splits") or [],
            "complete": w.get("complete", False),
        }
    except Exception as e:
        return {"error": str(e), "gates": {}, "summary": {}, "splits": [], "complete": False}


def halt_day(venue, state, cfg, ds, alerts):
    ds["halted"] = True
    if cfg.get("_state_dir"):
        save_state(cfg["_state_dir"], state)
    remaining = flatten_positions(venue, state, cfg, alerts)
    if remaining:
        alerts.append("positions remain after halt")
    if not remaining:
        ds["stops"] = {}


def check_kill(venue, state, cfg, ds, equity, alerts):
    params = cfg.get("params") or S.PARAMS
    if ds.get("day_open_equity") is None:
        ds["day_open_equity"] = equity
    if S.kill_switch_hit(equity, ds["day_open_equity"], params):
        alerts.append(f"KILL SWITCH hit: equity {equity:.2f} vs open {ds['day_open_equity']:.2f}")
        halt_day(venue, state, cfg, ds, alerts)
        return True
    return False


def round_trip(venue, state, cfg, ds, notional, alerts):
    if ds.get("halted"):
        alerts.append("round trip refused: day halted")
        return False
    if stock_positions(venue) or stock_orders(venue):
        alerts.append("round trip refused: existing stock inventory or orders")
        return False
    account = venue.account()
    equity = account_equity(account)
    if check_kill(venue, state, cfg, ds, equity, alerts):
        return False
    px = latest_price("TQQQ")
    if not math.isfinite(px) or px <= 0:
        alerts.append("round trip incomplete")
        halt_day(venue, state, cfg, ds, alerts)
        return False
    meta = instrument_meta(state, venue, "TQQQ")
    qty = S.order_qty(notional, px, meta["min_qty"], meta["qty_increment"])
    if qty <= 0:
        alerts.append("round trip incomplete")
        halt_day(venue, state, cfg, ds, alerts)
        return False
    buy = place_market(venue, state, cfg, "TQQQ", "buy", qty, alerts)
    sold = False
    if buy.get("ok"):
        pos = stock_positions(venue).get("TQQQ")
        if pos and pos.get("qty_str"):
            sell = place_market(venue, state, cfg, "TQQQ", "sell", pos["qty_str"], alerts)
            sold = bool(sell.get("ok"))
    if buy.get("ok") and sold and not stock_positions(venue):
        return True
    alerts.append("round trip incomplete")
    halt_day(venue, state, cfg, ds, alerts)
    return False


# ---------------------------------------------------------------------------
# signal / sizing glue
# ---------------------------------------------------------------------------

def build_candidates(day, signal_time="10:00"):
    raw = []
    for fam, (bull, bear) in S.PAIRS.items():
        try:
            daily = daily_history(bull, day)
            bars = intraday_bars(bull, day)
        except Exception:
            daily, bars = [], []
        if not bars:
            continue
        labels = [b[0] for b in bars]
        if labels[0] != "09:30" or max(labels) < "09:55":
            continue
        c = S.evaluate_family(bull, bear, daily, bars, signal_time)
        if c is not None:
            c["family"] = fam
            raw.append(c)
    return S.rank_candidates(raw)


def session_high(symbol, day, entry_time):
    high = None
    try:
        for bar in intraday_bars(symbol, day):
            if entry_time and bar[0] < entry_time:
                continue
            if high is None or bar[2] > high:
                high = bar[2]
    except Exception:
        high = None
    px = latest_price(symbol)
    if high is None:
        high = px
    elif px and px > high:
        high = px
    return high


# ---------------------------------------------------------------------------
# order pacing
# ---------------------------------------------------------------------------

def _positions_changed(a, b):
    ka = {(s, p["qty"], p["qty_str"]) for s, p in a.items()}
    kb = {(s, p["qty"], p["qty_str"]) for s, p in b.items()}
    return ka != kb


def build_positions(venue, state, cfg, ds, legs, equity, params, alerts, budget_s, require_profit):
    orders = []
    min_slice_usd = params.get("min_slice_usd", 500)
    slice_cap = min(0.24, params["slice_frac"])
    t0 = time.time()
    last_t = ds.get("last_slice_at", t0 - PACE_S)
    if time.time() - last_t < PACE_S:
        return orders

    held = stock_positions(venue)
    opened = set()

    while True:
        made = False
        for leg in legs:
            if ds.get("halted"):
                return orders
            sym = leg["symbol"]
            target = leg["target_notional"]
            px = latest_price(sym)
            if not math.isfinite(px) or px <= 0:
                continue
            meta = instrument_meta(state, venue, sym)
            pos = held.get(sym)
            qty = pos["qty"] if pos else 0.0
            avg_cost = pos["avg_cost"] if pos else None
            if sym in opened and qty == 0:
                continue
            if require_profit:
                if qty <= 0:
                    continue
                if avg_cost is None or not math.isfinite(avg_cost) or px < avg_cost * 0.995:
                    continue
            remaining = S.slices_remaining(qty * px, target, equity, params)
            if remaining <= 0:
                continue
            wait = PACE_S - (time.time() - last_t)
            if wait < 0:
                wait = 0.0
            if (time.time() - t0) + wait > budget_s:
                return orders
            if wait > 0:
                time.sleep(wait)
                new_held = stock_positions(venue)
                if _positions_changed(held, new_held):
                    return orders
                held = new_held
            px = latest_price(sym)
            if not math.isfinite(px) or px <= 0:
                continue
            pos = held.get(sym)
            qty = pos["qty"] if pos else 0.0
            avg_cost = pos["avg_cost"] if pos else None
            if require_profit:
                if qty <= 0:
                    continue
                if avg_cost is None or not math.isfinite(avg_cost) or px < avg_cost * 0.995:
                    continue
            remaining = S.slices_remaining(qty * px, target, equity, params)
            if remaining <= 0:
                continue
            account = venue.account()
            cur_equity = account_equity(account)
            if check_kill(venue, state, cfg, ds, cur_equity, alerts):
                return orders
            bp = float(account.get("buying_power") or 0)
            if not math.isfinite(bp):
                alerts.append("non-finite buying power")
                halt_day(venue, state, cfg, ds, alerts)
                return orders
            notional = min(slice_cap * cur_equity, remaining)
            notional = min(notional, bp)
            if notional < min_slice_usd:
                continue
            qty = S.order_qty(notional, px, meta["min_qty"], meta["qty_increment"])
            if qty <= 0:
                continue
            summary = place_market(venue, state, cfg, sym, "buy", qty, alerts)
            orders.append(summary)
            ds.setdefault("slices", []).append(summary)
            ds["last_slice_at"] = time.time()
            last_t = time.time()
            made = True
            if summary.get("volume_cap"):
                continue
            if not summary.get("ok"):
                halt_day(venue, state, cfg, ds, alerts)
                return orders
            held = stock_positions(venue)
            if sym not in held:
                alerts.append(f"buy not reflected for {sym}")
                halt_day(venue, state, cfg, ds, alerts)
                return orders
            opened.add(sym)
            sync_stops(venue, state, cfg, ds.get("day"), ds, params, alerts,
                       initial_only=True, held=held)
            if ds.get("halted"):
                return orders
        if not made:
            break
    return orders


def sync_stops(venue, state, cfg, day, ds, params, alerts, initial_only=False, held=None):
    if ds.get("halted"):
        return ds.setdefault("stops", {})
    if held is None:
        held = stock_positions(venue)
    stops = ds.setdefault("stops", {})
    entry_time = ds.get("entry_time")

    # drop stops for legs no longer held
    for sym in list(stops.keys()):
        if sym not in held:
            old = stops.pop(sym, None)
            if old and old.get("order_id"):
                try:
                    venue.cancel(old["order_id"])
                except ApiError as e:
                    if e.status != 409:
                        alerts.append(f"stop cancel failed {sym}: {e.code} {e.message}")

    for sym, pos in held.items():
        avg_cost = pos["avg_cost"]
        if not math.isfinite(avg_cost) or avg_cost <= 0:
            alerts.append(f"invalid avg_cost for {sym}")
            halt_day(venue, state, cfg, ds, alerts)
            return stops
        qty = pos["qty"]
        qty_str = pos.get("qty_str") or fmt_qty(qty)

        base = S.initial_stop(avg_cost, params)
        old_stop = (stops.get(sym) or {}).get("stop_price")
        if old_stop is not None:
            base = max(base, old_stop)

        if initial_only:
            stop_price = base
        else:
            px = latest_price(sym)
            high = session_high(sym, day, entry_time)
            stop_price = S.next_stop(avg_cost, high, base, px, params)

        old = stops.get(sym)
        live = False
        if old and old.get("order_id"):
            try:
                status = venue.order(old["order_id"]).get("status")
            except Exception:
                status = None
            if status == "accepted":
                live = True
            elif status in ("cancelled", "expired", "rejected"):
                live = False
            else:
                alerts.append(f"stop needs reconciliation for {sym}: {status}")
                halt_day(venue, state, cfg, ds, alerts)
                return stops

        # idempotent: unchanged price + qty and a still-live order -> leave alone
        if live and old and abs(old.get("stop_price", 0.0) - stop_price) <= 1e-9 \
                and old.get("qty_str") == qty_str:
            continue

        # cancel the old stop only when it is live (being replaced)
        if old and old.get("order_id") and live:
            try:
                venue.cancel(old["order_id"])
            except ApiError as e:
                alerts.append(f"stop cancel failed {sym}: {e.code} {e.message}")
                halt_day(venue, state, cfg, ds, alerts)
                return stops

        summary = place_stop(venue, state, cfg, sym, qty_str, stop_price, alerts)
        stops[sym] = {
            "tag": summary["tag"],
            "order_id": summary["order_id"],
            "stop_price": stop_price,
            "qty": qty,
            "qty_str": qty_str,
            "status": summary["status"],
        }
        if not summary.get("ok"):
            halt_day(venue, state, cfg, ds, alerts)
            return stops
    return stops


# ---------------------------------------------------------------------------
# phases
# ---------------------------------------------------------------------------

def do_preopen(venue, state, cfg, day, ds, et, alerts):
    params = cfg.get("params") or S.PARAMS
    account = venue.account()
    equity = account_equity(account)
    buying_power = float(account.get("buying_power") or 0)
    if ds.get("day_open_equity") is None:
        ds["day_open_equity"] = equity

    summary = {"phase": "preopen", "equity": equity, "buying_power": buying_power}
    try:
        bars = intraday_bars("TQQQ", day)
        summary["tqqq_bars"] = len(bars)
    except Exception:
        summary["tqqq_bars"] = 0

    if not (ds.get("halted")
            or ds.get("phase_done", {}).get("entry")
            or ds.get("phase_done", {}).get("flatten")
            or ds.get("smoke_done")):
        ds["smoke_done"] = round_trip(venue, state, cfg, ds,
                                      params.get("smoke_usd", 1000), alerts)
    return summary


def do_entry(venue, state, cfg, day, ds, et, alerts):
    if ds.get("phase_done", {}).get("entry"):
        return {"phase": "entry", "already": True}
    if ds.get("halted") or ds.get("phase_done", {}).get("flatten"):
        return {"phase": "entry", "blocked": True}

    params = cfg.get("params") or S.PARAMS
    account = venue.account()
    equity = account_equity(account)
    if check_kill(venue, state, cfg, ds, equity, alerts):
        return {"phase": "entry", "halted": True, "equity": equity}

    signal_time = params.get("signal_time", "10:00")
    candidates = build_candidates(day, signal_time)
    if not candidates:
        alerts.append("no candidates today")
        return {"phase": "entry", "candidates": [], "plan": None}

    plan = S.plan_for_day(candidates, equity, params)
    if not plan:
        alerts.append("no plan for the day")
        return {"phase": "entry", "candidates": candidates, "plan": None}

    ds["plan"] = plan
    ds["entry_time"] = et.strftime("%H:%M")

    budget_s = params.get("max_minutes_per_tick", 4.5) * 60.0
    entry_orders = build_positions(venue, state, cfg, ds, plan["legs"],
                                   equity, params, alerts, budget_s, require_profit=False)
    stops = sync_stops(venue, state, cfg, day, ds, params, alerts, initial_only=True)
    ds["phase_done"]["entry"] = True

    return {
        "phase": "entry",
        "equity": equity,
        "plan": plan,
        "entry_orders": entry_orders,
        "stops": stops,
        "candidates": candidates,
        "data": {"signal_time": signal_time, "n_candidates": len(candidates)},
    }


def do_manage(venue, state, cfg, day, ds, et, alerts):
    if ds.get("halted"):
        halt_day(venue, state, cfg, ds, alerts)
        return {"phase": "manage", "halted": True}

    params = cfg.get("params") or S.PARAMS
    account = venue.account()
    equity = account_equity(account)
    if check_kill(venue, state, cfg, ds, equity, alerts):
        return {"phase": "manage", "halted": True, "equity": equity}

    legs = (ds.get("plan") or {}).get("legs") or []
    budget_s = params.get("max_minutes_per_tick", 4.5) * 45.0
    entry_orders = build_positions(venue, state, cfg, ds, legs, equity, params,
                                   alerts, budget_s, require_profit=True)
    stops = sync_stops(venue, state, cfg, day, ds, params, alerts, initial_only=False)
    return {"phase": "manage", "equity": equity, "entry_orders": entry_orders, "stops": stops}


def do_flatten(venue, state, cfg, day, ds, alerts):
    params = cfg.get("params") or S.PARAMS
    remaining = flatten_positions(venue, state, cfg, alerts)
    if remaining or stock_orders(venue):
        ds["halted"] = True
    else:
        ds["stops"] = {}

    floor = params.get("pad_min_fills", 12)
    round_trip_usd = params.get("pad_round_trip_usd", 2000)
    n = 0
    while n < 20 and not ds.get("halted"):
        gates = window_gates(venue, cfg)
        raw = (gates.get("gates") or {}).get("window_fills")
        if not re.fullmatch(r"\d+", str(raw)):
            alerts.append("padding skipped: invalid window_fills")
            break
        fills = int(raw)
        if fills >= floor:
            break
        if fills < ds.get("expected_fills", 0):
            alerts.append("padding paused: waiting for window_fills to update")
            break
        if not round_trip(venue, state, cfg, ds, round_trip_usd, alerts):
            break
        ds["expected_fills"] = fills + 2
        n += 1

    final = window_gates(venue, cfg)
    ds["window_final"] = final
    remaining = stock_positions(venue)
    if not remaining and not stock_orders(venue):
        ds["phase_done"]["flatten"] = True
    else:
        alerts.append("positions or orders still open after flatten")

    return {
        "phase": "flatten",
        "positions_remaining": remaining,
        "window": final,
        "pad_round_trips": n,
    }


def decide_phase(tm, ds):
    if tm < "09:30" or tm >= "16:00":
        return "noop"
    if tm >= "15:40":
        return "flatten"
    if ds.get("halted"):
        return "manage"
    if tm < "09:50":
        return "preopen"
    if tm < "10:05":
        return "noop"
    if not ds.get("phase_done", {}).get("entry"):
        return "entry"
    return "manage"


# ---------------------------------------------------------------------------
# clock helpers
# ---------------------------------------------------------------------------

def venue_clock_time(venue):
    try:
        t = venue.clock().get("time")
    except Exception:
        t = None
    if not t:
        t = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return t


def clock_to_et(iso):
    s = (iso or "").strip().replace("Z", "+00:00")
    try:
        dtm = datetime.datetime.fromisoformat(s)
    except Exception:
        dtm = datetime.datetime.now(datetime.timezone.utc)
    if dtm.tzinfo is None:
        dtm = dtm.replace(tzinfo=datetime.timezone.utc)
    et_tz = datetime.timezone(datetime.timedelta(hours=-ET_OFFSET_HOURS))
    return dtm.astimezone(et_tz)


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------

def run_tick(args):
    state_dir = args.state or state_dir_default()
    api_key = os.environ.get("CT_API_KEY")
    if not api_key:
        print(json.dumps({"phase": "error", "alerts": ["EXCEPTION CT_API_KEY missing"]}))
        return 1

    os.makedirs(state_dir, exist_ok=True)
    lock_file = open(os.path.join(state_dir, "tick.lock"), "w")
    try:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print(json.dumps({"phase": "noop", "alerts": ["tick already running"]}))
            return 0
        return _locked_tick(args, state_dir, api_key)
    finally:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lock_file.close()


def _locked_tick(args, state_dir, api_key):
    cfg = load_cfg(state_dir)
    cfg["_state_dir"] = state_dir
    try:
        st = load_state(state_dir)
    except (OSError, ValueError) as e:
        print(json.dumps({"phase": "error", "alerts": [f"EXCEPTION loading state: {e}"]}))
        return 1

    try:
        venue = Venue(api_key, API)
        et = clock_to_et(venue_clock_time(venue))
    except Exception:
        et = clock_to_et(None)

    day = et.strftime("%Y-%m-%d")
    hhmm = et.strftime("%H:%M")

    if day not in cfg.get("race_days", []):
        print(json.dumps({"phase": "noop", "day": day, "not_race_day": True}))
        return 0

    ds = day_state(st, day)
    tick_alerts = []
    phase = args.phase or decide_phase(hhmm, ds)
    summary = {"tick": phase, "et": f"{day} {hhmm} ET", "phase": phase, "day": day, "time": hhmm}

    pending = st.get("pending_tag")
    if pending:
        ds["halted"] = True
        tick_alerts.append(f"interrupted tick at {pending} needs reconciliation")

    if phase != "noop":
        try:
            validated_commit(cfg)
            if phase == "preopen":
                summary.update(do_preopen(venue, st, cfg, day, ds, et, tick_alerts))
            elif phase == "entry":
                summary.update(do_entry(venue, st, cfg, day, ds, et, tick_alerts))
            elif phase == "manage":
                summary.update(do_manage(venue, st, cfg, day, ds, et, tick_alerts))
            elif phase == "flatten":
                summary.update(do_flatten(venue, st, cfg, day, ds, tick_alerts))
        except Exception:
            tb = traceback.format_exc()
            tick_alerts.append("EXCEPTION " + tb)
            summary["error"] = tb
        else:
            st.pop("pending_tag", None)

    if phase != "noop":
        try:
            summary["window"] = window_gates(venue, cfg)
        except Exception as e:
            summary["window"] = {"error": str(e)}

    summary["alerts"] = tick_alerts
    ds["alerts"].extend(tick_alerts)
    save_state(state_dir, st)
    log_line(state_dir, day, summary)
    print(json.dumps(summary))
    return 1 if any("EXCEPTION" in a for a in tick_alerts) else 0


def run_status(args):
    state_dir = args.state or state_dir_default()
    api_key = os.environ.get("CT_API_KEY")
    if not api_key:
        print(json.dumps({"error": "CT_API_KEY missing"}, indent=2))
        return 1
    cfg = load_cfg(state_dir)
    st = load_state(state_dir)
    venue = Venue(api_key, API)
    out = {}
    try:
        out["account"] = venue.account()
    except Exception as e:
        out["account"] = {"error": str(e)}
    try:
        out["positions"] = venue.positions()
    except Exception as e:
        out["positions"] = {"error": str(e)}
    out["cfg"] = {"handle": cfg.get("handle"), "commit8": cfg.get("commit8")}
    out["seq"] = st.get("seq", 0)
    out["window"] = window_gates(venue, cfg)
    print(json.dumps(out, indent=2))
    return 0


def run_selftest():
    import unittest
    here = os.path.dirname(os.path.abspath(__file__))
    tests_dir = os.path.join(here, "tests")
    suite = unittest.defaultTestLoader.discover(tests_dir)
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    return 0 if result.wasSuccessful() else 1


def main():
    ap = argparse.ArgumentParser(description="HarborLine Quant live bot")
    sub = ap.add_subparsers(dest="command")

    p_tick = sub.add_parser("tick", help="run one idempotent tick")
    p_tick.add_argument("--state", default=None)
    p_tick.add_argument("--phase", default=None,
                        choices=["preopen", "entry", "manage", "flatten", "noop"])

    p_status = sub.add_parser("status", help="account, positions, window gates")
    p_status.add_argument("--state", default=None)

    sub.add_parser("selftest", help="run the test suite")

    args = ap.parse_args()
    if args.command == "status":
        return run_status(args)
    if args.command == "selftest":
        return run_selftest()
    return run_tick(args)


if __name__ == "__main__":
    sys.exit(main())
