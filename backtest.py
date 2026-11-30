"""
Backtester + filter lab for the scalper's signal rules (same evaluate() code the live bot uses).

Replays weeks of past 5m candles for the top coins, simulates every signal with the same fees and
slippage tiers, and tests a FIXED list of filter ideas (decided in advance, not mined from the data):
  higher-timeframe trend (30m, 1h), tighter RSI, higher volume spike, trend quality (efficiency ratio),
  volatility floor, VWAP side, relative strength vs BTC, and stacks of these.
Each is tried with a tight stop (0.5% / 2R) and a wide stop (1.5% / 3R), and scored on a TRAIN period
(first 60% of time) and a separate TEST period (last 40%).

Because many ideas are tried, a few will look good by luck. Re-run on an OLDER window with --offset 30
and only trust what is positive in BOTH windows.

Run on GitHub Actions:  python backtest.py --days 30 --coins 80 [--offset 30]
Smoke test:             python backtest.py --smoke
Old exit-variant table: python backtest.py --classic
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


def agg(c5, n):
    """Aggregate 5m candles into n-candle bars (n=3 -> 15m, 6 -> 30m, 12 -> 1h); only complete bars."""
    span = n * TF
    groups = {}
    for c in c5:
        groups.setdefault(c[0] // span, []).append(c)
    out = []
    for k in sorted(groups):
        g = groups[k]
        if len(g) == n:
            out.append([k * span, g[0][1], max(x[2] for x in g), min(x[3] for x in g), g[-1][4], sum(x[5] for x in g)])
    return out


def trend_series(c5, n=3):
    """(bars, [(close_time_ms, trend, gap)]) using the same trend rule as the live bot."""
    bars = agg(c5, n)
    span = n * TF
    res = [(bars[j][0] + span,) + S.trend_info(bars[max(0, j - 59): j + 1]) for j in range(len(bars))]
    return bars, res


# ---------- signals + features ----------
def _lookup(times, vals, t):
    k = bisect.bisect_right(times, t) - 1
    return vals[k] if k >= 0 else None


def gen_signals(sym, c5, btc):
    _, tr15 = trend_series(c5, 3)
    _, tr30 = trend_series(c5, 6)
    _, tr60 = trend_series(c5, 12)
    t15 = [t[0] for t in tr15]
    t30 = [t[0] for t in tr30]
    t60 = [t[0] for t in tr60]
    rank = S.COIN_RANK.get(S.norm_base(sym.split("/")[0]), 999)
    sigs, j = [], -1
    for i in range(80, len(c5) - 1):
        t_close = c5[i][0] + TF
        while j + 1 < len(tr15) and t15[j + 1] <= t_close:
            j += 1
        if j < 0 or not tr15[j][1]:
            continue
        entry = c5[i + 1][1]                           # next candle's open = realistic entry
        sig = S.evaluate(sym, tr15[j][1], tr15[j][2], c5[i - 78: i + 1], entry, c5[i + 1][0])
        if not sig:
            continue
        # ---- extra features for the filter lab ----
        k30 = bisect.bisect_right(t30, t_close) - 1
        k60 = bisect.bisect_right(t60, t_close) - 1
        closes = [c5[x][4] for x in range(i - 35, i + 1)]
        path = sum(abs(closes[x] - closes[x - 1]) for x in range(1, len(closes)))
        er = abs(closes[-1] - closes[0]) / path if path > 0 else 0.0
        w = c5[max(0, i - 287): i + 1]
        vsum = sum(x[5] for x in w)
        vwap = sum((x[2] + x[3] + x[4]) / 3 * x[5] for x in w) / vsum if vsum > 0 else entry
        rs = None
        if i >= 12:
            b_now, b_old = btc["close"].get(c5[i][0]), btc["close"].get(c5[i - 12][0])
            if b_now and b_old:
                rs = (c5[i][4] / c5[i - 12][4] - 1) - (b_now / b_old - 1)
        sigs.append({
            "sym": sym, "i": i + 1, "ts": c5[i + 1][0], "side": sig["side"], "setup": sig["setup"],
            "entry": entry, "atr": sig["atr"], "rank": rank,
            "btc": _lookup(btc["times"], btc["trends"], t_close),
            "t30": tr30[k30][1] if k30 >= 0 else None, "t60": tr60[k60][1] if k60 >= 0 else None,
            "er": er, "atr_pct": sig["atr"] / entry, "above_vwap": entry > vwap, "rs": rs,
            "rsi": sig["rsi"], "vol_ratio": sig["vol_ratio"],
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


def run_variant(data, signals, p):
    """One open trade per coin. Returns list of (ts, net_R, reason, hold)."""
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


# ---------- filter lab ----------
def _dir(s):
    return "up" if s["side"] == "LONG" else "down"


def _tight_rsi(s):
    r, long_ = s["rsi"], s["side"] == "LONG"
    if s["setup"] == "pullback":
        return (48 <= r <= 60) if long_ else (40 <= r <= 52)
    return (58 <= r <= 72) if long_ else (28 <= r <= 42)


F = {
    "no filter":        lambda s: True,
    "30m trend":        lambda s: s["t30"] == _dir(s),
    "1h trend":         lambda s: s["t60"] == _dir(s),
    "30m + 1h trend":   lambda s: s["t30"] == _dir(s) and s["t60"] == _dir(s),
    "tight RSI":        _tight_rsi,
    "volume >= 1.3x":   lambda s: s["vol_ratio"] >= 1.3,
    "volume >= 1.6x":   lambda s: s["vol_ratio"] >= 1.6,
    "trend quality":    lambda s: s["er"] >= 0.25,
    "ATR >= 0.25%":     lambda s: s["atr_pct"] >= 0.0025,
    "VWAP side":        lambda s: s["above_vwap"] == (s["side"] == "LONG"),
    "rel. strength":    lambda s: s["rs"] is not None and ((s["rs"] > 0) == (s["side"] == "LONG")),
}
F["STACK A (HTF+RSI+vol)"] = lambda s: F["30m + 1h trend"](s) and _tight_rsi(s) and s["vol_ratio"] >= 1.3
F["STACK B (A+quality+VWAP)"] = lambda s: F["STACK A (HTF+RSI+vol)"](s) and F["trend quality"](s) and F["VWAP side"](s)
F["STACK C (B+RS+ATR)"] = lambda s: F["STACK B (A+quality+VWAP)"](s) and F["rel. strength"](s) and F["ATR >= 0.25%"](s)

CONFIGS = [("tight 0.5%/2R", dict(tp_r=2, min_stop=0.005)), ("wide 1.5%/3R", dict(tp_r=3, min_stop=0.015))]


def report_lab(data, signals, days, offset):
    ts_all = [sg["ts"] for sg in signals]
    cut = min(ts_all) + 0.6 * (max(ts_all) - min(ts_all))
    lines = [f"Filter lab: {len(data)} coins, {days}d (offset {offset}d), {len(signals)} raw signals, net R after costs",
             "filter                      n   win%  avgR  | TEST n  avgR"]
    winners = []
    for cname, cfg in CONFIGS:
        lines.append(f"--- {cname} ---")
        for fname, fn in F.items():
            rs = run_variant(data, signals, dict(cfg, filt=fn))
            a = summarize(rs)
            tr = summarize([r for r in rs if r[0] < cut])
            te = summarize([r for r in rs if r[0] >= cut])
            ok = tr["avg"] > 0 and te["avg"] >= 0.03 and te["n"] >= 100
            lines.append(f"{fname:<25}{a['n']:>5} {a['win']:>4.0f} {a['avg']:>+6.2f} | {te['n']:>5} {te['avg']:>+6.2f}{' ✅' if ok else ''}")
            if ok:
                winners.append(f"{fname} [{cname}] ({a['n'] / days:.0f}/day)")
    lines.append("✅ = train avgR > 0 and test avgR >= +0.03 with 100+ test trades.")
    lines.append(f"{len(CONFIGS) * len(F)} combinations tried: expect a few false positives by luck.")
    lines.append("Re-run with --offset 30 (older window): trust only what is positive in BOTH.")
    shown = "; ".join(winners[:10]) + (f"; +{len(winners) - 10} more" if len(winners) > 10 else "")
    lines.append("Positives: " + (shown if winners else "none"))
    return "\n".join(lines)


# ---------- old exit-variant table (kept for reference) ----------
CLASSIC = [
    ("base", dict(tp_r=2, min_stop=0.005)),
    ("tp3", dict(tp_r=3, min_stop=0.005)),
    ("stop1%", dict(tp_r=2, min_stop=0.010)),
    ("stop1.5%+tp3", dict(tp_r=3, min_stop=0.015)),
    ("breakeven@1R", dict(tp_r=2, min_stop=0.005, be=True)),
    ("trail@1R tp4", dict(tp_r=4, min_stop=0.005, trail=True)),
]


def report_classic(data, signals, days, offset):
    lines = ["variant           n   win%  avgR   PF"]
    for name, p in CLASSIC:
        a = summarize(run_variant(data, signals, p))
        lines.append(f"{name:<15}{a['n']:>5} {a['win']:>5.0f} {a['avg']:>+6.2f} {min(a['pf'], 9.99):>5.2f}")
    return "\n".join(lines)


# ---------- main ----------
def load_data(n_coins, days, offset):
    syms = S.top_symbols()[:n_coins]
    if "BTC/USDT:USDT" not in syms:
        syms = ["BTC/USDT:USDT"] + syms
    data, expected = {}, days * 288
    for k, sym in enumerate(syms, 1):
        inst = S.ex.markets[sym]["id"]
        try:
            c = fetch_5m(inst, days + offset)
        except Exception as e:
            print(f"[{k}/{len(syms)}] {sym}: failed ({e})")
            continue
        if offset:
            c = c[: len(c) - offset * 288]             # drop the newest `offset` days -> an older window
        cov = len(c) / (expected + 100) * 100
        print(f"[{k}/{len(syms)}] {sym}: {len(c)} candles ({cov:.0f}% of expected)"
              + (f", {time.strftime('%Y-%m-%d %H:%M', time.gmtime(c[0][0] / 1000))} to {time.strftime('%Y-%m-%d %H:%M', time.gmtime(c[-1][0] / 1000))} UTC" if c else ""), flush=True)
        if cov >= 85:
            data[sym] = c[-(expected + 100):]
    return data


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--coins", type=int, default=80)
    ap.add_argument("--offset", type=int, default=0, help="skip the newest N days (test an older window)")
    ap.add_argument("--smoke", action="store_true")
    ap.add_argument("--classic", action="store_true")
    a = ap.parse_args()
    if a.smoke:
        a.days, a.coins = 3, 3
    t0 = time.time()
    data = load_data(a.coins, a.days, a.offset)
    if "BTC/USDT:USDT" not in data:
        print("No BTC data, cannot continue")
        sys.exit(1)
    _, btr = trend_series(data["BTC/USDT:USDT"], 3)
    btc = {"times": [t[0] for t in btr], "trends": [t[1] for t in btr],
           "close": {c[0]: c[4] for c in data["BTC/USDT:USDT"]}}
    signals = []
    for sym, c5 in data.items():
        signals += gen_signals(sym, c5, btc)
    print(f"{len(data)} coins loaded, {len(signals)} signals in {time.time() - t0:.0f}s")
    if len(signals) < 20:
        msg = f"Backtest smoke test OK: {len(data)} coins loaded, {len(signals)} signals (too few for results; run the full test)."
        print(msg)
        S.send_telegram(msg)
        return
    text = (report_classic if a.classic else report_lab)(data, signals, a.days, a.offset)
    print(text)
    open("backtest_results.txt", "w").write(text)
    S.send_telegram("<pre>" + text + "</pre>")


if __name__ == "__main__":
    main()
