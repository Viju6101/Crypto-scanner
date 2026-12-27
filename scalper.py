"""
Crypto futures SCALPER -> Telegram alerts + automatic paper trading ($50 account).
No real orders are ever placed. Not financial advice.

Universe: top 300 CRYPTO coins by market cap (CoinGecko) as USDT perpetuals, PLUS the exchange's stock perpetuals
  (e.g. TSLAUSDT on Bitget; list in STOCK_TICKERS, turn off with INCLUDE_STOCKS=0). Stablecoins, gold tokens and
  wrapped/staked coins are excluded. Crypto trades also need 3 of the 5 trends (15m, 30m, 1h, 2h, 4h) to agree with the trade direction (the 15m trend
  sets the direction, so it always counts); stock perps use the original rules. Stats are split by crypto vs stock.

Two setups (max hold 4 hours), both need the 15m trend (EMA9 vs EMA21) to agree:
  1. BREAKOUT : SELECTIVE. 5m close breaks the prior 20-candle high/low with a strong body closing near
                the extreme, 1.8x volume, a clearly trending 15m, aligned 5m EMAs, and not over-extended.
  2. PULLBACK : in a trend, price dips to the 5m EMA20 and a confirming candle turns back
                (RSI rising, close above the previous high / below the previous low).
  Stop: max(1.2 x ATR, 0.5% of price). Target: 2R. Time stop: 4h.

Sizing: the account is split into slots. Each trade uses one slot of margin at 25x+ leverage
(the coin's own maximum if lower), so the whole balance (up to MAX_TOTAL_MARGIN) can be at work.
Per-trade risk is capped (1.5% of balance), at most 6 trades in the same direction, a daily loss
cap stops new trades, and liquidation must sit far beyond the stop. Fees + slippage are included.
"""
import os
import sys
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
TOP_N = int(os.getenv("TOP_N", "300"))            # top N coins by MARKET CAP
SCANNED = 0
LEV_MAP = {}          # coin -> max leverage (filled each scan)
LEV_LABEL = ""
SCAN_EVERY_SEC = int(os.getenv("SCAN_EVERY_SEC", "60"))

START_BALANCE = float(os.getenv("START_BALANCE", "50"))
MAX_TOTAL_MARGIN = float(os.getenv("MAX_TOTAL_MARGIN", "0.9"))  # max share of balance used as margin across all open trades
MIN_LEV = int(os.getenv("MIN_LEV", "25"))                   # leverage never goes below this
MAX_LEV = int(os.getenv("MAX_LEV", "75"))                   # automatic upper limit
MARGIN_MODE = os.getenv("MARGIN_MODE", "cross").lower()           # "cross" (whole balance backs all trades) or "isolated"
LAST_SIZING_REASON = ""
LIQ_BUFFER = float(os.getenv("LIQ_BUFFER", "2"))                  # liquidation must be at least this many times farther than the stop
MAX_LIQ_LOSS_PCT = float(os.getenv("MAX_LIQ_LOSS_PCT", "0.10"))  # margin at risk per trade <= 10% of balance
MAX_OPEN = int(os.getenv("MAX_OPEN", "10"))                    # number of margin slots
MAX_SAME_SIDE = int(os.getenv("MAX_SAME_SIDE", "6"))        # max open longs (or shorts) at once: crypto moves together
MAX_RISK_PCT = float(os.getenv("MAX_RISK_PCT", "0.015"))    # max loss per trade at the stop, as % of balance
DAILY_LOSS_PCT = float(os.getenv("DAILY_LOSS_PCT", "0"))      # 0 = no daily loss limit; e.g. 0.10 stops new trades after -10% in a UTC day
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

VOL_WINDOW = int(os.getenv("VOL_WINDOW", "10"))              # candles used as the volume baseline for the pullback setup
BO_N = int(os.getenv("BO_N", "20"))                          # breakout: must clear the prior 20 candles
BO_BODY = float(os.getenv("BO_BODY", "0.55"))                # breakout: strong candle body
BO_CLOSE_POS = float(os.getenv("BO_CLOSE_POS", "0.75"))      # breakout: close in the top (long) / bottom (short) quarter of the candle
BO_VOL = float(os.getenv("BO_VOL", "1.8"))                   # breakout: volume vs prior average
BO_STRETCH = float(os.getenv("BO_STRETCH", "2.5"))           # breakout: max distance from 5m EMA20 in ATRs (no chasing)
BO_TREND_GAP = float(os.getenv("BO_TREND_GAP", "0.001"))     # breakout: 15m EMA9/EMA21 must be at least 0.1% apart
RSI_LOOSEN = float(os.getenv("RSI_LOOSEN", "3"))              # widen every RSI band by this many points on each side
BO_RSI_UP = (55 - RSI_LOOSEN, min(100, 78 + RSI_LOOSEN))
BO_RSI_DOWN = (max(0, 22 - RSI_LOOSEN), 45 + RSI_LOOSEN)
PB_RSI_UP = (45 - RSI_LOOSEN, 65 + RSI_LOOSEN)                # pullback longs: RSI in this band and rising
PB_RSI_DOWN = (35 - RSI_LOOSEN, 55 + RSI_LOOSEN)              # pullback shorts: RSI in this band and falling
SETUPS = [x.strip() for x in os.getenv("SETUPS", "breakout,pullback").split(",")]
PB_BODY = float(os.getenv("PB_BODY", "0.3"))                 # pullback confirmation candle body
PB_VOL = float(os.getenv("PB_VOL", "0.9"))                   # pullback minimum volume ratio
TREND_TTL = int(os.getenv("TREND_TTL", "300"))               # re-check 15m trend at most every 5 min (saves data)
TREND_CACHE = {}
MIN_STOP_PCT = float(os.getenv("MIN_STOP_PCT", "0.005"))      # stop never tighter than 0.5%
SL_ATR = float(os.getenv("SL_ATR", "1.2"))
TP_R = float(os.getenv("TP_R", "2.0"))
EXPIRY_HOURS = float(os.getenv("EXPIRY_HOURS", "4"))
COOLDOWN_MIN = float(os.getenv("COOLDOWN_MIN", "10"))
FEE_RATE = float(os.getenv("FEE_RATE", "0.0006"))             # taker fee per side
FILL_MODE = os.getenv("FILL_MODE", "taker").lower()           # "taker" = market orders (conservative) or "maker" = limit entries/targets
MAKER_FEE = float(os.getenv("MAKER_FEE", "0.0002"))           # maker fee per side (Bitget: 0.02%)
SLIP_TOP = float(os.getenv("SLIP_TOP", "0.0002"))             # est. slippage per side, market-cap rank 1-50
SLIP_MID = float(os.getenv("SLIP_MID", "0.0004"))             # rank 51-150
SLIP_SMALL = float(os.getenv("SLIP_SMALL", "0.0008"))         # rank 151+ (thinner books, wider spreads)
COIN_RANK = {}
INCLUDE_STOCKS = os.getenv("INCLUDE_STOCKS", "1") == "1"
STOCK_TICKERS = set(x.strip().upper() for x in os.getenv("STOCK_TICKERS",
    "TSLA,NVDA,AAPL,MSFT,AMZN,GOOGL,GOOG,META,NFLX,AMD,INTC,ORCL,CRM,ADBE,AVGO,QCOM,MU,PLTR,COIN,MSTR,HOOD,CRCL,"
    "GME,AMC,BABA,NIO,PYPL,SHOP,UBER,DIS,MCD,KO,PEP,WMT,COST,NKE,JPM,BAC,GS,XOM,CVX,PFE,JNJ,LLY,BA,SPY,QQQ,IWM,"
    "SMCI,ARM,TSM,ASML,SNOW,ABNB,RBLX,SOFI,RIVN,LCID,F,GM,T,VZ,CSCO,IBM,TXN,MRVL,PANW,CRWD,NOW,INTU,BKNG,LMT,RTX,GE,CAT,MMM,UNH").split(","))
SLIP_STOCK = float(os.getenv("SLIP_STOCK", "0.0006"))         # est. slippage per side for stock perps (thinner books)
MAX_STOCK_OPEN = int(os.getenv("MAX_STOCK_OPEN", "3"))        # max stock perps open at once
HTF_FILTER = os.getenv("HTF_FILTER", "1") == "1"              # crypto trades need MIN_TF_AGREE of the 5 timeframes to agree
MIN_TF_AGREE = int(os.getenv("MIN_TF_AGREE", "5"))            # of 15m, 30m, 1h, 2h, 4h (15m always counts; 5 = all must agree)
MAX_CRYPTO_PER_HOUR = int(os.getenv("MAX_CRYPTO_PER_HOUR", "0"))   # optional hard cap on new crypto trades per hour (0 = off)
MAX_STOCK_PER_HOUR = int(os.getenv("MAX_STOCK_PER_HOUR", "0"))     # optional hard cap on new stock trades per hour (0 = off)
STOCK_SYMBOLS = set()
HTF_CACHE = {}
STOCK_COUNT = 0
TF_MS = 5 * 60 * 1000

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("scalper")

ex = getattr(ccxt, EXCHANGE)({"enableRateLimit": True, "options": {"defaultType": "swap"}})

# ---------- Database ----------
db = sqlite3.connect(os.getenv("DB_PATH", "scalp.db"))
db.execute(
    """CREATE TABLE IF NOT EXISTS trades (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts REAL, symbol TEXT, side TEXT,
        entry REAL, sl REAL, tp REAL,
        qty REAL, notional REAL, leverage INTEGER, margin REAL, risk_usd REAL,
        bar_close_ms REAL, setup TEXT, asset TEXT DEFAULT 'crypto',
        status TEXT DEFAULT 'open',
        closed_ts REAL, exit_price REAL, exit_notional REAL,
        gross_usd REAL, fees_usd REAL, pnl_usd REAL)"""
)
db.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
_tcols = {r[1] for r in db.execute("PRAGMA table_info(trades)")}
if "setup" not in _tcols:                                                     # upgrade older databases
    db.execute("ALTER TABLE trades ADD COLUMN setup TEXT")
if "asset" not in _tcols:
    db.execute("ALTER TABLE trades ADD COLUMN asset TEXT DEFAULT 'crypto'")
db.commit()


def balance():
    r = db.execute(
        "SELECT COALESCE(SUM(pnl_usd),0) FROM trades WHERE status IN ('tp','sl','expired','manual')"
    ).fetchone()[0]
    return START_BALANCE + r


def today_pnl():
    day_start = time.time() - (time.time() % 86400)  # UTC midnight
    return db.execute(
        "SELECT COALESCE(SUM(pnl_usd),0) FROM trades WHERE status IN ('tp','sl','expired','manual') AND closed_ts>=?",
        (day_start,),
    ).fetchone()[0]


def open_count():
    return db.execute("SELECT COUNT(*) FROM trades WHERE status='open'").fetchone()[0]


def open_margin():
    return db.execute("SELECT COALESCE(SUM(margin),0) FROM trades WHERE status='open'").fetchone()[0]


def side_notional(side):
    return db.execute("SELECT COALESCE(SUM(notional),0) FROM trades WHERE status='open' AND side=?", (side,)).fetchone()[0]


def stock_open():
    return db.execute("SELECT COUNT(*) FROM trades WHERE status='open' AND asset='stock'").fetchone()[0]


def hour_count(asset):
    return db.execute("SELECT COUNT(*) FROM trades WHERE asset=? AND ts>?", (asset, time.time() - 3600)).fetchone()[0]


def side_count(side):
    return db.execute("SELECT COUNT(*) FROM trades WHERE status='open' AND side=?", (side,)).fetchone()[0]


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


def ema_series(values, n):
    a, out, prev = 2 / (n + 1), [], None
    for x in values:
        prev = x if prev is None else a * x + (1 - a) * prev
        out.append(prev)
    return out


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
        pages = math.ceil(TOP_N / 250)                      # CoinGecko returns at most 250 coins per page
        per_page = math.ceil(TOP_N / pages)
        data = []
        for page in range(1, pages + 1):
            part = requests.get(
                "https://api.coingecko.com/api/v3/coins/markets",
                params={"vs_currency": "usd", "order": "market_cap_desc", "per_page": per_page, "page": page},
                timeout=20,
            ).json()
            if not isinstance(part, list):                  # e.g. rate-limit message
                raise ValueError(str(part)[:80])
            data += part
            if page < pages:
                time.sleep(2)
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


def side_cost(symbol):
    """Fee + estimated slippage per side; thinner (lower market-cap) coins get higher slippage."""
    if not COIN_RANK:
        try:
            for i, c in enumerate(mcap_coins(), 1):
                COIN_RANK[c] = i
        except Exception:
            pass
    if symbol in STOCK_SYMBOLS:
        return FEE_RATE + SLIP_STOCK
    rank = COIN_RANK.get(norm_base(symbol.split("/")[0]), 999)
    slip = SLIP_TOP if rank <= 50 else SLIP_MID if rank <= 150 else SLIP_SMALL
    return FEE_RATE + slip


def trade_costs(symbol, notional, exit_notional, status):
    """(exchange fees, slippage allowance) in USDT for one round trip.
    taker mode : market orders both ways -> taker fee + slippage on both sides.
    maker mode : limit entry and limit target -> maker fee, no slippage; stops / time exits / manual closes
                 are market-type exits -> taker fee + slippage on the exit."""
    slip_rate = side_cost(symbol) - FEE_RATE
    if FILL_MODE == "maker":
        fee = notional * MAKER_FEE
        if status == "tp":
            return fee + exit_notional * MAKER_FEE, 0.0
        return fee + exit_notional * FEE_RATE, exit_notional * slip_rate
    return (notional + exit_notional) * FEE_RATE, (notional + exit_notional) * slip_rate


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


def _is_stock_market(m, base, crypto_set):
    info = m.get("info") or {}
    flagged = str(info.get("isRwa", "")).lower() in ("yes", "true", "1")      # exchange flag, if it provides one
    return flagged or (base in STOCK_TICKERS and base not in crypto_set)


def top_symbols():
    """Stock perps first (few), then the top-N crypto coins in market-cap order."""
    coins = mcap_coins()
    if not coins:
        log.warning("No market-cap list available; skipping scan (will retry next run)")
        return []
    COIN_RANK.clear()
    COIN_RANK.update({c: i for i, c in enumerate(coins, 1)})
    ex.load_markets()
    crypto_set = set(coins)
    by_base, stock_syms = {}, []
    for sym, m in ex.markets.items():
        if not (m.get("swap") and m.get("linear") and m.get("quote") == "USDT" and m.get("active", True)):
            continue
        base = norm_base(m["base"])
        if _is_stock_market(m, base, crypto_set):
            stock_syms.append(sym)
            continue
        by_base.setdefault(base, sym)
    stocks = sorted(set(stock_syms)) if INCLUDE_STOCKS else []
    STOCK_SYMBOLS.clear()
    STOCK_SYMBOLS.update(stocks)
    return stocks + [by_base[c] for c in coins if c in by_base]    # crypto keeps market-cap order


def _agg_bars(candles, per, tf_ms):
    """Combine `per` consecutive candles into one bar (e.g. two 1h candles -> one 2h bar); complete bars only."""
    span, groups = per * tf_ms, {}
    for c in candles:
        groups.setdefault(c[0] // span, []).append(c)
    out = []
    for k in sorted(groups):
        g = groups[k]
        if len(g) == per:
            out.append([k * span, g[0][1], max(x[2] for x in g), min(x[3] for x in g), g[-1][4], sum(x[5] for x in g)])
    return out


def htf_trends(sym):
    """Trends for 30m, 1h, 2h, 4h (cached 5 minutes). Fetched only after a signal fires, to save data.
    The 2h trend is built from 1h candles, so it works on exchanges without a 2h chart."""
    hit = HTF_CACHE.get(sym)
    if hit and time.time() - hit[0] < 300:
        return hit[1]
    h1 = get_df(sym, "1h", limit=130)
    t = {
        "30m": trend_info(get_df(sym, "30m", limit=60))[0],
        "1h": trend_info(h1[-60:])[0],
        "2h": trend_info(_agg_bars(h1, 2, 3600000)[-60:])[0],
        "4h": trend_info(get_df(sym, "4h", limit=60))[0],
    }
    HTF_CACHE[sym] = (time.time(), t)
    return t


def tf_agree(sym, side, trend15):
    """(number of the 5 timeframes agreeing with the trade direction, {timeframe: trend})."""
    want = "up" if side == "LONG" else "down"
    votes = dict({"15m": trend15}, **htf_trends(sym))
    return sum(1 for v in votes.values() if v == want), votes


# ---------- Position sizing ----------
def size_position(entry, sl, equity, symbol):
    """One margin slot per trade at >= MIN_LEV leverage; risk per trade capped; exchange minimum respected.
    Sets LAST_SIZING_REASON when it returns None (used by /why)."""
    global LAST_SIZING_REASON

    def no(reason):
        global LAST_SIZING_REASON
        LAST_SIZING_REASON = reason
        return None

    side = "LONG" if sl < entry else "SHORT"
    stop_pct = abs(entry - sl) / entry
    base = norm_base(symbol.split("/")[0])
    min_n = MIN_OVERRIDES.get(base, MIN_NOTIONAL) * MIN_BUFFER
    coin_max = LEV_OVERRIDES.get(base) or LEV_MAP.get(base)   # None = unknown
    floor_lev, cap_lev = MIN_LEV, MAX_LEV
    if coin_max:                                    # coins that can't do 25x use their own maximum
        floor_lev, cap_lev = min(MIN_LEV, int(coin_max)), min(MAX_LEV, int(coin_max))
    budget = equity * MAX_TOTAL_MARGIN
    free_margin = budget - open_margin()
    slot = budget / MAX_OPEN
    if free_margin < slot * 0.5:
        return no(f"not enough free margin (${free_margin:.2f} left of ${budget:.2f})")
    slot = min(slot, free_margin)
    risk_cap = equity * MAX_RISK_PCT
    lev = floor_lev
    notional = min(slot * lev, risk_cap / stop_pct)
    if notional < min_n:                            # too small to place: raise leverage to reach the exchange minimum
        lev = max(floor_lev, math.ceil(min_n / slot))
        notional = min_n
        if lev > cap_lev:
            return no(f"{base} needs ${min_n:.0f} minimum order: would need {lev}x but max is {cap_lev}x")
        if notional * stop_pct > risk_cap:
            return no(f"{base} minimum order ${min_n:.0f} with a {stop_pct * 100:.2f}% stop risks ${notional * stop_pct:.2f}, above the ${risk_cap:.2f} per-trade cap")
    margin = notional / lev
    if MARGIN_MODE == "cross":                      # whole balance backs every trade; judge liquidation at account level
        worst = side_notional(side) + notional      # all same-direction trades moving against us together
        liq_dist = equity / worst - 0.005
    else:
        if margin > equity * MAX_LIQ_LOSS_PCT:
            return no(f"margin ${margin:.2f} is above {MAX_LIQ_LOSS_PCT * 100:.0f}% of balance")
        liq_dist = 1 / lev - 0.005                  # rough liquidation distance (isolated margin)
    if liq_dist < LIQ_BUFFER * stop_pct:            # liquidation must be well beyond the stop
        return no(f"liquidation only {liq_dist * 100:.1f}% away vs a {stop_pct * 100:.2f}% stop")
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
def trend_info(m15):
    """Returns (trend, gap): trend is 'up', 'down' or None; gap = EMA9/EMA21 separation as a fraction of price."""
    if len(m15) < 45:
        return None, 0.0
    closes = [c[4] for c in m15]
    e_fast, e_slow = ema_last(closes, 9), ema_last(closes, 21)
    gap = abs(e_fast - e_slow) / closes[-1]
    if e_fast > e_slow and closes[-1] > e_fast:
        return "up", gap
    if e_fast < e_slow and closes[-1] < e_fast:
        return "down", gap
    return None, gap


def trend_of(m15):
    return trend_info(m15)[0]


def get_trend(symbol):
    """15m trend and strength, cached for TREND_TTL seconds to save data."""
    hit = TREND_CACHE.get(symbol)
    if hit and time.time() - hit[0] < TREND_TTL:
        return hit[1], hit[2]
    trend, gap = trend_info(get_df(symbol, "15m", limit=60))
    TREND_CACHE[symbol] = (time.time(), trend, gap)
    return trend, gap


def analyze(symbol):
    trend, gap = get_trend(symbol)
    if not trend:
        return None
    raw5 = get_raw(symbol, "5m", limit=80)
    m5, forming = raw5[:-1], raw5[-1]
    return evaluate(symbol, trend, gap, m5, float(forming[4]), int(forming[0]))


def evaluate(symbol, trend, gap, m5, px, forming_ts):
    """Pure signal logic (no network): used by the live bot and by backtest.py.
    m5 = closed 5m candles, px = current price (entry), forming_ts = open time of the current candle."""
    if len(m5) < 40:
        return None
    last, prev = m5[-1], m5[-2]
    prior = m5[-(VOL_WINDOW + 1):-1]
    prior_bo = m5[-(BO_N + 1):-1]
    _, o, h, l, c, v = last
    rng = h - l
    avg_vol = sum(x[5] for x in prior) / len(prior)
    avg_vol_bo = sum(x[5] for x in prior_bo) / len(prior_bo)
    if rng <= 0 or avg_vol <= 0 or avg_vol_bo <= 0:
        return None
    body = (c - o) / rng
    vol_ratio = v / avg_vol
    vol_bo = v / avg_vol_bo
    close_pos = (c - l) / rng                           # 1 = closed at the high, 0 = at the low
    closes5 = [x[4] for x in m5]
    r_now, r_prev = rsi_last(closes5), rsi_last(closes5[:-1])
    a = atr_last(m5)
    if not a or a <= 0:
        return None
    ema20s = ema_series(closes5, 20)
    ema9 = ema_last(closes5, 9)
    stretch = abs(c - ema20s[-1]) / a

    side, setup = None, None
    if "breakout" in SETUPS and gap >= BO_TREND_GAP:
        if (trend == "up" and c > max(x[2] for x in prior_bo) and body >= BO_BODY
                and close_pos >= BO_CLOSE_POS and vol_bo >= BO_VOL
                and BO_RSI_UP[0] <= r_now <= BO_RSI_UP[1]
                and stretch <= BO_STRETCH and ema9 > ema20s[-1]):
            side, setup = "LONG", "breakout"
        elif (trend == "down" and c < min(x[3] for x in prior_bo) and body <= -BO_BODY
                and close_pos <= 1 - BO_CLOSE_POS and vol_bo >= BO_VOL
                and BO_RSI_DOWN[0] <= r_now <= BO_RSI_DOWN[1]
                and stretch <= BO_STRETCH and ema9 < ema20s[-1]):
            side, setup = "SHORT", "breakout"
    if not side and "pullback" in SETUPS:
        window = range(len(m5) - 6, len(m5) - 1)        # the 5 candles before the last one
        if trend == "up":
            touched = any(m5[i][3] <= ema20s[i] for i in window)
            if (touched and c > ema9 and c > ema20s[-1] and body >= PB_BODY and c > prev[2]
                    and PB_RSI_UP[0] <= r_now <= PB_RSI_UP[1] and r_now > r_prev and vol_ratio >= PB_VOL):
                side, setup = "LONG", "pullback"
        else:
            touched = any(m5[i][2] >= ema20s[i] for i in window)
            if (touched and c < ema9 and c < ema20s[-1] and body <= -PB_BODY and c < prev[3]
                    and PB_RSI_DOWN[0] <= r_now <= PB_RSI_DOWN[1] and r_now < r_prev and vol_ratio >= PB_VOL):
                side, setup = "SHORT", "pullback"
    if not side:
        return None

    risk_dist = max(SL_ATR * a, px * MIN_STOP_PCT)
    if abs(px - c) > 0.5 * risk_dist:                   # price already ran away: skip stale signal
        return None
    sign = 1 if side == "LONG" else -1
    return {
        "symbol": symbol, "side": side, "setup": setup, "entry": px,
        "sl": px - sign * risk_dist,
        "tp": px + sign * TP_R * risk_dist,
        "rsi": float(r_now), "vol_ratio": float(vol_ratio), "trend": trend,
        "bar_close_ms": int(forming_ts) + TF_MS,         # judge exits from the next candle on
        "atr": float(a), "body": float(body), "signal_close": float(c),
    }


# ---------- Paper trading ----------
def open_trade(s, pos):
    db.execute(
        "INSERT INTO trades (ts,symbol,side,entry,sl,tp,qty,notional,leverage,margin,risk_usd,bar_close_ms,setup,asset,status) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,'open')",
        (time.time(), s["symbol"], s["side"], s["entry"], s["sl"], s["tp"], pos["qty"],
         pos["notional"], pos["leverage"], pos["margin"], pos["risk_usd"], s["bar_close_ms"], s.get("setup"), s.get("asset", "crypto")),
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
            fee_usd, slip_usd = trade_costs(sym, notional, exit_notional, status)
            fees = fee_usd + slip_usd
            pnl = gross - fees
            bal_before = balance()
            db.execute(
                "UPDATE trades SET status=?, closed_ts=?, exit_price=?, exit_notional=?, "
                "gross_usd=?, fees_usd=?, pnl_usd=? WHERE id=?",
                (status, now, exit_px, exit_notional, gross, fees, pnl, tid),
            )
            db.commit()
            send_telegram(fmt_close(sym, side, status, entry, exit_px, notional, exit_notional,
                                    lev, margin, gross, fees, pnl, bal_before, balance(), now - ts, slip_usd))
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
    if FILL_MODE == "maker":
        tp_cost = pos["notional"] * 2 * MAKER_FEE
        sl_fee, sl_slip = trade_costs(s["symbol"], pos["notional"], pos["notional"], "sl")
        costs_line = (f"Est. costs: ${tp_cost:.2f} if the target fills (limit exit) | "
                      f"${sl_fee + sl_slip:.2f} if stopped (taker fee + slippage)")
    else:
        fees = pos["notional"] * 2 * side_cost(s["symbol"])
        fee_part = pos["notional"] * 2 * FEE_RATE          # what the exchange charges (taker, both sides)
        costs_line = f"Est. costs: ${fee_part:.2f} exchange fees + ${fees - fee_part:.2f} slippage allowance"
    liq_px = s["entry"] * (1 - sign * pos["liq_dist"])
    if not pos.get("coin_max"):
        lev_note = " (coin max leverage unverified)"
    elif pos["coin_max"] < MIN_LEV:
        lev_note = f" (this coin's max is {pos['coin_max']:g}x)"
    else:
        lev_note = ""
    return (
        f"{icon} <b>OPEN {s['side']}</b> {s['symbol']} (paper) [{s.get('setup', '')}{' | stock' if s.get('asset') == 'stock' else ''}]\n"
        f"Entry: <code>{s['entry']:.6g}</code>\n"
        f"Stop: <code>{s['sl']:.6g}</code> ({-stop_pct:.2f}%)\n"
        f"Target: <code>{s['tp']:.6g}</code> ({stop_pct * TP_R:+.2f}%)\n"
        f"\n"
        f"<b>Position: ${pos['notional']:.2f} USDT</b> (qty {pos['qty']:.5g})\n"
        f"<b>Leverage: {pos['leverage']}x</b> | Margin: ${pos['margin']:.2f}{lev_note}\n"
        f"Est. liquidation ({MARGIN_MODE}): <code>{liq_px:.6g}</code> ({pos['liq_dist'] * 100:.1f}% away)\n"
        f"Risk: -${pos['risk_usd']:.2f} ({pos['risk_usd'] / bal * 100:.1f}%) | Reward: +${reward:.2f} \n"
        f"{costs_line}\n"
        f"Margin in use: ${open_margin():.2f} of ${bal * MAX_TOTAL_MARGIN:.2f} cap\n"
        f"Balance: ${bal:.2f} | Max hold: {EXPIRY_HOURS:g}h\n"
        f"Trend 15m: {s['trend']} | RSI: {s['rsi']:.0f} | Vol: {s['vol_ratio']:.1f}x\n"
        + (f"Timeframes: {s['tf']}\n" if s.get("tf") else "") +
        f"<i>Set margin mode to {MARGIN_MODE.capitalize()} on the exchange and place the stop right away.</i>"
    )


def fmt_close(sym, side, status, entry, exit_px, notional, exit_notional, lev, margin,
              gross, fees, pnl, bal_before, bal_after, held_sec, slip=None):
    if slip is None:
        slip = fees - (notional + exit_notional) * FEE_RATE
    label = {"tp": "✅ TARGET HIT", "sl": "❌ STOP HIT", "expired": "⏱ TIME EXIT", "manual": "✋ MANUAL CLOSE"}[status]
    return (
        f"{label} <b>CLOSE {side}</b> {sym} (paper)\n"
        f"Entry: <code>{entry:.6g}</code> → Exit: <code>{exit_px:.6g}</code> ({held_sec / 60:.0f} min)\n"
        f"\n"
        f"<b>Position at open: ${notional:.2f} USDT</b>\n"
        f"<b>Position at close: ${exit_notional:.2f} USDT</b>\n"
        f"Leverage: {lev}x | Margin: ${margin:.2f}\n"
        f"Gross: {gross:+.2f} | Fees: -{fees - slip:.2f} | Slippage est.: -{slip:.2f}\n"
        f"<b>Net P&L: {pnl:+.2f} USDT</b>\n"
        f"Balance: ${bal_before:.2f} → <b>${bal_after:.2f}</b>"
    )


def stats_text():
    rows = db.execute(
        "SELECT side, pnl_usd, fees_usd, status, COALESCE(setup,'breakout'), COALESCE(asset,'crypto') FROM trades WHERE status IN ('tp','sl','expired','manual')"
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
    for asset in sorted({r[5] for r in rows}):
        sub = [r for r in rows if r[5] == asset]
        lines.append(f"{asset}: {len(sub)} trades, {sum(1 for r in sub if r[1] > 0) / len(sub) * 100:.0f}% win, {sum(r[1] for r in sub):+.2f} net")
    for setup in sorted({r[4] for r in rows}):
        sub = [r for r in rows if r[4] == setup]
        lines.append(f"{setup}: {len(sub)} trades, {sum(1 for r in sub if r[1] > 0) / len(sub) * 100:.0f}% win, {sum(r[1] for r in sub):+.2f} net")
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
        pnl = sign * (px - entry) * qty - sum(trade_costs(sym, notional, value_now, "manual"))   # after est. costs if closed now
        age_min = (time.time() - ts) / 60
        total_pnl += pnl
        total_margin += margin
        total_value += value_now
        icon = "🟢" if side == "LONG" else "🔴"
        lines.append(
            f"\n{icon} <b>{side}</b> {sym}{' 📈stock' if sym in STOCK_SYMBOLS else ''} | {lev}x\n"
            f"Now: <code>{px:.6g}</code> (entry <code>{entry:.6g}</code>)\n"
            f"Position value: ${value_now:.2f} (opened ${notional:.2f})\n"
            f"<b>Unrealized: {pnl:+.2f} USDT</b> ({pnl / margin * 100:+.1f}% of margin)\n"
            f"Stop <code>{sl:.6g}</code> | Target <code>{tp:.6g}</code>\n"
            f"Open {fmt_duration(age_min)} | time exit in {fmt_duration(EXPIRY_HOURS * 60 - age_min)}"
        )
    lines.append(
        f"\n<b>Total unrealized: {total_pnl:+.2f} USDT</b>\n"
        f"Positions: ${total_value:.2f} | Margin used: ${total_margin:.2f}\n"
        f"Balance: ${bal:.2f} | Equity: ${bal + total_pnl:.2f}\n"
        f"<i>/close COIN, /closeall, /be COIN, /sl COIN PRICE, /tp COIN PRICE</i>"
    )
    return "\n".join(lines)


def history_text(n=8):
    rows = db.execute(
        "SELECT symbol, side, status, pnl_usd, notional, leverage, closed_ts FROM trades "
        "WHERE status IN ('tp','sl','expired','manual') ORDER BY closed_ts DESC LIMIT ?", (n,)
    ).fetchall()
    if not rows:
        return "🧾 No closed trades yet."
    icons = {"tp": "✅", "sl": "❌", "expired": "⏱", "manual": "✋"}
    lines = [f"🧾 <b>Last {len(rows)} closed trades</b>"]
    for sym, side, status, pnl, notional, lev, cts in rows:
        lines.append(f"{icons[status]} {side} {sym}: {pnl:+.2f} USDT (${notional:.0f} at {lev}x)")
    return "\n".join(lines)


def explain(coin):
    """/why BTC : shows, check by check, why a coin is (not) producing a trade right now."""
    coin = norm_base(coin.strip())
    ok = lambda b: "✅" if b else "❌"
    lines = [f"🔍 <b>Why no {coin} trade?</b> ({EXCHANGE})"]
    try:
        ex.load_markets()
        coins = mcap_coins()
        lines.append(f"{ok(coin in coins)} In the top {TOP_N} by market cap list (stablecoins etc. excluded)")
        sym = next((k for k, m in ex.markets.items() if m.get("swap") and m.get("linear")
                    and m.get("quote") == "USDT" and m.get("active", True) and norm_base(m["base"]) == coin), None)
        if not sym:
            lines.append(f"❌ {EXCHANGE} has no USDT perpetual for {coin}, so it can't be scanned here")
            return "\n".join(lines)
        lines.append(f"{ok(not blocked(sym))} Not already open or in cooldown ({COOLDOWN_MIN:g} min)")
        lines.append(f"{ok(open_count() < MAX_OPEN)} Free slot ({open_count()}/{MAX_OPEN} open)")

        trend, gap = trend_info(get_df(sym, "15m", limit=60))
        if not trend:
            lines.append("❌ 15m trend: none (EMA9/EMA21 flat or price on the wrong side). No setup is even considered.")
            return "\n".join(lines)
        lines.append(f"✅ 15m trend: {trend}")
        if not STOCK_SYMBOLS:
            top_symbols()                                   # fills STOCK_SYMBOLS
        if HTF_FILTER and sym not in STOCK_SYMBOLS:
            n_agree, votes = tf_agree(sym, "LONG" if trend == "up" else "SHORT", trend)
            lines.append("<b>Timeframe trends</b> (crypto needs " + str(MIN_TF_AGREE) + " of 5 to agree):")
            lines += [f"{ok(v == trend)} {k}: {v or 'none'}" for k, v in votes.items()]
            lines.append(f"{ok(n_agree >= MIN_TF_AGREE)} {n_agree} of 5 agree")
        if side_count("LONG" if trend == "up" else "SHORT") >= MAX_SAME_SIDE:
            lines.append(f"❌ Already {MAX_SAME_SIDE} trades in this direction")

        raw5 = get_raw(sym, "5m", limit=80)
        m5, forming = raw5[:-1], raw5[-1]
        last, prev = m5[-1], m5[-2]
        prior = m5[-(VOL_WINDOW + 1):-1]
        prior_bo = m5[-(BO_N + 1):-1]
        _, o, h, l, c, v = last
        rng = (h - l) or 1e-12
        body = (c - o) / rng
        vol_ratio = v / (sum(x[5] for x in prior) / len(prior))
        vol_bo = v / (sum(x[5] for x in prior_bo) / len(prior_bo))
        close_pos = (c - l) / rng
        closes5 = [x[4] for x in m5]
        r_now, r_prev = rsi_last(closes5), rsi_last(closes5[:-1])
        a = atr_last(m5)
        e20 = ema_series(closes5, 20)
        e9 = ema_last(closes5, 9)
        stretch = abs(c - e20[-1]) / a
        px = float(forming[4])
        risk_dist = max(SL_ATR * a, px * MIN_STOP_PCT)
        lines.append(f"ℹ️ 5m ATR {a / c * 100:.2f}% of price, stop would be {risk_dist / px * 100:.2f}%")
        up = trend == "up"
        window = range(len(m5) - 6, len(m5) - 1)
        lines.append("<b>Breakout setup</b> (all must pass):")
        if up:
            hi = max(x[2] for x in prior_bo)
            checks = [
                (gap >= BO_TREND_GAP, f"15m trend strength {gap * 100:.2f}% (need ≥ {BO_TREND_GAP * 100:.2f}%)"),
                (c > hi, f"close {c:.6g} above {BO_N}-candle high {hi:.6g}"),
                (body >= BO_BODY, f"body {body:.2f} (need ≥ {BO_BODY})"),
                (close_pos >= BO_CLOSE_POS, f"close near the high: {close_pos:.2f} (need ≥ {BO_CLOSE_POS})"),
                (vol_bo >= BO_VOL, f"volume {vol_bo:.2f}x (need ≥ {BO_VOL}x)"),
                (BO_RSI_UP[0] <= r_now <= BO_RSI_UP[1], f"RSI {r_now:.0f} (need {BO_RSI_UP[0]:g} to {BO_RSI_UP[1]:g})"),
                (stretch <= BO_STRETCH, f"stretch {stretch:.1f} ATR (need ≤ {BO_STRETCH})"),
                (e9 > e20[-1], "5m EMA9 above EMA20"),
            ]
        else:
            lo = min(x[3] for x in prior_bo)
            checks = [
                (gap >= BO_TREND_GAP, f"15m trend strength {gap * 100:.2f}% (need ≥ {BO_TREND_GAP * 100:.2f}%)"),
                (c < lo, f"close {c:.6g} below {BO_N}-candle low {lo:.6g}"),
                (body <= -BO_BODY, f"body {body:.2f} (need ≤ -{BO_BODY})"),
                (close_pos <= 1 - BO_CLOSE_POS, f"close near the low: {close_pos:.2f} (need ≤ {1 - BO_CLOSE_POS:.2f})"),
                (vol_bo >= BO_VOL, f"volume {vol_bo:.2f}x (need ≥ {BO_VOL}x)"),
                (BO_RSI_DOWN[0] <= r_now <= BO_RSI_DOWN[1], f"RSI {r_now:.0f} (need {BO_RSI_DOWN[0]:g} to {BO_RSI_DOWN[1]:g})"),
                (stretch <= BO_STRETCH, f"stretch {stretch:.1f} ATR (need ≤ {BO_STRETCH})"),
                (e9 < e20[-1], "5m EMA9 below EMA20"),
            ]
        lines += [f"{ok(p)} {t}" for p, t in checks]
        lines.append("<b>Pullback setup</b> (all must pass):")
        if up:
            touched = any(m5[i][3] <= e20[i] for i in window)
            checks = [
                (touched, "price dipped to the 5m EMA20 in the last 5 candles"),
                (c > e9 and c > e20[-1], "close back above EMA9 and EMA20"),
                (body >= PB_BODY, f"body {body:.2f} (need ≥ {PB_BODY})"),
                (c > prev[2], "close above the previous candle's high"),
                (PB_RSI_UP[0] <= r_now <= PB_RSI_UP[1] and r_now > r_prev, f"RSI {r_now:.0f} ({PB_RSI_UP[0]:g} to {PB_RSI_UP[1]:g} and rising from {r_prev:.0f})"),
                (vol_ratio >= PB_VOL, f"volume {vol_ratio:.2f}x (need ≥ {PB_VOL}x)"),
            ]
        else:
            touched = any(m5[i][2] >= e20[i] for i in window)
            checks = [
                (touched, "price rose to the 5m EMA20 in the last 5 candles"),
                (c < e9 and c < e20[-1], "close back below EMA9 and EMA20"),
                (body <= -PB_BODY, f"body {body:.2f} (need ≤ -{PB_BODY})"),
                (c < prev[3], "close below the previous candle's low"),
                (PB_RSI_DOWN[0] <= r_now <= PB_RSI_DOWN[1] and r_now < r_prev, f"RSI {r_now:.0f} ({PB_RSI_DOWN[0]:g} to {PB_RSI_DOWN[1]:g} and falling from {r_prev:.0f})"),
                (vol_ratio >= PB_VOL, f"volume {vol_ratio:.2f}x (need ≥ {PB_VOL}x)"),
            ]
        lines += [f"{ok(p)} {t}" for p, t in checks]
        sl = px - risk_dist if up else px + risk_dist
        pos = size_position(px, sl, balance(), sym)
        if pos:
            lines.append(f"✅ Sizing: ${pos['notional']:.0f} position at {pos['leverage']}x (margin ${pos['margin']:.2f})")
        else:
            lines.append(f"❌ Sizing blocked: {LAST_SIZING_REASON}")
        lines.append("<i>A trade opens only if one whole setup passes AND sizing is OK.</i>")
    except Exception as e:
        lines.append(f"⚠️ Could not finish the check: {str(e)[:100]}")
    return "\n".join(lines)


# ---------- Manual control: close early, move stop / target ----------
def _open_rows(coin=None):
    rows = db.execute(
        "SELECT id, symbol, side, entry, sl, tp, qty, notional, leverage, margin, ts "
        "FROM trades WHERE status='open' ORDER BY ts"
    ).fetchall()
    if coin:
        rows = [r for r in rows if norm_base(r[1].split("/")[0]) == norm_base(coin)]
    return rows


def _last_price(sym):
    return float(ex.fetch_ticker(sym)["last"])


def _close_now(row, px):
    """Close one paper trade at price px. Returns (detailed message, net pnl)."""
    tid, sym, side, entry, sl, tp, qty, notional, lev, margin, ts = row
    sign = 1 if side == "LONG" else -1
    exit_notional = qty * px
    gross = sign * (px - entry) * qty
    fee_usd, slip_usd = trade_costs(sym, notional, exit_notional, "manual")
    fees = fee_usd + slip_usd
    pnl = gross - fees
    before = balance()
    db.execute(
        "UPDATE trades SET status='manual', closed_ts=?, exit_price=?, exit_notional=?, "
        "gross_usd=?, fees_usd=?, pnl_usd=? WHERE id=?",
        (time.time(), px, exit_notional, gross, fees, pnl, tid),
    )
    db.commit()
    return fmt_close(sym, side, "manual", entry, px, notional, exit_notional, lev, margin,
                     gross, fees, pnl, before, balance(), time.time() - ts, slip_usd), pnl


def close_command(rows, title):
    """Close several trades and answer with one compact message."""
    if not rows:
        return "No matching open positions."
    lines, total = [f"✋ <b>{title}</b>"], 0.0
    for row in rows:
        try:
            _, pnl = _close_now(row, _last_price(row[1]))
            total += pnl
            lines.append(f"{'🟢' if row[2] == 'LONG' else '🔴'} {row[2]} {row[1]}: {pnl:+.2f} USDT")
        except Exception as e:
            lines.append(f"⚠️ {row[1]}: could not close ({str(e)[:60]})")
    lines.append(f"<b>Net: {total:+.2f} USDT</b> | Balance: ${balance():.2f}")
    return "\n".join(lines)


def close_one(coin):
    rows = _open_rows(coin)
    if not rows:
        names = ", ".join(norm_base(r[1].split("/")[0]) for r in _open_rows()) or "none"
        return f"No open position for {coin.upper()}. Open now: {names}"
    try:
        msg, _ = _close_now(rows[0], _last_price(rows[0][1]))
        return msg
    except Exception as e:
        return f"⚠️ Could not close {coin.upper()}: {str(e)[:80]}"


def move_level(coin, which, price):
    """which = 'sl' or 'tp'. The new level must sit on the correct side of the current price."""
    rows = _open_rows(coin)
    if not rows:
        return f"No open position for {coin.upper()}."
    tid, sym, side, entry = rows[0][0], rows[0][1], rows[0][2], rows[0][3]
    try:
        px = _last_price(sym)
    except Exception as e:
        return f"⚠️ Could not get the price: {str(e)[:80]}"
    long_ = side == "LONG"
    ok = (price < px) if (which == "sl") == long_ else (price > px)
    if not ok:
        want = "below" if (which == "sl") == long_ else "above"
        return (f"❌ For this {side}, the {'stop' if which == 'sl' else 'target'} must be {want} the current price "
                f"({px:.6g}). To exit right now, use /close {norm_base(coin)}.")
    now_ms = int(time.time() * 1000)
    # only judge candles after this moment against the new level (not earlier history)
    db.execute(f"UPDATE trades SET {which}=?, bar_close_ms=? WHERE id=?",
               (price, (now_ms // TF_MS + 1) * TF_MS, tid))
    db.commit()
    return (f"✅ {side} {sym}: {'stop' if which == 'sl' else 'target'} moved to <code>{price:.6g}</code> "
            f"(price now <code>{px:.6g}</code>, entry <code>{entry:.6g}</code>)")


def breakeven(coin):
    rows = _open_rows(coin)
    if not rows:
        return f"No open position for {coin.upper()}."
    sym, side, entry = rows[0][1], rows[0][2], rows[0][3]
    sign = 1 if side == "LONG" else -1
    new_sl = entry * (1 + sign * 2 * side_cost(sym))     # entry plus enough to cover estimated fees
    msg = move_level(coin, "sl", new_sl)
    return msg if msg.startswith("✅") else msg + "\nPrice isn't far enough in profit for a breakeven stop yet."


HELP_TEXT = (
    "Commands:\n/positions - open paper positions and live P&L\n/stats - performance summary\n"
    "/history - last closed trades\n/why BTC - why a coin is not trading\n"
    "/close BTC - close one position now\n/closeall - close everything\n"
    "/closewin - close all positions in profit\n/closeloss - close all positions in loss\n"
    "/be BTC - move stop to breakeven\n/sl BTC 65000 - move stop\n/tp BTC 70000 - move target\n/help - this list\n"
    "<i>Replies take a few seconds when running on Termux, or arrive on the next scheduled run on GitHub.</i>"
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
        if cmd in ("/ppositions", "/ppos", "/pstats", "/phistory", "/pcloseall", "/phelp"):
            continue                                    # reserved for the Polymarket bot sharing this chat
        if cmd in ("/positions", "/pos", "/position"):
            send_telegram(positions_text())
        elif cmd == "/stats":
            send_telegram(stats_text())
        elif cmd == "/history":
            send_telegram(history_text())
        elif cmd == "/close":
            parts = text.split()
            send_telegram(close_one(parts[1]) if len(parts) > 1 else "Usage: /close BTC")
        elif cmd == "/closeall":
            send_telegram(close_command(_open_rows(), "Closed all positions"))
        elif cmd in ("/closewin", "/closeloss"):
            want_win = cmd == "/closewin"
            picked = []
            for r in _open_rows():
                try:
                    px = _last_price(r[1])
                    sign = 1 if r[2] == "LONG" else -1
                    pnl = sign * (px - r[3]) * r[6] - sum(trade_costs(r[1], r[7], r[6] * px, "manual"))
                    if (pnl > 0) == want_win:
                        picked.append(r)
                except Exception:
                    pass
            send_telegram(close_command(picked, "Closed winners" if want_win else "Closed losers"))
        elif cmd == "/be":
            parts = text.split()
            send_telegram(breakeven(parts[1]) if len(parts) > 1 else "Usage: /be BTC")
        elif cmd in ("/sl", "/tp"):
            parts = text.split()
            try:
                send_telegram(move_level(parts[1], cmd[1:], float(parts[2])))
            except (IndexError, ValueError):
                send_telegram(f"Usage: {cmd} BTC 65000")
        elif cmd == "/why":
            parts = text.split()
            send_telegram(explain(parts[1]) if len(parts) > 1 else "Usage: /why BTC")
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
    if DAILY_LOSS_PCT > 0 and today_pnl() <= -DAILY_LOSS_PCT * START_BALANCE:
        log.info("Daily loss cap reached: no new trades today")
        maybe_send_summary()
        return
    global SCANNED, STOCK_COUNT, LEV_MAP, LEV_LABEL
    symbols = top_symbols()
    SCANNED, STOCK_COUNT = len(symbols), len(STOCK_SYMBOLS)
    LEV_MAP, LEV_LABEL = build_lev_map()
    log.info("Scanning %d symbols (%d stock perps + %d of the top %d crypto coins) on %s | balance $%.2f",
             len(symbols), STOCK_COUNT, len(symbols) - STOCK_COUNT, TOP_N, EXCHANGE, balance())
    for n, sym in enumerate(symbols):
        if open_count() >= MAX_OPEN:
            break
        if n and n % 25 == 0:
            handle_commands()                              # stay responsive during long scans
        try:
            if blocked(sym):
                continue
            stock = sym in STOCK_SYMBOLS
            if stock and stock_open() >= MAX_STOCK_OPEN:
                continue
            s = analyze(sym)
            if not s:
                continue
            if side_count(s["side"]) >= MAX_SAME_SIDE:     # avoid piling into one direction
                continue
            cap = MAX_STOCK_PER_HOUR if stock else MAX_CRYPTO_PER_HOUR
            if cap and hour_count("stock" if stock else "crypto") >= cap:
                continue
            if not stock and HTF_FILTER:
                n_agree, votes = tf_agree(sym, s["side"], s["trend"])
                if n_agree < MIN_TF_AGREE:
                    continue                               # crypto needs MIN_TF_AGREE of the 5 timeframes
                s["tf"] = " ".join(f"{k}{'✓' if v == s['trend'] else '✗'}" for k, v in votes.items()) + f" ({n_agree}/5)"
            s["asset"] = "stock" if stock else "crypto"
            bal = balance()
            pos = size_position(s["entry"], s["sl"], bal, sym)
            if not pos:
                continue
            open_trade(s, pos)
            send_telegram(fmt_open(s, pos, bal))
            log.info("Signal: %s %s [%s, %s]", s["side"], sym, s["setup"], s["asset"])
        except Exception as e:
            log.warning("%s failed: %s", sym, e)
    maybe_send_summary()


def check_exchanges():
    """python scalper.py --check : which exchange works from THIS connection, and how many top coins it covers."""
    coins = mcap_coins()
    lines = [f"🔎 Exchange check (top {TOP_N} coins by market cap, {len(coins)} after exclusions)"]
    for name in ("binanceusdm", "bybit", "bitget", "okx"):
        try:
            x = getattr(ccxt, name)({"enableRateLimit": True, "options": {"defaultType": "swap"}})
            x.load_markets()
            bases = {norm_base(m["base"]) for m in x.markets.values()
                     if m.get("swap") and m.get("linear") and m.get("quote") == "USDT" and m.get("active", True)}
            n = sum(1 for c in coins if c in bases)
            cs = set(coins)
            stk = sorted({norm_base(m["base"]) for m in x.markets.values()
                          if m.get("swap") and m.get("linear") and m.get("quote") == "USDT" and m.get("active", True)
                          and _is_stock_market(m, norm_base(m["base"]), cs)})
            lev = sum(1 for m in x.markets.values() if m.get("swap") and _max_lev_of(m))
            lines.append(f"✅ {name}: works, {n} of {len(coins)} coins tradable, {len(stk)} stock perps ({', '.join(stk[:12])}{'...' if len(stk) > 12 else ''}), leverage data for {lev} contracts")
        except Exception as e:
            lines.append(f"❌ {name}: {str(e)[:70]}")
    text = "\n".join(lines)
    print(text)
    send_telegram(text)


if __name__ == "__main__":
    if "--why" in sys.argv:
        i = sys.argv.index("--why")
        print(explain(sys.argv[i + 1] if len(sys.argv) > i + 1 else "BTC"))
        raise SystemExit(0)
    if "--check" in sys.argv:
        check_exchanges()
        raise SystemExit(0)
    if os.getenv("ONCE") == "1":  # single scan then exit (GitHub Actions)
        scan_once()
        if os.getenv("GITHUB_EVENT_NAME") == "workflow_dispatch":
            send_telegram(f"✅ Manual scan complete on {EXCHANGE}: {SCANNED} of the top {TOP_N} coins by market cap have a USDT perpetual and were scanned ({STOCK_COUNT} stock perps included). Max-leverage data for {len(LEV_MAP)} coins (source: {LEV_LABEL}).")
            maybe_send_summary(force=True)
        raise SystemExit(0)
    send_telegram(f"✅ Scalper started on {EXCHANGE} (top {TOP_N}, every {SCAN_EVERY_SEC}s). Send /help for commands.")
    while True:
        try:
            scan_once()
        except Exception as e:
            log.error("Scan failed: %s", e)
        idle(SCAN_EVERY_SEC)
