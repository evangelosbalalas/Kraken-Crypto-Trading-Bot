"""
Kraken bot  -  runs the v3 strategy (BTC/ETH core only, SMA100 +/-2% regime filter,
inverse-vol weights, weekly rebalance, 50% volatility targeting).

Designed to run ONCE per day from GitHub Actions (scheduled workflow).

MODES
  paper : default. Simulates fills with real Kraken prices. NO orders, no API keys.
  live  : real orders. Needs KRAKEN_API_KEY / KRAKEN_API_SECRET environment variables
          AND LIVE_CONFIRM = True below.

TELEGRAM: every run sends a daily report (portfolio value, profit, holdings, action).
          Errors are also sent, and the run is marked failed (red) on GitHub.

PAPER START CAPITAL: if PAPER_START_CAPITAL changes (or the paper file is from an older
          version), the paper portfolio and the bot state are reset automatically to the
          new amount at the next run.

API KEY SAFETY (live): create a key with only "Query funds" + "Create & modify orders".
NEVER enable withdrawals. Keep keys in GitHub Secrets / environment variables.

FEES: Kraken Pro spot starts at 0.40% maker / 0.80% taker (check kraken.com/pro/fees).

Requirements: pip install ccxt pandas numpy requests
"""

import os
import json
import time
import logging
from datetime import datetime, timezone, date
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd

# ============================================================
#                         SETTINGS
# ============================================================

MODE = "paper"                   # "paper" or "live"
LIVE_CONFIRM = False             # must be True to place real orders
QUOTE = "USD"                    # "USD", "GBP", "EUR"... pairs are BTC/<QUOTE>, ETH/<QUOTE>
ASSETS = ["BTC", "ETH"]

# --- strategy (same as backtest v3 defaults) ---
SMA_DAYS = 100
REGIME_BAND = 0.02
REBALANCE_DAYS = 7
K_CORE = 2
VOL_WINDOW = 30
TARGET_VOL = 0.50                # None = off
VT_WINDOW = 30
MAX_SCALE = 1.0                  # never leverage
SCALE_TRIGGER = 0.15
MIN_TRADE_FRAC = 0.01

# --- sizing ---
CAPITAL_CAP = None               # None = use whole account equity (BTC+ETH+quote balance)
                                 # or a number in QUOTE currency, e.g. 300

# --- paper mode ---
PAPER_START_CAPITAL = 1000.0     # change this -> paper portfolio resets to the new amount
PAPER_FEE = 0.004                # use 0.008 to model market (taker) orders
PAPER_SLIPPAGE = 0.001

# --- live order execution ---
ORDER_STYLE = "limit"            # "limit" (post-only at best bid/ask) or "market"
LIMIT_ATTEMPTS = 4
LIMIT_WAIT_SEC = 90
ALLOW_MARKET_FALLBACK = True     # if limit orders don't fill, finish with market order
FEE_BUFFER = 0.009               # keep this much quote currency free for fees on buys

# --- files ---
STATE_FILE = "bot_state.json"
PAPER_FILE = "paper_portfolio.json"
LOG_FILE = "kraken_bot.log"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(message)s",
    handlers=[logging.FileHandler(LOG_FILE, encoding="utf-8"), logging.StreamHandler()],
)
log = logging.info


# ============================================================
#                         HELPERS
# ============================================================

def load_json(path, default):
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return default


def save_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2)
    os.replace(tmp, path)


def make_exchange():
    import ccxt
    params = {"enableRateLimit": True}
    if MODE == "live":
        if not LIVE_CONFIRM:
            raise RuntimeError("MODE is 'live' but LIVE_CONFIRM is False. Refusing to trade.")
        key, secret = os.environ.get("KRAKEN_API_KEY"), os.environ.get("KRAKEN_API_SECRET")
        if not key or not secret:
            raise RuntimeError("Set KRAKEN_API_KEY and KRAKEN_API_SECRET environment variables.")
        params.update({"apiKey": key, "secret": secret})
    ex = ccxt.kraken(params)
    ex.load_markets()
    return ex


def send_telegram_message(message):
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip().strip("\"'")
    chat_id = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip().strip("\"'")
    if token.lower().startswith("bot"):
        token = token[3:]
    log(f"Telegram: token length {len(token)}, has colon {':' in token}, chat_id set {bool(chat_id)}")
    if not token or not chat_id or ":" not in token or "/" in token:
        log("Telegram: token/chat id missing or malformed, skipping")
        return False
    try:
        import requests
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": message},
            timeout=10,
        )
        log(f"Telegram status {r.status_code}: {r.text[:200]}")
        return 200 <= r.status_code <300
    except Exception as e:
        log(f"Telegram error: {e}") 
        return False


# ============================================================
#                         SIGNALS
# ============================================================

def fetch_closes(ex):
    frames = {}
    for a in ASSETS:
        rows = ex.fetch_ohlcv(f"{a}/{QUOTE}", "1d", limit=720)
        df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
        df.index = pd.to_datetime(df["ts"], unit="ms")
        frames[a.lower()] = df["close"]
    closes = pd.concat(frames, axis=1).dropna()
    today = pd.Timestamp(datetime.now(timezone.utc).date())
    return closes[closes.index < today]          # drop the unfinished candle of today


def regime_on(btc_close, sma_days, band):
    sma = pd.Series(btc_close).rolling(sma_days, min_periods=sma_days).mean().values
    state = False
    for t in range(len(btc_close)):
        s = sma[t]
        if np.isnan(s):
            state = False
        elif btc_close[t] > s * (1 + band):
            state = True
        elif btc_close[t] < s * (1 - band):
            state = False
    return state, float(sma[-1])


def core_weights(closes):
    """Top-K positive-momentum assets, inverse-vol weighted, sum = 1 (or {} if none)."""
    vol = np.log(closes).diff().rolling(VOL_WINDOW, min_periods=VOL_WINDOW).std().iloc[-1]
    mom30 = closes.iloc[-1] / closes.iloc[-31] - 1
    mom90 = closes.iloc[-1] / closes.iloc[-91] - 1
    score = 0.5 * mom30 + 0.5 * mom90
    cand = [c for c in closes.columns if score[c] > 0 and vol[c] > 0]
    cand = sorted(cand, key=lambda c: -score[c])[:K_CORE]
    if not cand:
        return {}, score, vol
    inv = {c: 1.0 / vol[c] for c in cand}
    tot = sum(inv.values())
    return {c: inv[c] / tot for c in cand}, score, vol


def vol_scale(closes, w):
    if TARGET_VOL is None or not w:
        return 1.0
    ret = closes.pct_change().iloc[-VT_WINDOW:]
    wv = np.array([w.get(c, 0.0) for c in closes.columns])
    realized = (ret.values @ wv).std() * np.sqrt(365)
    if realized <= 0 or np.isnan(realized):
        return 1.0
    return float(np.clip(TARGET_VOL / realized, 0.0, MAX_SCALE))


def decide(closes, state, today):
    """Returns (target_weights or None, new_state, info). None = do not trade."""
    new = dict(state)
    on, last_sma = regime_on(closes["btc"].values, SMA_DAYS, REGIME_BAND)
    last_reb = date.fromisoformat(state["last_reb_date"]) if state.get("last_reb_date") else None
    days_since = (today - last_reb).days if last_reb else 10**9
    info = {
        "regime": on,
        "sma100": last_sma,
        "btc_close": float(closes["btc"].iloc[-1]),
        "days_since_rebalance": None if last_reb is None else days_since,
    }
    if not on:
        new.update(last_reb_date=None, base_w={}, cur_scale=1.0)
        return {a: 0.0 for a in ASSETS}, new, info

    if days_since >= REBALANCE_DAYS:
        base, score, vol = core_weights(closes)
        scale = vol_scale(closes, base)
        new.update(last_reb_date=today.isoformat(), base_w=base, cur_scale=scale)
        info.update(score={c: round(float(score[c]), 3) for c in closes.columns}, scale=round(scale, 2))
        return {a: base.get(a.lower(), 0.0) * scale for a in ASSETS}, new, info

    base = state.get("base_w", {})
    if TARGET_VOL is not None and base:
        s = vol_scale(closes, base)
        info["scale"] = round(s, 2)
        if abs(s - state.get("cur_scale", 1.0)) >= SCALE_TRIGGER:
            new["cur_scale"] = s
            return {a: base.get(a.lower(), 0.0) * s for a in ASSETS}, new, info
    return None, new, info


# ============================================================
#                         EXECUTION
# ============================================================

def mid_prices(ex):
    out = {}
    for a in ASSETS:
        t = ex.fetch_ticker(f"{a}/{QUOTE}")
        bid, ask = t.get("bid") or t["last"], t.get("ask") or t["last"]
        out[a] = {"bid": bid, "ask": ask, "mid": (bid + ask) / 2}
    return out


def get_balances(ex, paper):
    if MODE == "paper":
        return dict(paper["units"]), paper["cash"]
    bal = ex.fetch_balance()["free"]
    return {a: float(bal.get(a, 0.0) or 0.0) for a in ASSETS}, float(bal.get(QUOTE, 0.0) or 0.0)


def live_order(ex, symbol, side, amount):
    """Execute one order according to ORDER_STYLE. Returns total filled base amount."""
    amount = float(ex.amount_to_precision(symbol, amount))
    market = ex.markets[symbol]
    min_amt = (market.get("limits", {}).get("amount", {}) or {}).get("min") or 0
    if amount <= 0 or amount < min_amt:
        log(f"   skip {side} {symbol}: amount {amount} below minimum {min_amt}")
        return 0.0

    if ORDER_STYLE == "market":
        o = ex.create_order(symbol, "market", side, amount)
        log(f"   MARKET {side} {amount} {symbol} -> id {o.get('id')}")
        return amount

    remaining = amount
    for attempt in range(1, LIMIT_ATTEMPTS + 1):
        try:
            ob = ex.fetch_order_book(symbol, 5)
            price = ob["bids"][0][0] if side == "buy" else ob["asks"][0][0]
            qty = float(ex.amount_to_precision(symbol, remaining))
            if qty <= 0 or qty < min_amt:
                break
            o = ex.create_order(symbol, "limit", side, qty, price, {"postOnly": True})
        except Exception as e:
            log(f"   limit order attempt {attempt} failed: {e}")
            time.sleep(5)
            continue

        deadline = time.time() + LIMIT_WAIT_SEC
        filled = 0.0
        while time.time() < deadline:
            time.sleep(10)
            o2 = ex.fetch_order(o["id"], symbol)
            filled = float(o2.get("filled") or 0.0)
            if o2.get("status") == "closed":
                break
        else:
            try:
                ex.cancel_order(o["id"], symbol)
            except Exception:
                pass
            o2 = ex.fetch_order(o["id"], symbol)
            filled = float(o2.get("filled") or 0.0)

        remaining -= filled
        log(f"   LIMIT {side} {symbol} attempt {attempt}: filled {filled}, remaining {max(remaining, 0):.8f}")
        if remaining <= min_amt * 1.0001 or remaining / amount < 0.01:
            return amount - max(remaining, 0.0)

    if ALLOW_MARKET_FALLBACK and remaining > min_amt:
        qty = float(ex.amount_to_precision(symbol, remaining))
        if qty >= min_amt and qty > 0:
            ex.create_order(symbol, "market", side, qty)
            log(f"   MARKET fallback {side} {qty} {symbol}")
            remaining = 0.0
    return amount - max(remaining, 0.0)


def rebalance(ex, target, paper):
    prices = mid_prices(ex)
    holdings, quote = get_balances(ex, paper)
    equity_full = quote + sum(holdings[a] * prices[a]["mid"] for a in ASSETS)
    equity = min(equity_full, CAPITAL_CAP) if CAPITAL_CAP else equity_full
    log(f"   equity {equity_full:,.2f} {QUOTE} (using {equity:,.2f}) | holdings "
        + ", ".join(f"{a} {holdings[a]:.6f}" for a in ASSETS) + f" | {QUOTE} {quote:,.2f}")

    plan = []
    for a in ASSETS:
        px = prices[a]["mid"]
        cur_val = holdings[a] * px
        tgt_val = target.get(a, 0.0) * equity
        delta = tgt_val - cur_val
        if tgt_val > 0 and cur_val > 0 and abs(delta) < MIN_TRADE_FRAC * equity:
            continue
        if delta < 0:
            amount = holdings[a] if tgt_val <= 0 else -delta / px
            plan.append((a, "sell", min(amount, holdings[a])))
        elif delta > 0:
            plan.append((a, "buy", delta / px))

        if not plan:
            log("   nothing to trade")
            return False

    # sells first (frees cash), then buys
    for a, side, amount in sorted(plan, key=lambda p: p[1] != "sell"):
        symbol = f"{a}/{QUOTE}"
        if side == "buy":
            _, quote_free = get_balances(ex, paper)
            max_amt = quote_free / (1 + FEE_BUFFER) / prices[a]["ask"]
            amount = min(amount, max_amt)

        if MODE == "paper":
            paper.setdefault("total_fees", 0.0)
            if side == "sell":
                fill_px = prices[a]["bid"] * (1 - PAPER_SLIPPAGE)
                paper["total_fees"] += amount * fill_px * PAPER_FEE
                paper["cash"] += amount * fill_px * (1 - PAPER_FEE)
                paper["units"][a] -= amount
            else:
                fill_px = prices[a]["ask"] * (1 + PAPER_SLIPPAGE)
                paper["total_fees"] += amount * fill_px * PAPER_FEE
                paper["units"][a] += amount * (1 - PAPER_FEE)
                paper["cash"] -= amount * fill_px
            log(f"   PAPER {side} {amount:.6f} {symbol} @ {fill_px:.4f}")
        else:
            log(f"   LIVE {side} {amount:.8f} {symbol}")
            live_order(ex, symbol, side, amount)

    if MODE == "paper":
        save_json(PAPER_FILE, paper)
    return True

# ============================================================
#                         DAILY REPORT
# ============================================================

def generate_ai_commentary(context_text):
    api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if not api_key:
        return None
    prompt = (
        "You are a concise trading bot reporter. Summarize the bot status below in 2 short, clear English sentences. "
        "STRICT RULES: Use ONLY the exact numbers provided. Do NOT invent numbers, do NOT give financial advice, "
        "do NOT predict prices, and do NOT question the bot's decision.\n\n"
        f"{context_text}"
    )
    try:
        import requests
        sub = "generativelanguage"
        dom = "googleapis.com"
        base = "https:/" + f"/{sub}.{dom}/v1beta/models"
        url = f"{base}/gemini-2.5-flash-lite:generateContent?key={api_key}"
        r = requests.post(
            url,
            json={"contents": [{"parts": [{"text": prompt}]}]},
            timeout=10,
        )
        if r.status_code != 200:
            log(f"Gemini API status {r.status_code}: {r.text[:150]}")
            return None
        data = r.json()
        return data["candidates"][0]["content"]["parts"][0]["text"].strip()
    except Exception as e:
        log(f"Gemini AI skipped due to error: {e}")
        return None


def send_report(ex, paper, action, info=None, traded=False):
    prices = mid_prices(ex)
    holdings, quote = get_balances(ex, paper)
    value = quote + sum(holdings[a] * prices[a]["mid"] for a in ASSETS)
    has_position = any(holdings[a] * prices[a]["mid"] > 1.0 for a in ASSETS)

    lines = [f"🤖 Daily Report ({MODE})", "", f"💰 Portfolio: {value:,.2f} {QUOTE}"]
    if paper is not None:
        start = paper.get("start_capital", PAPER_START_CAPITAL)
        profit = value - start
        pct = profit / start * 100 if start else 0.0
        total_fees = paper.get("total_fees", 0.0)
        lines.append(f"📈 Profit: {profit:+,.2f} {QUOTE} ({pct:+.2f}%)")
        lines.append(f"💸 Total Fees: {total_fees:,.2f} {QUOTE} ({PAPER_FEE * 100:.2f}% rate)")

    lines.append("")
    lines.append(f"💵 Cash: {quote:,.2f} {QUOTE}")
    for a in ASSETS:
        lines.append(f"• {a}: {holdings[a]:.6f} (~{holdings[a] * prices[a]['mid']:,.2f} {QUOTE})")

    signal_summary = ""
    if info and info.get("sma100") and info.get("btc_close"):
        btc_px = info["btc_close"]
        sma100 = info["sma100"]
        upper = sma100 * (1 + REGIME_BAND)
        lower = sma100 * (1 - REGIME_BAND)
        diff_sma = (btc_px / sma100 - 1) * 100
        dist_buy = (upper / btc_px - 1) * 100
        dist_exit = (lower / btc_px - 1) * 100

        lines.append("")
        lines.append("📊 Signal (BTC SMA 100 ±2%):")
        lines.append(f"• BTC Close: {btc_px:,.2f} {QUOTE}")
        lines.append(f"• SMA 100: {sma100:,.2f} {QUOTE} ({diff_sma:+.2f}%)")
        if has_position:
            lines.append(f"• Exit Threshold (-2%): {lower:,.2f} ({dist_exit:+.2f}%)")
            signal_summary = f"BTC Close {btc_px:,.2f}, SMA100 {sma100:,.2f} ({diff_sma:+.2f}%), Exit threshold (-2%) {lower:,.2f} ({dist_exit:+.2f}%)."
        else:
            lines.append(f"• Buy Threshold (+2%): {upper:,.2f} ({dist_buy:+.2f}%)")
            signal_summary = f"BTC Close {btc_px:,.2f}, SMA100 {sma100:,.2f} ({diff_sma:+.2f}%), Buy threshold (+2%) {upper:,.2f} ({dist_buy:+.2f}%)."

    if traded and not has_position:
        status_label = "🚪 EXIT (Closed position to 100% Cash)"
    elif traded and has_position:
        status_label = f"✅ BUY / REBALANCE ({action})"
    elif has_position:
        status_label = f"📈 In Position (Holding) | {action}"
    else:
        status_label = f"⏳ Out of Position (Waiting in Cash) | {action}"

    lines.append("")
    lines.append(f"📌 Status: {status_label}")

    ai_context = f"Portfolio: {value:,.2f} {QUOTE}. Status: {status_label}. {signal_summary}"
    ai_note = generate_ai_commentary(ai_context)
    if ai_note:
        lines.append("")
        lines.append(f"🧠 AI Summary (Gemini):\n{ai_note}")

    return send_telegram_message("\n".join(lines))


# ============================================================
#                         MAIN
# ============================================================

def run_once(ex):
    today = datetime.now(ZoneInfo("Europe/London")).date()
    force_run = os.getenv("FORCE_RUN", "false").lower() == "true"
    state = load_json(STATE_FILE, {})
    paper = None
    notes = []

    if MODE == "paper":
        paper = load_json(PAPER_FILE, None)
        if not paper or paper.get("start_capital") != PAPER_START_CAPITAL:
            paper = {"cash": PAPER_START_CAPITAL,
                     "units": {a: 0.0 for a in ASSETS},
                     "start_capital": PAPER_START_CAPITAL}
            state = {}
            save_json(PAPER_FILE, paper)
            save_json(STATE_FILE, state)
            notes.append(f"Paper portfolio reset to {PAPER_START_CAPITAL:,.0f} {QUOTE}")
            log(notes[-1])

    if state.get("last_run_date") == today.isoformat() and not force_run:
        log(f"Already ran for {today} (Europe/London). Skipping silently.")
        return

    log(f"=== run {today} (Europe/London) | force={force_run} | mode {MODE} | {', '.join(a + '/' + QUOTE for a in ASSETS)} ===")
    closes = fetch_closes(ex)
    if len(closes) < max(SMA_DAYS, 91) + 5:
        raise RuntimeError(f"Not enough candle history ({len(closes)} days)")

    target, new_state, info = decide(closes, state, today)
    log(f"   last completed close {closes.index[-1].date()} | info {info}")

    traded = False
    if target is None:
        log("   no rebalance needed today")
        summary = "No rebalance today"
    else:
        log("   target weights: " + ", ".join(f"{a} {target[a]:.0%}" for a in ASSETS)
            + f" | cash {1 - sum(target.values()):.0%}")
        traded = rebalance(ex, target, paper)
        if sum(target.values()) <= 0:
            summary = "Rebalanced: all in cash" if traded else "Already in cash"
        else:
            summary = "Rebalanced: " + ", ".join(f"{a} {target[a]:.0%}" for a in ASSETS)

    # Save position state immediately so a Telegram failure never causes duplicate trades
    save_json(STATE_FILE, new_state)

    regime = "ON" if info.get("regime") else "OFF (cash)"
    sent_ok = send_report(ex, paper, " | ".join(notes + [summary, f"Regime {regime}"]), info, traded)
    # Record last_run_date ONLY after Telegram succeeds
    if sent_ok:
        new_state["last_run_date"] = today.isoformat()
        save_json(STATE_FILE, new_state)
    else:
        log("Telegram failed; leaving last_run_date unset so retry can send report.")

def main():
    try:
        ex = make_exchange()
        run_once(ex)
    except Exception as e:
        log(f"ERROR: {e}")
        send_telegram_message(f"⚠️ Bot ERROR: {e}")
        raise                      # makes the GitHub run show red


if __name__ == "__main__":
    main()
