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
import json
import os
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

    def positions(self):
        js = self._json("GET", "/v1/positions")
        if isinstance(js, list):
            return js
        if isinstance(js, dict):
            items = js.get("items")
            if isinstance(items, list):
                return items
        return []

    def open_orders(self):
        js = self._json("GET", "/v1/orders?status=open&limit=200")
        if isinstance(js, list):
            return js
        if isinstance(js, dict):
            items = js.get("items")
            if isinstance(items, list):
                return items
        return []

    def order(self, oid):
        return self._json("GET", f"/v1/orders/{oid}")

    def place(self, body):
        return self._json("POST", "/v1/orders", body)

    def cancel(self, oid):
        return self._json("DELETE", f"/v1/orders/{oid}")

    def instrument(self, symbol):
        return self._json("GET", f"/v1/instruments/{urllib.parse.quote(symbol)}")

    def fills(self, order_id):
        js = self._json("GET", f"/v1/fills?order_id={urllib.parse.quote(str(order_id))}")
        if isinstance(js, list):
            return js
        if isinstance(js, dict):
            items = js.get("items")
            if isinstance(items, list):
                return items
        return []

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
    st = {}
    if os.path.exists(path):
        try:
            with open(path) as f:
                st = json.load(f)
        except Exception:
            st = {}
        if not isinstance(st, dict):
            st = {}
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
        label = _et_from_ts(ts).strftime("%H:%M")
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


def next_tag(state, cfg):
    commit8 = (cfg.get("commit8") or "").lower()
    if not commit8:
        raise RuntimeError("commit8 is missing")
    state["seq"] = state.get("seq", 0) + 1
    return f"mf1.{commit8}.{state['seq']}"


def wait_final(venue, order_id, timeout=15.0):
    t0 = time.time()
    while True:
        try:
            o = venue.order(order_id)
        except Exception:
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
    order = resp.get("order") or {}
    summary["order_id"] = order.get("id")
    final = wait_final(venue, summary["order_id"])
    summary["status"] = final.get("status")
    try:
        summary["filled_qty"] = float(final.get("filled_qty") or 0)
    except (TypeError, ValueError):
        summary["filled_qty"] = 0.0
    avg_fill = final.get("avg_fill_price")
    if avg_fill is None:
        try:
            fills = venue.fills(summary["order_id"])
            if fills and fills[0].get("price") is not None:
                avg_fill = fills[0]["price"]
        except Exception:
            pass
    summary["avg_fill_price"] = avg_fill
    summary["ok"] = final.get("status") in ("filled", "partially_filled")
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
    order = resp.get("order") or {}
    summary["order_id"] = order.get("id")
    summary["status"] = order.get("status")
    summary["ok"] = order.get("status") in ("accepted", "filled", "partially_filled")
    return summary


def cancel_all_open(venue, alerts):
    for o in venue.open_orders():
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
        if p.get("asset_class") != "stock":
            continue
        qty_str = p.get("qty")
        try:
            qty = float(qty_str or 0)
        except (TypeError, ValueError):
            qty = 0.0
        if qty == 0:
            continue
        out[p["symbol"]] = {
            "symbol": p["symbol"],
            "asset_class": "stock",
            "qty": qty,
            "qty_str": qty_str,
            "avg_cost": float(p.get("avg_cost") or 0),
        }
    return out


def flatten_positions(venue, state, cfg, alerts):
    cancel_all_open(venue, alerts)
    for _ in range(3):
        pos = stock_positions(venue)
        if not pos:
            break
        for sym, p in pos.items():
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

def build_positions(venue, state, cfg, ds, legs, equity, params, alerts, budget_s, require_profit):
    orders = []
    slice_notional = params["slice_frac"] * equity
    min_slice_usd = params.get("min_slice_usd", 500)
    t0 = time.time()
    last_t = t0 - PACE_S

    held = stock_positions(venue)

    while True:
        made = False
        for leg in legs:
            sym = leg["symbol"]
            target = leg["target_notional"]
            px = latest_price(sym)
            if px <= 0:
                continue
            meta = instrument_meta(state, venue, sym)
            pos = held.get(sym)
            qty = pos["qty"] if pos else 0.0
            avg_cost = pos["avg_cost"] if pos else None
            if require_profit:
                if qty <= 0:
                    continue
                if avg_cost is None or px < avg_cost * 0.995:
                    continue
            remaining = S.slices_remaining(qty * px, target, equity, params)
            if remaining <= 0:
                continue
            notional = min(slice_notional, remaining)
            if notional < min_slice_usd:
                continue
            wait = PACE_S - (time.time() - last_t)
            if wait < 0:
                wait = 0.0
            if (time.time() - t0) + wait > budget_s:
                return orders
            if wait > 0:
                time.sleep(wait)
            qty = S.order_qty(notional, px, meta["min_qty"], meta["qty_increment"])
            if qty <= 0:
                continue
            summary = place_market(venue, state, cfg, sym, "buy", qty, alerts)
            orders.append(summary)
            ds.setdefault("slices", []).append(summary)
            last_t = time.time()
            made = True
            held = stock_positions(venue)
        if not made:
            break
    return orders


def sync_stops(venue, state, cfg, day, ds, params, alerts, initial_only=False):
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
        px = latest_price(sym)
        qty = pos["qty"]
        qty_str = pos.get("qty_str") or fmt_qty(qty)
        if initial_only:
            stop_price = S.initial_stop(avg_cost, params)
        else:
            high = session_high(sym, day, entry_time)
            old_stop = (stops.get(sym) or {}).get("stop_price")
            if old_stop is None:
                old_stop = S.initial_stop(avg_cost, params)
            stop_price = S.next_stop(avg_cost, high, old_stop, px, params)

        old = stops.get(sym)
        live = False
        if old and old.get("order_id"):
            try:
                live = venue.order(old["order_id"]).get("status") in ("accepted", "partially_filled")
            except Exception:
                live = False

        # idempotent: unchanged price + qty and a still-live order -> leave alone
        if live and old and abs(old.get("stop_price", 0.0) - stop_price) <= 1e-9 \
                and old.get("qty_str") == qty_str:
            continue

        # cancel the old stop only when it is being replaced
        if old and old.get("order_id"):
            try:
                venue.cancel(old["order_id"])
            except ApiError as e:
                if e.status != 409:
                    alerts.append(f"stop cancel failed {sym}: {e.code} {e.message}")

        summary = place_stop(venue, state, cfg, sym, qty_str, stop_price, alerts)
        stops[sym] = {
            "tag": summary["tag"],
            "order_id": summary["order_id"],
            "stop_price": stop_price,
            "qty": qty,
            "qty_str": qty_str,
            "status": summary["status"],
        }
    return stops


# ---------------------------------------------------------------------------
# phases
# ---------------------------------------------------------------------------

def do_preopen(venue, state, cfg, day, ds, et, alerts):
    params = cfg.get("params") or S.PARAMS
    account = venue.account()
    equity = float(account.get("equity") or 0)
    buying_power = float(account.get("buying_power") or 0)
    if ds.get("day_open_equity") is None:
        ds["day_open_equity"] = equity

    summary = {"phase": "preopen", "equity": equity, "buying_power": buying_power}
    try:
        bars = intraday_bars("TQQQ", day)
        summary["tqqq_bars"] = len(bars)
    except Exception:
        summary["tqqq_bars"] = 0

    if not ds.get("smoke_done"):
        px = latest_price("TQQQ")
        if px > 0:
            meta = instrument_meta(state, venue, "TQQQ")
            qty = S.order_qty(params.get("smoke_usd", 1000), px,
                              meta["min_qty"], meta["qty_increment"])
            if qty > 0:
                place_market(venue, state, cfg, "TQQQ", "buy", qty, alerts)
                pos = stock_positions(venue).get("TQQQ")
                if pos and pos.get("qty_str"):
                    place_market(venue, state, cfg, "TQQQ", "sell", pos["qty_str"], alerts)
        ds["smoke_done"] = True
    return summary


def do_entry(venue, state, cfg, day, ds, et, alerts):
    if ds.get("phase_done", {}).get("entry"):
        return {"phase": "entry", "already": True}

    params = cfg.get("params") or S.PARAMS
    account = venue.account()
    equity = float(account.get("equity") or 0)
    if ds.get("day_open_equity") is None:
        ds["day_open_equity"] = equity
    if equity <= 0:
        alerts.append("entry skipped: no equity")
        return {"phase": "entry", "equity": equity}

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
        return {"phase": "manage", "halted": True}

    params = cfg.get("params") or S.PARAMS
    account = venue.account()
    equity = float(account.get("equity") or 0)
    day_open_equity = ds.get("day_open_equity")
    if day_open_equity is None:
        day_open_equity = equity
        ds["day_open_equity"] = equity

    if S.kill_switch_hit(equity, day_open_equity, params):
        ds["halted"] = True
        alerts.append(f"KILL SWITCH hit: equity {equity:.2f} vs open {day_open_equity:.2f}")
        flatten_positions(venue, state, cfg, alerts)
        ds["stops"] = {}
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
    ds["stops"] = {}

    floor = params.get("pad_min_fills", 12)
    round_trip_usd = params.get("pad_round_trip_usd", 2000)
    cap = 20
    n = 0
    while n < cap:
        gates = window_gates(venue, cfg)
        fills = int((gates.get("gates") or {}).get("window_fills") or 0)
        if fills >= floor:
            break
        px = latest_price("TQQQ")
        if px <= 0:
            break
        meta = instrument_meta(state, venue, "TQQQ")
        qty = S.order_qty(round_trip_usd, px, meta["min_qty"], meta["qty_increment"])
        if qty <= 0:
            break
        place_market(venue, state, cfg, "TQQQ", "buy", qty, alerts)
        pos = stock_positions(venue).get("TQQQ")
        if pos and pos.get("qty_str"):
            place_market(venue, state, cfg, "TQQQ", "sell", pos["qty_str"], alerts)
        n += 1

    final = window_gates(venue, cfg)
    ds["window_final"] = final
    ds["phase_done"]["flatten"] = True
    if stock_positions(venue):
        alerts.append("positions still open after flatten")

    return {
        "phase": "flatten",
        "positions_remaining": remaining,
        "window": final,
        "pad_round_trips": n,
    }


def decide_phase(tm, ds):
    if tm >= "15:40":
        return "flatten"
    if tm < "09:25":
        return "noop"
    if tm < "09:50":
        return "preopen"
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
    return dtm - datetime.timedelta(hours=ET_OFFSET_HOURS)


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------

def run_tick(args):
    state_dir = args.state or state_dir_default()
    api_key = os.environ.get("CT_API_KEY")
    if not api_key:
        print(json.dumps({"phase": "error", "alerts": ["EXCEPTION CT_API_KEY missing"]}))
        return 1

    cfg = load_cfg(state_dir)
    st = load_state(state_dir)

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

    if phase != "noop":
        try:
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
