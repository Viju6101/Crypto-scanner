"""
SWING paper test: BTC / ETH only, ONE position at a time, held for hours or days. No real orders.

Idea (as discussed): enter on the bot's usual signal (5m setup + 3 of 5 timeframe trends), then NO tight stop:
  - take profit at +1.5% from the AVERAGE entry
  - if price moves against you, add to the position (average down/up) at -5% and again at -10% from the first entry
  - a wide DISASTER stop at -15% from the first entry (the only stop)
  - time exit after 14 days
Sizing is a share of the balance, so effective leverage stays low:
  first entry 0.6x balance, each add 0.4x balance -> at most 1.4x balance if both adds fill.
The exchange leverage setting (default 10x) only decides how much margin is locked, not how big the position is.
Funding fees are estimated (default 0.01% per 8h, paid by longs, received by shorts).

Run INSTEAD of scalper.py (both poll the same Telegram bot): python swing.py
Commands: /positions /close /stats /history /help
"""
import os
import sys
import json
import time
import math

os.environ.setdefault("DB_PATH", "swing.db")        # separate paper account from the scalper
os.environ.setdefault("EXCHANGE", "bitget")
import scalper as S

log = S.log
SYMS = []

SW_INIT = float(os.getenv("SWING_INIT", "0.6"))                       # first entry, x balance
SW_ADD = float(os.getenv("SWING_ADD", "0.4"))                         # each add, x balance
SW_ADD_AT = [float(x) / 100 for x in os.getenv("SWING_ADD_AT", "5,10").split(",") if x.strip()]   # % against first entry
SW_STOP = float(os.getenv("SWING_STOP_PCT", "15")) / 100               # disaster stop, % from first entry
SW_TP = float(os.getenv("SWING_TP_PCT", "1.5")) / 100                  # take profit, % from average entry
SW_MAX_DAYS = float(os.getenv("SWING_MAX_DAYS", "14"))
SW_LEV = int(os.getenv("SWING_LEVERAGE", "10"))                        # exchange leverage setting (margin only)
SW_COOLDOWN_MIN = float(os.getenv("SWING_COOLDOWN_MIN", "60"))
SW_FUNDING = float(os.getenv("SWING_FUNDING_PER_8H", "0.0001"))
SCAN_EVERY_SEC = int(os.getenv("SCAN_EVERY_SEC", "60"))

S.db.execute(
    """CREATE TABLE IF NOT EXISTS swing (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        symbol TEXT, side TEXT, status TEXT DEFAULT 'open',
        open_ts REAL, close_ts REAL, init_entry REAL, base_equity REAL,
        legs TEXT, checked_ms REAL,
        exit_price REAL, exit_reason TEXT,
        gross_usd REAL, fees_usd REAL, funding_usd REAL, pnl_usd REAL)"""
)
S.db.commit()
COLS = "id, symbol, side, open_ts, init_entry, base_equity, legs, checked_ms"


# ---------- state ----------
def balance():
    r = S.db.execute("SELECT COALESCE(SUM(pnl_usd),0) FROM swing WHERE status='closed'").fetchone()[0]
    return S.START_BALANCE + r


def get_open():
    r = S.db.execute(f"SELECT {COLS} FROM swing WHERE status='open' ORDER BY id DESC LIMIT 1").fetchone()
    if not r:
        return None
    return dict(zip(("id", "symbol", "side", "open_ts", "init_entry", "base_equity", "legs", "checked_ms"), r),
                legs=json.loads(r[6]))


def save_legs(p):
    S.db.execute("UPDATE swing SET legs=?, checked_ms=? WHERE id=?", (json.dumps(p["legs"]), p["checked_ms"], p["id"]))
    S.db.commit()


def totals(legs):
    qty = sum(l[3] for l in legs)
    return qty, sum(l[2] for l in legs), sum(l[1] * l[3] for l in legs) / qty      # qty, notional, average entry


def sgn(side):
    return 1 if side == "LONG" else -1


def levels(p):
    sign, e0 = sgn(p["side"]), p["init_entry"]
    qty, notional, avg = totals(p["legs"])
    return {
        "adds": [e0 * (1 - sign * x) for x in SW_ADD_AT],
        "stop": e0 * (1 - sign * SW_STOP),
        "tp": avg * (1 + sign * SW_TP),
        "avg": avg, "qty": qty, "notional": notional,
    }


def funding_usd(side, legs, now):
    """Estimated funding paid (+) or received (-) while the position was open."""
    cost = sum(l[2] * max(0.0, now - l[0]) / 3600 / 8 * SW_FUNDING for l in legs)
    return cost if side == "LONG" else -cost


def swing_costs(sym, legs, exit_notional, reason):
    """(exchange fees, slippage allowance) for all legs plus the exit, following FILL_MODE like the scalper."""
    entry_n = sum(l[2] for l in legs)
    slip_rate = S.side_cost(sym) - S.FEE_RATE
    if S.FILL_MODE == "maker":
        fee = entry_n * S.MAKER_FEE
        if reason == "tp":
            return fee + exit_notional * S.MAKER_FEE, 0.0
        return fee + exit_notional * S.FEE_RATE, exit_notional * slip_rate
    return (entry_n + exit_notional) * S.FEE_RATE, (entry_n + exit_notional) * slip_rate


def pnl_at(p, px, reason, now):
    legs, side = p["legs"], p["side"]
    gross = sgn(side) * sum(l[3] * (px - l[1]) for l in legs)
    qty = sum(l[3] for l in legs)
    fee, slip = swing_costs(p["symbol"], legs, qty * px, reason)
    fund = funding_usd(side, legs, now)
    return gross, fee + slip, fund, gross - fee - slip - fund, slip


def worst_case(side, e0, base_equity):
    """Loss at the disaster stop if every planned add fills (before fees)."""
    sign, stop = sgn(side), e0 * (1 - sgn(side) * SW_STOP)
    legs = [(e0, base_equity * SW_INIT)] + [(e0 * (1 - sign * x), base_equity * SW_ADD) for x in SW_ADD_AT]
    return sum(n / pr * (stop - pr) * sign for pr, n in legs)


def dur(sec):
    sec = max(0, int(sec))
    d, r = divmod(sec, 86400)
    h, m = divmod(r // 60, 60)
    return (f"{d}d " if d else "") + (f"{h}h " if (h or d) else "") + f"{m}m"


# ---------- messages ----------
def fmt_open(p, px, lv, equity):
    icon = "🟢" if p["side"] == "LONG" else "🔴"
    qty, notional, avg = lv["qty"], lv["notional"], lv["avg"]
    max_total = equity * (SW_INIT + SW_ADD * len(SW_ADD_AT))
    liq = equity / max_total - 0.005
    wc = worst_case(p["side"], p["init_entry"], equity)
    adds = " and ".join(f"-{x * 100:g}% (<code>{lv['adds'][i]:.6g}</code>)" for i, x in enumerate(SW_ADD_AT))
    base = S.norm_base(p["symbol"].split("/")[0])
    cap = S.LEV_OVERRIDES.get(base) or S.LEV_MAP.get(base)
    lev = min(SW_LEV, int(cap)) if cap else SW_LEV
    return (
        f"{icon} <b>SWING OPEN {p['side']}</b> {p['symbol']} (paper)\n"
        f"Entry: <code>{px:.6g}</code>\n"
        f"Take profit: +{SW_TP * 100:g}% from the average entry (<code>{lv['tp']:.6g}</code>)\n"
        f"Adds: ${equity * SW_ADD:.2f} each at {adds}\n"
        f"Disaster stop: -{SW_STOP * 100:g}% (<code>{lv['stop']:.6g}</code>)\n\n"
        f"<b>Position: ${notional:.2f} USDT</b> = {notional / equity:.2f}x balance\n"
        f"<b>Leverage setting: {lev}x</b> | Margin: ${notional / lev:.2f} (cross)\n"
        f"If every add fills: ${max_total:.2f} total ({max_total / equity:.1f}x balance)\n"
        f"Worst case at the disaster stop: about -${abs(wc):.2f} ({abs(wc) / equity * 100:.1f}% of balance)\n"
        f"Est. liquidation if all adds fill (cross): about {liq * 100:.0f}% from the average\n"
        f"Balance: ${equity:.2f} | Max hold: {SW_MAX_DAYS:g} days\n"
        f"<i>Set margin mode to Cross on the exchange. Paper only.</i>"
    )


def fmt_add(p, n, price, lv, equity):
    return (
        f"➕ <b>SWING ADD #{n}</b> {p['side']} {p['symbol']} (paper)\n"
        f"Added ${p['legs'][-1][2]:.2f} at <code>{price:.6g}</code>\n"
        f"New average: <code>{lv['avg']:.6g}</code> | Take profit: <code>{lv['tp']:.6g}</code>\n"
        f"<b>Position now: ${lv['notional']:.2f} USDT</b> = {lv['notional'] / equity:.2f}x balance\n"
        f"Disaster stop stays at <code>{lv['stop']:.6g}</code>"
    )


def fmt_close(p, px, reason, gross, costs, slip, fund, pnl, bal_before, now):
    label = {"tp": "✅ TARGET HIT", "stop": "🛑 DISASTER STOP", "time": "⏱ TIME EXIT", "manual": "✋ MANUAL CLOSE"}[reason]
    qty, notional, avg = totals(p["legs"])
    return (
        f"{label} <b>SWING CLOSE {p['side']}</b> {p['symbol']} (paper)\n"
        f"Average entry: <code>{avg:.6g}</code> → Exit: <code>{px:.6g}</code> | Held {dur(now - p['open_ts'])} | Adds used: {len(p['legs']) - 1}\n\n"
        f"<b>Position at open: ${p['legs'][0][2]:.2f} USDT</b>\n"
        f"<b>Position at close: ${qty * px:.2f} USDT</b> (cost basis ${notional:.2f})\n"
        f"Gross: {gross:+.2f} | Fees: -{costs - slip:.2f} | Slippage est.: -{slip:.2f} | Funding est.: {-fund:+.2f}\n"
        f"<b>Net P&L: {pnl:+.2f} USDT</b>\n"
        f"Balance: ${bal_before:.2f} → <b>${bal_before + pnl:.2f}</b>"
    )


# ---------- lifecycle ----------
def last_price(sym):
    return float(S.ex.fetch_ticker(sym)["last"])


def candles_since(sym, since_ms):
    """Closed candles from since_ms on, using finer candles for short gaps and coarser ones for long gaps."""
    gap = time.time() * 1000 - since_ms
    if gap <= 8 * 3600e3:
        tf, lim = "5m", 100
    elif gap <= 50 * 3600e3:
        tf, lim = "30m", 120
    elif gap <= 8 * 86400e3:
        tf, lim = "1h", 200
    else:
        tf, lim = "4h", 100
    return [c for c in S.get_df(sym, tf, limit=lim) if c[0] >= since_ms], {"5m": 300e3, "30m": 1800e3, "1h": 3600e3, "4h": 14400e3}[tf]


def close_position(p, px, reason, now=None):
    now = now or time.time()
    bal = balance()
    gross, costs, fund, pnl, slip = pnl_at(p, px, reason, now)
    S.db.execute(
        "UPDATE swing SET status='closed', close_ts=?, exit_price=?, exit_reason=?, gross_usd=?, fees_usd=?, funding_usd=?, pnl_usd=? WHERE id=?",
        (now, px, reason, gross, costs, fund, pnl, p["id"]))
    S.db.commit()
    S.send_telegram(fmt_close(p, px, reason, gross, costs, slip, fund, pnl, bal, now))
    log.info("Swing closed: %s %s -> %s %+.2f", p["side"], p["symbol"], reason, pnl)


def min_notional(sym):
    return S.MIN_OVERRIDES.get(S.norm_base(sym.split("/")[0]), S.MIN_NOTIONAL) * S.MIN_BUFFER


def update_position(p):
    sym, side = p["symbol"], p["side"]
    sign = sgn(side)
    candles, tf_ms = candles_since(sym, p["checked_ms"])
    for c in candles:
        _, o, h, l, cl, v = c
        lv = levels(p)
        adverse = l if sign == 1 else h
        favorable = h if sign == 1 else l
        acted = False
        for i, lvl in enumerate(lv["adds"]):                       # adds fill in order as price moves against us
            if len(p["legs"]) - 1 > i:
                continue
            if (sign == 1 and adverse <= lvl) or (sign == -1 and adverse >= lvl):
                notional = p["base_equity"] * SW_ADD
                if notional < min_notional(sym):
                    continue
                p["legs"].append([c[0] / 1000, lvl, notional, notional / lvl])
                acted = True
                new = levels(p)
                S.send_telegram(fmt_add(p, len(p["legs"]) - 1, lvl, new, p["base_equity"]))
        lv = levels(p)
        if (sign == 1 and adverse <= lv["stop"]) or (sign == -1 and adverse >= lv["stop"]):
            p["checked_ms"] = c[0] + tf_ms
            save_legs(p)
            close_position(p, lv["stop"], "stop", c[0] / 1000 + tf_ms / 1000)
            return
        if not acted and ((sign == 1 and favorable >= lv["tp"]) or (sign == -1 and favorable <= lv["tp"])):
            p["checked_ms"] = c[0] + tf_ms
            save_legs(p)
            close_position(p, lv["tp"], "tp", c[0] / 1000 + tf_ms / 1000)
            return
        p["checked_ms"] = c[0] + tf_ms
    save_legs(p)
    if time.time() - p["open_ts"] >= SW_MAX_DAYS * 86400:
        close_position(p, last_price(sym), "time")


def try_open():
    row = S.db.execute("SELECT close_ts FROM swing WHERE status='closed' ORDER BY close_ts DESC LIMIT 1").fetchone()
    if row and time.time() - row[0] < SW_COOLDOWN_MIN * 60:
        return
    equity = balance()
    for sym in SYMS:
        if equity * SW_INIT < min_notional(sym):
            continue                                                # position too small for this coin's minimum order
        s = S.analyze(sym)
        if not s:
            continue
        n, votes = S.tf_agree(sym, s["side"], s["trend"])
        if n < S.MIN_TF_AGREE:
            continue
        px, notional = s["entry"], equity * SW_INIT
        legs = [[time.time(), px, notional, notional / px]]
        now_ms = int(time.time() * 1000)
        S.db.execute("INSERT INTO swing (symbol, side, open_ts, init_entry, base_equity, legs, checked_ms) VALUES (?,?,?,?,?,?,?)",
                     (sym, s["side"], time.time(), px, equity, json.dumps(legs), (now_ms // 300000 + 1) * 300000))
        S.db.commit()
        p = get_open()
        S.send_telegram(fmt_open(p, px, levels(p), equity))
        log.info("Swing opened: %s %s", s["side"], sym)
        return


# ---------- Telegram commands ----------
def positions_text():
    p = get_open()
    bal = balance()
    if not p:
        return f"📭 No open swing position.\nBalance: ${bal:.2f}"
    px = last_price(p["symbol"])
    lv = levels(p)
    now = time.time()
    gross, costs, fund, pnl, _ = pnl_at(p, px, "manual", now)
    move = (px / lv["avg"] - 1) * 100 * sgn(p["side"])
    nxt = next((lv["adds"][i] for i in range(len(lv["adds"])) if len(p["legs"]) - 1 <= i), None)
    icon = "🟢" if p["side"] == "LONG" else "🔴"
    return (
        f"📌 <b>Swing position</b>\n{icon} <b>{p['side']}</b> {p['symbol']}\n"
        f"Now: <code>{px:.6g}</code> | Average entry: <code>{lv['avg']:.6g}</code> ({move:+.2f}%)\n"
        f"Position value: ${lv['qty'] * px:.2f} (cost ${lv['notional']:.2f}, {lv['notional'] / p['base_equity']:.2f}x balance) | Adds used: {len(p['legs']) - 1}/{len(SW_ADD_AT)}\n"
        f"<b>Unrealized: {pnl:+.2f} USDT</b> (after est. costs and funding)\n"
        f"Take profit <code>{lv['tp']:.6g}</code>"
        + (f" | Next add <code>{nxt:.6g}</code>" if nxt else " | No adds left")
        + f" | Disaster stop <code>{lv['stop']:.6g}</code>\n"
        f"Open {dur(now - p['open_ts'])} (max {SW_MAX_DAYS:g} days)\n"
        f"Balance: ${bal:.2f} | Equity: ${bal + pnl:.2f}\n<i>/close to exit now</i>"
    )


def stats_text():
    rows = S.db.execute("SELECT exit_reason, pnl_usd, fees_usd, funding_usd, open_ts, close_ts, legs FROM swing WHERE status='closed'").fetchall()
    bal = balance()
    if not rows:
        return f"📊 Swing stats: no closed positions yet. Balance ${bal:.2f}."
    n = len(rows)
    wins = [r[1] for r in rows if r[1] > 0]
    tot = sum(r[1] for r in rows)
    holds = [(r[5] - r[4]) / 3600 for r in rows]
    adds = sum(len(json.loads(r[6])) - 1 for r in rows)
    by = {}
    for r in rows:
        by[r[0]] = by.get(r[0], 0) + 1
    return (
        f"📊 <b>Swing paper stats</b>\n"
        f"Balance: ${bal:.2f} ({(bal / S.START_BALANCE - 1) * 100:+.1f}%) | Closed: {n}\n"
        f"Win rate: {len(wins) / n * 100:.0f}% | Net: {tot:+.2f} USDT\n"
        f"Best: {max(r[1] for r in rows):+.2f} | Worst: {min(r[1] for r in rows):+.2f}\n"
        f"Avg hold: {sum(holds) / n:.1f}h | Adds used: {adds} | Fees: ${sum(r[2] for r in rows):.2f} | Funding: {sum(r[3] for r in rows):+.2f}\n"
        f"Exits: " + ", ".join(f"{k} {v}" for k, v in sorted(by.items()))
    )


def history_text(n=8):
    rows = S.db.execute("SELECT symbol, side, exit_reason, pnl_usd, open_ts, close_ts, legs FROM swing WHERE status='closed' ORDER BY close_ts DESC LIMIT ?", (n,)).fetchall()
    if not rows:
        return "🧾 No closed swing positions yet."
    icons = {"tp": "✅", "stop": "🛑", "time": "⏱", "manual": "✋"}
    return "🧾 <b>Last closed</b>\n" + "\n".join(
        f"{icons.get(r[2], '')} {r[1]} {r[0]}: {r[3]:+.2f} USDT | {dur(r[5] - r[4])} | adds {len(json.loads(r[6])) - 1}" for r in rows)


HELP = ("Swing commands:\n/positions - current position and live P&L\n/close - close it now (paper)\n"
        "/stats - results\n/history - last closed\n/help\n<i>Replies take a few seconds.</i>")


def handle_commands():
    if not S.TELEGRAM_TOKEN or not S.TELEGRAM_CHAT_ID:
        return
    row = S.db.execute("SELECT v FROM meta WHERE k='tg_offset'").fetchone()
    offset = int(row[0]) if row else 0
    try:
        r = S.requests.get(f"https://api.telegram.org/bot{S.TELEGRAM_TOKEN}/getUpdates",
                           params={"offset": offset, "timeout": 0}, timeout=15).json()
    except Exception as e:
        log.warning("getUpdates failed: %s", e)
        return
    if not r.get("ok"):
        return
    for u in r.get("result", []):
        offset = u["update_id"] + 1
        m = u.get("message") or {}
        if str(m.get("chat", {}).get("id")) != str(S.TELEGRAM_CHAT_ID) or time.time() - m.get("date", 0) > 3600:
            continue
        text = (m.get("text") or "").strip().lower()
        if not text.startswith("/"):
            continue
        cmd = text.split()[0].split("@")[0]
        try:
            if cmd in ("/positions", "/pos", "/position"):
                S.send_telegram(positions_text())
            elif cmd == "/close":
                p = get_open()
                if not p:
                    S.send_telegram("No open swing position.")
                else:
                    close_position(p, last_price(p["symbol"]), "manual")
            elif cmd == "/stats":
                S.send_telegram(stats_text())
            elif cmd == "/history":
                S.send_telegram(history_text())
            else:
                S.send_telegram(HELP)
        except Exception as e:
            S.send_telegram(f"⚠️ {cmd} failed: {str(e)[:100]}")
    S.db.execute("INSERT OR REPLACE INTO meta VALUES ('tg_offset', ?)", (str(offset),))
    S.db.commit()


def idle(seconds):
    end = time.time() + seconds
    while time.time() < end:
        try:
            handle_commands()
        except Exception as e:
            log.warning("command check failed: %s", e)
        time.sleep(max(0, min(5, end - time.time())))


def cycle():
    p = get_open()
    if p:
        update_position(p)
    else:
        try_open()


def main():
    S.COIN_RANK.update({"BTC": 1, "ETH": 2})
    S.ex.load_markets()
    for base in ("BTC", "ETH"):
        for sym, m in S.ex.markets.items():
            if m.get("swap") and m.get("linear") and m.get("quote") == "USDT" and m.get("active", True) and S.norm_base(m["base"]) == base:
                SYMS.append(sym)
                break
    S.LEV_MAP, _ = S.build_lev_map()
    eq = balance()
    ok = [s.split("/")[0] for s in SYMS if eq * SW_INIT >= min_notional(s)]
    skipped = [s.split("/")[0] for s in SYMS if s.split("/")[0] not in ok]
    S.send_telegram(
        f"✅ Swing paper test started on {S.EXCHANGE}. Balance ${eq:.2f}.\n"
        f"Tradeable at this size: {', '.join(ok) or 'none'}"
        + (f"\nSkipped (first entry ${eq * SW_INIT:.0f} is below the minimum order): {', '.join(skipped)}. "
           f"Set MIN_NOTIONAL_OVERRIDES to your exchange's real minimums if different." if skipped else "")
        + "\nSend /help for commands.")
    while True:
        try:
            cycle()
        except Exception as e:
            log.error("Swing cycle failed: %s", e)
        idle(SCAN_EVERY_SEC)


if __name__ == "__main__":
    main()
