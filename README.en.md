# MyStock HTS (Home Trading System)

[Korean](README.md) | [English](README.en.md)

[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)

A **terminal-based stock trading and analysis system** built on the Korea Investment & Securities (KIS) and Toss Securities Open APIs.
Real-time quotes, technical analysis, strategy-driven automated trading, backtesting, and AI reports — all in one CLI.

> **The operating principle is trend following.** Cut losses fast and let winners run until the trend breaks (no fixed take-profit; a Chandelier trailing stop is the primary exit). Settings that contradict this principle (fixed take-profit, half take-profit, RSI-overheat selling, mean-reversion buying) remain in the code but are **disabled by default and hidden from the settings menu.**

### Disclaimer

> This software is for learning and research purposes and is only an aid to investing. **You alone are responsible for any investment losses.**
> API outages, network instability, or bugs may cause missed, duplicated, or mispriced orders. In an emergency, stop the program immediately and act through your broker's own HTS/MTS.
> Always validate thoroughly in **paper trading (mode 1)** before going live.

---

## Table of Contents

| # | Section | # | Section |
|---|---|---|---|
| 1 | [Feature Overview](#1-feature-overview) | 6 | [Environment Variables & Credentials](#6-environment-variables--credentials) |
| 2 | [Trading Strategy](#2-trading-strategy) | 7 | [Project Structure](#7-project-structure) |
| 3 | [Risk Management](#3-risk-management) | 8 | [Architecture & Stability](#8-architecture--stability) |
| 4 | [Key Settings](#4-key-settings) | 9 | [Telegram Bot](#9-telegram-bot) |
| 5 | [Installation & Execution](#5-installation--execution) | 10 | [Reserved Orders · Journal · Known Issues](#10-reserved-orders) |

---

## 1. Feature Overview

Quotes, orders, analysis, and automated trading all run in the terminal. Each menu number is a functional unit.

| Menu | Feature | Details |
|---|---|---|
| `[0]` | Settings | Buy/sell strategy, scoring & market regime, risk & allocation, indicator parameters, environment/system. **Changes apply immediately while running and persist across restarts.** |
| `[1]` | Market Indices | Domestic/US/Europe/Asia indices, sector indices, commodities (gold, silver, copper, oil), FX, US Treasury yields, crypto, and **KRX spot gold**. Index name color encodes the regime (Bull / PendUp / PendDown / Bear). |
| `[2]` | Stock Analysis | Combines real-time quotes and technical indicators for domestic/US stocks and ETFs into a state: **Buy / Wait / Rise / Interest / Neutral / Caution / Sell**. Per-index deep analysis included. `[6] Signal History` shows each watchlist symbol's state over the last 10 trading days, judged at each day's regular-session close (in watchlist order, with the streak length); pick a number to see 20 days of scores and reasons. |
| `[3]` | Chart Analysis | Weekly/daily/hourly/intraday chart images, plus **AI chart image reading** (Gemini Vision). `[7] Batch` collects several stocks (watchlist, indices, direct input with comma-separated names or codes; `1,3,5-8`, `all` or search) and renders the same chart type for all of them at once (same quality as a single chart, up to `BATCH_CHART_MAX`=30). Charts are drawn from the last-added stock backwards, so the first stock in the list is drawn last (Telegram `/chart batch` too); the result table keeps the list order. `[8] Delete` removes chosen stocks by number, or all of them with `0`. `[7] Groups Setting` saves the current selection to a slot A–Z and loads it back later for a quick rerun (asks replace or append when other stocks are already selected; overwrite and delete ask for confirmation; stored in `json/chart_groups.json`). `[4] Edit` picks a group and adds stocks to it (choosing where they go; Enter puts them at the end) or removes them, saving each change and returning to the 3-7 screen; a selection loaded unchanged from that group follows the edit. When groups exist, `[7]` is the default on entering 3-7. |
| `[4]` | Backtesting | Single stock / **N-slot watchlist portfolio** / **Monte Carlo** (±1% price noise that persists for days, slippage variance, fill misses, 1,000 runs → mean, VaR 95%, stdev) / **Walk-Forward** validation. Optimization over buy score, RSI cap, stop width, pyramiding depth, and scoring weights runs alongside. |
| `[5]` | System Trading | Start/stop/status/report/log for the auto-trader, **per-symbol trading rules**, and **restricted symbols**. |
| `[6]` | Discovery & Financials | Naver theme ranking, **TradingView screener** (9 presets: top movers, gap-up, breakout, pullback, volume momentum, oversold rebound, value turnaround, high dividend, trend reversal — KR/US), AI theme analysis, AI stock diagnosis, investment calendar, disclosure monitoring, supply/overhang signals, financial snapshot, **investor net-buy and sector rankings** (bars of market-wide foreign / institutional / retail net buying for KOSPI and KOSDAQ, top net buys and sells by each investor type, top sectors by change and their constituents. Toss mode uses Toss rankings and Toss sectors; KIS mode uses intraday broker estimates for foreign / institutional flows, a settled ranking built from the confirmed flows of the top-turnover and estimate-listed stocks (before 18:00, when it ranks the previous session's confirmed flows, that session's KRX top-turnover stocks are added as candidates), and KRX industry indices. Only the latest business day is available, so they are shown on screen and never feed trading decisions). |
| `[7]` | Watchlist | Add/remove/view/edit/memo for domestic & US stocks and ETFs. `[2] Search Add Stock` also finds domestic and US symbols by name (Korean or English) and lets you pick one by number (the same search works in Direct Input of every other menu: analysis, charts, backtest, trading rules, AI diagnosis, orders and position analysis). Includes **candidate discovery** (rule-based screening with multi-select add). |
| `[8]` | Order Management | Buy, sell, modify, cancel, and **9 types of reserved orders**. |
| `[9]` | Assets | Asset summary, holdings, trade history (Excel export), trade evaluation, **position analysis** (direct entry handles unlisted assets — enter ticker `KRXGOLD` to register spot-gold holdings in grams and see ATR stop / trailing levels), **paper account management**. |

### Three Operating Modes

Chosen at startup or via `--mode`. Each mode keeps a separate config profile, so **settings used for validation never leak into live trading.**

| Mode | Name | Quotes | Orders | Purpose |
|---|---|---|---|---|
| `1` | Paper (Observation) | KIS live | Simulated fills | Long-run observation on live quotes — real orders blocked at the source, separate DB file |
| `2` | KIS Live | KIS live | **Real orders** | Live account |
| `3` | Toss Live | Toss | **Real orders** | Live account |

> The KIS simulation mode was retired on 2026-08-26. Its server is capped at 2 TPS and the
> account must be reissued every three months, and with no NXT/SOR support plus an open-order
> query bug its conditions diverged from live trading. **Mode 1 (paper) replaces it** — quotes,
> indicators, and decisions take the same path as live; only fills are simulated. The old
> `--mode 4` still works but warns and runs as mode 1.
>
> Paper fills default to an immediate full fill at the order price. To exercise the order state
> machine, `config.PAPER_FAULT_MODEL` (off by default) replays rejects, delays, partial fills and
> cancel/fill races **deterministically from a seed** — a fault-injection tool, not a market model.

### Highlights

**Trading & Quotes**
- Unified management of domestic/US stocks and ETFs; real-time quotes with buy/sell/modify/cancel orders
- **KRX after-market (16:00–20:00), NXT pre-market & SOR support** — from 2026-09-14 KRX runs an after-market session 16:00–20:00. Quotes and orders use the KRX after-market (exchange pinned to `KRX`, order types auto-mapped to the after-market codes `41` limit / `44` best-counter / `47` best-own; there is no market order, so market orders go out as best-counter; **ETF/ETN are not traded after hours — common stock only**); 15:30–16:00 is a break with no open venue, so the auto-trader and reserved orders stay closed for those 30 minutes and manual orders require confirmation. NXT runs pre-market only (08:00–08:50) and keeps using NXT quotes and orders there. Trading pauses during the KRX single-price auctions (08:50–09:00 and 15:20–15:30). **The auto-trader's default window is the KRX regular session, 09:00–15:30** (in KIS mode, indicators and daily bars are on a KRX regular-session basis). The primary source for domestic dailies, the **KRX Open API, reports the regular-session 15:30 close** (same as the exchange base price, KIS daily bars and Toss basePrice — measured 9/14 Samsung: 249,000), whereas **the KRX data-portal (FDR) daily close has been the after-market final print since 2026-09-14** (248,500 that day), so only the bars appended from FDR for today and the not-yet-published previous session carry the after-market value. Toss mode **remembers the regular-session close and swaps it into those bars** (Toss last price captured during the 15:30–16:00 break, else the yfinance daily close) — indicators use the same bars as KIS mode, and only days with no captured value keep the portal close. KIS mode restores the provisional evening close (after-market value shown by KIS between 16:00 and the overnight batch) to the 15:30 minute-bar close before caching. To run through the after-market, set the trading end time to `2000` under `[0] → 5-1` (both entries and exits run until then).
- **US day market** — uses KIS's dedicated exchange codes (`BAQ`/`BAY`/`BAA`) for the overnight ATS session, falling back to regular-session codes when there are no fills (including when the day-market code returns the base price with zero volume, as it does for SOXL and SOXS). During the exchange break (20:00–21:00 ET, 10:00–11:00 KST in winter) regular-session codes are frozen at the close, so if the day-market query fails then, the price is reported as unavailable instead of using that close. KIS orders, amendments and cancellations in this session go through the dedicated day-market API (limit only), and overseas reserved orders are watched in every open US session (pre, regular, after, day market). KIS mode follows the broker's acceptance hours: its after-hours session ends at 07:00 KST (09:00 for accounts with the extension, `KIS_US_AFTER_END_KST`) and day trading starts at 10:00, so in between reserved orders do not fire and manual orders ask before sending (half-day after-hours ends at 15:00 ET).
- **US regular-session close while the US market is closed** — on weekends and holidays, when every US session is closed, US stocks show the last regular-session close bar for price, change and indicators in every mode (table title `휴장(주말·공휴일) · 정규장 종가`). Toss reports the after-hours final print, so its numbers and indicators used to differ from KIS mode. Open sessions (pre, regular, after, day market) still use the live price; overseas index, FX and crypto charts are unaffected. Half days (the day after Thanksgiving, and July 3 / December 24 when they fall Monday–Thursday) close at 13:00 regular / 17:00 extended (ET), after which the title reads `장 마감(반일장) · 정규장 종가`.
- **KRX regular-session close after hours** (`USE_KRX_CLOSE_AFTER_HOURS`, ON by default) — once every session has closed, the current price is pinned to the KRX regular-session close. Turn it off to keep showing that day's last KRX after-market print until the next open. This setting only affects the displayed price — indicators use regular-session-close bars in both modes (Toss mode swaps the remembered regular close into the portal bars), and **order prices always use the live price.**
- **9 reserved-order types** — stop, breakout, limit, time, quant score, RSI, trailing buy/sell, EMA cross. Watched every 3 seconds in the background and persisted to the DB.

**Analysis & Discovery**
- Quant multi-factor scoring (10 points) with 7-state classification
- Per-symbol trading rules (score, RSI, stop-loss, trailing ratios)
- Candidate discovery — instead of letting a human pick "promising" names, it **filters by rule and fills by breadth** (excluding empirically weaker groups such as defensive sectors and holding companies), based on audit findings that a wider candidate pool keeps slots from idling
- Naver theme ranking crawler, TradingView screener integration

**AI Assistant (Gemini)**
- Stock deep-dive / index deep-dive / chart image reading (Vision) / market theme analysis / pre-market briefing / closing briefing / watchlist curation / conversational Q&A / backtest evaluation / trade autopsy
- **Safeguards**: ① every prompt carries the trend-following stance so counter-trend advice (fixed take-profit, averaging down) is not generated ② proposals already rejected by backtests are blocked from being re-suggested ③ reports state a confidence level and the **falsification condition** ④ ticker codes written by the AI are cross-checked against the KRX listing to flag non-existent codes or sub-threshold market caps
- Note: **Search Grounding (real-time web search) is not used.** Up-to-date inputs (macro indicators, investor flows, disclosures) are collected by the system and placed in the prompt.

**Disclosures (DART)**
- Disclosure monitoring (severity classification, AI positive/negative reading, automatic extraction of supply contracts, treasury stock, bonus issues, capital reduction, CB/BW)
- Investment calendar (key economic events plus expected ex-dividend dates, confirmed record dates, expected earnings dates)
- Supply/overhang signals (treasury-stock decisions, mezzanine overhang, insider and 5%-holder net changes)
- Financial snapshot (revenue/operating/net income changes, standalone quarterly results, ROE, debt ratio)
- **Automatic Telegram alerts** for material disclosures and same-day calendar items

**Operations**
- Telegram notifications and remote control (30+ commands)
- **Circuit breaker (CB) and VI alerts** based on exchange status flags. VI is monitored in both the KRX regular session and the after-market (16:00–20:00); CB exists only in the regular session and is checked there only.
- Live settings changes applied instantly; restricted-symbol management
- **Trading journal web sync** (outbox pattern plus a two-stage backfill)
- **Process stop detection** by an external cron watcher — it only notifies and never auto-restarts
- Memory caps and cache eviction for long unattended runs on a Raspberry Pi (1 GB)

---

## 2. Trading Strategy

> The auto-trader operates only on the **domestic stocks** in your watchlist (domestic ETFs are opt-in via `SYSTEM_INCLUDE_ETF`).

### Entry — every gate must pass

| # | Condition | Default |
|---|---|---|
| 1 | Total score ≥ `BUY_SCORE` | 7.0 |
| 2 | RSI < `BUY_RSI_MAX` (relaxed under super momentum) | 70 |
| 3 | Volume strength ≥ `BUY_VOL_STRENGTH` | 100% |
| 4 | Index above its moving average or within the deviation band (`MARKET_FILTER_MA`/`BAND`) | 80d / 1% |
| 5 | Trend quality < `TREND_QUALITY_MAX` (blocks momentum crashes) | 300 |

- **Entry ranking**: ① total score → ② trend quality → ③ proximity to the 52-week high → ④ volume strength.
  Trend quality is the annualized slope × R² of a log-close linear regression over 90 days (Clenow momentum); it breaks score ties, which occur on 25–32% of contested slot days.
- **Why trend quality has a ceiling**: higher is not better. Above 300 lies the **momentum-crash** zone right after a vertical run, where 20-day forward returns turn negative and the right tail is cut off.
- **Super momentum**: leaders near their 52-week high get a relaxed RSI cap so the trend can be ridden further.
- **Pyramiding**: only positions already up `PYRAMIDING_PROFIT_TRIGGER` (+10%) with an intact buy signal are increased (50% of held quantity, up to 3 times). **Averaging down is structurally impossible**, and the added tranche's stop is recomputed from the ATR at that moment and folded into the weighted-average stop. During the first 30 minutes after the open (`SYSTEM_ENTRY_OPEN_DELAY_USE`) pyramiding is held back just like new entries — an opening spike can push the gain past the trigger for a moment, and the add would be bought at that price (stop and trailing monitoring keep running).

### Exit — evaluated in priority order

1. **Stop loss** — ATR-based dynamic stop (`USE_ATR_STOP`, ON). The stop-width cap (default -15%) widens when KOSPI volatility runs above its long-run median (dynamic cap, up to about -26%). Live trading measures that ratio once a day from 15 years of confirmed index closes, independent of the market-filter setting; the current value appears in the risk line of `/health`. The **break-even stop** (raising the stop to +0.5% once peak profit clears the threshold) is off by default after measurement (`USE_BREAK_EVEN_STOP`).
2. **Time stop** — after `TIME_STOP_DAYS` (15), only names still **at a loss** with no upside momentum are cleared (winners are never sold on time alone).
3. **Trailing stop (primary exit · Chandelier)** — arming is set by the symbol's own volatility (break-even linked), then it sells on a dynamic callback from the high. **The arming multiplier and the callback multiplier are separate**, so arming earlier never narrows the exit line.
4. **Trend break** — full exit when the score falls below `SELL_SCORE` (4.0) **and** price loses the 60-day line (structural damage). A score drop alone does not sell, so ordinary pullbacks inside an aligned trend do not trigger early exits.

> **Disabled by default** (upside-capping options — hidden from the menu, editable only in `json/dynamic_config.json`): fixed take-profit, half take-profit, RSI-overheat selling, defensive half-sell, mean-reversion entries.

### Scoring (10 points, 0.5 increments)

| Factor | Weight | Components |
|---|---|---|
| **Trend** | 4.0 | MA alignment (EMA cluster capped at 2.0), early trend reversal, trend persistence (≥70% of the last 120 days above the 60-day line), MACD, SAR |
| **Momentum** | 2.5 | RSI bands, CCI, DMI cross, **price momentum** (6-month return + 52-week position ≥ 80%, withheld if 1M/3M are negative) |
| **Strength & Volume** | 1.5 | ADX ≥ 20, volume surge with an up candle, OBV / smart-money turnaround |
| **Synergy** | 2.0 | Trend start (above 60-day line + MACD positive + ADX ≥ 20), momentum burst (MACD positive + RSI ≥ 60 + OBV rising) |

| State | Condition | Meaning |
|---|---|---|
| **Buy** | score ≥ 7.0 and all gates pass | Enter |
| **Wait** | score ≥ 7.0 but RSI overheated | Waiting for a pullback (auto-promotes to Buy as RSI cools) |
| **Rise** | 6.0 ≤ score < 7.0 | Trend alive but below threshold |
| **Interest** | early reversal signals ≥ `INTEREST_SIGNAL_MIN` (3) | Manual swing monitoring; not an auto-buy target |
| **Caution** | past the overheat line | Risky |
| **Sell** | score < 4.0 and 60-day line lost | Exit |

---

## 3. Risk Management

**Position sizing — the min of three caps**
The order amount is the **smallest** of ① the base weight (concentration control) ② the risk-based cap (loss control) ③ the volatility cap (volatility normalization). ② and ③ are not multiplied because both are inversely proportional to ATR when ATR stops are used, so multiplying would shrink size as `1/ATR²`.

- **Max holdings with auto-linked weight** — with per-symbol weight at its default `0` (auto), the weight is `1 ÷ slots`, so changing only the slot count keeps the notional sum at 100%. A positive value allows a cash buffer (4 × 0.2 = 80%) or deliberate overcommitment.
- **Risk-based sizing** — caps single-trade loss against account equity (4% default); wider stops automatically get smaller positions.
- **Portfolio heat cap** — limits the summed loss if every holding fell to its effective stop simultaneously, to 10% of equity (`SYSTEM_MAX_PORTFOLIO_RISK`).
- **Volatility targeting** — normalizes annualized volatility to a 25% target via ATR, clamped so the scale-up never exceeds the base weight.
- **Dynamic risk scaling** — ① regime-linked (×0.6 in PendDown) ② whipsaw-rate linked (smaller in choppy markets) ③ stepped drawdown deceleration (−5% ×0.90, −10% ×0.80) ④ gap-risk buffer (stop width ×1.2). The multiplier is re-measured every cycle but only tightens within a day; it loosens at the next day's first cycle (and survives an intraday restart). It only shrinks entry size and never touches exit logic.

**Entry blocks & defenses**

| Guard | Behavior |
|---|---|
| Market index filter | Blocks new buys when the index falls more than 1% below its SMA80; resumes after recovering the same band. The backtest applies the identical rule |
| Direction unknown | If index data cannot be fetched, new buys are **held, not allowed** (fail-closed). Sell/stop paths never consult index state, so they keep working during outages |
| Correlation filter | Blocks a new buy correlated ≥ 0.7 with existing holdings (prevents portfolio concentration) |
| Two-stage technical filter | Holds buys on trend damage; **panic-selling zones (ADX ≥ 45 with -DI dominant) are blocked outright regardless of score** |
| Daily loss limit | If equity falls past the limit (−10%), **only new buys and pyramiding stop**. Exit monitoring keeps running and the block clears when the day rolls over |
| No stop, no entry | If neither ATR nor fixed stop is available, entry is skipped (never enter without an exit plan) |
| Pyramiding market gate | In a weak market, even a proven winner is not increased |
| Consecutive-error kill switch | Five consecutive API/system errors put the system into standby |
| Alert for exempt positions | Restricted symbols and ETFs outside auto-trading are not auto-sold — breaching the stop raises a **Telegram alert** instead (24h throttle) |

**Market regime and adaptive thresholds**
A dual-EMA rule: the fast EMA (9) crossing the slow EMA (41) counts as a confirmed trend only after the index advances **5% past the cross**. Reversals before confirmation are counted as whipsaws. The regime feeds the risk multiplier (PendDown ×0.6) and the whipsaw-rate scaling.

> **Adaptive thresholds (±0.5 buy score per regime) are off by default** (`USE_ADAPTIVE_THRESHOLD=False`, 2026-08-16). In a 10-year backtest the fixed threshold won (lost 25 of 36 pairs), and moving the threshold in either direction hurt. The 'Buy threshold' column below describes the behavior when it is turned on.

| Regime | Definition | Buy threshold (when adaptive is on) |
|---|---|---|
| Bull | Up-cross confirmed by +5% | Relaxed |
| PendUp | Up-cross, below 5% | Unchanged |
| PendDown | Down-cross, above −5% = **early trend breakdown** | Tightened |
| Bear | Down-cross confirmed by −5% | Tightened |

**Slippage** — 0.2% by default. Backtests apply it adversely; live orders shift the price toward a higher fill probability. (Large caps/ETFs 0.1–0.2% · KOSDAQ 0.3–0.5% · fast movers 0.5–1.0%)

---

## 4. Key Settings

`config.py` holds the defaults. Values changed under `[0] Settings` are saved to `json/dynamic_config.json` and survive restarts. Per-symbol overrides live under `[5] → 6. Per-symbol trading rules`.

| Group | Key | Default | Description |
|---|---|---|---|
| **Indicators** | `CHART_LOOKBACK_DAYS` | 730 | Lookback (headroom for the 120-day MA) |
| | `RSI_PERIOD` / `RSI_UPPER` / `RSI_LOWER` | 14 / 70 / 30 | RSI |
| | `SAR_AF_START` / `STEP` / `MAX` | 0.02 / 0.02 / 0.2 | Parabolic SAR acceleration |
| | `CCI_WINDOW` / `CCI_UPPER` / `CCI_LOWER` | 20 / +100 / −100 | CCI |
| | `ADX_PERIOD` | 14 | ADX (≥20 means a trend is present) |
| | `OBV_MA_PERIOD` | 5 | OBV moving average |
| **Entry** | `BUY_SCORE` / `RISE_SCORE` | 7.0 / 6.0 | Buy and rise thresholds |
| | `BUY_RSI_MAX` | 70 | RSI ceiling for entries |
| | `BUY_VOL_STRENGTH` | 100.0 | Minimum volume strength (%) |
| | `INTEREST_SIGNAL_MIN` / `INTEREST_MA60_NEAR` | 3 / 0.97 | "Interest" classification |
| | `TREND_QUALITY_MAX` / `LOOKBACK` | 300 / 90 | Trend-quality cap and window |
| | `SUPER_MOMENTUM_SCORE` / `W52_POS` / `SUPER_BUY_RSI_MAX` | 8.0 / 90% / 80 | Super momentum trigger and relaxation |
| | `PYRAMIDING_PROFIT_TRIGGER` / `RATIO` / `MAX_COUNT` | +10% / 0.5 / 3 | Pyramiding |
| **Exit** | `STOP_LOSS_RATE` | −7.0% | Fixed stop |
| | `USE_ATR_STOP` / `ATR_STOP_MULTIPLIER` | True / 2.0 | ATR stop |
| | `MAX_ATR_STOP_LOSS_RATE` | −15.0% | Safety cap on stop width |
| | `BREAK_EVEN_PROFIT_RATE` / `STOP_RATE` | 5.0% / +0.5% | Break-even stop |
| | `TIME_STOP_DAYS` / `MIN_PROFIT_RATE` | 15d / 0.0% | Time stop |
| | `TS_ACTIVATION_MODE` / `TS_ACTIVATION_ATR_MULTIPLIER` | breakeven / 3.0 | Trailing arming |
| | `TRAILING_ATR_MULTIPLIER` / `CALLBACK_RATE` | 3.5 / 5.0% | Trailing callback (whichever is larger) |
| | `SELL_SCORE` | 4.0 | Trend-break exit (with the 60-day line lost) |
| **Risk** | `SYSTEM_MAX_HOLDINGS` | 4 | Max holdings (slots) |
| | `SYSTEM_INVEST_PER_STOCK` | 0 (auto) | Per-symbol weight — `1÷slots` when 0 |
| | `SYSTEM_RISK_PER_TRADE` | 4% | Max loss per trade |
| | `SYSTEM_MAX_PORTFOLIO_RISK` | 10% | Portfolio heat cap |
| | `TARGET_VOLATILITY` | 25% | Volatility target |
| | `GAP_RISK_BUFFER` | 1.2 | Gap-risk buffer |
| | `MARKET_FILTER_MA` / `BAND` | 80d / 1% | Market filter |
| | `USE_CORRELATION_FILTER` / `CORRELATION_THRESHOLD` | True / 0.7 | Correlation filter |
| | `SLIPPAGE_RATE` | 0.002 | Slippage |
| **Scoring** | `TREND`/`MOMENTUM`/`STRENGTH`/`SYNERGY` | 4.0 / 2.5 / 1.5 / 2.0 | Factor weights |
| **Regime** | `REGIME_EMA_FAST`/`SLOW`/`CONFIRM_PCT` | 9 / 41 / 5% | Regime detection |
| | `USE_ADAPTIVE_THRESHOLD` | False | Enable per-regime threshold adjustment (off by default) |
| | `BULL_SCORE_ADJ` / `PENDING_DOWN_SCORE_ADJ` | −0.5 / +0.5 | Per-regime threshold adjustment (only when adaptive is on) |

> Slot count follows the seed: ~2M KRW → 3 · 3M–10M → 4 · 15M–50M → 5 · 50M+ → 6. Sizing scales with equity, so a larger seed keeps the same exposure ratio and only raises the amounts.

---

## 5. Installation & Execution

**Requirements**: Python 3.12+, a brokerage account and API keys.

```bash
# 1) Get the source
git clone https://github.com/your-username/my-stock-hts.git
cd my-stock-hts

# 2) Virtual environment (recommended)
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate

# 3) Dependencies
pip install -r requirements.txt
pip install -r requirements-dev.txt   # for development and tests
python tools/core_checks.py           # fast core checks (decision/order/config invariants, DB schema, auto-trading cycle replay, ~20s) — run before every commit
python tools/check_secrets.py --install # install git hooks that block commits containing keys or account numbers (once per machine)
python -m pytest                      # full regression suite (includes clock-dependent tests; run when needed)

# 4) Run
chmod +x run.sh                    # first time only
./run.sh                           # interactive menu
./run.sh --help                    # options
./run.sh --mode 1 --auto           # start auto-trading immediately in paper mode
./run.sh --webchart                # also serve the chart gallery web dashboard
```

- `run.sh` activates the virtual environment and installs dependencies for you. **`requirements.txt` is the single source of truth** for dependencies, and `run.sh` reads that file.
- The TradingView screener (`tradingview-screener`) and the secondary index/Treasury source (`tvdatafeed`) **disappeared from their distribution sites in December 2026 and were removed from the dependency list.** Menu 6-2 and Telegram `/scan` are unavailable on fresh installs, and on existing installs the search does not work while TradingView refuses the requests.
- The `holidays` package is **not** silently upgraded at startup — if the holiday calendar changed on every launch, trading-hour decisions would change without anyone noticing. Instead **the app upgrades it in the background every 7 days**, diffs the next 400 days of KR/US/exchange holidays before and after, and **reports any changed dates via Telegram and the log** (the new calendar applies from the next start). No cron is needed; `tools/update_holidays.sh` remains for manual runs.
- **Days with shifted sessions are table-driven.** On the CSAT day (every session delayed by one hour, regular session 10:00–16:30) and the first trading day of the year (10:00 open) every 09:00/15:30 literal would be wrong, so session phase, trading window, single-price auction breaks (opening and closing), open-delay hold, settled-close baseline, NXT phase and the times printed in session-change alerts all go through one source (`api.krx_session_shift`). The first trading day is computed from the calendar, and **the CSAT date is fetched automatically by the startup check from the KICE schedule (suneung.re.kr)** into `json/krx_session_shift_auto.json` (the stored value is kept when the fetch fails). `config.KRX_SESSION_SHIFT_DAYS` is a manual/offline override layered on top; from October on, the startup check warns if no source knows the current year's CSAT date.
- **The system timezone must be KST.** Every domestic session and holiday decision trusts local time as KST. If a laptop boots abroad or a Raspberry Pi image runs on UTC, the startup check reports a failure and **the auto-trader's time gate stays closed** (manual menus still work). Run `timedatectl set-timezone Asia/Seoul` (Linux) and restart.
- **One instance per mode, per host.** A second launch names the process already holding the mode and exits — two instances fight over Telegram polling (409), the KIS rate/websocket/token budget, and the same DB file. Add `--allow-duplicate` for a read-only second instance (the account lock still blocks live orders).
- **Chart web dashboard (`--webchart`)** — view generated charts in a browser when no image viewer is available (SSH / headless). It is a static file server running as a daemon thread inside the same process, serving `chart/` only, at `http://<server IP>:9095/` by default.
  - Change the port/binding with the `WEBCHART_PORT` / `WEBCHART_HOST` environment variables. **Avoid 6000, 6566, 6665-6669, 6697 and 10080** — browsers block those ports and return `ERR_UNSAFE_PORT`.
  - **There is no authentication.** The default binding is `0.0.0.0` (reachable from other devices on the same network); on an untrusted network set `WEBCHART_HOST=127.0.0.1` and use an SSH tunnel.
  - **Drag to reorder cards** — the default order is newest-first, but if you drag a card into place, **that browser** remembers the order (localStorage; the server is not involved). Newly rendered charts appear at the front, newest-first; "최신순으로 되돌리기" at the top resets it.
  - **Delete a card (✕)** — hovering a card reveals ✕, which deletes the chart PNG (and its thumbnail) on the server. Only `*.png` files directly under `chart/` are eligible; since the server is unauthenticated, anyone on the same network can delete, so set `WEBCHART_ALLOW_DELETE=0` on an untrusted network (the button disappears too).
  - To serve charts on their own, run `python tools/web_server.py`.
  - **Batch generation (`[3]-7`)** — charts for the selected stocks land in the gallery one after another. Without the web dashboard, no viewer is opened; only the `chart/` location is printed.
  - The server **stays up while charts are being rendered** (it is a thread in the same process). It used to be stopped and restarted around rendering, which only made sense while it was a separate process being reclaimed for memory.
- **Raspberry Pi memory (`CHART_DPI`)** — the memory spike during rendering grows with the square of the DPI. Measured (16x9 inches, RSS delta): `100`->+9MB, `150`->+13MB, `200`->+22MB, `300`->+53MB. matplotlib itself already holds ~145MB, so on a 1GB Pi a 300 DPI spike invites the Linux OOM killer (on 2026-08-26 it did kill the web server process for exactly this reason). On a Pi, prefer `CHART_DPI=150` — a quarter of the spike, and 2400x1350 is plenty readable. The default is unchanged at `300`.
- **Theme-independent colors** — the 16 named colors (red, blue, …) are emitted as fixed 256-color codes (`core/vivid_colors.py`), so a pastel terminal theme in cmux/iTerm2 etc. no longer washes them out. Set `HTS_VIVID_COLORS=0` to use the terminal theme's colors instead (automatically off on 16-color-only terminals).
- Use `run.bat` on Windows; for always-on Linux hosts see `tools/stock-hts` (tmux session setup).

---

## 6. Environment Variables & Credentials

Secrets live in **environment variables**. Put them in a shell profile such as `~/.htsrc` with `export`; `run.sh` sources that file (a `.env` file also works — see `.env.example`).

> **After adding or changing a variable, re-source the shell (`source ~/.htsrc`) and restart the program.** A process that is already running will not pick up new variables. The startup pre-flight prints one line per integration so you can confirm what is actually enabled.

### 6.0 At a glance

| Area | Variables | Required | Without it |
|---|---|:---:|---|
| KIS live | `REAL_APP_KEY` `REAL_APP_SECRET` `REAL_ACC_NUM` | mode 2 | Live trading unavailable |
| KIS auto-trading account | `AUTO_APP_KEY` `AUTO_APP_SECRET` `AUTO_ACC_NUM` | optional | Shares the live key |
| KIS paper mode | `VIRT_APP_KEY` `VIRT_APP_SECRET` `VIRT_ACC_NUM` | mode 1 | Paper mode unavailable |
| KIS fill notifications (WS) | `REAL_HTS_ID` (or `KIS_HTS_ID`/`HTS_ID`) | optional | Fill detection falls back to REST polling |
| Toss Securities | `TOSS_APP_KEY` `TOSS_APP_SECRET` `TOSS_ACC_NUM` | mode 3 | Toss mode unavailable |
| Telegram | `TELEGRAM_BOT_TOKEN` `TELEGRAM_CHAT_ID` `TELEGRAM_INSTANCE_NAME` | recommended | No alerts or remote control |
| Google Gemini | `GEMINI_API_KEY` `GEMINI_MODEL` `GEMINI_FALLBACK_MODEL` | optional | All AI features disabled |
| OpenDART | `DART_API_KEY` | optional | Domestic disclosure/dividend/financial features disabled |
| FRED | `FRED_API_KEY` | optional | Only US indicator dates are missing |
| TradingView | `TV_USERNAME` `TV_PASSWORD` | optional | Anonymous mode (lower quota and stability) |
| KRX Open API | `KRX_OPENAPI_KEY` | recommended | The **primary source** for domestic dailies, indices, VKOSPI200, futures and spot gold (§6.8). Without it they fall back to FDR and other alternate sources |
| Trading journal sync | `JOURNAL_API_URL` `JOURNAL_API_KEY` and others | optional | Journal sync disabled |

---

### 6.1 Korea Investment & Securities (KIS)

**How to obtain**
1. Open an account (e.g. via the mobile app)
2. Apply for the **KIS Developers** service
3. Issue the App Key / App Secret under **My Page > My Services > Issue**
4. Issue a **second key** for paper mode (mode 1) — TPS, WebSocket, and token-issuance limits are
   all per app key, so sharing one key makes the two instances eat each other's budget
5. (Optional) Note your **KIS HTS login ID** if you want real-time fill notifications over WebSocket

```sh
export REAL_APP_KEY="..."   ; export REAL_APP_SECRET="..." ; export REAL_ACC_NUM="12345678-01"
export VIRT_APP_KEY="..."   ; export VIRT_APP_SECRET="..." ; export VIRT_ACC_NUM="12345678-01"
export REAL_HTS_ID="myhtsid"                 # optional — subscription key for fill notifications
```

- **`AUTO_*` (optional)** — for running auto-trading on a separate account and app key. KIS limits (20 TPS, one concurrent WebSocket, token issuance) are **all per app key**, so splitting manual lookups from auto-trading keeps them from consuming each other's budget.
- **`VIRT_*` (mode 1)** — a dedicated key for paper mode, so observation never interferes with the live instance's order path. `VIRT_ACC_NUM` is **display-only** (it identifies the instance in alert footers); the internal account number is always `PAPER` as a safeguard.
- **`*_HTS_ID` (optional)** — the subscription key for fill notifications (H0STCNI0) is the HTS login ID. Without it, fill detection falls back to REST polling.
- Account numbers use the `12345678-01` form (8-digit account + 2-digit product code).

### 6.2 Toss Securities

**How to obtain**
1. Open a Toss Securities account in the **Toss app**
2. Apply for Open API access in the **Toss Securities developer center**
3. Issue the **App Key / App Secret**
4. **Register your allowed IP (required)** — see the warning below

```sh
export TOSS_APP_KEY="..." ; export TOSS_APP_SECRET="..."
export TOSS_ACC_NUM="..."     # optional — the first account is selected if omitted
```

> ⚠️ **Toss requires IP allow-listing.** From an unregistered network (mobile tethering, VPN, dynamic IP) token issuance itself is refused with `IP address not allowed`. Register the **public IP** of the machine that will run the program (developer center → app settings → allowed IPs); a static IP line is recommended for always-on operation.
> KIS does not require IP registration, but if you set a customer-IP restriction on the key, only that IP will connect. On token failure the pre-flight check prints your **current public IP along with cause-specific guidance**.
> ⚠️ **Toss allows only one valid token per app key.** Issuing a token with the same key on another machine revokes the token the first machine was using at once (REST gets a 401 and re-issues; the WebSocket is closed with `auth-revoked` and reconnects with a new token). Test lookups from anywhere other than the machine running Toss mode briefly disturb that machine.
> Checking rate limits: `python tools/toss_tps_probe.py --limits` calls each group once and shows the per-second limit the server reports next to the program's setting. For the reason above, run it **on the machine that runs Toss mode (the Pi)**.

### 6.3 Telegram Bot

**How to obtain**
1. Search for **@BotFather** in Telegram and start a chat
2. Send `/newbot` and follow the prompts to name the bot
3. Copy the issued **API token**
4. Send any message (e.g. `start`) to your new bot
5. Run `python tools/get_telegram_chat_id.py`, paste the token, and it prints your **Chat ID**

```sh
export TELEGRAM_BOT_TOKEN="123456:ABC-DEF..."
export TELEGRAM_CHAT_ID="123456789"
export TELEGRAM_INSTANCE_NAME="RasPi3B"   # optional — alert prefix for multi-host setups
```

### 6.4 Google Gemini (AI features)

**How to obtain**
1. Open [Google AI Studio](https://aistudio.google.com/) and sign in with a Google account
2. **Get API key** → **Create API key**
3. The key runs on the **free tier** by default (no charge within the daily request quota)

```sh
export GEMINI_API_KEY="AIza..."
export GEMINI_MODEL="gemini-flash-latest"               # optional (default)
export GEMINI_FALLBACK_MODEL="gemini-flash-lite-latest" # optional — used on 429 (quota exceeded)
```

> The free tier's per-model daily quota is easy to hit. **Do not leave the fallback model empty** — on quota (429) or overload (503) the system retries automatically on the fallback.

### 6.5 OpenDART (disclosures)

Powers domestic **disclosure monitoring, the dividend/earnings calendar, supply/overhang signals, and financial snapshots**. Without it only those features are disabled; overseas dividends and earnings still come from yfinance without a key.

**How to obtain**
1. Go to [OpenDART](https://opendart.fss.or.kr) → **Apply/Manage Auth Key > Open API application** (top right)
2. Fill in basic details such as email and submit (issued instantly, free)
3. Retrieve the **40-character key** from the email (or under *Apply/Manage Auth Key > Open API key*)

```sh
export DART_API_KEY="40_character_key"
```

> The daily quota is 20,000 calls; the program only queries watchlist symbols once a day, well inside the limit.
> On first run it downloads the ticker↔DART corp-code mapping and caches it in `json/dart_corp_map.json` (auto-refreshed monthly).

### 6.6 FRED (US economic calendar)

Needed only for **US indicator release dates** (CPI, employment, PCE, PPI, GDP, retail sales, JOLTS) at the top of `[6] → 5. Investment Calendar`. FOMC dates come from the Federal Reserve's own calendar, **Bank of Korea MPC meetings** from the bok.or.kr annual schedule table (it lists the rest of the current year's meetings; next year appears automatically once published in December), **Bank of Japan (BOJ) Monetary Policy Meetings** from the boj.or.jp English schedule table (day two of the meeting = decision day; Outlook Report meetings are flagged), and KR/US quadruple-witching dates are computed locally, so all of these **work without a key**. Every schedule is **fetched fresh on each query**; the cache is only a fallback when a fetch fails.

**How to obtain**
1. Go to [FRED API Keys](https://fredaccount.stlouisfed.org/apikeys) → **Create New Account** if needed (free, email verification)
2. After signing in, click **Request API Key**, describe your use briefly, and submit (issued instantly)
3. Copy the **32-character key**

```sh
export FRED_API_KEY="32_character_key"
```

> FRED publishes scheduled future release dates, so the dates shown are **official, not estimated** (US local time). Results are saved to `json/econ_calendar_cache.json` and used only as a fallback when a fetch fails. One-off events with no machine-readable source (summits etc.) can optionally be entered in `json/econ_calendar_seed.json` — BOK, FOMC, BOJ and US releases are fetched automatically, so do not add them there.

### 6.7 TradingView (index & Treasury stability)

Not a key issuance — these are **your existing TradingView account credentials**. With them, tvDatafeed (used for indices and US Treasury yields) runs in logged-in mode with a better quota and stability than anonymous access.

```sh
export TV_USERNAME="tv_id"
export TV_PASSWORD="tv_password"
```

- Without them it runs anonymously and logs a WARNING (INFO on successful login).
- The token is cached for **7 days** in `data/tv_token.json` so restarts do not re-login — frequent logins trigger TradingView **CAPTCHA**. If a CAPTCHA appears, retry later or sign in once in a browser and restart.

### 6.8 KRX Open API (`KRX_OPENAPI_KEY`)

Sign up for free at [openapi.krx.co.kr](https://openapi.krx.co.kr) → apply for the **services** in the table below → request an **API key** on My Page (usually approved within a day). One key covers everything below; 10,000 calls per key per day.

```sh
export KRX_OPENAPI_KEY="your_key"
```

> The former `KRX_ID`/`KRX_PW` (data.krx.co.kr web login) are **no longer used — remove them from `.htsrc`.** That path (pykrx scraping) violates KRX terms §10-2 (no automated collection) and got the IP blocked (2026-09-17); it was removed from the code together with the pykrx package on 2026-10-05. If installed, you can remove it with `pip uninstall pykrx`.

Services to apply for (each is approved separately — an unapproved service answers 401 and falls back):

| Service (category) | Used for | Without it |
|---|---|---|
| KOSPI / KOSDAQ / KONEX **daily trading info** (stocks) | Domestic stock dailies (indicators, backtests, audits) | FDR (Naver) fallback |
| ETF / ETN **daily trading info** (ETP) | ETF/ETN dailies (charts, validation) | FDR (Naver) fallback |
| KOSPI / KOSDAQ / KONEX **issue base info** (stocks) | Listed-symbol master (market type, AI output validation, stock names); market cap, section (administrative issues) and share class (preferred) for watchlist discovery | FDR cached listing (without an API key) |
| KOSPI / KOSDAQ series **daily index prices** (indices) | Settled bars for KOSPI, KOSDAQ, KOSPI200, KOSDAQ150 | Real-time sources only |
| **Derivative index prices** (indices) | VKOSPI200 with OHLC | None (mode 2 KIS only) |
| **Futures daily trading info** (derivatives) | KOSPI200 futures front month (day and night) | None (mode 2 KIS only) |
| **Gold market daily trading info** (general) | KRX spot gold OHLC + volume | Naver (close only → flattened bars) |

The Open API is keyed by **one base date × all instruments**, so daily snapshots accumulate in `data/krx_openapi.db` and symbols are sliced from there. The app fetches at most 60 calls per request (the few missing days); the initial load is done once with a tool:

```sh
python3 tools/krx_openapi_backfill.py --days 1200            # operations (includes indicator warm-up)
python3 tools/krx_openapi_backfill.py --days 4050 --only stocks   # 10 years of stocks for audits
python3 tools/krx_openapi_backfill.py --status               # coverage
```

A Raspberry Pi can simply copy `data/krx_openapi.db` from the Mac (pure settled data, identical across machines). The previous day's data is published at 08:00 on the next business day, so **today's bar is topped up via the FDR path (Naver dailies)** and intraday prices still come from the real-time sources. Daily trading info arrives as raw prices and is adjusted with each day's base price (close − change), covering splits, reverse splits, rights offerings and capital reductions. On an event day the Open API has no row for that day yet, so the settled history is rescaled by the ratio of the previous day's open in the overlapping Naver bar, preventing a false gap. The FDR path no longer goes through the FinanceDataReader library: it fetches the same sources (Naver dailies, FDR's GitHub listing cache) directly, only the range it needs and with timeouts (the library has no timeouts and contacts data.krx.co.kr before every listing fetch). The audit tools also read KOSPI/KOSDAQ index history (from 2010) from the Open API store, so the `finance-datareader` package is no longer installed (its index cache stopped updating on 2026-09-17).

> KRX only publishes **settled bars after the close**, so intraday prices still come from the existing real-time sources.
> **VKOSPI200 and KOSPI200 futures are mode-2 (KIS live) only.** Neither has an alternative real-time source, and filling the gap with settled bars leaves a stale number for the whole session — futures sessions cover nearly the whole day (day 09:00–15:45, night 18:00–06:00), drifting up to a full day (measured 40-point divergence during a night session), and a volatility index goes quiet precisely when volatility spikes. Rather than display an inaccurate number, both are omitted from the index list in Toss mode.

### 6.9 Trading journal web sync

Sends fills to a remote trading-journal server ([stock-memo](https://github.com/batmi/stock-memo)). The protocol follows [`UniversalTradingHistoryAPI.json`](UniversalTradingHistoryAPI.json) (OpenAPI 3.1), shared by both projects.

1. **Toggle**: `[0] → 5. Environment & System → 3. Data & Communication → Trading journal sync` (OFF by default)
2. **API key**: web dashboard → **Settings → HTS integration API key**

```sh
export JOURNAL_API_URL="https://memo.example.com"   # required (HTTPS recommended)
export JOURNAL_API_KEY="skm_..."                    # required
export JOURNAL_SOURCE="my-stock-hts"                # optional — must differ per installation
export JOURNAL_BOT_ID=""                            # optional (defaults to JOURNAL_SOURCE)
export JOURNAL_BOT_LABEL=""                         # optional — display name on the web
```

> The toggle **and** both URL and key must be present; the menu tells you what is missing.
> Running several hosts? `JOURNAL_SOURCE` must differ per machine, or the backfill checkpoints overwrite each other and leave gaps.
> Virtual trading (mode 1) uses **its own journal account** — put a separate `JOURNAL_API_KEY` in that machine's `~/.htsrc` and its records never mix with the live ones on the server.

The sync has three strands.

| Strand | What it does |
|---|---|
| **Queued send** | Fills are queued in the same transaction that records them; a background worker sends them in batches, so the trading loop never waits on the network. |
| **Correction (PATCH)** | When a partial fill settles across several polling cycles, the quantity and realized P&L are recomputed; that correction is pushed to the server. Re-POSTing a fill the server already has is discarded as a duplicate, so an already-sent record can only be fixed with `PATCH`. |
| **Opening balance** | Positions held when the sync is first switched on are seeded as buy records, **once per account**. Without them the first sell of a pre-existing holding is flagged "no buy record" and the position count goes negative. Symbols that already have a local buy record are skipped — that buy reaches the server on its own, and a seed on top would create a second one. |

---

## 7. Project Structure

```text
my-stock-hts/
├── main.py                 # Entry point — menus and routing
├── config.py               # Single source of settings (defaults, env vars, dynamic validation)
├── run.sh / run.bat        # Launchers (auto-install dependencies)
├── requirements.txt        # Single source of runtime dependencies — read by run.sh
├── requirements-dev.txt    # Development/test dependencies (pytest)
│
├── core/                   # Lowest layer — code that knows nothing about trading
│   ├── constants.py        #   TR IDs, field mappings
│   ├── indicators.py       #   Indicator math (RSI, MACD, ADX, ATR, SAR…)
│   ├── utils.py            #   Dates, formatting, shared helpers
│   ├── jsonio.py           #   JSON load/save helpers
│   ├── caching.py          #   TTL cache (item caps, auto eviction)
│   ├── vivid_colors.py     #   Pins the 16 named colours to 256-colour codes (theme-independent)
│   ├── executors.py        #   Global thread pools (AI, IO, Telegram)
│   ├── trading_cost.py     #   Single source for fees and taxes
│   ├── tv_scanner.py       #   Single gateway to the TradingView scanner (pauses automatic lookups for 10 minutes when refused)
│   ├── trade_tags.py       #   Single source for trade-reason tags (balance screen + Telegram)
│   ├── code_version.py     #   Commit of the running code (start-up log, heartbeat, /health)
│   ├── session.py          #   Session, token, and mode management
│   └── context.py          #   Thread-global state and locks
│
├── brokers/                # Raw broker clients
│   ├── toss_api.py         #   Toss Securities Open API
│   └── realtime.py         #   Realtime WebSocket — KIS (quotes, fills) / Toss (order events)
│
├── api/                    # Quote/order API layer (callers use api.func())
│   ├── auth.py             #   Token issuance/refresh, shared call entry point
│   ├── http.py             #   TPS gate, retries, connection pool
│   ├── quotes/             #   Prices, order book, flows, overseas detail / NXT multi-quote
│   ├── charts.py           #   Daily, weekly, intraday bars
│   ├── chart_cache.py      #   Chart memory/disk cache, watchlist warm-up
│   ├── indices.py          #   Indices and K200 futures
│   ├── yf_quotes.py        #   yfinance / TradingView quotes
│   ├── sessions.py         #   Session detection (regular, pre, after, day market)
│   ├── market_calendar.py  #   Holidays and overseas clocks
│   ├── instruments.py      #   NXT eligibility, ETF/ETN detection
│   ├── account.py          #   Balances, fills, open orders
│   ├── orders.py           #   Place, modify, cancel, deposits
│   └── toss.py             #   Toss layer + domestic daily-bar fallback
│
├── modules/                # Feature modules (mapped to menu numbers)
│   ├── settings.py         # [0] Settings
│   ├── market.py           # [1] Market indices
│   ├── analysis.py         # [2] Quotes and technical analysis
│   ├── signal_history.py   #     [2]-6 Signal history (daily state, streak and reasons for watchlist symbols)
│   ├── stock_search.py     #     Find a symbol by name — shared by Direct Input in every menu (KIS public master files, domestic and US)
│   ├── judgment.py         #     Decision core (scoring, stock state, index regime, 52-week position) — re-exported by analysis
│   ├── score_model.py      #     Structured score results (item IDs, status, contributions, boundary probes)
│   ├── exit_rules.py       #     Shared exit-decision layer (live and backtest use one priority chain)
│   ├── position_sizing.py  #     Shared entry sizing (base weight, risk and volatility caps, min-combined)
│   ├── run_manifest.py     #     Experiment run records (commit, config, data sources, seeds, results → data/audit_runs/)
│   ├── chart.py            # [3] Chart rendering
│   ├── chart_batch.py      #     [3]-7 Batch chart generation (many stocks, same quality)
│   ├── web_dashboard.py    #     Responsive web dashboard for chart galleries
│   ├── backtest.py         # [4] Single-symbol backtesting
│   ├── portfolio_backtest.py #   N-slot portfolio backtest (slot competition, cash, heat cap)
│   ├── benchmark.py        #   Benchmarks — buy-and-hold of the same symbols, KOSPI, KOSDAQ (backtest screens and audits)
│   ├── auto_trade/         # [5] System trading
│   │   ├── engine.py       #     Trading engine (strategy, orders, risk)
│   │   ├── trader.py       #     Trader core (singleton, initial state, mixin composition, shared methods)
│   │   ├── reporting.py    #     Trader screens and reports (status, ops health, performance report, log viewer)
│   │   ├── market_risk.py  #     Trader market and risk state (market filter, judgement on hold, risk multiplier, stop-cap ratio)
│   │   ├── account_sync.py #     Trader account sync (equity baseline, transfer detection, account circuit breaker, external-fill sync)
│   │   ├── selling.py      #     Trader selling (sell loop, unmanaged-position alerts, stop protection, trailing anchor, corporate actions, after-close signals)
│   │   ├── buying.py       #     Trader buying (account-state gates, re-entry guards, candidate analysis and gates, order execution, pyramiding)
│   │   ├── lifecycle.py    #     Trader startup and stop (initialization, duplicate-instance lock, DB checks, start/stop alerts)
│   │   ├── loop.py         #     Trader main loop (one cycle, server-outage wait, cycle timing, memory alerts, stall watch)
│   │   ├── conclusion.py   #     Fill monitoring and confirmation
│   │   ├── performance.py  #     Performance-report math (record cleanup, statistics; pure functions)
│   │   ├── common.py       #     Shared helpers (restrictions, hours, order status)
│   │   └── menu.py         #     Trading-rule and restriction menus
│   ├── theme_analysis.py   # [6] Discovery + AI (Gemini) reports
│   ├── manage/             # [7] Watchlist + [6-5~8] fundamentals
│   │   ├── watchlist.py    #     Add/remove/view watchlist
│   │   ├── discover.py     #     [7-4] Candidate discovery
│   │   ├── events.py       #     [6-5] Dividend/earnings calendar
│   │   ├── econ_events.py  #     Key economic events (FRED, Fed, BOK, BOJ)
│   │   ├── scan.py         #     Shared parallel fetch collector (failure counts shown on screen)
│   │   ├── disclosure.py   #     [6-6] Disclosure monitoring
│   │   ├── insider.py      #     [6-7] Supply and overhang signals
│   │   ├── financials.py   #     [6-8] Financial snapshot
│   │   ├── toss_rankings.py#     [6-9] Investor net-buy and sector rankings (Toss)
│   │   └── kis_rankings.py #     [6-9] Investor net-buy and industry rankings (KIS)
│   ├── trading.py          # [8] Order management
│   ├── account.py          # [9] Assets and balances
│   ├── paper_broker.py     # Paper-mode virtual broker (intercepts at the api layer)
│   ├── paper_report.py     # [9-6] Paper account reporting
│   ├── reserved_order_monitor.py # Reserved-order watcher thread
│   ├── holiday_calendar_update.py # 7-day auto refresh of the holidays package with before/after diff alerts
│   ├── krx_daily.py        # Domestic daily bars (Open API first → FDR fallback; today's bar appended from FDR — its close swapped to the regular-session close by api/toss)
│   ├── krx_openapi.py      # KRX Open API primary source (per-date snapshots in data/krx_openapi.db, backfill, split adjustment)
│   ├── krx_data.py         # Official KRX data (gold, indices, VKOSPI200, KOSPI200 futures — delegated to Open API)
│   ├── intraday_bars.py    # Intraday bar collection/cache (tvDatafeed)
│   ├── dart_api.py         # OpenDART integration
│   ├── industry.py         # Domestic industry (DART company profile KSIC code, 180-day cache — discover rules)
│   ├── ksic11.py           # KSIC rev. 11 name table (do not edit by hand)
│   ├── market_halt.py      # Circuit breaker / VI detection
│   ├── telegram_bot.py     # Telegram command handling
│   ├── telegram_notify.py  # Telegram sending
│   ├── scheduler.py        # Background scheduler
│   ├── heartbeat.py        # Process liveness stamps
│   ├── instance_lock.py    # Duplicate-instance guard (per app key)
│   ├── db_manager.py       # DB connections and queries
│   ├── db_queue.py         # Single-worker queue proxy (blocks SQLite locks)
│   ├── holdings_backfill.py# Rebuild trade history from broker fills
│   ├── journal_sync.py     # Trading journal sync (outbox)
│   └── prompts.py          # AI prompt templates
│
├── tools/                  # Diagnostics and utilities (137 files)
│   ├── web_server.py       #   Thin CLI to serve the chart gallery standalone (logic lives in web_dashboard)
│   ├── hts_watchdog.py     #   Process watchdog (cron) — alerts only, no restarts
│   ├── pi_weekly_check.py  #   Weekly check of a copied DB + logs — read-only
│   ├── get_telegram_chat_id.py  # Verify Telegram Chat ID helper
│   ├── update_holidays.sh  #   Manual holiday-library refresh (automatic refresh lives in modules/holiday_calendar_update)
│   ├── journal_sync_e2e.py #   End-to-end journal sync verification
│   ├── check_*.py          #   Quote, fill, balance, and API diagnostics
│   ├── audit_common.py     #   Shared audit contract (exit sample, metrics)
│   └── audit_*.py          #   Strategy-dial backtest audits (~80 scripts)
│
├── tests/                  # pytest unit and integration tests (5,900+)
│
├── json/                   # [auto] settings and state
│   ├── stock.json                 # Watchlist
│   ├── restricted_stocks.json     # Restricted symbols
│   ├── dynamic_config.json        # Live baseline settings
│   ├── dynamic_config.{sim,toss,paper}.json  # Per-mode profiles (deltas only)
│   ├── daily_asset_state.json     # Start-of-day equity (daily loss limit)
│   ├── token_cache.json           # API token cache
│   └── dart_corp_map.json         # DART corp-code mapping cache
├── db/                     # [auto] SQLite (trades, reserved orders, signal ledger)
├── logs/                   # [auto] logs and heartbeat.json
├── chart/                  # [auto] chart images (one per stock+period, overwritten on redraw)
└── data/                   # [auto] Excel/CSV exports, intraday cache
```

**Layering rule**: dependencies flow only `core` → `brokers` → `api` → `modules`. Lower layers never import upper layers at module top level (deferred imports inside functions are allowed), and `tests/test_layer_packages.py` enforces this.

---

## 8. Architecture & Stability

**Concurrency**
- **DB queue proxy** — every DB write is routed through a single worker queue, eliminating `database is locked` across threads.
- **Global thread pools** — AI, IO, and Telegram pools are reused instead of spawning threads ad hoc.
- **Thread-safe dynamic settings** — runtime changes take an `RLock`, and **Pydantic** validates types and ranges.

**Order safety**
- **Order state machine** — tracks accept → fill → cancel → partial fill to prevent duplicate orders and ghost positions. A lost order response is never retransmitted; it is **reconciled against the day's order history** instead.
- **Kill switch** — consecutive errors move the system to standby to protect the account.
- **Single-instance guard** — warns at startup if another process holds the same app key (TPS, WebSocket, and token limits are per app key).

**Quote consistency**
- **Unified real-time price** — the analysis screen and the auto-trader compute indicators from the same intraday price through a single entry point (`indicators.apply_realtime_price`).
- **WebSocket quotes and fill notifications (KIS)** — KIS WS pushes prices and volume strength (automatic REST fallback when unsubscribed or disconnected), and fill notifications (AES256-CBC) wake fill confirmation immediately. A single connection caps at 41 subscriptions, so **holdings then buy candidates are always subscribed** and the remaining slots rotate. `USE_WEBSOCKET` applies without a restart.
- **WebSocket order events and quotes (Toss, mode 3)** — Toss mode supports WebSocket too. An **order event (`personal:order`)** is never trusted on its content: it wakes an order-history reconciliation so fills are confirmed immediately, and REST polling remains in place if the socket fails. **Quotes (last price and order-book totals)** are subscribed as well (`TOSS_WS_SUBSCRIBE_QUOTES`, on by default) but used only for order prices and triggers; cumulative volume and fill strength are not taken (Toss realtime quotes merge KRX and NXT, and the spec says not to rebuild volume from frames). The server re-validates the token during the connection (AsyncAPI 1.2.3), so a token change closes the socket with `auth-revoked`; the rejected token is not reused and a fresh one is fetched before reconnecting. It needs no extra environment variables (the Toss app key is reused) and is toggled by the same `USE_WEBSOCKET`.
- **Backtest/live data parity** — domestic backtests always use the same official KRX dailies as live trading (Open API first → FDR fallback) regardless of mode. The Open API close is the regular-session close, identical to the live bars; only ranges served by FDR alone (no key, not yet backfilled) differ slightly from 2026-09-14 on, where the portal close is the after-market final print. A **warning** is raised when the retrieved window is shorter than requested, so truncation is never silent.

**Observability & operations**
- **Signal ledger** — live-only gates that daily bars cannot reproduce (volume strength, ask/bid ratio, same-day re-entry block) record their verdicts in the DB, **one row per (date, symbol)**, retained for 3 years by default. "Blocked all day" is distinguishable from "blocked on some cycles", and cycles that passed every gate but still did not buy keep their reason (holding slots, cash, one share costing more than the allocation cap, portfolio risk cap) alongside the pass count. Auto-trading logs are kept 120 days, separate from general logs (30 days). Analyze with `python3 tools/audit_signal_ledger.py`.
- **Score boundary ledger** — only symbols that came near the MACD-expansion boundary shared by both synergy items (0.8× the previous histogram), flipped that condition, or received the price-momentum bonus fail-open are recorded, **one row per (date, symbol)** (kept 1 year by default; observation only, never used for decisions). Counterfactual states count both the cycles the boundary admitted and the ones it excluded. Analyze with `python3 tools/audit_score_boundary.py`.
- **Audit run records** — running any `tools/audit_*.py` writes one file to `data/audit_runs/` with the commit and modified files, the full config and its fingerprint, scoring-rule version, trading costs, seeds, daily/flow data-source summary, conditions the backtest cannot reproduce, and the result table (output tail). Same commit and config but different data sources or dates count as a different experiment. Disable with `HTS_NO_RUN_MANIFEST=1`.
- **Index benchmark and gap decomposition** — `python3 tools/audit_pit_walkforward.py --offline --anchors 5` re-selects the strategy universe every N months from that date's top market-cap candidates and puts it next to buy-and-hold of the same symbols, KOSPI and KOSDAQ. A line that holds KOSPI at exactly the equity weight the strategy held each day sits in between, splitting the gap to the index into an **exposure share** (holding less) and a **selection/trading share** (what stock selection and trading added at the same exposure). `--anchors` shifts the period boundaries a month at a time and measures again — one big winner per year decides this strategy's result, so beating the index from only one or two starting points is read as boundary luck. `--offline` blocks outbound connections and uses only the local KRX Open API store (the investor-flow axis drops out).
- **Auto-trading cycle replay** — runs auto-trading through its real startup path (start → 4 trading-loop cycles, 5 for account sync and sell paths, 7 for buy paths, 8 for the lifecycle → screens → stop), records orders, fills, trade history, alerts, logs and screens to one file, and compares it character by character with a golden record. The account is the paper broker, quotes come from 7 synthetic symbols (plus 9 holdings-only ones for sell paths, and a separate 19 for buy paths) and the clock is fixed, so it runs offline and gives the same result every time. There are six scenarios: trading paths (`tests/fixtures/cycle_replay_golden.json`: pyramiding, stops, time exit, trend exit, trailing stop, new entries), market/risk stress (`cycle_replay_golden_market.json`: market-filter block and recovery, index judgement on hold, regime/whipsaw/drawdown deceleration with the intraday ratchet, fixed dynamic stop cap) account sync (`cycle_replay_golden_account.json`: offline transfer reconciliation, an intraday withdrawal with defensive mode lifting itself, transfer detection, startup sync of external fills, a degraded asset total at startup and on the first cycle with the baseline deferred) and sell paths (`cycle_replay_golden_sell.json`: stop-breach alerts for trading-restricted and excluded-ETF holdings, a stop-loss with a pending buy open, half take-profit, a stock-split corporate action, a lost sell response and sellable-quantity anomalies, a failed quote, a sell-analysis error, and after-close exit-signal alerts) and buy paths (`cycle_replay_golden_buy.json`: open orders unknown right after startup, the same-day re-entry blocks above the stop price and on the fill-strength hurdle, correlation / trend-quality cap / order-flow gate / trading restriction / unknown index holds, a missing chart and a buy-analysis error, holds for a failed live quote, one share above the allocation and no stop basis, the ATR stop-rate cap, auto-cancel of a reserved buy, the holdings limit, a pending order holding a slot and a short D+2 deposit, failed deletes of an old trailing high and half take-profit record, lost buy and pyramid responses, the pyramiding hold reasons and an after-close pyramid signal) and the lifecycle (`cycle_replay_golden_lifecycle.json`: startups blocked by a duplicate instance, a corrupt DB and an initialization exception, a startup with a failed DB backup, low disk and failed cache loads, a pre-market start and the market-open transition, the two branches at the consecutive-error limit — no waiting when the server is healthy, waiting for recovery when it is down — DB write-failure and memory alerts, the zero-holdings recheck, the single-price break, the midnight date change, and stops with an unresponsive loop thread and a failed balance query). It is the yardstick that structural work (such as splitting AutoTrader) did not change outward behaviour; it is part of the core checks, so it runs before every commit. After an intentional behaviour change, regenerate the record with `CYCLE_REPLAY_UPDATE=1 python -m pytest tests/test_cycle_replay.py -o addopts=`.
- **Process stop detection** — the live process stamps `logs/heartbeat.json` every minute together with a deadline for its next stamp; an external cron watcher (`tools/hts_watchdog.py`) only checks whether that promise expired. **It never auto-restarts** — restarting blind either dies the same way or comes back half-alive and places orders. Clean shutdowns do not alert.
- **Running-code display** — the start-up log line (`시스템 시작 (PID …, 코드 4a23f94 (main), …)`), the heartbeat file (`commit`) and the '코드' line of `/health` show the commit the process loaded. After a `git pull` without a restart the process keeps running the old commit, so when the repository has moved since start-up `/health` raises a caution that a restart is needed.
- **Weekly check of an operations copy** — `python tools/pi_weekly_check.py` only reads a DB and log folder copied from the production machine (defaults `db/RasPi3B`, `logs/RasPi3B`) and prints one table per day — cycles, market-filter holds and their agreement with the signal ledger, fills, opening equity, cycle duration, rate-limit failures, memory warnings, restarts, stop cap — then lists what to look at again (`--days`, `--since`, `--db`, `--logs`). It checks that the machine ran as designed, not strategy performance.
- **Per-mode config profiles** — live reads and writes only the baseline file; other modes layer their own profile on top, storing only the deltas. A safeguard disabled for observation cannot leak into live, and promotion is manual.
- **Memory protection** — quote and chart caches have item caps with oldest-first eviction, so memory does not grow without bound on a 1 GB Raspberry Pi.

**API efficiency (TPS)**
- **Adaptive TPS (AIMD)** — raises the effective rate as successes accumulate and backs off immediately on `EGW00201`, converging on a sustainable value.
- **NXT time gating** — skips NXT lookups during the regular session, roughly halving per-symbol calls.
- **Persistent daily-bar cache** — kept per trading day on disk, so restarts do not re-fetch the same day.
- **Skips unneeded order-book calls**, and **worker count is matched to TPS**.

**DB backup and restore**
- While the app is up — **whether or not auto trading runs** — one `db/backups/<ledger>_YYYYMMDD.db` per day is taken (right after start-up and at each date change; SQLite backup API, consistent snapshot including WAL; last 7 kept; on failure it retries every 10 minutes and alerts on Telegram once a day). Average cost, trailing highs, stop levels and trade history live only in this file.
- `--no-bot` turns off bot command polling and the **scheduled notices** (holiday notice, morning briefing, disclosures, calendar, market halt) only. Immediate alerts, the liveness heartbeat, ledger backups and the CSAT-date refresh keep running — the option exists so two machines sharing one bot token do not send each scheduled notice twice.
- **Schema number** — the ledger DB file header (`PRAGMA user_version`) carries the schema generation. Missing tables and columns are still filled at every start-up, and only a file that got all of them is stamped with the current number (if a column cannot be added the number is not raised and the DB write-failure alert fires — the next start-up tries again). If the file's number is higher than the code's (the code was rolled back, or a DB was copied from another machine) the number is left as is and a warning is logged. When you change the schema, raise `SCHEMA_VERSION` in `modules/db_manager.py` and rebuild the record with `DB_SCHEMA_UPDATE=1 python -m pytest tests/test_db_schema.py -o addopts=`. `tests/test_db_schema.py` (core checks) catches a schema change without a new number, a column that does not appear when a real old DB (`tests/fixtures/db_schema_history/` — DDL from the operating machines' backups) is opened by the current code, and SQL that writes to a column the schema does not have.
- If `PRAGMA integrity_check` fails at start-up, auto trading refuses to start. To restore: ① stop every instance → ② move `db/trade_history.db` and its `-wal`/`-shm` sidecars aside → ③ `cp db/backups/trade_history_<date>.db db/trade_history.db` → ④ restart (missing columns are added by the migrations) → ⑤ if you use the journal web app, **re-sync** (section 10). Restore rehearsal 2026-09-20: backup integrity ok, boot/read/write fine.

---

## 9. Telegram Bot

| Category | Commands |
|---|---|
| System control | `/start` `/stop` `/restart` `/status` `/health` `/config` |
| Account & assets | `/balance` `/holdings` `/pending` `/reserves` `/profit [period]` `/history [period]` `/report [period]` `/stats [symbol]` `/position` |
| Market & analysis | `/market [group]` `/signal <symbol>` `/analyze <symbol>` `/chart [period] <symbol>` `/chart [period] batch [group]` (renders batch-chart group A–Z to the web chart gallery only — no photos sent; A if omitted) `/briefing` `/closing` `/curate` `/scan [market]` `/news <symbol>` `/calendar [days]` `/disclosure` `/ask <question>` |
| Management | `/stocks` `/rules [symbol]` `/restrict` `/addrestrict <symbol> [reason]` `/delrestrict <symbol>` `/memo [a/d/symbol]` `/log` `/help` |

> `<symbol>` accepts a **name** as well as a code (e.g. `/signal 에코프로머티`, `/chart h 보잉`). Korean and US stocks outside your watchlist are found too; if the name is not an exact match or matches several stocks, the bot replies with up to 10 candidates you can tap. `/news` is the exception: it searches with the text you typed instead of listing candidates.
>
> Commands keep evolving. **Send `/help` to the bot for the current list.**

---

## 10. Reserved Orders

Beyond a broker's simple price/time reservations, orders can trigger on **quant scores and technical indicators**. A background thread checks every 3 seconds, and reservations persist in SQLite across restarts.

| Type | Trigger |
|---|---|
| STOP | Price falls to or below the target (take-profit or stop-loss sell) |
| BREAKOUT | Price breaks above resistance (momentum buy) |
| LIMIT | Limit price touched |
| TIME | A specified time (e.g. 15:20) |
| SCORE | Quant score reaches or falls below a threshold |
| RSI | RSI crosses a threshold |
| TRAILING_BUY | Rebound of N% off the low (bottom fishing) |
| TRAILING_SELL | Decline of N% from the high (profit protection) |
| EMA | Price crosses an EMA up or down |

**Protections**
- **Validity period** (today / this week / this month / open-ended) with automatic expiry — overseas reservations count US trading days, so 'today' lasts until that day's after-hours session ends (not Korean midnight)
- **Duplicate protection** — selling out a symbol cancels its pending reserved sells; a new buy cancels stale reserved buys
- **Network savings** — quote lookups are blocked after hours (20:00–08:00) and during single-price auctions (08:50–09:00, 15:20–15:30)
- **Market-price substitution** — set the execution price to `0` and the order is sent at the price prevailing when it triggers

### How journal sync works

The fill path never touches the network. `insert_trade()` writes to `journal_outbox` in the **same transaction** as the trade record, and a background worker sends batches every 30 seconds (exponential backoff on failure). The server deduplicates by idempotency key, so retransmission is always safe.

| Failure | Covered by | Recovery |
|---|---|---|
| Server down / network cut | Stage 1 queue | Sent automatically on recovery |
| Sync toggled off / env vars missing | Stage 2 backfill | Local `trades` reconciled against the server's last sync point (once 60s after startup, then every 6 hours) |

- **What is sent**: `filled` (CONFIRMED) and `filled (estimated)` (ESTIMATED) only — `accepted` and `cancelled` are not.
- **Paper mode (mode 1)**: uses the same toggle. Fills go out flagged `isSimulated=true`, kept apart from live records and statistics on the server, and the bot id splits off as `…:paper:PAPER` so a paper bot never overwrites the live bot's status slot. The toggle is stored per mode (`dynamic_config.paper.json`), so turning it on in paper mode does not leak into live.
- **`isSystem` classification**: only AutoTrader orders tagged `(AUTO)` are `true`. Reserved orders execute unattended but **a human set the condition**, so they are not counted as system trades.
- **Records deleted on the web are not resent** automatically (otherwise an intentional deletion could never stick). Use **Account settings → Resync** on the web. **A restore from backup always requires a resync.**
- Verify with `python tools/journal_sync_e2e.py [--cleanup]` — a synthetic fill travels the production path: enqueue → send → read back → field comparison.

---

## License

Released under the [Apache License 2.0](LICENSE.md).
