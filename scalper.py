"""
Crypto futures SCALPER -> Telegram alerts + automatic paper trading ($50 account).
No real orders are ever placed. Not financial advice.

Universe: top 100 CRYPTO coins by market cap (CoinGecko), traded as USDT perpetuals.
  Stablecoins, gold tokens, wrapped/staked coins, and non-crypto (stock/commodity) contracts are excluded.

Strategy: AGGRESSIVE momentum breakout scalp, max hold 4 hours
  - 15m trend filter: EMA9 vs EMA21 (price on the right side of EMA9)
  - 5m trigger: close breaks the prior 12-candle high (long) / low (short),
    decent candle body, volume pickup, RSI not exhausted, not over-extended
  - Stop: max(1.2 x ATR, 0.5% of price). Target: 2R. Time stop: 4h.

Sizing: every trade uses the exchange MINIMUM order value in USDT (never scaled up).
Leverage starts at 25x (or the coin's own maximum if that is lower) and rises
automatically only if free margin gets tight (cap 75x or the coin's maximum), as long as
liquidation stays far beyond the stop and the margin at risk per trade is <= 10% of balance. Up to 80% of balance can be used as margin in total.
Estimated fees + slippage are included in all P&L.
"""
import os
import json
import math
import time
import sqlite3
import logging

import ccxt
import requests

# ---------- Config (environment variables) ----------
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
EXCHANGE = os.getenv("EXCHANGE", "bybit")        # data source: okx, bybit, binanceusdm, bitget...
TOP_N = int(os.getenv("TOP_N", "100"))            # top N coins by MARKET CAP
SCANNED = 0
LEV_MAP = {}          # coin -> max leverage (filled each scan)
LEV_LABEL = ""
SCAN_EVERY_SEC = int(os.getenv("SCAN_EVERY_SEC", "300"))

START_BALANCE = float(os.getenv("START_BALANCE", "50"))
MAX_TOTAL_MARGIN = float(os.getenv("MAX_TOTAL_MARGIN", "0.8"))  # max share of balance used as margin across all open trades
MIN_LEV = int(os.getenv("MIN_LEV", "25"))                   # leverage never goes below this
MAX_LEV = int(os.getenv("MAX_LEV", "75"))                   # automatic upper limit
MAX_LIQ_LOSS_PCT = float(os.getenv("MAX_LIQ_LOSS_PCT", "0.10"))  # margin at risk per trade <= 10% of balance
MAX_OPEN = int(os.getenv("MAX_OPEN", "15"))
DAILY_LOSS_PCT = float(os.getenv("DAILY_LOSS_PCT", "0.06"))   # stop new trades after -6% in a UTC day
MIN_NOTIONAL = float(os.getenv("MIN_NOTIONAL", "5"))          # default exchange minimum order value (USDT)
MIN_BUFFER = float(os.getenv("MIN_BUFFER", "1.1"))            # +10% above the minimum so rounding never rejects the order
# Per-coin minimum order value overrides (Binance: BTC 100, ETH 20). Edit to match YOUR exchange, e.g. "BTC:10,ETH:5".
LEV_SOURCE = os.getenv("LEV_SOURCE", "")                     # optional: read coin max leverage from this exchange (bybit, bitget...)
LEV_OVERRIDES = {}                                           # manual per-coin max leverage, e.g. "PEPE:20,DOGE:50"
for _part in os.getenv("LEV_OVERRIDES", "").split(","):
    if ":" in _part:
        _k, _v = _part.split(":")
        LEV_OVERRIDES[_k.strip().upper()] = float(_v)
MIN_OVERRIDES = {}
for _part in os.getenv("MIN_NOTIONAL_OVERRIDES", "BTC:100,ETH:20").split(","):
    if ":" in _part:
        _k, _v = _part.split(":")
        MIN_OVERRIDES[_k.strip().upper()] = float(_v)

VOL_SPIKE = float(os.getenv("VOL_SPIKE", "1.2"))
BREAKOUT_N = int(os.getenv("BREAKOUT_N", "12"))
BODY_MIN = float(os.getenv("BODY_MIN", "0.4"))
MAX_STRETCH = float(os.getenv("MAX_STRETCH", "4"))
MIN_STOP_PCT = float(os.getenv("MIN_STOP_PCT", "0.005"))      # stop never tighter than 0.5%
SL_ATR = float(os.getenv("SL_ATR", "1.2"))
TP_R = float(os.getenv("TP_R", "2.0"))
EXPIRY_HOURS = float(os.getenv("EXPIRY_HOURS", "4"))
COOLDOWN_MIN = float(os.getenv("COOLDOWN_MIN", "20"))
FEE_RATE = float(os.getenv("FEE_RATE", "0.0006"))             # taker fee per side
SLIPPAGE = float(os.getenv("SLIPPAGE", "0.0002"))             # est. slippage per side
SIDE_COST = FEE_RATE + SLIPPAGE
TF_MS = 5 * 60 * 1000

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("scalper")

ex = getattr(ccxt, EXCHANGE)({"enableRateLimit": True, "options": {"defaultType": "swap"}})

# ---------- Database ----------
db = sqlite3.connect("scalp.db")
db.execute(
    """CREATE TABLE IF NOT EXISTS trades (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts REAL, symbol TEXT, side TEXT,
        entry REAL, sl REAL, tp REAL,
        qty REAL, notional REAL, leverage INTEGER, margin REAL, risk_usd REAL,
        bar_close_ms REAL,
        status TEXT DEFAULT 'open',
        closed_ts REAL, exit_price REAL, exit_notional REAL,
        gross_usd REAL, fees_usd REAL, pnl_usd REAL)"""
)
db.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
db.commit()


def balance():
    r = db.execute(
        "SELECT COALESCE(SUM(pnl_usd),0) FROM trades WHERE status IN ('tp','sl','expired')"
    ).fetchone()[0]
    return START_BALANCE + r


def today_pnl():
    day_start = time.time() - (time.time() % 86400)  # UTC midnight
    return db.execute(
        "SELECT COALESCE(SUM(pnl_usd),0) FROM trades WHERE status IN ('tp','sl','expired') AND closed_ts>=?",
        (day_start,),
    ).fetchone()[0]


def open_count():
    return db.execute("SELECT COUNT(*) FROM trades WHERE status='open'").fetchone()[0]


def open_margin():
    return db.execute("SELECT COALESCE(SUM(margin),0) FROM trades WHERE status='open'").fetchone()[0]


def blocked(symbol):
    cutoff = time.time() - COOLDOWN_MIN * 60
    row = db.execute(
        "SELECT 1 FROM trades WHERE symbol=? AND (status='open' OR ts>?) LIMIT 1", (symbol, cutoff)
    ).fetchone()
    return row is not None


# ---------- Indicators (pure Python: no pandas/numpy needed) ----------
def _ewm_last(values, alpha):
    """Exponential moving average (same as pandas ewm(adjust=False)); None entries are skipped."""
    prev = None
    for x in values:
        if x is None:
            continue
        prev = x if prev is None else alpha * x + (1 - alpha) * prev
    return prev


def ema_last(values, n):
    return _ewm_last(values, 2 / (n + 1))


def rsi_last(closes, n=14):
    gains, losses = [], []
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        gains.append(max(d, 0.0))
        losses.append(max(-d, 0.0))
    g, l = _ewm_last(gains, 1 / n), _ewm_last(losses, 1 / n)
    if g is None or l is None:
        return float("nan")
    if l == 0:
        return 100.0 if g > 0 else float("nan")
    return 100 - 100 / (1 + g / l)


def atr_last(candles, n=14):
    tr = []
    for i, c in enumerate(candles):                     # candle = [ts, open, high, low, close, volume]
        if i == 0:
            tr.append(c[2] - c[3])
        else:
            pc = candles[i - 1][4]
            tr.append(max(c[2] - c[3], abs(c[2] - pc), abs(c[3] - pc)))
    return _ewm_last(tr, 1 / n)


# ---------- Data ----------
def get_raw(symbol, timeframe, limit=100):
    """Candles as lists [ts, open, high, low, close, volume]; the last one is still forming."""
    return ex.fetch_ohlcv(symbol, timeframe, limit=limit)


def get_df(symbol, timeframe, limit=100):
    return get_raw(symbol, timeframe, limit)[:-1]       # closed candles only


EXCLUDE = {  # not crypto assets you want to scalp: stablecoins, gold tokens, wrapped/staked copies
    "USDT", "USDC", "DAI", "USDE", "FDUSD", "TUSD", "USDD", "PYUSD", "USDS", "USD1", "USDG", "RLUSD",
    "BUIDL", "USYC", "USDY", "EURC", "PAXG", "XAUT",
    "WBTC", "WETH", "STETH", "WSTETH", "WEETH", "WBETH", "CBBTC", "CBETH", "RETH", "WEETH", "BSC-USD",
}


def mcap_coins():
    """Top-N crypto coins by market cap from CoinGecko (cached 12h; stale cache used if the API fails)."""
    row = db.execute("SELECT v FROM meta WHERE k='mcap'").fetchone()
    cached = json.loads(row[0]) if row else None
    if cached and time.time() - cached["ts"] < 12 * 3600:
        return cached["coins"]
    try:
        data = requests.get(
            "https://api.coingecko.com/api/v3/coins/markets",
            params={"vs_currency": "usd", "order": "market_cap_desc", "per_page": TOP_N, "page": 1},
            timeout=20,
        ).json()
        coins = []
        for c in data:
            sym = c["symbol"].upper()
            price = c.get("current_price") or 0
            chg = abs(c.get("price_change_percentage_24h") or 99)
            if sym in EXCLUDE or (0.985 <= price <= 1.015 and chg < 0.3):   # skip stablecoins
                continue
            coins.append(sym)
        if len(coins) >= 30:
            db.execute("INSERT OR REPLACE INTO meta VALUES ('mcap', ?)",
                       (json.dumps({"ts": time.time(), "coins": coins}),))
            db.commit()
            return coins
        log.warning("CoinGecko returned too few coins")
    except Exception as e:
        log.warning("CoinGecko failed: %s", e)
    return cached["coins"] if cached else []


def norm_base(base):
    base = base.upper()
    for prefix in ("1000000", "1000", "1M"):              # e.g. 1000PEPE -> PEPE
        if base.startswith(prefix) and len(base) > len(prefix):
            return base[len(prefix):]
    return base


def _max_lev_of(m):
    try:
        v = ((m.get("limits") or {}).get("leverage") or {}).get("max")
        if not v:
            info = m.get("info") or {}
            v = info.get("lever") or info.get("maxLever") or (info.get("leverageFilter") or {}).get("maxLeverage")
        return float(v) if v else None
    except Exception:
        return None


def build_lev_map():
    """Max leverage per coin: LEV_SOURCE exchange first (if set and reachable), then the data exchange."""
    sources = []
    if LEV_SOURCE and LEV_SOURCE != EXCHANGE:
        try:
            lx = getattr(ccxt, LEV_SOURCE)({"enableRateLimit": True, "options": {"defaultType": "swap"}})
            lx.load_markets()
            sources.append((LEV_SOURCE, lx.markets))
        except Exception as e:
            log.warning("Leverage source %s unavailable (%s); using %s", LEV_SOURCE, str(e)[:80], EXCHANGE)
    sources.append((EXCHANGE, ex.markets))
    lev, used = {}, []
    for name, markets in sources:
        n = 0
        for sym, m in markets.items():
            if not (m.get("swap") and m.get("linear") and m.get("quote") == "USDT"):
                continue
            mx, base = _max_lev_of(m), norm_base(m["base"])
            if mx and base not in lev:
                lev[base] = mx
                n += 1
        if n:
            used.append(name)
    return lev, "+".join(used) if used else "none"


def top_symbols():
    coins = mcap_coins()
    if not coins:
        log.warning("No market-cap list available; skipping scan (will retry next run)")
        return []
    ex.load_markets()
    by_base = {}
    for sym, m in ex.markets.items():
        if not (m.get("swap") and m.get("linear") and m.get("quote") == "USDT" and m.get("active", True)):
            continue
        by_base.setdefault(norm_base(m["base"]), sym)
    return [by_base[c] for c in coins if c in by_base]    # keeps market-cap order


# ---------- Position sizing ----------
def size_position(entry, sl, equity, symbol):
    """Fixed MINIMUM position size in USDT; leverage >= MIN_LEV, rising only if free margin is tight."""
    stop_pct = abs(entry - sl) / entry
    base = norm_base(symbol.split("/")[0])
    notional = MIN_OVERRIDES.get(base, MIN_NOTIONAL) * MIN_BUFFER
    coin_max = LEV_OVERRIDES.get(base) or LEV_MAP.get(base)   # None = unknown
    floor_lev, cap_lev = MIN_LEV, MAX_LEV
    if coin_max:                                    # coins that can't do 25x use their own maximum
        floor_lev, cap_lev = min(MIN_LEV, int(coin_max)), min(MAX_LEV, int(coin_max))
    free_margin = equity * MAX_TOTAL_MARGIN - open_margin()
    if free_margin <= 0:
        return None
    lev = max(floor_lev, math.ceil(notional / free_margin))
    if lev > cap_lev:
        return None
    margin = notional / lev
    if margin > equity * MAX_LIQ_LOSS_PCT:          # loss if liquidated must stay <= 10% of balance
        return None
    liq_dist = 1 / lev - 0.005                      # rough liquidation distance (isolated margin)
    if liq_dist < 3 * stop_pct:                     # liquidation must be far beyond the stop
        return None
    return {
        "notional": notional,
        "leverage": lev,
        "margin": margin,
        "qty": notional / entry,
        "risk_usd": notional * stop_pct,
        "liq_dist": liq_dist,
        "coin_max": coin_max,
    }


# ---------- Signal logic ----------
def analyze(symbol):
    m15 = get_df(symbol, "15m")
    if len(m15) < 60:
        return None
    closes15 = [c[4] for c in m15]
    e_fast, e_slow = ema_last(closes15, 9), ema_last(closes15, 21)
    c15 = closes15[-1]
    if e_fast > e_slow and c15 > e_fast:
        trend = "up"
    elif e_fast < e_slow and c15 < e_fast:
        trend = "down"
    else:
        return None

    raw5 = get_raw(symbol, "5m")
    m5, forming = raw5[:-1], raw5[-1]
    if len(m5) < 40:
        return None
    last = m5[-1]
    prior = m5[-(BREAKOUT_N + 1):-1]
    _, o, h, l, c, v = last
    rng = h - l
    avg_vol = sum(x[5] for x in prior) / len(prior)
    if rng <= 0 or avg_vol <= 0:
        return None
    body = (c - o) / rng
    vol_ratio = v / avg_vol
    closes5 = [x[4] for x in m5]
    r14 = rsi_last(closes5)
    a = atr_last(m5)
    if not a or a <= 0:
        return None
    stretch = abs(c - ema_last(closes5, 20)) / a

    side = None
    if (trend == "up" and c > max(x[2] for x in prior) and body >= BODY_MIN
            and vol_ratio >= VOL_SPIKE and 52 <= r14 <= 85 and stretch <= MAX_STRETCH):
        side = "LONG"
    elif (trend == "down" and c < min(x[3] for x in prior) and body <= -BODY_MIN
            and vol_ratio >= VOL_SPIKE and 15 <= r14 <= 48 and stretch <= MAX_STRETCH):
        side = "SHORT"
    if not side:
        return None

    px = float(forming[4])                              # current price = realistic entry
    risk_dist = max(SL_ATR * a, px * MIN_STOP_PCT)
    if abs(px - c) > 0.5 * risk_dist:                   # price already ran away: skip stale signal
        return None
    sign = 1 if side == "LONG" else -1
    return {
        "symbol": symbol, "side": side, "entry": px,
        "sl": px - sign * risk_dist,
        "tp": px + sign * TP_R * risk_dist,
        "rsi": float(r14), "vol_ratio": float(vol_ratio), "trend": trend,
        "bar_close_ms": int(forming[0]) + TF_MS,         # judge exits from the next candle on
    }


# ---------- Paper trading ----------
def open_trade(s, pos):
    db.execute(
        "INSERT INTO trades (ts,symbol,side,entry,sl,tp,qty,notional,leverage,margin,risk_usd,bar_close_ms,status) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'open')",
        (time.time(), s["symbol"], s["side"], s["entry"], s["sl"], s["tp"], pos["qty"],
         pos["notional"], pos["leverage"], pos["margin"], pos["risk_usd"], s["bar_close_ms"]),
    )
    db.commit()


def update_open_trades():
    rows = db.execute(
        "SELECT id, ts, symbol, side, entry, sl, tp, qty, notional, leverage, margin, bar_close_ms "
        "FROM trades WHERE status='open'"
    ).fetchall()
    now = time.time()
    for tid, ts, sym, side, entry, sl, tp, qty, notional, lev, margin, bar_close in rows:
        try:
            candles = [c for c in get_df(sym, "5m", limit=100) if c[0] >= bar_close]
            status, exit_px = None, None
            for c in candles:                    # c = [ts, open, high, low, close, volume]
                if side == "LONG":
                    hit_sl, hit_tp = c[3] <= sl, c[2] >= tp
                else:
                    hit_sl, hit_tp = c[2] >= sl, c[3] <= tp
                if hit_sl:                       # both in one candle -> assume stop first
                    status, exit_px = "sl", sl
                    break
                if hit_tp:
                    status, exit_px = "tp", tp
                    break
            if status is None and now - ts >= EXPIRY_HOURS * 3600:
                if not candles:
                    db.execute("UPDATE trades SET status='unknown', closed_ts=? WHERE id=?", (now, tid))
                    db.commit()
                    continue
                status, exit_px = "expired", float(candles[-1][4])
            if not status:
                continue

            sign = 1 if side == "LONG" else -1
            exit_notional = qty * exit_px
            gross = sign * (exit_px - entry) * qty
            fees = (notional + exit_notional) * SIDE_COST
            pnl = gross - fees
            bal_before = balance()
            db.execute(
                "UPDATE trades SET status=?, closed_ts=?, exit_price=?, exit_notional=?, "
                "gross_usd=?, fees_usd=?, pnl_usd=? WHERE id=?",
                (status, now, exit_px, exit_notional, gross, fees, pnl, tid),
            )
            db.commit()
            send_telegram(fmt_close(sym, side, status, entry, exit_px, notional, exit_notional,
                                    lev, margin, gross, fees, pnl, bal_before, balance(), now - ts))
            log.info("Paper trade closed: %s %s -> %s %+.2f", side, sym, status, pnl)
        except Exception as e:
            log.warning("update %s failed: %s", sym, e)


# ---------- Messages ----------
def send_telegram(text):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log.warning("Telegram not configured. Message:\n%s", text)
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML"},
            timeout=15,
        )
    except requests.RequestException as e:
        log.error("Telegram error: %s", e)


def fmt_open(s, pos, bal):
    icon = "🟢" if s["side"] == "LONG" else "🔴"
    sign = 1 if s["side"] == "LONG" else -1
    stop_pct = abs(s["entry"] - s["sl"]) / s["entry"] * 100
    reward = pos["risk_usd"] * TP_R
    fees = pos["notional"] * 2 * SIDE_COST
    liq_px = s["entry"] * (1 - sign * pos["liq_dist"])
    if not pos.get("coin_max"):
        lev_note = " (coin max leverage unverified)"
    elif pos["coin_max"] < MIN_LEV:
        lev_note = f" (this coin's max is {pos['coin_max']:g}x)"
    else:
        lev_note = ""
    return (
        f"{icon} <b>OPEN {s['side']}</b> {s['symbol']} (paper)\n"
        f"Entry: <code>{s['entry']:.6g}</code>\n"
        f"Stop: <code>{s['sl']:.6g}</code> ({-stop_pct:.2f}%)\n"
        f"Target: <code>{s['tp']:.6g}</code> ({stop_pct * TP_R:+.2f}%)\n"
        f"\n"
        f"<b>Position: ${pos['notional']:.2f} USDT</b> (qty {pos['qty']:.5g})\n"
        f"<b>Leverage: {pos['leverage']}x</b> | Margin: ${pos['margin']:.2f}{lev_note}\n"
        f"Est. liquidation: <code>{liq_px:.6g}</code> ({pos['liq_dist'] * 100:.1f}% away)\n"
        f"Risk: -${pos['risk_usd']:.3f} | Reward: +${reward:.3f} | Est. fees: ${fees:.3f}\n"
        f"Margin in use: ${open_margin():.2f} of ${bal * MAX_TOTAL_MARGIN:.2f} cap\n"
        f"Balance: ${bal:.2f} | Max hold: {EXPIRY_HOURS:g}h\n"
        f"Trend 15m: {s['trend']} | RSI: {s['rsi']:.0f} | Vol: {s['vol_ratio']:.1f}x\n"
        f"<i>Use isolated margin and place the stop on the exchange right away.</i>"
    )


def fmt_close(sym, side, status, entry, exit_px, notional, exit_notional, lev, margin,
              gross, fees, pnl, bal_before, bal_after, held_sec):
    label = {"tp": "✅ TARGET HIT", "sl": "❌ STOP HIT", "expired": "⏱ TIME EXIT"}[status]
    return (
        f"{label} <b>CLOSE {side}</b> {sym} (paper)\n"
        f"Entry: <code>{entry:.6g}</code> → Exit: <code>{exit_px:.6g}</code> ({held_sec / 60:.0f} min)\n"
        f"\n"
        f"<b>Position at open: ${notional:.2f} USDT</b>\n"
        f"<b>Position at close: ${exit_notional:.2f} USDT</b>\n"
        f"Leverage: {lev}x | Margin: ${margin:.2f}\n"
        f"Gross: {gross:+.2f} | Fees: -{fees:.2f}\n"
        f"<b>Net P&L: {pnl:+.2f} USDT</b>\n"
        f"Balance: ${bal_before:.2f} → <b>${bal_after:.2f}</b>"
    )


def stats_text():
    rows = db.execute(
        "SELECT side, pnl_usd, fees_usd, status FROM trades WHERE status IN ('tp','sl','expired')"
    ).fetchall()
    bal, open_n = balance(), open_count()
    ret = (bal / START_BALANCE - 1) * 100
    if not rows:
        return f"📊 Scalper stats: no closed trades yet ({open_n} open). Balance ${bal:.2f}."
    n = len(rows)
    wins = [r[1] for r in rows if r[1] > 0]
    losses = [r[1] for r in rows if r[1] <= 0]
    total = sum(r[1] for r in rows)
    pf = (sum(wins) / abs(sum(losses))) if losses and sum(losses) != 0 else float("inf")
    lines = [
        "📊 <b>Scalper paper stats</b> (after est. fees)",
        f"Balance: ${bal:.2f} ({ret:+.1f}%) | Closed: {n} | Open: {open_n}",
        f"Win rate: {len(wins) / n * 100:.0f}% | Net: {total:+.2f} USDT | Profit factor: {pf:.2f}",
        f"Avg win: {(sum(wins) / len(wins)) if wins else 0:+.2f} | Avg loss: {(sum(losses) / len(losses)) if losses else 0:+.2f}",
        f"Fees paid: ${sum(r[2] for r in rows):.2f} | Today: {today_pnl():+.2f}",
    ]
    for side in ("LONG", "SHORT"):
        sub = [r for r in rows if r[0] == side]
        if sub:
            lines.append(f"{side}: {len(sub)} trades, {sum(1 for r in sub if r[1] > 0) / len(sub) * 100:.0f}% win, {sum(r[1] for r in sub):+.2f} net")
    if n < 100:
        lines.append(f"<i>Only {n} closed trades: too few to judge. Aim for 100+ before risking real money.</i>")
    return "\n".join(lines)


def maybe_send_summary(force=False):
    row = db.execute("SELECT v FROM meta WHERE k='last_summary'").fetchone()
    last = float(row[0]) if row else 0
    if force or time.time() - last >= 86400:
        send_telegram(stats_text())
        db.execute("INSERT OR REPLACE INTO meta VALUES ('last_summary', ?)", (str(time.time()),))
        db.commit()


# ---------- Telegram commands (/positions, /stats, /history, /help) ----------
def fmt_duration(minutes):
    minutes = max(0, int(minutes))
    h, m = divmod(minutes, 60)
    return f"{h}h {m}m" if h else f"{m}m"


def positions_text():
    rows = db.execute(
        "SELECT symbol, side, entry, sl, tp, qty, notional, leverage, margin, ts "
        "FROM trades WHERE status='open' ORDER BY ts"
    ).fetchall()
    bal = balance()
    if not rows:
        return f"📭 No open paper positions.\nBalance: ${bal:.2f}"
    lines = ["📌 <b>Open paper positions</b>"]
    total_pnl, total_margin, total_value = 0.0, 0.0, 0.0
    for sym, side, entry, sl, tp, qty, notional, lev, margin, ts in rows:
        try:
            px = float(ex.fetch_ticker(sym)["last"])
        except Exception as e:
            lines.append(f"\n{sym}: price unavailable ({e})")
            continue
        sign = 1 if side == "LONG" else -1
        value_now = qty * px
        pnl = sign * (px - entry) * qty - (notional + value_now) * SIDE_COST   # after est. fees if closed now
        age_min = (time.time() - ts) / 60
        total_pnl += pnl
        total_margin += margin
        total_value += value_now
        icon = "🟢" if side == "LONG" else "🔴"
        lines.append(
            f"\n{icon} <b>{side}</b> {sym} | {lev}x\n"
            f"Now: <code>{px:.6g}</code> (entry <code>{entry:.6g}</code>)\n"
            f"Position value: ${value_now:.2f} (opened ${notional:.2f})\n"
            f"<b>Unrealized: {pnl:+.2f} USDT</b> ({pnl / margin * 100:+.1f}% of margin)\n"
            f"Stop <code>{sl:.6g}</code> | Target <code>{tp:.6g}</code>\n"
            f"Open {fmt_duration(age_min)} | time exit in {fmt_duration(EXPIRY_HOURS * 60 - age_min)}"
        )
    lines.append(
        f"\n<b>Total unrealized: {total_pnl:+.2f} USDT</b>\n"
        f"Positions: ${total_value:.2f} | Margin used: ${total_margin:.2f}\n"
        f"Balance: ${bal:.2f} | Equity: ${bal + total_pnl:.2f}"
    )
    return "\n".join(lines)


def history_text(n=8):
    rows = db.execute(
        "SELECT symbol, side, status, pnl_usd, notional, leverage, closed_ts FROM trades "
        "WHERE status IN ('tp','sl','expired') ORDER BY closed_ts DESC LIMIT ?", (n,)
    ).fetchall()
    if not rows:
        return "🧾 No closed trades yet."
    icons = {"tp": "✅", "sl": "❌", "expired": "⏱"}
    lines = [f"🧾 <b>Last {len(rows)} closed trades</b>"]
    for sym, side, status, pnl, notional, lev, cts in rows:
        lines.append(f"{icons[status]} {side} {sym}: {pnl:+.2f} USDT (${notional:.0f} at {lev}x)")
    return "\n".join(lines)


HELP_TEXT = (
    "Commands:\n/positions - open paper positions and live P&L\n/stats - performance summary\n"
    "/history - last closed trades\n/help - this list\n"
    "<i>Replies arrive when the scanner next runs (every ~5 min, sometimes later).</i>"
)


def handle_commands():
    """Check Telegram for new commands from YOU and answer them."""
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        return
    row = db.execute("SELECT v FROM meta WHERE k='tg_offset'").fetchone()
    offset = int(row[0]) if row else 0
    try:
        r = requests.get(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getUpdates",
            params={"offset": offset, "timeout": 0}, timeout=15,
        ).json()
    except Exception as e:
        log.warning("getUpdates failed: %s", e)
        return
    if not r.get("ok"):
        return
    for u in r.get("result", []):
        offset = u["update_id"] + 1
        m = u.get("message") or {}
        if str(m.get("chat", {}).get("id")) != str(TELEGRAM_CHAT_ID):
            continue                                   # ignore anyone else
        if time.time() - m.get("date", 0) > 3600:
            continue                                   # ignore stale commands
        text = (m.get("text") or "").strip().lower()
        if not text.startswith("/"):
            continue
        cmd = text.split()[0].split("@")[0]
        if cmd in ("/positions", "/pos", "/position"):
            send_telegram(positions_text())
        elif cmd == "/stats":
            send_telegram(stats_text())
        elif cmd == "/history":
            send_telegram(history_text())
        else:
            send_telegram(HELP_TEXT)
    db.execute("INSERT OR REPLACE INTO meta VALUES ('tg_offset', ?)", (str(offset),))
    db.commit()


# ---------- Main loop ----------
def idle(seconds):
    """Wait between scans, but answer Telegram commands every ~5s so replies feel instant (always-on mode)."""
    end = time.time() + seconds
    while time.time() < end:
        try:
            handle_commands()
        except Exception as e:
            log.warning("command check failed: %s", e)
        time.sleep(max(0, min(5, end - time.time())))


def scan_once():
    handle_commands()                                      # answer your Telegram commands
    update_open_trades()                                   # settle earlier trades first
    if today_pnl() <= -DAILY_LOSS_PCT * START_BALANCE:
        log.info("Daily loss cap reached: no new trades today")
        maybe_send_summary()
        return
    global SCANNED, LEV_MAP, LEV_LABEL
    symbols = top_symbols()
    SCANNED = len(symbols)
    LEV_MAP, LEV_LABEL = build_lev_map()
    log.info("Scanning %d of the top %d coins by market cap on %s | balance $%.2f", len(symbols), TOP_N, EXCHANGE, balance())
    for sym in symbols:
        if open_count() >= MAX_OPEN:
            break
        try:
            if blocked(sym):
                continue
            s = analyze(sym)
            if not s:
                continue
            bal = balance()
            pos = size_position(s["entry"], s["sl"], bal, sym)
            if not pos:
                continue
            open_trade(s, pos)
            send_telegram(fmt_open(s, pos, bal))
            log.info("Signal: %s %s", s["side"], sym)
        except Exception as e:
            log.warning("%s failed: %s", sym, e)
    maybe_send_summary()


if __name__ == "__main__":
    if os.getenv("ONCE") == "1":  # single scan then exit (GitHub Actions)
        scan_once()
        if os.getenv("GITHUB_EVENT_NAME") == "workflow_dispatch":
            send_telegram(f"✅ Manual scan complete on {EXCHANGE}: {SCANNED} of the top {TOP_N} coins by market cap have a USDT perpetual and were scanned. Max-leverage data for {len(LEV_MAP)} coins (source: {LEV_LABEL}).")
            maybe_send_summary(force=True)
        raise SystemExit(0)
    send_telegram(f"✅ Scalper started on {EXCHANGE} (top {TOP_N}, every {SCAN_EVERY_SEC}s). Send /help for commands.")
    while True:
        try:
            scan_once()
        except Exception as e:
            log.error("Scan failed: %s", e)
        idle(SCAN_EVERY_SEC)
