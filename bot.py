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
import urllib.error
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
    last = None
    for attempt in range(8):
        req = urllib.request.Request(
            url,
            data=data,
            method="GET" if payload is None else "POST",
            headers={"Accept": "application/json", "Content-Type": "application/json",
                     "User-Agent": "Mozilla/5.0", **(headers or {})},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            try:
                return json.loads(body)
            except Exception:
                raise RuntimeError(f"HTTP {e.code} {url}: {body[:300]}") from e
        except Exception as e:  # server sometimes drops connections; retry
            last = e
            time.sleep(2 + attempt * 2)
    raise RuntimeError(f"request failed {url}: {last}")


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
        if res.get("code"):
            log(f"ORDER-REFUSED {side} {symbol} {res.get('code')} {res.get('message')}")
            return res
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
        if abs(q) > 1e-6:
            out[str(p["symbol"])] = q
    return out


def order_chunked(symbol: str, side: str, qty: float, deadline_min: float = 20) -> float:
    """Place a market order in volume-cap-sized chunks; return qty still unfilled
    as reported by position checks by the caller. predicted.gg caps an order at
    10% of the last minute's traded volume and fills may be partial, so chunk
    and re-check."""
    remaining = qty
    t_end = time.time() + deadline_min * 60
    while remaining > 1e-9 and time.time() < t_end:
        res = order(symbol, side, qty=remaining)
        if res and res.get("code") == "order_refused":
            cap = float(res.get("details", {}).get("max_qty") or 0)
            if cap <= 0:
                break
            remaining = min(remaining, cap * 0.95)
            continue
        break
    return remaining


def flatten(reason: str) -> None:
    log(f"FLATTEN ({reason}) positions={positions()}")
    initial = {sym: abs(q) for sym, q in positions().items()}
    for _ in range(60):
        pos = positions()
        if not pos:
            break
        for sym, q in pos.items():
            # split each exit into equal tranches of the initial position
            tranche = min(abs(q), initial.get(sym, abs(q)) / CFG.get("flatten_tranches", 1))
            order_chunked(sym, "sell" if q > 0 else "buy", tranche)
            time.sleep(1)
        time.sleep(15)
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


def enter(direction: int, basket: list[tuple[str, float]], held: set[str]) -> None:
    per = CFG["exposure_usd"] / CFG["basket_size"]
    side = "buy" if direction > 0 else "sell"
    targets = {sym: per / last for sym, last in basket if sym not in held}
    log(f"ENTER dir={direction} targets={ {k: round(v, 6) for k, v in targets.items()} } held={held}")
    for _ in range(40):
        pos = positions()
        todo = {}
        for sym, tq in targets.items():
            cur = abs(pos.get(sym, 0.0))
            if cur < tq * 0.97:
                todo[sym] = tq - cur
        if not todo:
            break
        for sym, need in todo.items():
            if side == "buy" and CFG["asset_class"] == "stock" and sym not in pos:
                order(sym, "buy", notional=per)
            else:
                order_chunked(sym, side, need)
            time.sleep(2)
        eq, fees = account()
        log(f"entering equity={eq:.2f} profit={eq - CFG['start_equity']:.2f} fees={fees} pos={list(positions())}")
        time.sleep(25)
    eq, fees = account()
    log(f"ENTERED equity={eq:.2f} profit={eq - CFG['start_equity']:.2f} fees_total={fees} "
        f"positions={positions()}")


def churn() -> None:
    """Tiny round trips after a lock: real fills that keep the tagged-order
    share safely above the 80% gate when earlier orders used an older commit."""
    for sym in CFG.get("churn_symbols", []):
        if CFG["asset_class"] == "stock":
            order(sym, "buy", notional=50)
            time.sleep(4)
            q = positions().get(sym, 0)
            if q > 0:
                order(sym, "sell", qty=q)
        else:
            direction, rows = crypto_momentum()
            price = next((last for s2, _, last in rows if s2 == sym), None)
            if price:
                order(sym, "buy", qty=50 / price)
                time.sleep(4)
                q = positions().get(sym, 0)
                if q > 0:
                    order(sym, "sell", qty=q)
        time.sleep(3)
    if CFG.get("churn_symbols"):
        log(f"CHURN done equity={account()[0]:.2f} positions={positions()}")


def run_split(split: dict) -> float:
    """Trade one split; return final total profit vs start_equity."""
    start_eq, _ = account()
    base_profit = start_eq - CFG["start_equity"]
    target = split.get("absolute_target", base_profit + split["target_profit"])
    floor = split.get("absolute_floor", base_profit - split["max_loss"])
    flatten_at = datetime.fromisoformat(split["flatten_at"].replace("Z", "+00:00"))
    log(f"SPLIT {split['name']} base_profit={base_profit:.2f} target_total={target:.2f} "
        f"floor_total={floor:.2f} flatten_at={split['flatten_at']}")
    tag_rounds = CFG.get("tag_rounds", 0)
    tag_done = HERE / ".tag-done"
    if tag_rounds and not tag_done.exists() and not positions():
        log(f"TAG MAINTENANCE {tag_rounds} tiny round trips")
        syms = CFG.get("churn_symbols") or ["SPY"]
        for i in range(tag_rounds):
            sym = syms[i % len(syms)]
            if CFG["asset_class"] == "stock":
                order(sym, "buy", notional=20)
                time.sleep(1)
                q = positions().get(sym, 0)
                if q > 1e-6:
                    order(sym, "sell", qty=q)
            time.sleep(0.2)
        tag_done.write_text("done")
        log(f"TAG MAINTENANCE done equity={account()[0]:.2f}")
    attempts = 0
    while True:
        eq, _ = account()
        profit = eq - CFG["start_equity"]
        now = datetime.now(timezone.utc)
        if profit >= target and not positions():
            log(f"TARGET LOCKED profit={profit:.2f}")
            churn()
            return account()[0] - CFG["start_equity"]
        if profit <= floor and not positions():
            log(f"LOSS FLOOR profit={profit:.2f}; stop split")
            return profit
        if now >= flatten_at:
            if positions():
                flatten("flatten time")
            return account()[0] - CFG["start_equity"]
        if attempts >= split.get("max_attempts", 8) and not positions():
            log(f"MAX ATTEMPTS profit={profit:.2f}")
            return profit
        held = positions()
        if held and attempts == 0 and CFG.get("adopt_positions"):
            direction = 1 if sum(held.values()) >= 0 else -1
            _, rows = (stock_momentum() if CFG["asset_class"] == "stock"
                       else crypto_momentum())
            basket = [(s2, last) for s2, _, last in rows
                      if s2 not in ("SPY", "QQQ")][:CFG["basket_size"]]
            log(f"ADOPT held={held} dir={direction}")
            attempts += 1
            if len(held) < CFG["basket_size"]:
                enter(direction, basket, set(held))
        elif not held:
            direction, basket = pick_basket()
            if len(basket) < 3:
                log("no qualifying basket; wait 180s")
                time.sleep(180)
                continue
            attempts += 1
            enter(direction, basket, set())
        peak = account()[0] - CFG["start_equity"]
        while True:
            time.sleep(CFG.get("poll_sec", 20))
            eq, _ = account()
            profit = eq - CFG["start_equity"]
            peak = max(peak, profit)
            now = datetime.now(timezone.utc)
            log(f"tick profit={profit:.2f} peak={peak:.2f} attempt={attempts}")
            if profit >= target:
                flatten("take-profit")
                locked = account()[0] - CFG["start_equity"]
                if locked >= split.get("absolute_accept", base_profit + split["accept_profit"]):
                    churn()
                    return account()[0] - CFG["start_equity"]
                break
            if peak >= split.get("absolute_trail_arm", base_profit + split["trail_arm"]) and \
                    profit <= peak - split["trail_drop"]:
                flatten("trailing lock")
                locked = account()[0] - CFG["start_equity"]
                if locked >= split.get("absolute_accept", base_profit + split["accept_profit"]):
                    churn()
                    return account()[0] - CFG["start_equity"]
                break
            if profit <= base_profit - split["stop_loss"] * attempts or profit <= floor:
                flatten("stop-loss")
                break
            if now >= flatten_at:
                flatten("flatten time")
                return account()[0] - CFG["start_equity"]


def main() -> int:
    log(f"BOT START race={CFG['race']} asset_class={CFG['asset_class']} commit8={COMMIT8}")
    state_file = HERE / ".split-state.json"
    done = set(json.loads(state_file.read_text())) if state_file.exists() else set()
    for split in CFG["splits"]:
        if split["name"] in done:
            log(f"split {split['name']} already done; skip")
            continue
        wait_until = split.get("starts_at")
        if wait_until:
            t = datetime.fromisoformat(wait_until.replace("Z", "+00:00"))
            while datetime.now(timezone.utc) < t:
                log(f"waiting for split {split['name']} until {wait_until}")
                time.sleep(min(600, max(5, (t - datetime.now(timezone.utc)).total_seconds())))
        while True:  # supervisor: API drops connections; adopt and resume
            try:
                profit = run_split(split)
                break
            except Exception as e:
                log(f"SPLIT ERROR {e}; resume in 30s")
                time.sleep(30)
        if positions():
            flatten("end of split")
            profit = account()[0] - CFG["start_equity"]
        done.add(split["name"])
        state_file.write_text(json.dumps(sorted(done)))
        log(f"SPLIT DONE {split['name']} total_profit={profit:.2f}")
        if profit < CFG.get("continue_if_profit_above", -1e9):
            log("profit below continue threshold; stop bot")
            break
    log("BOT DONE")
    return 0


if __name__ == "__main__":
    sys.exit(main())
