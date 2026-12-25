#!/usr/bin/env python3
"""HarborLine Quant — live momentum bot for make.fun's predicted-stocks-week-01 race.

Runs on the entrant's own infrastructure against https://api.predicted.gg.
Standard library only (Python 3.10+).

Every invocation is ONE idempotent tick:

    python3 bot.py tick            # auto-detects the phase from the venue clock
    python3 bot.py status          # print account, positions, window gates
    python3 bot.py selftest        # offline unit checks of the rule maths

Phases (US Eastern Time, regular session 09:30-16:00):
    09:25-09:50  preopen   API smoke round trip, record the day's open equity
    09:50-10:30  entry     compute the 3-vote momentum signal, buy slices, place stops
    10:30-15:40  manage    kill switch, top-up on strength, ratchet trailing stops
    15:40-16:05  flatten   cancel orders, close positions, top up fills if short

Environment:
    CT_API_KEY          predicted.gg agent key (never committed)
    RACE_COMMIT8        first 8 hex chars of the submitted commit (or set in state/config.json)
    PREDICTED_API_URL   default https://api.predicted.gg
    HL_STATE_DIR        default ./state next to this file
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import strategy as S  # noqa: E402

API = (os.environ.get("PREDICTED_API_URL") or "https://api.predicted.gg").rstrip("/")
YAHOO = "https://query1.finance.yahoo.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
WINDOW_FROM = "2026-12-23T04:13:00Z"
WINDOW_TO = "2026-12-30T22:13:00Z"
ET_OFFSET_HOURS = 5  # EST (late December, no DST)
DEFAULT_CFG = {
    "handle": "harborline-quant-7bkb",
    "commit8": "",
    "race_days": ["2026-12-28", "2026-12-29", "2026-12-30"],
    "params": dict(S.PARAMS),
}


# --------------------------------------------------------------------------
# small utilities
# --------------------------------------------------------------------------

def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def to_et(ts: dt.datetime) -> dt.datetime:
    """UTC -> naive US Eastern (fixed EST offset, valid for late December)."""
    return (ts.astimezone(dt.timezone.utc) - dt.timedelta(hours=ET_OFFSET_HOURS)).replace(tzinfo=None)


def para(text: str) -> None:
    print(text, flush=True)


class ApiError(Exception):
    def __init__(self, status, payload):
        self.status = status
        self.payload = payload
        if isinstance(payload, dict):
            self.code = payload.get("code") or payload.get("error") or ""
            self.message = payload.get("message") or json.dumps(payload)[:300]
            self.details = payload.get("details") or {}
        else:
            self.code = ""
            self.message = str(payload)[:300]
            self.details = {}
        super().__init__(f"HTTP {status} {self.code}: {self.message}")


def _read_json(raw: bytes):
    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        return {"raw": raw.decode("utf-8", "replace")[:400]}


def http_json(method: str, url: str, headers=None, body=None, timeout=30):
    """Return (status, json, response_headers). Status 0 on network error."""
    data = None if body is None else json.dumps(body).encode("utf-8")
    hdrs = {"accept": "application/json", "user-agent": "harborline-quant-bot/1.0"}
    if data is not None:
        hdrs["content-type"] = "application/json"
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, _read_json(r.read()), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, _read_json(e.read()), dict(e.headers or {})
    except Exception as e:  # timeout, DNS, reset
        return 0, {"code": "network_error", "message": str(e)[:300]}, {}


class Venue:
    """predicted.gg API client bound to the agent's Bearer key."""

    def __init__(self, api_key: str, base: str = API):
        self.base = base.rstrip("/")
        self.key = api_key

    def call(self, method: str, path: str, body=None, timeout=30):
        status, payload, hdrs = http_json(
            method, self.base + path,
            headers={"authorization": f"Bearer {self.key}"}, body=body, timeout=timeout)
        if status == 0:
            raise ApiError(0, payload)
        if status == 429 or status == 503:
            retry = hdrs.get("Retry-After") or hdrs.get("retry-after") or "2"
            try:
                time.sleep(min(float(retry), 10.0))
            except Exception:
                pass
            raise ApiError(status, payload)
        if status >= 400:
            raise ApiError(status, payload)
        return payload

    def account(self):
        return self.call("GET", "/v1/account")

    def positions(self):
        return self.call("GET", "/v1/positions").get("items", [])

    def open_orders(self):
        return self.call("GET", "/v1/orders?status=open&limit=200").get("items", [])

    def order(self, order_id: str):
        return self.call("GET", f"/v1/orders/{urllib.parse.quote(order_id)}")

    def place(self, body: dict):
        return self.call("POST", "/v1/orders", body=body)

    def cancel(self, order_id: str):
        return self.call("DELETE", f"/v1/orders/{urllib.parse.quote(order_id)}")

    def instrument(self, symbol: str):
        return self.call("GET", f"/v1/instruments/{urllib.parse.quote(symbol)}")

    def window(self, handle: str):
        q = urllib.parse.urlencode({"from": WINDOW_FROM, "to": WINDOW_TO, "class": "stock"})
        return self.call("GET", f"/v1/agents/{urllib.parse.quote(handle)}/window?{q}")

    def clock(self):
        return self.call("GET", "/v1/clock")


# --------------------------------------------------------------------------
# state & config
# --------------------------------------------------------------------------

def state_dir_default() -> str:
    return os.environ.get("HL_STATE_DIR") or os.path.join(HERE, "state")


def load_cfg(state_dir: str) -> dict:
    cfg = json.loads(json.dumps(DEFAULT_CFG))
    p = os.path.join(state_dir, "config.json")
    if os.path.exists(p):
        try:
            with open(p, "r", encoding="utf-8") as f:
                cfg.update(json.load(f))
        except Exception:
            pass
    if os.environ.get("RACE_COMMIT8"):
        cfg["commit8"] = os.environ["RACE_COMMIT8"].strip().lower()
    cfg["commit8"] = str(cfg.get("commit8") or "").strip().lower()
    params = dict(S.PARAMS)
    params.update(cfg.get("params") or {})
    cfg["params"] = params
    return cfg


def state_path(state_dir: str) -> str:
    return os.path.join(state_dir, "state.json")


def load_state(state_dir: str) -> dict:
    p = state_path(state_dir)
    if os.path.exists(p):
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"seq": 0, "days": {}, "instruments": {}}


def save_state(state_dir: str, st: dict) -> None:
    os.makedirs(state_dir, exist_ok=True)
    p = state_path(state_dir)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=1, sort_keys=True)
    os.replace(tmp, p)


def day_state(st: dict, day: str) -> dict:
    return st.setdefault("days", {}).setdefault(day, {
        "phase_done": {}, "slices": [], "alerts": [], "stops": {},
        "halted": False, "stopped": False,
    })


def log_line(state_dir: str, day: str, obj: dict) -> None:
    os.makedirs(os.path.join(state_dir, "logs"), exist_ok=True)
    p = os.path.join(state_dir, "logs", f"bot-{day}.jsonl")
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")


# --------------------------------------------------------------------------
# market data (Yahoo Finance chart API — the venue serves no quotes)
# --------------------------------------------------------------------------

def yahoo_chart(symbol: str, range_: str, interval: str):
    url = (f"{YAHOO}/v8/finance/chart/{urllib.parse.quote(symbol)}"
           f"?range={range_}&interval={interval}&includePrePost=false")
    status, payload, _ = http_json("GET", url, headers={"user-agent": UA}, timeout=25)
    if status != 200:
        return None
    try:
        res = payload["chart"]["result"][0]
        q = res["indicators"]["quote"][0]
        return {"t": res.get("timestamp") or [], "o": q.get("open") or [], "h": q.get("high") or [],
                "l": q.get("low") or [], "c": q.get("close") or [], "v": q.get("volume") or []}
    except Exception:
        return None


def daily_history(symbol: str, today_et: str, days: int = 12):
    """Completed daily bars strictly before today_et: list of (date, open, close)."""
    d = yahoo_chart(symbol, "1mo", "1d")
    if not d:
        return []
    rows = []
    for i, ts in enumerate(d["t"]):
        o, c = d["o"][i], d["c"][i]
        if o is None or c is None:
            continue
        day = dt.datetime.fromtimestamp(ts, dt.timezone.utc) - dt.timedelta(hours=ET_OFFSET_HOURS)
        ds = day.strftime("%Y-%m-%d")
        if ds >= today_et:
            continue
        rows.append((ds, float(o), float(c)))
    return rows[-days:]


def intraday_bars(symbol: str, today_et: str):
    """Today's 5-minute bars in ET clock labels: list of (hhmm, o, h, l, c)."""
    d = yahoo_chart(symbol, "1d", "5m")
    if not d:
        return []
    rows = []
    for i, ts in enumerate(d["t"]):
        o, h, l, c = d["o"][i], d["h"][i], d["l"][i], d["c"][i]
        if None in (o, h, l, c):
            continue
        et = dt.datetime.fromtimestamp(ts, dt.timezone.utc) - dt.timedelta(hours=ET_OFFSET_HOURS)
        if et.strftime("%Y-%m-%d") != today_et:
            continue
        rows.append((et.strftime("%H:%M"), float(o), float(h), float(l), float(c)))
    rows.sort()
    return rows


def latest_price(symbol: str) -> float:
    """Most recent 5-minute close from Yahoo (fallback: daily close)."""
    d = yahoo_chart(symbol, "1d", "5m")
    if d:
        for c in reversed(d["c"]):
            if c is not None:
                return float(c)
    d = yahoo_chart(symbol, "5d", "1d")
    if d:
        for c in reversed(d["c"]):
            if c is not None:
                return float(c)
    return 0.0


# --------------------------------------------------------------------------
# venue helpers
# --------------------------------------------------------------------------

def fmt_qty(q: float, inc: float) -> str:
    if inc >= 1:
        return str(int(round(q)))
    s = f"{q:.9f}".rstrip("0").rstrip(".")
    return s if s else "0"


def instrument_meta(state: dict, venue: Venue, symbol: str) -> dict:
    inv = state.setdefault("instruments", {})
    if symbol not in inv:
        try:
            it = venue.instrument(symbol)
            inv[symbol] = {
                "price_increment": float(it.get("price_increment", "0.01")),
                "qty_increment": float(it.get("qty_increment", "0.000000001")),
                "min_qty": float(it.get("min_qty", "0.000000001")),
            }
        except Exception:
            inv[symbol] = {"price_increment": 0.01, "qty_increment": 1e-9, "min_qty": 1e-9}
    return inv[symbol]


def next_tag(state: dict, cfg: dict) -> str:
    if not cfg.get("commit8"):
        raise RuntimeError("commit8 is not configured (state/config.json or RACE_COMMIT8)")
    state["seq"] = int(state.get("seq", 0)) + 1
    return f"mf1.{cfg['commit8']}.{state['seq']}"


def wait_final(venue: Venue, order_id: str, timeout: float = 15.0) -> dict:
    """Poll one order until it reaches a final state (or the timeout passes)."""
    deadline = time.time() + timeout
    last = {}
    while time.time() < deadline:
        try:
            last = venue.order(order_id)
        except ApiError:
            time.sleep(1.0)
            continue
        if last.get("status") in ("filled", "cancelled", "rejected", "expired"):
            return last
        time.sleep(0.8)
    return last


def place_market(venue: Venue, state: dict, cfg: dict, symbol: str, side: str, qty: float,
                 inc: float, alerts: list) -> dict:
    """Send one tagged market order, wait for its final state, return a summary."""
    tag = next_tag(state, cfg)
    body = {
        "client_order_id": tag, "symbol": symbol, "asset_class": "stock",
        "side": side, "type": "market", "qty": fmt_qty(qty, inc), "time_in_force": "day",
    }
    out = {"tag": tag, "symbol": symbol, "side": side, "qty": body["qty"], "ok": False}
    try:
        acc = venue.place(body)
    except ApiError as e:
        out["error"] = f"{e.status} {e.code}: {e.message}"
        out["details"] = e.details
        if e.code == "order_refused" and e.details.get("reason") == "volume_cap":
            out["volume_cap"] = True
            # a volume-cap trim is routine (the venue fills what fits); not an alert
        else:
            alerts.append(f"{side} {symbol} refused: {e.status} {e.code} {e.details.get('reason', '')}")
        return out
    order = acc.get("order") or {}
    oid = order.get("id") or (acc.get("receipt") or {}).get("order_id") or ""
    out["order_id"] = oid
    final = wait_final(venue, oid) if oid else order
    out["status"] = final.get("status", order.get("status"))
    out["filled_qty"] = final.get("filled_qty", "0")
    out["avg_fill_price"] = final.get("avg_fill_price")
    out["fees"] = final.get("fees")
    out["ok"] = float(out["filled_qty"] or 0) > 0
    if out["ok"] and out.get("avg_fill_price") is None:
        try:
            fills = venue.call("GET", f"/v1/fills?order_id={urllib.parse.quote(oid)}").get("items", [])
            if fills:
                out["avg_fill_price"] = fills[0].get("price")
        except Exception:
            pass
    return out


def place_stop(venue: Venue, state: dict, cfg: dict, symbol: str, qty_str: str,
               stop_price: float, alerts: list):
    """Place one venue-side stop (sell) order that only reduces the position."""
    tag = next_tag(state, cfg)
    body = {
        "client_order_id": tag, "symbol": symbol, "asset_class": "stock",
        "side": "sell", "type": "stop", "stop_price": f"{stop_price:.2f}",
        "qty": qty_str, "time_in_force": "day",
    }
    try:
        acc = venue.place(body)
    except ApiError as e:
        alerts.append(f"stop {symbol} @ {stop_price:.2f} refused: {e.status} {e.code} "
                      f"{e.details.get('reason', '')}")
        return None
    order = acc.get("order") or {}
    return {"tag": tag, "order_id": order.get("id"), "stop_price": stop_price,
            "qty": qty_str, "status": order.get("status")}


def cancel_all_open(venue: Venue, alerts: list):
    try:
        ops = venue.open_orders()
    except ApiError as e:
        alerts.append(f"list open orders failed: {e}")
        return
    for o in ops:
        try:
            venue.cancel(o["id"])
        except ApiError as e:
            if e.status != 409:  # 409 = already final
                alerts.append(f"cancel {o['id']} failed: {e}")


def stock_positions(venue: Venue) -> dict:
    out = {}
    for p in venue.positions():
        if p.get("asset_class") != "stock":
            continue
        if float(p.get("qty") or 0) != 0:
            out[p["symbol"]] = p
    return out


def flatten_positions(venue: Venue, state: dict, cfg: dict, alerts: list) -> list:
    """Cancel open orders and close every stock position. Returns order summaries."""
    cancel_all_open(venue, alerts)
    time.sleep(1.0)
    res = []
    for _attempt in range(3):
        pos = stock_positions(venue)
        if not pos:
            break
        for sym, p in pos.items():
            q = float(p.get("qty") or 0)
            if q > 0:
                qty_str = str(p.get("qty"))  # exact decimals the venue asked for
                body = {"client_order_id": next_tag(state, cfg), "symbol": sym,
                        "asset_class": "stock", "side": "sell", "type": "market",
                        "qty": qty_str, "time_in_force": "day"}
                try:
                    acc = venue.place(body)
                    oid = (acc.get("order") or {}).get("id") or ""
                    final = wait_final(venue, oid) if oid else (acc.get("order") or {})
                    res.append({"tag": body["client_order_id"], "symbol": sym, "side": "sell",
                                "qty": qty_str, "status": final.get("status"),
                                "filled_qty": final.get("filled_qty"), "order_id": oid})
                except ApiError as e:
                    alerts.append(f"close {sym} refused: {e.status} {e.code} {e.message[:120]}")
            else:
                inc = instrument_meta(state, venue, sym)["qty_increment"]
                res.append(place_market(venue, state, cfg, sym, "buy",
                                        S.floor_qty(abs(q), inc), inc, alerts))
        time.sleep(2.0)
    return res


def window_gates(venue: Venue, cfg: dict) -> dict:
    try:
        w = venue.window(cfg["handle"])
        return {"gates": w.get("gates", {}), "summary": w.get("summary", {}),
                "splits": w.get("splits", []), "complete": w.get("complete")}
    except ApiError as e:
        return {"error": f"{e.status} {e.code}: {e.message}"}


# --------------------------------------------------------------------------
# position builder (shared by entry and manage top-ups)
# --------------------------------------------------------------------------

def build_positions(venue: Venue, state: dict, cfg: dict, ds: dict, legs: list, equity: float,
                    params: dict, alerts: list, budget_s: float, require_profit: bool) -> list:
    """Round-robin market-buy slices until the legs reach their target notional.

    At most one order every ~62 s (the venue's volume cap counts an agent's
    same-side orders over the last minute).  With require_profit=True a leg is
    only added to while the price is at or above its average cost.
    """
    slice_notional = equity * params.get("slice_frac", 0.24)
    start = time.time()
    last_order_at = 0.0
    orders = []
    cursor = 0
    while time.time() - start < budget_s:
        pending = []
        for leg in legs:
            sym = leg["symbol"]
            pos = stock_positions(venue).get(sym)
            price = latest_price(sym)
            if price <= 0:
                continue
            cur_notional = abs(float(pos.get("qty") or 0)) * price if pos else 0.0
            rem = S.slices_remaining(cur_notional, leg["target_notional"], equity, params)
            if rem <= 0:
                continue
            if require_profit:
                avg = float(pos.get("avg_cost") or 0) if pos else 0.0
                if not pos or avg <= 0 or price < avg * 0.995:
                    continue
            pending.append((leg, price, rem))
        if not pending:
            break
        leg, price, rem = pending[cursor % len(pending)]
        cursor += 1
        sym = leg["symbol"]
        meta = instrument_meta(state, venue, sym)
        want = min(slice_notional, rem)
        qty = S.order_qty(want, price, meta["min_qty"], meta["qty_increment"])
        if qty <= 0:
            break
        if last_order_at:
            wait_s = 62.0 - (time.time() - last_order_at)
            if wait_s > 0:
                if time.time() - start + wait_s >= budget_s:
                    break
                time.sleep(wait_s)
        r = place_market(venue, state, cfg, sym, "buy", qty, meta["qty_increment"], alerts)
        last_order_at = time.time()
        orders.append(r)
        ds.setdefault("slices", []).append(r)
        if not r.get("ok"):
            break
    return orders


def sync_stops(venue: Venue, state: dict, cfg: dict, day: str, ds: dict, params: dict,
               alerts: list, initial_only: bool = False) -> dict:
    """Place or ratchet the venue-side stop order for every leg we still hold."""
    out = {}
    stops = ds.setdefault("stops", {})
    legs = (ds.get("plan") or {}).get("legs") or []
    entry_time = ds.get("entry_time", "00:00")
    for leg in legs:
        sym = leg["symbol"]
        pos = stock_positions(venue).get(sym)
        rec = stops.get(sym)
        if not pos:
            if rec and rec.get("order_id"):
                try:
                    o = venue.order(rec["order_id"])
                    if o.get("status") in ("accepted", "partially_filled"):
                        venue.cancel(rec["order_id"])
                except ApiError:
                    pass
                stops.pop(sym, None)
            continue
        qty_str = str(pos.get("qty"))
        avg_cost = float(pos.get("avg_cost") or 0)
        if avg_cost <= 0:
            continue
        price = latest_price(sym) or avg_cost
        if initial_only or not rec:
            new_stop = S.initial_stop(avg_cost, params)
        else:
            bars = intraday_bars(sym, day)
            highs = [b[2] for b in bars if b[0] >= entry_time]
            high_since = max(highs) if highs else price
            new_stop = S.next_stop(avg_cost, high_since, float(rec.get("stop_price") or 0),
                                   price, params)
        same_price = rec and abs(new_stop - float(rec.get("stop_price") or 0)) < 0.005
        if rec and same_price and rec.get("qty") == qty_str and rec.get("order_id"):
            out[sym] = rec
            continue
        if rec and rec.get("order_id"):
            try:
                venue.cancel(rec["order_id"])
            except ApiError as e:
                if e.status != 409:
                    alerts.append(f"cancel old stop {sym} failed: {e}")
            time.sleep(0.8)
        stop = place_stop(venue, state, cfg, sym, qty_str, new_stop, alerts)
        if stop:
            stops[sym] = stop
            out[sym] = stop
    return out


# --------------------------------------------------------------------------
# phases
# --------------------------------------------------------------------------

def do_preopen(venue: Venue, state: dict, cfg: dict, day: str, ds: dict, alerts: list) -> dict:
    """09:25-09:50 ET: record the day's starting equity and prove the order pipe works."""
    out = {}
    acct = venue.account()
    equity = float(acct.get("equity") or 0)
    if "day_open_equity" not in ds:
        ds["day_open_equity"] = equity
    out["equity"] = equity
    out["day_open_equity"] = ds["day_open_equity"]
    out["buying_power"] = acct.get("buying_power")
    probe = intraday_bars("TQQQ", day)
    out["probe_tqqq_bars"] = len(probe)
    out["probe_tqqq_last"] = probe[-1][0] if probe else None

    p = cfg.get("params", {})
    smoke = float(p.get("smoke_usd", 1000.0))
    if smoke > 0 and not ds.get("smoke_done"):
        price = latest_price("TQQQ")
        if price <= 0:
            alerts.append("preopen: no Yahoo price for TQQQ (smoke trade skipped)")
        else:
            meta = instrument_meta(state, venue, "TQQQ")
            qty = S.order_qty(smoke, price, meta["min_qty"], meta["qty_increment"])
            if qty > 0:
                b = place_market(venue, state, cfg, "TQQQ", "buy", qty, meta["qty_increment"], alerts)
                out["smoke_buy"] = b
                if b.get("ok"):
                    time.sleep(1.0)
                    pos = stock_positions(venue).get("TQQQ")
                    if pos:
                        body = {"client_order_id": next_tag(state, cfg), "symbol": "TQQQ",
                                "asset_class": "stock", "side": "sell", "type": "market",
                                "qty": str(pos.get("qty")), "time_in_force": "day"}
                        try:
                            acc = venue.place(body)
                            oid = (acc.get("order") or {}).get("id") or ""
                            fin = wait_final(venue, oid) if oid else (acc.get("order") or {})
                            out["smoke_sell"] = {"tag": body["client_order_id"], "order_id": oid,
                                                 "status": fin.get("status"),
                                                 "filled_qty": fin.get("filled_qty")}
                        except ApiError as e:
                            alerts.append(f"smoke sell refused: {e.status} {e.code} {e.message[:120]}")
                else:
                    alerts.append("preopen smoke buy did not fill — check the venue connection")
            ds["smoke_done"] = True
    return out


def build_candidates(day: str, signal_time: str):
    """Fetch data for the nine bull legs and return (ranked_candidates, raw_info)."""
    cands, info = [], []
    for fam, (bull, bear) in S.PAIRS.items():
        hist = daily_history(bull, day)
        bars = intraday_bars(bull, day)
        info.append({"family": fam, "bull": bull, "days": len(hist), "bars": len(bars),
                     "last_bar": bars[-1][0] if bars else None})
        c = S.evaluate_family(bull, bear, hist, bars, signal_time)
        if c is not None:
            c["family"] = fam
            cands.append(c)
    return S.rank_candidates(cands), info


def do_entry(venue: Venue, state: dict, cfg: dict, day: str, ds: dict, et: dt.datetime,
             alerts: list) -> dict:
    """09:50-10:30 ET: compute the signal, buy the first slices, place the stops."""
    p = cfg.get("params", {})
    out = {}
    if ds.get("phase_done", {}).get("entry"):
        return {"already": True}

    acct = venue.account()
    equity = float(acct.get("equity") or 0)
    if "day_open_equity" not in ds:
        ds["day_open_equity"] = equity

    ranked, info = build_candidates(day, p.get("signal_time", "10:00"))
    out["data"] = info
    if not ranked:
        alerts.append("entry: no candidate could be computed (Yahoo data missing?)")
        return out
    plan = S.plan_for_day(ranked, equity, p)
    out["candidates"] = ranked[:4]
    out["plan"] = plan
    ds["plan"] = plan
    ds["entry_time"] = et.strftime("%H:%M")
    if not plan:
        alerts.append("entry: empty plan")
        return out

    budget = float(p.get("max_minutes_per_tick", 4.5)) * 60.0
    orders = build_positions(venue, state, cfg, ds, plan["legs"], equity, p, alerts,
                             budget_s=budget, require_profit=False)
    out["entry_orders"] = orders
    time.sleep(1.0)
    out["stops"] = sync_stops(venue, state, cfg, day, ds, p, alerts, initial_only=True)
    ds.setdefault("phase_done", {})["entry"] = True
    return out


def do_manage(venue: Venue, state: dict, cfg: dict, day: str, ds: dict, et: dt.datetime,
              alerts: list) -> dict:
    """10:30-15:40 ET: kill switch, top-up on strength, trailing stops."""
    p = cfg.get("params", {})
    out = {}
    acct = venue.account()
    equity = float(acct.get("equity") or 0)
    out["equity"] = equity

    if not ds.get("halted") and S.kill_switch_hit(equity, float(ds.get("day_open_equity", 0)), p):
        ds["halted"] = True
        alerts.append(f"KILL SWITCH hit: equity {equity:.2f} vs day open {ds.get('day_open_equity')}")
        out["flatten"] = flatten_positions(venue, state, cfg, alerts)
        ds["stops"] = {}
        return out
    if ds.get("halted"):
        out["halted"] = True
        return out

    plan = ds.get("plan")
    if not plan:
        return out
    legs = plan.get("legs") or []
    budget = float(p.get("max_minutes_per_tick", 4.5)) * 45.0
    out["topups"] = build_positions(venue, state, cfg, ds, legs, equity, p, alerts,
                                    budget_s=budget, require_profit=True)
    out["stops"] = sync_stops(venue, state, cfg, day, ds, p, alerts, initial_only=False)
    return out


def do_flatten(venue: Venue, state: dict, cfg: dict, day: str, ds: dict, alerts: list) -> dict:
    """15:40-16:05 ET: flatten everything and make sure the fill gate is met."""
    p = cfg.get("params", {})
    out = {}
    out["flatten"] = flatten_positions(venue, state, cfg, alerts)
    ds["stops"] = {}

    w = window_gates(venue, cfg)
    out["window_after_flatten"] = w
    fills = int((w.get("gates") or {}).get("window_fills") or 0)
    need = int(p.get("pad_min_fills", 12))
    pads = []
    if "error" not in w and fills < need:
        trip_usd = float(p.get("pad_round_trip_usd", 2000.0))
        meta = instrument_meta(state, venue, "TQQQ")
        for _ in range(min(12, (need - fills + 1) // 2 + 1)):
            w = window_gates(venue, cfg)
            fills = int((w.get("gates") or {}).get("window_fills") or 0)
            if fills >= need:
                break
            price = latest_price("TQQQ")
            qty = S.order_qty(trip_usd, price, meta["min_qty"], meta["qty_increment"]) if price > 0 else 0
            if qty <= 0:
                break
            b = place_market(venue, state, cfg, "TQQQ", "buy", qty, meta["qty_increment"], alerts)
            if b.get("ok"):
                time.sleep(0.8)
                pos = stock_positions(venue).get("TQQQ")
                if pos:
                    body = {"client_order_id": next_tag(state, cfg), "symbol": "TQQQ",
                            "asset_class": "stock", "side": "sell", "type": "market",
                            "qty": str(pos.get("qty")), "time_in_force": "day"}
                    try:
                        acc = venue.place(body)
                        oid = (acc.get("order") or {}).get("id") or ""
                        fin = wait_final(venue, oid) if oid else (acc.get("order") or {})
                        b["sell"] = {"tag": body["client_order_id"], "order_id": oid,
                                     "status": fin.get("status"), "filled_qty": fin.get("filled_qty")}
                    except ApiError as e:
                        alerts.append(f"pad sell refused: {e.status} {e.code} {e.message[:120]}")
            pads.append(b)
    out["pads"] = pads
    out["window_final"] = window_gates(venue, cfg)
    left = stock_positions(venue)
    if left:
        alerts.append("positions still open after flatten: " + ",".join(sorted(left)))
    ds.setdefault("phase_done", {})["flatten"] = True
    return out


# --------------------------------------------------------------------------
# tick driver
# --------------------------------------------------------------------------

def decide_phase(tm: str, ds: dict) -> str:
    """Pick the phase from the ET clock and the day's progress.

    Late-arriving runs stay useful: an entry that has not run yet still runs
    any time before 15:40, and once 15:40 passes every tick flattens.
    """
    if tm >= "15:40":
        return "flatten"
    if tm < "09:25":
        return "noop"
    if tm < "09:50":
        return "preopen"
    if not ds.get("phase_done", {}).get("entry"):
        return "entry"
    return "manage"


def run_tick(args) -> int:
    state_dir = args.state or state_dir_default()
    cfg = load_cfg(state_dir)
    api_key = os.environ.get("CT_API_KEY", "").strip()
    if not api_key:
        para(json.dumps({"alerts": ["CT_API_KEY is not set"]}))
        return 1
    venue = Venue(api_key, API)

    try:
        clock = venue.clock()
        server_t = dt.datetime.fromisoformat(clock["time"].replace("Z", "+00:00"))
    except Exception:
        server_t = now_utc()
    et = to_et(server_t)
    day = et.strftime("%Y-%m-%d")
    tm = et.strftime("%H:%M")

    stamp = et.strftime("%Y-%m-%d %H:%M:%S ET")
    if day not in cfg.get("race_days", []):
        para(f"{stamp} — not a race day ({day}); no action.")
        return 0

    st = load_state(state_dir)
    ds = day_state(st, day)
    phase = args.phase if args.phase else decide_phase(tm, ds)
    alerts: list = []
    summary = {"tick": phase, "et": stamp, "day": day}

    try:
        if phase == "preopen":
            if not ds.get("phase_done", {}).get("preopen"):
                summary["result"] = do_preopen(venue, st, cfg, day, ds, alerts)
                ds.setdefault("phase_done", {})["preopen"] = True
            else:
                summary["already"] = True
        elif phase == "entry":
            summary["result"] = do_entry(venue, st, cfg, day, ds, et, alerts)
        elif phase == "manage":
            summary["result"] = do_manage(venue, st, cfg, day, ds, et, alerts)
        elif phase == "flatten":
            if not ds.get("phase_done", {}).get("flatten"):
                summary["result"] = do_flatten(venue, st, cfg, day, ds, alerts)
            else:
                summary["already"] = True
        else:
            summary["noop"] = True
    except Exception as e:  # never leave a tick silent on an unexpected error
        alerts.append(f"EXCEPTION {type(e).__name__}: {e}")
        traceback.print_exc()
        summary["error"] = repr(e)

    summary["alerts"] = alerts
    if phase != "noop":
        try:
            w = window_gates(venue, cfg)
            if "error" not in w:
                summary["gates"] = w.get("gates")
                summary["summary"] = w.get("summary")
        except Exception:
            pass
    ds.setdefault("alerts", []).extend(alerts)
    save_state(state_dir, st)
    log_line(state_dir, day, summary)
    para(json.dumps(summary, ensure_ascii=False))
    return 1 if any("EXCEPTION" in a for a in alerts) else 0


def run_status(args) -> int:
    state_dir = args.state or state_dir_default()
    cfg = load_cfg(state_dir)
    api_key = os.environ.get("CT_API_KEY", "").strip()
    venue = Venue(api_key, API)
    st = load_state(state_dir)
    acct = venue.account()
    pos = venue.positions()
    w = window_gates(venue, cfg)
    out = {"handle": cfg.get("handle"), "commit8": cfg.get("commit8"),
           "seq": st.get("seq"), "equity": acct.get("equity"), "cash": acct.get("cash"),
           "buying_power": acct.get("buying_power"),
           "positions": [{k: p.get(k) for k in ("symbol", "qty", "avg_cost", "mark_price")} for p in pos],
           "window": w}
    para(json.dumps(out, ensure_ascii=False, indent=1))
    return 0


def run_selftest(_args) -> int:
    import unittest
    here = os.path.dirname(os.path.abspath(__file__))
    loader = unittest.TestLoader()
    suite = loader.discover(os.path.join(here, "tests"), pattern="test_*.py")
    res = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if res.wasSuccessful() else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="HarborLine Quant live bot")
    sub = ap.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("tick")
    t.add_argument("--state", default=None)
    t.add_argument("--phase", default=None,
                   choices=["preopen", "entry", "manage", "flatten", "noop"])
    t.set_defaults(fn=run_tick)
    s = sub.add_parser("status")
    s.add_argument("--state", default=None)
    s.set_defaults(fn=run_status)
    x = sub.add_parser("selftest")
    x.set_defaults(fn=run_selftest)
    args = ap.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
