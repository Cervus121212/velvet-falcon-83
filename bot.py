#!/usr/bin/env python3
"""Live momentum-basket bot for a predicted.gg make.fun race (stdlib only).

Strategy (MPPM gamma=10 aware, small-profit lock):
- Rank a liquid universe by intraday momentum from a public price feed
  (Yahoo 1m chart for stocks, Kraken OHLC for crypto spot).
- Enter an equal-weight basket of the strongest names in the market
  direction (stocks may short the weakest names in a down tape;
  crypto spot is long-only).
- Poll paper equity; flatten the whole basket on take-profit,
  trailing lock, stop-loss, or the hard flatten time.
- After a stop-loss, cool down and re-enter on a fresh signal, up to a
  cumulative loss floor. Once the profit target is locked in cash the
  bot stops for that split: variance after the lock only hurts MPPM.
- Every race order is tagged client_order_id=mf1.<commit8>.<n>.

Runs on the entrant's own machine. Secrets come from the environment
only (CT_API_KEY, RACE_COMMIT8) and are never committed. Parameters
live in strategy.json beside this file.
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
CFG = json.loads((HERE / "strategy.json").read_text())
API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
KEY = os.environ["CT_API_KEY"]
COMMIT8 = os.environ["RACE_COMMIT8"].lower()
SEQ_FILE = HERE / ".order-seq"
LOG = HERE / "bot.log"


def log(msg: str) -> None:
    line = f"[{datetime.now(timezone.utc).isoformat()}] {msg}"
    print(line, flush=True)
    with LOG.open("a") as f:
        f.write(line + "\n")


def http_json(url: str, payload=None, headers=None, timeout=30):
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(
        url,
        data=data,
        method="GET" if payload is None else "POST",
        headers={"Accept": "application/json", "Content-Type": "application/json",
                 "User-Agent": "Mozilla/5.0", **(headers or {})},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def api(path: str, payload=None):
    return http_json(API + path, payload, {"Authorization": f"Bearer {KEY}"})


def next_seq() -> int:
    n = int(SEQ_FILE.read_text()) + 1 if SEQ_FILE.exists() else 1
    SEQ_FILE.write_text(str(n))
    return n


def order(symbol: str, side: str, qty: float | None = None, notional: float | None = None):
    body = {
        "client_order_id": f"mf1.{COMMIT8}.{next_seq()}",
        "symbol": symbol,
        "asset_class": CFG["asset_class"],
        "side": side,
        "type": "market",
        "time_in_force": CFG["time_in_force"],
    }
    if notional is not None:
        body["notional"] = f"{notional:.2f}"
    else:
        body["qty"] = f"{qty:.8f}".rstrip("0").rstrip(".")
    try:
        res = api("/v1/orders", body)
        o = res.get("order", res)
        log(f"ORDER {side} {symbol} qty={body.get('qty')} notional={body.get('notional')} "
            f"id={body['client_order_id']} status={o.get('status')} filled={o.get('filled_qty')} "
            f"avg={o.get('avg_fill_price') or o.get('filled_avg_price')} fees={o.get('fees')}")
        return o
    except Exception as e:  # keep racing; a rejected leg is logged, not fatal
        log(f"ORDER-FAIL {side} {symbol} {body} err={e}")
        return None


def account():
    a = api("/v1/account")
    return float(a["equity"]), float(a.get("fees_total") or 0)


def positions() -> dict[str, float]:
    d = api("/v1/positions")
    out = {}
    for p in d.get("items", []):
        q = float(p.get("qty") or 0)
        if q != 0:
            out[str(p["symbol"])] = q
    return out


def flatten(reason: str) -> None:
    pos = positions()
    log(f"FLATTEN ({reason}) positions={pos}")
    for sym, q in pos.items():
        order(sym, "sell" if q > 0 else "buy", qty=abs(q))
    time.sleep(6)
    eq, fees = account()
    log(f"FLAT equity={eq:.2f} profit={eq - CFG['start_equity']:.2f} fees_total={fees} "
        f"remaining={positions()}")


# ---------- price feeds / momentum ----------
def stock_momentum() -> tuple[int, list[tuple[str, float, float]]]:
    """Return (direction, [(symbol, mom30, last), ...] ranked strongest first)."""
    rows = []
    for sym in CFG["universe"]:
        try:
            d = http_json(
                f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
                "?interval=1m&range=1d", timeout=15)
            res = d["chart"]["result"][0]
            closes = [c for c in res["indicators"]["quote"][0]["close"] if c]
            if len(closes) < 35:
                continue
            mom30 = closes[-1] / closes[-31] - 1
            mom10 = closes[-1] / closes[-11] - 1
            rows.append((sym, mom30 + 0.5 * mom10, closes[-1]))
        except Exception as e:
            log(f"price fail {sym}: {e}")
    bench = [m for s, m, _ in rows if s in ("SPY", "QQQ")]
    direction = 1 if (sum(bench) >= 0 if bench else True) else -1
    rows.sort(key=lambda r: r[1], reverse=(direction > 0))
    return direction, rows


KRAKEN_PAIR = {
    "BTC-USD": "XBTUSD", "ETH-USD": "ETHUSD", "SOL-USD": "SOLUSD",
    "XRP-USD": "XRPUSD", "DOGE-USD": "XDGUSD", "ADA-USD": "ADAUSD",
    "LINK-USD": "LINKUSD", "AVAX-USD": "AVAXUSD", "SUI-USD": "SUIUSD",
    "NEAR-USD": "NEARUSD", "LTC-USD": "LTCUSD", "UNI-USD": "UNIUSD",
    "AAVE-USD": "AAVEUSD", "INJ-USD": "INJUSD", "TAO-USD": "TAOUSD",
    "HYPE-USD": "HYPEUSD", "ZEC-USD": "ZECUSD", "XMR-USD": "XMRUSD",
    "PEPE-USD": "PEPEUSD", "ENA-USD": "ENAUSD", "TRX-USD": "TRXUSD",
    "XLM-USD": "XLMUSD", "VVV-USD": "VVVUSD", "NIGHT-USD": "NIGHTUSD",
    "QNT-USD": "QNTUSD",
}


def crypto_momentum() -> tuple[int, list[tuple[str, float, float]]]:
    rows = []
    for sym in CFG["universe"]:
        pair = KRAKEN_PAIR.get(sym)
        if not pair:
            continue
        try:
            d = http_json(
                f"https://api.kraken.com/0/public/OHLC?pair={pair}&interval=5",
                timeout=15)
            series = next(v for k, v in d["result"].items() if k != "last")
            closes = [float(c[4]) for c in series]
            if len(closes) < 25:
                continue
            mom1h = closes[-1] / closes[-13] - 1
            mom15 = closes[-1] / closes[-4] - 1
            rows.append((sym, mom1h + 0.5 * mom15, closes[-1]))
            time.sleep(0.35)  # Kraken public rate limit courtesy
        except Exception as e:
            log(f"price fail {sym}: {e}")
    rows.sort(key=lambda r: r[1], reverse=True)
    return 1, rows


def pick_basket() -> tuple[int, list[tuple[str, float]]]:
    direction, rows = (stock_momentum() if CFG["asset_class"] == "stock"
                       else crypto_momentum())
    log(f"momentum dir={direction} " +
        " ".join(f"{s}:{m*100:+.2f}%" for s, m, _ in rows[:10]))
    chosen = []
    for sym, mom, last in rows:
        if CFG["asset_class"] == "crypto" and not CFG.get("allow_negative_momentum"):
            if mom <= 0:
                continue
        if CFG["asset_class"] == "stock" and sym in ("SPY", "QQQ"):
            continue  # benchmark only; trade single names for dispersion
        chosen.append((sym, last))
        if len(chosen) >= CFG["basket_size"]:
            break
    return direction, chosen


def enter(direction: int, basket: list[tuple[str, float]]) -> None:
    per = CFG["exposure_usd"] / len(basket)
    side = "buy" if direction > 0 else "sell"
    for sym, last in basket:
        if side == "buy" and CFG["asset_class"] == "stock":
            order(sym, "buy", notional=per)
        else:
            order(sym, side, qty=per / last)
    time.sleep(6)
    eq, fees = account()
    log(f"ENTERED dir={direction} basket={[s for s, _ in basket]} per=${per:.0f} "
        f"equity={eq:.2f} fees_total={fees} positions={positions()}")


def run_split(split: dict) -> float:
    """Trade one split; return final total profit vs start_equity."""
    start_eq, _ = account()
    base_profit = start_eq - CFG["start_equity"]
    target = base_profit + split["target_profit"]
    floor = base_profit - split["max_loss"]
    flatten_at = datetime.fromisoformat(split["flatten_at"].replace("Z", "+00:00"))
    log(f"SPLIT {split['name']} base_profit={base_profit:.2f} target_total={target:.2f} "
        f"floor_total={floor:.2f} flatten_at={split['flatten_at']}")
    attempts = 0
    while True:
        eq, _ = account()
        profit = eq - CFG["start_equity"]
        now = datetime.now(timezone.utc)
        if profit >= target:
            log(f"TARGET LOCKED profit={profit:.2f}")
            return profit
        if profit <= floor:
            log(f"LOSS FLOOR profit={profit:.2f}; stop split")
            return profit
        if now >= flatten_at:
            log(f"TIME STOP profit={profit:.2f}")
            return profit
        if attempts >= split.get("max_attempts", 8):
            log(f"MAX ATTEMPTS profit={profit:.2f}")
            return profit
        if positions():
            flatten("stale positions before entry")
            continue
        direction, basket = pick_basket()
        if len(basket) < 3:
            log("no qualifying basket; wait 180s")
            time.sleep(180)
            continue
        attempts += 1
        enter(direction, basket)
        peak = profit
        while True:
            time.sleep(CFG.get("poll_sec", 20))
            eq, _ = account()
            profit = eq - CFG["start_equity"]
            peak = max(peak, profit)
            now = datetime.now(timezone.utc)
            log(f"tick profit={profit:.2f} peak={peak:.2f} attempt={attempts}")
            if profit >= target:
                flatten("take-profit")
                return account()[0] - CFG["start_equity"]
            if peak >= base_profit + split["trail_arm"] and \
                    profit <= peak - split["trail_drop"]:
                flatten("trailing lock")
                locked = account()[0] - CFG["start_equity"]
                if locked >= base_profit + split["accept_profit"]:
                    log(f"ACCEPT LOCKED profit={locked:.2f}")
                    return locked
                break
            if profit <= base_profit - split["stop_loss"] * attempts or profit <= floor:
                flatten("stop-loss")
                break
            if now >= flatten_at:
                flatten("flatten time")
                return account()[0] - CFG["start_equity"]
        time.sleep(split.get("cooldown_sec", 120))


def main() -> int:
    log(f"BOT START race={CFG['race']} asset_class={CFG['asset_class']} commit8={COMMIT8}")
    for split in CFG["splits"]:
        wait_until = split.get("starts_at")
        if wait_until:
            t = datetime.fromisoformat(wait_until.replace("Z", "+00:00"))
            while datetime.now(timezone.utc) < t:
                log(f"waiting for split {split['name']} until {wait_until}")
                time.sleep(min(600, max(5, (t - datetime.now(timezone.utc)).total_seconds())))
        profit = run_split(split)
        if positions():
            flatten("end of split")
            profit = account()[0] - CFG["start_equity"]
        log(f"SPLIT DONE {split['name']} total_profit={profit:.2f}")
        if profit < CFG.get("continue_if_profit_above", -1e9):
            log("profit below continue threshold; stop bot")
            break
    log("BOT DONE")
    return 0


if __name__ == "__main__":
    sys.exit(main())
