# Automated Crypto Paper-Trading & Reporting Bot (Make.com + Python + GitHub Actions)

I built this project to combine *no-code workflow orchestration (Make.com)* with a *Python quantitative trading engine (ccxt)* and *automated Telegram reporting*.

Instead of relying on manual chart-checking or emotional decisions, the system runs automatically every night at 00:05 (London time), evaluates BTC/USD and ETH/USD market conditions using a rule-based trend & volatility model, simulates trades in *paper-trading mode*, and sends a clean daily summary to Telegram.

> *Note:* This bot operates strictly in *paper-trading (simulation) mode* (MODE = "paper") for strategy testing and workflow automation. Nothing here is financial advice.

---

## How It Works (End-to-End Flow)

1. *Daily Trigger (Make.com):* A scheduled scenario in Make.com sends a POST request to the GitHub REST API every day at 00:05 London time.
2. *Serverless Execution (GitHub Actions):* GitHub spins up a Linux runner, applies a concurrency lock so two runs never collide, and executes Kraken_bot.py.
3. *Market Check & Simulation (Python + CCXT):* The script pulls daily closing prices from Kraken, checks the trend filter, calculates position sizes and simulated fees (0.40%), and updates the JSON state files.
4. *AI Summary & Alert (Gemini AI + Telegram):* The bot formats the portfolio metrics and passes the exact numbers to Gemini AI for a 2-sentence plain-English summary before sending the report to Telegram.

---

## Trading Strategy Rules (Long-Only v3)

The strategy is designed to stay out of major crypto downturns and only take risk when momentum and volatility conditions align:

* *Trend Filter (BTC 100-Day SMA ±2%):* Only enters the market when Bitcoin closes more than *2% above* its 100-day moving average (Regime ON). Exits 100% to USD cash if Bitcoin drops more than *2% below* it (Regime OFF).
* *Momentum Check (30d & 90d):* Evaluates 30-day and 90-day returns for BTC and ETH, filtering out assets with negative momentum.
* *Risk-Balanced Sizing (Inverse-Volatility):* Allocates more weight to the less volatile asset over a 30-day window.
* *Volatility Cap (50% Target Vol, No Leverage):* Automatically scales down exposure and holds extra cash when market volatility spikes above 50%.

---

## Backtest Highlights (2018–2026)

Tested on historical daily BTC/USD and ETH/USD data starting with *$1,000* (including 0.40% trading fees and zero leverage):

* *Full Period (2018–2026):* $1,000.00 → *$4,660.85* (+366.09%)
* *Recent Bear/Chop Market (2025–2026):* *+41.19%* (compared to -8.26% for Buy & Hold)
* *Max Drawdown (2025–2026):* *-13.9%*

---

## Reliability & Safety Guardrails

* *Duplicate-Run Protection:* Uses Europe/London date checks so the bot never trades or alerts twice on the same day unless manually forced (force=true).
* *Safe AI Integration:* Gemini AI only summarizes numbers already calculated by Python—it cannot change trades or invent figures, and a try/except timeout ensures the Telegram report still goes out even if the AI API is down.
* *Secret Management:* All API keys and Telegram tokens are stored safely in GitHub Encrypted Secrets.

---

## Tech Stack

* *Automation & APIs:* Make.com, GitHub Actions REST API, Telegram Bot API, Google Gemini API
* *Python:* ccxt, pandas, numpy, requests, zoneinfo

## Live Execution Output (kraken_bot.log)

Sample automated nightly run log demonstrating market regime evaluation, portfolio equity tracking, and Telegram delivery:
text
2026-12-16 00:05:23,914 | === run 2026-12-16 (Europe/London) | force=False | mode paper | BTC/USD, ETH/USD ===
2026-12-16 00:05:26,658 | Last completed close 2026-12-15 | info {'regime': False, 'sma100': 72364.71, 'btc_close': 48238.6, 'days_since_rebalance': None}
2026-12-16 00:05:26,658 | target weights: BTC 0%, ETH 0% | cash 100%
2026-12-16 00:05:28,274 | equity 1,000.00 USD (using 1,000.00) | holdings BTC 0.000000, ETH 0.000000 | USD 1,000.00
2026-12-16 00:05:28,274 | nothing to trade
2026-12-16 00:05:30,883 | Telegram status 200: {"ok":true,"result":{"message_id":160,...}}

## Repository Structure & Tech Stack

* Kraken_bot.py: Core Python engine handling REST API ingestion (ccxt), data validation, regime calculations, AI summary (Google Gemini API), and Telegram reporting.
* .github/workflows/: GitHub Actions CI/CD workflow triggered by Make.com for scheduled nightly runs and automated state commits.
* paper_portfolio.json & bot_state.json: Persistent JSON state tracking simulated balances and ensuring idempotency (preventing duplicate runs on the same day).
* kraken_bot.log: Timestamped audit trail of every scheduled run and API response.
