"""
Polymarket paper-trading scalper -> Telegram alerts. No real orders are ever placed. Not financial advice.

IMPORTANT, READ FIRST:
Polymarket prices are probabilities (0 to 1 / 0% to 100%) of a real-world event, not a trending
tradable asset like a crypto coin. There is no proven edge in treating probability wiggles like a
crypto chart. This script is an experiment, built from Polymarket's public, no-key-needed endpoints
(Gamma for market discovery, CLOB for prices/order books). I could not test it against the live API
from where this was written, so expect to debug field names and response shapes on first real runs.

Universe: liquid, currently-open, binary (2-outcome) markets from Gamma, refreshed periodically,
          sorted by 24h volume, limited to TOP_N.
Setup   : build 1-minute price candles (0..1) for the YES token from CLOB /prices-history, then look
          for a breakout of the prior N-candle high/low with a minimum move size, in the direction of
          a simple EMA9/EMA21 trend on those same candles.
Exit    : target = entry +/- TP_CENTS, stop = entry -/+ SL_CENTS (both in probability points, e.g. 0.02
          = 2 cents), OR a forced close MARKET_SAFETY_MIN before the market resolves, OR MAX_HOLD_HOURS.
Costs   : Polymarket's taker fee is feeRate * price * (1 - price), where feeRate depends on category
          (roughly 0.07 crypto, 0.05 sports, 0.04 politics per Polymarket's docs at build time - these
          change, so verify in-app before trusting this). Spread cost is added on top as a flat estimate.
Sizing  : no leverage/margin/liquidation here - risk is simply the stake. Each trade risks RISK_PCT of
          the paper balance, capped at MAX_STAKE_PCT of balance as the position size.

Run: python polymarket_scalper.py          (loops forever, for Termux)
     ONCE=1 python polymarket_scalper.py   (single pass, for GitHub Actions)
Commands in Telegram: /positions /stats /history /close NAME /closeall /help
"""
import os
import re
import sys
import time
import json
import sqlite3
import logging

import requests

# ---------- Config ----------
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
START_BALANCE = float(os.getenv("START_BALANCE", "50"))
TOP_N = int(os.getenv("TOP_N", "40"))                      # number of markets scanned each cycle
MIN_VOLUME_USD = float(os.getenv("MIN_VOLUME_USD", "20000"))   # skip illiquid markets
SCAN_EVERY_SEC = int(os.getenv("SCAN_EVERY_SEC", "90"))
UNIVERSE_REFRESH_SEC = int(os.getenv("UNIVERSE_REFRESH_SEC", "900"))

BREAKOUT_N = int(os.getenv("BREAKOUT_N", "10"))            # prior candles to break
MIN_MOVE = float(os.getenv("MIN_MOVE", "0.015"))           # min candle body, in probability points
SL_CENTS = float(os.getenv("SL_CENTS", "0.02"))            # stop distance, in probability points
TP_R = float(os.getenv("TP_R", "2.0"))                     # target = TP_R x stop distance
MAX_HOLD_HOURS = float(os.getenv("MAX_HOLD_HOURS", "3"))
MARKET_SAFETY_MIN = float(os.getenv("MARKET_SAFETY_MIN", "60"))  # force-close this many minutes before resolution
COOLDOWN_MIN = float(os.getenv("COOLDOWN_MIN", "20"))

RISK_PCT = float(os.getenv("RISK_PCT", "0.03"))            # fraction of balance risked per trade
MAX_STAKE_PCT = float(os.getenv("MAX_STAKE_PCT", "0.10"))  # max fraction of balance staked per trade
MAX_OPEN = int(os.getenv("MAX_OPEN", "8"))
MIN_STAKE_USD = float(os.getenv("MIN_STAKE_USD", "1.0"))
SPREAD_COST_EST = float(os.getenv("SPREAD_COST_EST", "0.01"))  # est. round-trip spread cost, probability points
FEE_RATES = {"crypto": 0.07, "sports": 0.05, "politics": 0.04, "geopolitics": 0.0}
DEFAULT_FEE_RATE = float(os.getenv("DEFAULT_FEE_RATE", "0.05"))

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("poly")

db = sqlite3.connect(os.getenv("DB_PATH", "poly.db"))
db.execute("""CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL, market TEXT, question TEXT, token_id TEXT, side TEXT,
    entry REAL, sl REAL, tp REAL, stake REAL, shares REAL, end_ts REAL,
    status TEXT DEFAULT 'open', closed_ts REAL, exit_price REAL,
    gross_usd REAL, fees_usd REAL, pnl_usd REAL, reason TEXT)""")
db.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
db.commit()


# ---------- HTTP helpers ----------
def get_json(url, params=None, timeout=15):
    r = requests.get(url, params=params or {}, timeout=timeout)
    r.raise_for_status()
    return r.json()


# ---------- Universe ----------
UNIVERSE = []   # list of dicts: {condition_id, question, yes_token, no_token, end_ts, fee_rate}


def category_fee(market):
    tags = " ".join(str(x).lower() for x in (market.get("tags") or [])) + " " + str(market.get("category", "")).lower()
    for key, rate in FEE_RATES.items():
        if key in tags:
            return rate
    return DEFAULT_FEE_RATE


def refresh_universe():
    global UNIVERSE
    try:
        data = get_json(f"{GAMMA}/markets", params={
            "active": "true", "closed": "false", "order": "volume24hr", "ascending": "false", "limit": 200,
        })
    except Exception as e:
        log.warning("Gamma /markets failed: %s", e)
        return
    out = []
    for m in data if isinstance(data, list) else data.get("markets", []):
        try:
            vol = float(m.get("volume24hr") or m.get("volume") or 0)
            if vol < MIN_VOLUME_USD:
                continue
            outcomes = json.loads(m.get("outcomes", "[]")) if isinstance(m.get("outcomes"), str) else m.get("outcomes") or []
            tokens = json.loads(m.get("clobTokenIds", "[]")) if isinstance(m.get("clobTokenIds"), str) else m.get("clobTokenIds") or []
            if len(outcomes) != 2 or len(tokens) != 2:
                continue                                    # binary markets only, for a clean YES/NO signal
            yes_i = 0 if str(outcomes[0]).strip().lower() == "yes" else (1 if str(outcomes[1]).strip().lower() == "yes" else 0)
            end_raw = m.get("endDate") or m.get("end_date_iso") or ""
            end_ts = None
            mm = re.match(r"(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}:\d{2})", str(end_raw))
            if mm:
                end_ts = time.mktime(time.strptime(mm.group(1) + " " + mm.group(2), "%Y-%m-%d %H:%M:%S"))
            out.append({
                "condition_id": m.get("conditionId") or m.get("condition_id"),
                "question": m.get("question", "?")[:60],
                "yes_token": tokens[yes_i], "no_token": tokens[1 - yes_i],
                "end_ts": end_ts, "fee_rate": category_fee(m), "volume": vol,
            })
        except Exception:
            continue
        if len(out) >= TOP_N:
            break
    if out:
        UNIVERSE = out
        log.info("Universe refreshed: %d liquid binary markets", len(UNIVERSE))
    else:
        log.warning("Universe refresh returned 0 usable markets - check Gamma response shape")


# ---------- Indicators (pure python) ----------
def ema_last(values, n):
    a, prev = 2 / (n + 1), None
    for x in values:
        prev = x if prev is None else a * x + (1 - a) * prev
    return prev


def rsi_last(vals, n=14):
    gains = [max(vals[i] - vals[i - 1], 0) for i in range(1, len(vals))]
    losses = [max(vals[i - 1] - vals[i], 0) for i in range(1, len(vals))]
    g, l = ema_last(gains, n), ema_last(losses, n)
    if g is None or l is None or l == 0:
        return 50.0
    return 100 - 100 / (1 + g / l)


# ---------- Market data ----------
def fetch_candles(token_id, minutes=180, fidelity=1):
    """1-minute (default) price points for a token as [(ts, price), ...], oldest first.
    Polymarket moved this endpoint to /v2/prices-history (the old /prices-history now returns
    410 Gone); try v2 first and fall back to v1 in case v2 also needs adjusting later."""
    now = int(time.time())
    params = {"market": token_id, "startTs": now - minutes * 60, "endTs": now, "fidelity": fidelity}
    try:
        data = get_json(f"{CLOB}/v2/prices-history", params=params)
    except requests.HTTPError:
        data = get_json(f"{CLOB}/prices-history", params=params)
    pts = data.get("history", data) if isinstance(data, dict) else data
    out = []
    for p in pts:
        t = p.get("t") or p.get("timestamp")
        v = p.get("p") or p.get("price")
        if t is not None and v is not None:
            out.append((float(t), float(v)))
    return sorted(out)


def fetch_midpoint(token_id):
    d = get_json(f"{CLOB}/midpoint", params={"token_id": token_id})
    return float(d.get("mid", d.get("midpoint")))


def fetch_book(token_id):
    return get_json(f"{CLOB}/book", params={"token_id": token_id})


# ---------- Signal ----------
def analyze(mkt):
    try:
        candles = fetch_candles(mkt["yes_token"])
    except Exception as e:
        log.warning("%s: candle fetch failed (%s)", mkt["question"], e)
        return None
    if len(candles) < BREAKOUT_N + 25:
        return None
    closes = [c[1] for c in candles]
    e9, e21 = ema_last(closes[-30:], 9), ema_last(closes[-30:], 21)
    last = closes[-1]
    trend = "up" if e9 > e21 else "down" if e9 < e21 else None
    if not trend:
        return None
    prior = closes[-(BREAKOUT_N + 1):-1]
    r = rsi_last(closes[-20:])
    side = None
    if trend == "up" and last > max(prior) + MIN_MOVE and last - prior[-1] > 0 and 50 <= r <= 85 and last < 0.93:
        side = "YES"
    elif trend == "down" and last < min(prior) - MIN_MOVE and prior[-1] - last > 0 and 15 <= r <= 50 and last > 0.07:
        side = "NO"                                        # "NO" = buy the NO token, i.e. bet against YES
    if not side:
        return None
    try:
        mid = fetch_midpoint(mkt["yes_token"] if side == "YES" else mkt["no_token"])
    except Exception:
        mid = last if side == "YES" else 1 - last
    sign = 1 if side == "YES" else -1
    entry = mid
    sl = max(0.01, min(0.99, entry - sign * SL_CENTS))
    tp = max(0.01, min(0.99, entry + sign * TP_R * SL_CENTS))
    return {"side": side, "entry": entry, "sl": sl, "tp": tp, "rsi": r, "trend": trend}


# ---------- Paper trading ----------
def balance():
    r = db.execute("SELECT COALESCE(SUM(pnl_usd),0) FROM trades WHERE status='closed'").fetchone()[0]
    return START_BALANCE + r


def open_count():
    return db.execute("SELECT COUNT(*) FROM trades WHERE status='open'").fetchone()[0]


def blocked(condition_id):
    cutoff = time.time() - COOLDOWN_MIN * 60
    return db.execute(
        "SELECT 1 FROM trades WHERE market=? AND (status='open' OR ts>?) LIMIT 1", (condition_id, cutoff)
    ).fetchone() is not None


def fee_cost(fee_rate, entry_price, stake):
    return stake * fee_rate * entry_price * (1 - entry_price)


def open_trade(mkt, sig):
    bal = balance()
    risk_usd = bal * RISK_PCT
    stake = min(risk_usd / SL_CENTS, bal * MAX_STAKE_PCT)
    if stake < MIN_STAKE_USD:
        return
    shares = stake / sig["entry"]
    db.execute(
        "INSERT INTO trades (ts,market,question,token_id,side,entry,sl,tp,stake,shares,end_ts,status) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,'open')",
        (time.time(), mkt["condition_id"], mkt["question"], mkt["yes_token"], sig["side"],
         sig["entry"], sig["sl"], sig["tp"], stake, shares, mkt["end_ts"]))
    db.commit()
    fee = fee_cost(mkt["fee_rate"], sig["entry"], stake)
    send_telegram(
        f"{'🟢' if sig['side'] == 'YES' else '🔴'} <b>OPEN {sig['side']}</b> {mkt['question']} (paper)\n"
        f"Entry: {sig['entry']:.3f} | Stop: {sig['sl']:.3f} | Target: {sig['tp']:.3f}\n"
        f"Stake: ${stake:.2f} ({stake / bal * 100:.1f}% of balance) | Shares: {shares:.1f}\n"
        f"Trend: {sig['trend']} | RSI: {sig['rsi']:.0f} | Est. entry fee: ${fee:.3f}\n"
        f"Balance: ${bal:.2f} | Max hold: {MAX_HOLD_HOURS:g}h\n"
        f"<i>Paper only - Polymarket prices are event probabilities, not a trending chart.</i>")
    log.info("Opened %s %s @ %.3f", sig["side"], mkt["question"], sig["entry"])


def close_trade(row, exit_price, reason):
    tid, ts, market, question, token_id, side, entry, sl, tp, stake, shares, end_ts = row
    mkt = next((m for m in UNIVERSE if m["condition_id"] == market), None)
    fee_rate = mkt["fee_rate"] if mkt else DEFAULT_FEE_RATE
    gross = shares * (exit_price - entry)
    fees = fee_cost(fee_rate, entry, stake) + fee_cost(fee_rate, exit_price, shares * exit_price) + stake * SPREAD_COST_EST
    pnl = gross - fees
    bal_before = balance()
    db.execute(
        "UPDATE trades SET status='closed', closed_ts=?, exit_price=?, gross_usd=?, fees_usd=?, pnl_usd=?, reason=? WHERE id=?",
        (time.time(), exit_price, gross, fees, pnl, reason, tid))
    db.commit()
    label = {"tp": "✅ TARGET", "sl": "❌ STOP", "time": "⏱ TIME EXIT", "safety": "⏰ PRE-RESOLUTION EXIT", "manual": "✋ MANUAL"}[reason]
    send_telegram(
        f"{label} <b>CLOSE {side}</b> {question} (paper)\n"
        f"Entry {entry:.3f} → Exit {exit_price:.3f} | Held {(time.time() - ts) / 60:.0f} min\n"
        f"Gross: {gross:+.2f} | Fees+spread: -{fees:.2f}\n"
        f"<b>Net P&L: {pnl:+.2f} USDT</b> | Balance: ${bal_before:.2f} → ${bal_before + pnl:.2f}")
    log.info("Closed %s %s -> %s %+.2f", side, question, reason, pnl)


def update_open_trades():
    rows = db.execute(
        "SELECT id,ts,market,question,token_id,side,entry,sl,tp,stake,shares,end_ts FROM trades WHERE status='open'"
    ).fetchall()
    now = time.time()
    for row in rows:
        tid, ts, market, question, token_id, side, entry, sl, tp, stake, shares, end_ts = row
        try:
            mkt = next((m for m in UNIVERSE if m["condition_id"] == market), None)
            tok = (mkt["yes_token"] if side == "YES" else mkt["no_token"]) if mkt else token_id
            px = fetch_midpoint(tok)
        except Exception as e:
            log.warning("%s: price check failed (%s)", question, e)
            continue
        sign = 1 if side == "YES" else -1
        hit_sl = sign * (px - sl) <= 0
        hit_tp = sign * (px - tp) >= 0
        if hit_sl:
            close_trade(row, sl, "sl")
        elif hit_tp:
            close_trade(row, tp, "tp")
        elif end_ts and now >= end_ts - MARKET_SAFETY_MIN * 60:
            close_trade(row, px, "safety")
        elif now - ts >= MAX_HOLD_HOURS * 3600:
            close_trade(row, px, "time")


def positions_text():
    rows = db.execute(
        "SELECT question, side, entry, sl, tp, stake, shares, token_id, market FROM trades WHERE status='open'"
    ).fetchall()
    bal = balance()
    if not rows:
        return f"📭 No open paper positions.\nBalance: ${bal:.2f}"
    lines, total = ["📌 <b>Open positions</b>"], 0.0
    for q, side, entry, sl, tp, stake, shares, token_id, market in rows:
        try:
            mkt = next((m for m in UNIVERSE if m["condition_id"] == market), None)
            tok = (mkt["yes_token"] if side == "YES" else mkt["no_token"]) if mkt else token_id
            px = fetch_midpoint(tok)
            pnl = shares * (px - entry)
        except Exception:
            px, pnl = None, 0
        total += pnl
        lines.append(f"\n{'🟢' if side == 'YES' else '🔴'} {side} {q}\n"
                     f"Entry {entry:.3f} | Now {px:.3f if px else 0}\n"
                     f"Stake ${stake:.2f} | Unrealized: {pnl:+.2f}")
    lines.append(f"\n<b>Total unrealized: {total:+.2f}</b> | Balance: ${bal:.2f} | Equity: ${bal + total:.2f}")
    return "\n".join(lines)


def stats_text():
    rows = db.execute("SELECT side, pnl_usd FROM trades WHERE status='closed'").fetchall()
    bal = balance()
    if not rows:
        return f"📊 No closed trades yet. Balance ${bal:.2f}."
    n = len(rows)
    wins = [r[1] for r in rows if r[1] > 0]
    tot = sum(r[1] for r in rows)
    return (f"📊 <b>Polymarket paper stats</b>\n"
            f"Balance: ${bal:.2f} ({(bal / START_BALANCE - 1) * 100:+.1f}%) | Closed: {n} | Open: {open_count()}\n"
            f"Win rate: {len(wins) / n * 100:.0f}% | Net: {tot:+.2f} USDT\n"
            f"<i>{'Only ' + str(n) + ' trades: too few to judge.' if n < 100 else ''}</i>")


def history_text(n=8):
    rows = db.execute("SELECT question, side, reason, pnl_usd FROM trades WHERE status='closed' ORDER BY closed_ts DESC LIMIT ?", (n,)).fetchall()
    if not rows:
        return "🧾 No closed trades yet."
    icons = {"tp": "✅", "sl": "❌", "time": "⏱", "safety": "⏰", "manual": "✋"}
    return "🧾 <b>Last closed</b>\n" + "\n".join(f"{icons.get(r[2], '')} {r[1]} {r[0]}: {r[3]:+.2f}" for r in rows)


HELP = "/ppositions /pstats /phistory /pcloseall /phelp\n<i>Replies take a few seconds.</i>"


# ---------- Telegram ----------
def send_telegram(text):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log.warning("Telegram not configured:\n%s", text)
        return
    try:
        requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
                      json={"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML"}, timeout=15)
    except requests.RequestException as e:
        log.error("Telegram error: %s", e)


def handle_commands():
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        return
    row = db.execute("SELECT v FROM meta WHERE k='tg_offset'").fetchone()
    offset = int(row[0]) if row else 0
    try:
        r = requests.get(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getUpdates",
                         params={"offset": offset, "timeout": 0}, timeout=15).json()
    except Exception as e:
        log.warning("getUpdates failed: %s", e)
        return
    if not r.get("ok"):
        return
    for u in r.get("result", []):
        offset = u["update_id"] + 1
        m = u.get("message") or {}
        if str(m.get("chat", {}).get("id")) != str(TELEGRAM_CHAT_ID) or time.time() - m.get("date", 0) > 3600:
            continue
        text = (m.get("text") or "").strip().lower()
        if not text.startswith("/p"):                  # this bot only answers its own /p... commands
            continue                                   # (plain /stats etc. belong to the crypto bot)
        cmd = text.split()[0].split("@")[0]
        if cmd in ("/ppositions", "/ppos"):
            send_telegram(positions_text())
        elif cmd == "/pstats":
            send_telegram(stats_text())
        elif cmd == "/phistory":
            send_telegram(history_text())
        elif cmd == "/pcloseall":
            rows = db.execute("SELECT id,ts,market,question,token_id,side,entry,sl,tp,stake,shares,end_ts FROM trades WHERE status='open'").fetchall()
            for row in rows:
                try:
                    mkt = next((mk for mk in UNIVERSE if mk["condition_id"] == row[2]), None)
                    tok = (mkt["yes_token"] if row[5] == "YES" else mkt["no_token"]) if mkt else row[4]
                    close_trade(row, fetch_midpoint(tok), "manual")
                except Exception as e:
                    send_telegram(f"⚠️ Could not close {row[3]}: {e}")
        elif cmd == "/phelp":
            send_telegram(HELP)
        # any other /p... command is silently ignored rather than replied to
    db.execute("INSERT OR REPLACE INTO meta VALUES ('tg_offset', ?)", (str(offset),))
    db.commit()


# ---------- Main loop ----------
def scan_once():
    update_open_trades()
    row = db.execute("SELECT v FROM meta WHERE k='universe_ts'").fetchone()
    if not UNIVERSE or not row or time.time() - float(row[0]) > UNIVERSE_REFRESH_SEC:
        refresh_universe()
        db.execute("INSERT OR REPLACE INTO meta VALUES ('universe_ts', ?)", (str(time.time()),))
        db.commit()
    log.info("Scanning %d liquid markets | balance $%.2f", len(UNIVERSE), balance())
    for mkt in UNIVERSE:
        if open_count() >= MAX_OPEN:
            break
        if blocked(mkt["condition_id"]):
            continue
        try:
            sig = analyze(mkt)
            if sig:
                open_trade(mkt, sig)
        except Exception as e:
            log.warning("%s failed: %s", mkt["question"], e)


if __name__ == "__main__":
    if os.getenv("ONCE") == "1":
        scan_once()
        if os.getenv("GITHUB_EVENT_NAME") == "workflow_dispatch":
            send_telegram(f"✅ Manual Polymarket scan complete. {len(UNIVERSE)} markets scanned.")
        sys.exit(0)
    send_telegram(f"✅ Polymarket paper scalper started. Balance ${balance():.2f}.")
    while True:
        try:
            scan_once()
        except Exception as e:
            log.error("Scan failed: %s", e)
        end = time.time() + SCAN_EVERY_SEC
        while time.time() < end:
            try:
                handle_commands()
            except Exception as e:
                log.warning("command check failed: %s", e)
            time.sleep(max(0, min(5, end - time.time())))
