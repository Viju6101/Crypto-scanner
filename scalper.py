"""
Crypto futures SCALPER -> Telegram alerts + automatic paper trading ($50 account).
No real orders are ever placed. Not financial advice.

Strategy: momentum breakout scalp, max hold 4 hours
  - 15m trend filter: EMA20 vs EMA50 (price on the right side of EMA20)
  - 5m trigger: close breaks the prior 20-candle high (long) / low (short),
    strong candle body, volume spike, RSI not exhausted, not over-extended
  - Stop: max(1.5 x ATR, 0.6% of price). Target: 2R. Time stop: 4h.

Sizing for a small account: risk 1% of balance per trade, leverage = just enough
to hold the position with <= 40% of balance as margin (capped at 10x).
Max 2 open trades, daily loss cap, estimated fees + slippage included.
"""
import os
import math
import time
import sqlite3
import logging

import ccxt
import pandas as pd
import requests

# ---------- Config (environment variables) ----------
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
EXCHANGE = os.getenv("EXCHANGE", "bybit")        # data source: okx, bybit, binanceusdm, bitget...
TOP_N = int(os.getenv("TOP_N", "100"))
SCAN_EVERY_SEC = int(os.getenv("SCAN_EVERY_SEC", "300"))

START_BALANCE = float(os.getenv("START_BALANCE", "50"))
RISK_PCT = float(os.getenv("RISK_PCT", "0.01"))               # 1% of balance risked per trade
MAX_MARGIN_FRAC = float(os.getenv("MAX_MARGIN_FRAC", "0.8"))  # max share of balance used as margin per trade
MAX_TOTAL_MARGIN = float(os.getenv("MAX_TOTAL_MARGIN", "0.8"))  # max share of balance used as margin across all open trades
MAX_LEV = int(os.getenv("MAX_LEV", "10"))
MAX_OPEN = int(os.getenv("MAX_OPEN", "2"))
DAILY_LOSS_PCT = float(os.getenv("DAILY_LOSS_PCT", "0.06"))   # stop new trades after -6% in a UTC day
MIN_NOTIONAL = float(os.getenv("MIN_NOTIONAL", "5.5"))        # default exchange minimum order value (USDT)
# Per-coin minimum order value overrides (Binance: BTC 100, ETH 20). Edit to match YOUR exchange, e.g. "BTC:10,ETH:5".
MIN_OVERRIDES = {}
for _part in os.getenv("MIN_NOTIONAL_OVERRIDES", "BTC:100,ETH:20").split(","):
    if ":" in _part:
        _k, _v = _part.split(":")
        MIN_OVERRIDES[_k.strip().upper()] = float(_v)

VOL_SPIKE = float(os.getenv("VOL_SPIKE", "1.5"))
MIN_STOP_PCT = float(os.getenv("MIN_STOP_PCT", "0.006"))      # stop never tighter than 0.6%
SL_ATR = float(os.getenv("SL_ATR", "1.5"))
TP_R = float(os.getenv("TP_R", "2.0"))
EXPIRY_HOURS = float(os.getenv("EXPIRY_HOURS", "4"))
COOLDOWN_MIN = float(os.getenv("COOLDOWN_MIN", "60"))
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


# ---------- Indicators ----------
def ema(s, n):
    return s.ewm(span=n, adjust=False).mean()


def rsi(close, n=14):
    d = close.diff()
    gain = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    loss = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + gain / loss)


def atr(df, n=14):
    pc = df["close"].shift()
    tr = pd.concat(
        [df["high"] - df["low"], (df["high"] - pc).abs(), (df["low"] - pc).abs()], axis=1
    ).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False).mean()


# ---------- Data ----------
def get_raw(symbol, timeframe, limit=100):
    raw = ex.fetch_ohlcv(symbol, timeframe, limit=limit)
    return pd.DataFrame(raw, columns=["ts", "open", "high", "low", "close", "volume"])


def get_df(symbol, timeframe, limit=100):
    return get_raw(symbol, timeframe, limit).iloc[:-1].reset_index(drop=True)  # closed candles only


def top_symbols():
    ex.load_markets()
    tickers = ex.fetch_tickers()
    rows = []
    for sym, t in tickers.items():
        m = ex.markets.get(sym)
        if not m or not m.get("swap") or not m.get("linear") or m.get("quote") != "USDT":
            continue
        if not m.get("active", True):
            continue
        rows.append((sym, t.get("quoteVolume") or 0))
    rows.sort(key=lambda x: x[1], reverse=True)
    return [s for s, _ in rows[:TOP_N]]


# ---------- Position sizing ----------
def size_position(entry, sl, equity, symbol):
    stop_pct = abs(entry - sl) / entry
    risk_usd = equity * RISK_PCT
    notional = risk_usd / stop_pct
    free_margin = equity * MAX_TOTAL_MARGIN - open_margin()
    margin_cap = min(equity * MAX_MARGIN_FRAC, free_margin)
    if margin_cap <= 0:
        return None
    lev = max(1, math.ceil(notional / margin_cap))
    if lev > MAX_LEV:                       # cap leverage, shrink the position (risk drops below target)
        lev = MAX_LEV
        notional = margin_cap * MAX_LEV
        risk_usd = notional * stop_pct
    min_n = MIN_OVERRIDES.get(symbol.split("/")[0].upper(), MIN_NOTIONAL)
    if notional < min_n:                    # below the exchange's minimum order value: can't be placed
        return None
    liq_dist = 1 / lev - 0.005              # rough liquidation distance
    if liq_dist < 3 * stop_pct:             # liquidation must be far beyond the stop
        return None
    return {
        "notional": notional,
        "leverage": lev,
        "margin": notional / lev,
        "qty": notional / entry,
        "risk_usd": risk_usd,
    }


# ---------- Signal logic ----------
def analyze(symbol):
    m15 = get_df(symbol, "15m")
    if len(m15) < 60:
        return None
    e20, e50 = ema(m15["close"], 20).iloc[-1], ema(m15["close"], 50).iloc[-1]
    c15 = m15["close"].iloc[-1]
    if e20 > e50 and c15 > e20:
        trend = "up"
    elif e20 < e50 and c15 < e20:
        trend = "down"
    else:
        return None

    raw5 = get_raw(symbol, "5m")
    m5 = raw5.iloc[:-1].reset_index(drop=True)
    forming = raw5.iloc[-1]
    if len(m5) < 40:
        return None
    last = m5.iloc[-1]
    prior = m5.iloc[-21:-1]
    rng = last["high"] - last["low"]
    if rng <= 0:
        return None
    body = (last["close"] - last["open"]) / rng
    vol_ratio = last["volume"] / prior["volume"].mean()
    r14 = rsi(m5["close"]).iloc[-1]
    a = atr(m5).iloc[-1]
    stretch = abs(last["close"] - ema(m5["close"], 20).iloc[-1]) / a

    side = None
    if (trend == "up" and last["close"] > prior["high"].max() and body >= 0.5
            and vol_ratio >= VOL_SPIKE and 55 <= r14 <= 80 and stretch <= 3):
        side = "LONG"
    elif (trend == "down" and last["close"] < prior["low"].min() and body <= -0.5
            and vol_ratio >= VOL_SPIKE and 20 <= r14 <= 45 and stretch <= 3):
        side = "SHORT"
    if not side:
        return None

    px = float(forming["close"])                       # current price = realistic entry
    risk_dist = max(SL_ATR * a, px * MIN_STOP_PCT)
    if abs(px - last["close"]) > 0.5 * risk_dist:       # price already ran away: skip stale signal
        return None
    sign = 1 if side == "LONG" else -1
    return {
        "symbol": symbol, "side": side, "entry": px,
        "sl": px - sign * risk_dist,
        "tp": px + sign * TP_R * risk_dist,
        "rsi": float(r14), "vol_ratio": float(vol_ratio), "trend": trend,
        "bar_close_ms": int(forming["ts"]) + TF_MS,      # judge exits from the next candle on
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
            df = get_df(sym, "5m", limit=100)
            df = df[df["ts"] >= bar_close]
            status, exit_px = None, None
            for _, c in df.iterrows():
                if side == "LONG":
                    hit_sl, hit_tp = c["low"] <= sl, c["high"] >= tp
                else:
                    hit_sl, hit_tp = c["high"] >= sl, c["low"] <= tp
                if hit_sl:                       # both in one candle -> assume stop first
                    status, exit_px = "sl", sl
                    break
                if hit_tp:
                    status, exit_px = "tp", tp
                    break
            if status is None and now - ts >= EXPIRY_HOURS * 3600:
                if df.empty:
                    db.execute("UPDATE trades SET status='unknown', closed_ts=? WHERE id=?", (now, tid))
                    db.commit()
                    continue
                status, exit_px = "expired", float(df["close"].iloc[-1])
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
    return (
        f"{icon} <b>OPEN {s['side']}</b> {s['symbol']} (paper)\n"
        f"Entry: <code>{s['entry']:.6g}</code>\n"
        f"Stop: <code>{s['sl']:.6g}</code> ({-stop_pct:.2f}%)\n"
        f"Target: <code>{s['tp']:.6g}</code> ({stop_pct * TP_R:+.2f}%)\n"
        f"\n"
        f"<b>Position: ${pos['notional']:.2f} USDT</b> (qty {pos['qty']:.5g})\n"
        f"<b>Leverage: {pos['leverage']}x</b> | Margin: ${pos['margin']:.2f}\n"
        f"Risk: -${pos['risk_usd']:.2f} | Reward: +${reward:.2f} | Est. fees: ${fees:.2f}\n"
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
def scan_once():
    handle_commands()                                      # answer your Telegram commands
    update_open_trades()                                   # settle earlier trades first
    if today_pnl() <= -DAILY_LOSS_PCT * START_BALANCE:
        log.info("Daily loss cap reached: no new trades today")
        maybe_send_summary()
        return
    symbols = top_symbols()
    log.info("Scanning %d symbols on %s | balance $%.2f", len(symbols), EXCHANGE, balance())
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
            send_telegram(f"✅ Manual scan complete on {EXCHANGE}.")
            maybe_send_summary(force=True)
        raise SystemExit(0)
    send_telegram(f"✅ Scalper started on {EXCHANGE} (top {TOP_N}, every {SCAN_EVERY_SEC}s)")
    while True:
        try:
            scan_once()
        except Exception as e:
            log.error("Scan failed: %s", e)
        time.sleep(SCAN_EVERY_SEC)
