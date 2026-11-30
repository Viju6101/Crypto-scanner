"""
Backtester for the scalper's signal rules (same evaluate() code the live bot uses).

Replays weeks of past 5m candles for the top coins, simulates every signal with the same fees and
slippage tiers, and compares exit/filter variants. Variants are scored on a TRAIN period (first 60%
of the time) and a separate TEST period (last 40%): trust only changes that are positive on BOTH.

Run on GitHub Actions (free, fast connection):  python backtest.py --days 30 --coins 80
Smoke test (tiny, checks data download):         python backtest.py --smoke
Data source: OKX public candles. Results are net R multiples (1R = the distance to the stop).
"""
import os
import sys
import time
import bisect
import argparse

os.environ.setdefault("EXCHANGE", "okx")
import requests
import scalper as S

TF = 5 * 60 * 1000
EXPIRY_CANDLES = int(S.EXPIRY_HOURS * 12)          # 4h = 48 five-minute candles
COOLDOWN_CANDLES = 2


# ---------- data ----------
def fetch_5m(inst_id, days):
    """5m candles from OKX, newest to oldest pages, returned oldest to newest (confirmed candles only)."""
    need = days * 288 + 100
    rows_all, after = [], None
    while len(rows_all) < need:
        params = {"instId": inst_id, "bar": "5m", "limit": "100"}
        if after:
            params["after"] = after
        data = None
        for attempt in range(4):
            try:
                r = requests.get("https://www.okx.com/api/v5/market/history-candles", params=params, timeout=20).json()
                if r.get("code") == "0":
                    data = r["data"]
                    break
                time.sleep(2 + attempt)                # rate limited or temporary error
            except Exception:
                time.sleep(2 + attempt)
        if data is None:
            raise RuntimeError(f"OKX request failed for {inst_id}")
        if not data:
            break
        rows_all += data
        after = data[-1][0]                            # oldest timestamp in this page
        time.sleep(0.12)
    candles = {}
    for x in rows_all:
        if len(x) > 8 and x[8] != "1":
            continue                                   # skip the unfinished candle
        candles[int(x[0])] = [int(x[0]), float(x[1]), float(x[2]), float(x[3]), float(x[4]), float(x[5])]
    return [candles[k] for k in sorted(candles)]


def agg15(c5):
    groups = {}
    for c in c5:
        groups.setdefault(c[0] // 900000, []).append(c)
    out = []
    for k in sorted(groups):
        g = groups[k]
        if len(g) == 3:
            out.append([k * 900000, g[0][1], max(x[2] for x in g), min(x[3] for x in g), g[-1][4], sum(x[5] for x in g)])
    return out


def trend_series(c5):
    """List of (close_time_ms, trend) for every 15m candle, using the same trend rule as the live bot."""
    c15 = agg15(c5)
    res = []
    for j in range(len(c15)):
        trend, gap = S.trend_info(c15[max(0, j - 59): j + 1])
        res.append((c15[j][0] + 900000, trend, gap))
    return c15, res


# ---------- signals ----------
def gen_signals(sym, c5, btc_times, btc_trends):
    c15, tr = trend_series(c5)
    close15 = [t[0] for t in tr]
    rank = S.COIN_RANK.get(S.norm_base(sym.split("/")[0]), 999)
    sigs, j = [], -1
    for i in range(80, len(c5) - 1):
        t_close = c5[i][0] + TF
        while j + 1 < len(tr) and close15[j + 1] <= t_close:
            j += 1
        if j < 0 or not tr[j][1]:
            continue
        entry = c5[i + 1][1]                           # next candle's open = realistic entry
        sig = S.evaluate(sym, tr[j][1], tr[j][2], c5[i - 78: i + 1], entry, c5[i + 1][0])
        if not sig:
            continue
        k = bisect.bisect_right(btc_times, t_close) - 1
        sigs.append({
            "sym": sym, "i": i + 1, "ts": c5[i + 1][0], "side": sig["side"], "setup": sig["setup"],
            "entry": entry, "atr": sig["atr"], "rank": rank, "btc": btc_trends[k] if k >= 0 else None,
        })
    return sigs


# ---------- trade simulation ----------
def side_cost_rank(rank):
    slip = S.SLIP_TOP if rank <= 50 else S.SLIP_MID if rank <= 150 else S.SLIP_SMALL
    return S.FEE_RATE + slip


def simulate(c5, sg, p):
    """Returns (net_R, candles_held, reason) or None if the 4h window runs past the data."""
    entry, sign = sg["entry"], (1 if sg["side"] == "LONG" else -1)
    risk = max(S.SL_ATR * sg["atr"], entry * p["min_stop"])
    sl, tp = entry - sign * risk, entry + sign * p["tp_r"] * risk
    cost_side = side_cost_rank(sg["rank"])
    cost_r = 2 * cost_side * entry / risk
    start = sg["i"]
    if start + EXPIRY_CANDLES > len(c5):
        return None
    moved = False
    for k in range(start, start + EXPIRY_CANDLES):
        _, o, h, l, c, v = c5[k]
        hit_sl = (l <= sl) if sign == 1 else (h >= sl)
        hit_tp = (h >= tp) if sign == 1 else (l <= tp)
        if hit_sl:                                      # stop first if both are touched in one candle
            r = sign * (sl - entry) / risk
            return r - cost_r, k - start + 1, ("be/trail" if moved else "sl")
        if hit_tp:
            return p["tp_r"] - cost_r, k - start + 1, "tp"
        fav = sign * ((h if sign == 1 else l) - entry) / risk
        if p.get("be") and fav >= 1.0 and not moved:
            sl, moved = entry + sign * 2 * cost_side * entry, True
        if p.get("trail") and fav >= 1.0:
            cand = entry + sign * (fav - 1.0) * risk
            sl = max(sl, cand) if sign == 1 else min(sl, cand)
            moved = True
    last = c5[start + EXPIRY_CANDLES - 1][4]
    return sign * (last - entry) / risk - cost_r, EXPIRY_CANDLES, "time"


VARIANTS = [
    ("base",            dict(tp_r=2, min_stop=0.005)),
    ("tp3",             dict(tp_r=3, min_stop=0.005)),
    ("stop1%",          dict(tp_r=2, min_stop=0.010)),
    ("stop1%+tp3",      dict(tp_r=3, min_stop=0.010)),
    ("stop1.5%+tp3",    dict(tp_r=3, min_stop=0.015)),
    ("breakeven@1R",    dict(tp_r=2, min_stop=0.005, be=True)),
    ("trail@1R tp4",    dict(tp_r=4, min_stop=0.005, trail=True)),
    ("btc-filter",      dict(tp_r=2, min_stop=0.005, filt=lambda s: (s["side"] == "LONG") == (s["btc"] == "up") and s["btc"] is not None)),
    ("btc+stop1%+tp3",  dict(tp_r=3, min_stop=0.010, filt=lambda s: (s["side"] == "LONG") == (s["btc"] == "up") and s["btc"] is not None)),
    ("top50 only",      dict(tp_r=2, min_stop=0.005, filt=lambda s: s["rank"] <= 50)),
    ("pullback only",   dict(tp_r=2, min_stop=0.005, filt=lambda s: s["setup"] == "pullback")),
    ("breakout only",   dict(tp_r=2, min_stop=0.005, filt=lambda s: s["setup"] == "breakout")),
    ("longs only",      dict(tp_r=2, min_stop=0.005, filt=lambda s: s["side"] == "LONG")),
    ("shorts only",     dict(tp_r=2, min_stop=0.005, filt=lambda s: s["side"] == "SHORT")),
]


def run_variant(data, signals, p):
    """data: sym -> candles. Returns list of (ts, net_R, reason, hold) with one open trade per coin."""
    out, busy = [], {}
    f = p.get("filt")
    for sg in sorted(signals, key=lambda x: x["ts"]):
        if f and not f(sg):
            continue
        if sg["i"] < busy.get(sg["sym"], 0):
            continue
        res = simulate(data[sg["sym"]], sg, p)
        if res is None:
            continue
        net, held, reason = res
        busy[sg["sym"]] = sg["i"] + held + COOLDOWN_CANDLES
        out.append((sg["ts"], net, reason, held))
    return out


def summarize(rs):
    n = len(rs)
    if not n:
        return dict(n=0, win=0, avg=0, pf=0, tot=0)
    vals = [r[1] for r in rs]
    wins, losses = [v for v in vals if v > 0], [v for v in vals if v <= 0]
    pf = (sum(wins) / abs(sum(losses))) if losses and sum(losses) != 0 else float("inf")
    return dict(n=n, win=len(wins) / n * 100, avg=sum(vals) / n, pf=pf, tot=sum(vals))


def report(data, signals, days):
    ts_all = [sg["ts"] for sg in signals]
    cut = min(ts_all) + 0.6 * (max(ts_all) - min(ts_all))
    lines = [f"Backtest: {len(data)} coins, {days} days, {len(signals)} raw signals (net R after fees + slippage)",
             "variant           n   win%  avgR   PF | TEST n  avgR",
             "-" * 52]
    best = []
    for name, p in VARIANTS:
        rs = run_variant(data, signals, p)
        a, tr, te = summarize(rs), summarize([r for r in rs if r[0] < cut]), summarize([r for r in rs if r[0] >= cut])
        flag = " ✅" if tr["avg"] > 0 and te["avg"] > 0 and te["n"] >= 30 else ""
        lines.append(f"{name:<15}{a['n']:>5} {a['win']:>5.0f} {a['avg']:>+6.2f} {min(a['pf'], 9.99):>5.2f} | {te['n']:>5} {te['avg']:>+6.2f}{flag}")
        if flag:
            best.append(name)
    base = run_variant(data, signals, dict(VARIANTS)["base"])
    if base:
        sample = base[:2000]
        exits = {}
        for r in sample:
            exits[r[2]] = exits.get(r[2], 0) + 1
        mix = ", ".join(f"{k} {v / len(sample) * 100:.0f}%" for k, v in sorted(exits.items()))
        lines.append(f"base exits: {mix} | avg hold {sum(r[3] for r in base) / len(base) * 5:.0f} min")
        lines.append(f"base trades/day: {len(base) / days:.0f}")
    lines.append("✅ = positive on BOTH train and test periods with 30+ test trades.")
    lines.append("Positive avgR needs to beat the cost drag; more variants tried = more chance of luck." )
    lines.append("Best: " + (", ".join(best) if best else "none positive on both periods"))
    return "\n".join(lines)


def load_data(n_coins, days, smoke=False):
    syms = S.top_symbols()[:n_coins]
    if "BTC/USDT:USDT" not in syms:
        syms = ["BTC/USDT:USDT"] + syms
    data = {}
    for k, sym in enumerate(syms, 1):
        inst = S.ex.markets[sym]["id"]
        try:
            c = fetch_5m(inst, days)
        except Exception as e:
            print(f"[{k}/{len(syms)}] {sym}: failed ({e})")
            continue
        expected = days * 288
        cov = len(c) / expected * 100
        print(f"[{k}/{len(syms)}] {sym}: {len(c)} candles ({cov:.0f}% of expected)"
              + (f", {time.strftime('%Y-%m-%d %H:%M', time.gmtime(c[0][0] / 1000))} to {time.strftime('%Y-%m-%d %H:%M', time.gmtime(c[-1][0] / 1000))} UTC" if c else ""), flush=True)
        if cov >= 85:
            data[sym] = c[-(expected + 100):]
    return data


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--coins", type=int, default=80)
    ap.add_argument("--smoke", action="store_true")
    a = ap.parse_args()
    if a.smoke:
        a.days, a.coins = 3, 3
    t0 = time.time()
    data = load_data(a.coins, a.days)
    if "BTC/USDT:USDT" not in data:
        print("No BTC data, cannot continue")
        sys.exit(1)
    bc15, btr = trend_series(data["BTC/USDT:USDT"])
    btc_times, btc_trends = [t[0] for t in btr], [t[1] for t in btr]
    signals = []
    for sym, c5 in data.items():
        signals += gen_signals(sym, c5, btc_times, btc_trends)
    print(f"{len(data)} coins loaded, {len(signals)} signals in {time.time() - t0:.0f}s")
    if len(signals) < 20:
        msg = f"Backtest smoke test OK: {len(data)} coins loaded, {len(signals)} signals (too few for results; run the full test)."
        print(msg)
        S.send_telegram(msg)
        return
    text = report(data, signals, a.days)
    print(text)
    open("backtest_results.txt", "w").write(text)
    S.send_telegram("<pre>" + text + "</pre>")


if __name__ == "__main__":
    main()
