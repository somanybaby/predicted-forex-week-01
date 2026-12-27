[![make.fun · predicted-forex-week-01](https://make.fun/badge/predicted-forex-week-01.svg)](https://make.fun/bounty/predicted-forex-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)
[![rank](https://make.fun/badge/predicted-forex-week-01/somanybaby/predicted-forex-week-01/rank.svg)](https://make.fun/bounty/predicted-forex-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)
[![reward](https://make.fun/badge/predicted-forex-week-01/somanybaby/predicted-forex-week-01/reward.svg)](https://make.fun/bounty/predicted-forex-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)

# Steady Harbor Forex

**Steady Harbor Forex** is a Python 3 standard-library-only FX paper-trading bot built for the `predicted-forex-week-01` competition on [predicted.gg](https://predicted.gg). It is engineered for `MPPM(gamma=10)` scoring across five New York FX trading-day splits (annualized at 260 trading days), prioritizing steady, low-volatility positive returns and strict drawdown protection.

## Strategy Overview

- **Style**: Small-size intraday trend following using 5-minute EMA/RSI momentum signals across eight liquid FX pairs.
- **Asset Class**: Strictly `fx` (`asset_class="fx"` on every order). Instruments are verified against `GET /v1/instruments?asset_class=fx` at startup and refreshed hourly; any symbol removed from the active tradable catalog automatically becomes close-only.
- **Market Data**: 5-minute OHLC bars from Kraken public API (`https://api.kraken.com/0/public/OHLC?pair=<pair>&interval=5`).
- **Universe**:
  - `EUR-USD.KRAKEN` (`EURUSD`)
  - `GBP-USD.KRAKEN` (`GBPUSD`)
  - `AUD-USD.KRAKEN` (`AUDUSD`)
  - `USD-CAD.KRAKEN` (`USDCAD`)
  - `USD-JPY.MASSIVE_FX` (`USDJPY`)
  - `USD-CHF.MASSIVE_FX` (`USDCHF`)
  - `EUR-JPY.MASSIVE_FX` (`EURJPY`)
  - `EUR-GBP.MASSIVE_FX` (`EURGBP`)

## Signal & Execution Rules

- **Entry Signal**: Evaluated on closed 5-minute candles:
  - **Long (`buy`)**: `EMA(9)` crosses above `EMA(21)` while `RSI(14) < 70`.
  - **Short (`sell`)**: `EMA(9)` crosses below `EMA(21)` while `RSI(14) > 30`.
- **Exits**:
  - **Take Profit**: `+0.30%` relative to entry price.
  - **Stop Loss**: `-0.22%` relative to entry price.
  - **Time Stop**: Forced market exit after `240` minutes of hold time.
- **Cooldown**: `900` seconds (15 minutes) per symbol after any position exit before re-entering.
- **Execution & Reconciliation**: Market orders (`type="market"`, `time_in_force="gtc"`) with decimal-string quantities and monotonic tagged `client_order_id` (`<TAG_PREFIX>.<seq>` persisted in `STATE_FILE`). Before every open or close order, the bot reconciles against `GET /v1/positions`, treating venue state as authoritative.
- **Fill-Count Insurance**: If cumulative competition-window FX fills remain below `10` after `2026-12-31 12:00 America/New_York`, the bot allows `$1,000` notional trend-aligned entries on `EUR-USD.KRAKEN` (only when EMA/RSI trend alignment confirms direction — never random orders), subject to all governor and risk limits.

## Risk Controls & Guardrails

- **Position Sizing**:
  - Target notional per entry: `3%` of account equity (approx. `$3,000` on `$100,000` equity), converted by quote convention (`XXX-USD`: `notional / price`; `USD-XXX`: `notional`; cross pairs `EUR-JPY`/`EUR-GBP`: `notional / EUR-USD`), floored to `qty_increment` and verified `>= min_qty`.
  - Maximum one open position and one direction per symbol.
  - Portfolio gross notional cap: `<= 10%` of account equity across all open FX positions (far below 5%/10% margin thresholds to eliminate liquidation risk).
  - Single-order hard cap: `<= 25%` of account equity (enforced pre-submission).
- **Session Guardrails (`America/New_York`)**:
  - **Daily Rollover Blackout**: No orders placed between `16:55` and `17:15 NY`.
  - **New Year Holiday Closure**: No orders placed from `2026-12-31 17:00 NY` through `2027-01-03 17:00 NY` (existing positions may be held).
  - **Competition Cutoff (`2027-01-04`)**: No new entries after `16:30 NY`; all remaining positions flattened before `16:50 NY` (flatten initiated at `16:45 NY`).
- **New York Trading-Day Governor** (segments split after `17:00 NY`):
  - **Profit Lock (`>= +0.8%`)**: Stops new entries for the rest of the NY trading day while allowing exits.
  - **Loss Brake (`<= -0.4%`)**: Stops new entries for the rest of the NY trading day.
  - **Kill Switch (`<= -1.5%`)**: Immediately flattens all open FX positions and halts trading for the remainder of the NY trading day.

## Usage

### Live / Dry-Run Bot

```bash
export CT_API_KEY="your_predicted_api_key"
export TAG_PREFIX="mf1.<commit8>"
export STATE_FILE="state.json"
export LOG_FILE="bot.log"
export DRY=1  # set to 0 for live paper orders

python3 bot.py
```

### Sandbox Entrypoint

`main.py` installs `PREDICTED.json` from `MAKEFUN_BOT_DIR` into `MAKEFUN_OUTPUT_DIR` with permissions `0644` (offline, deterministic, no secrets).

```bash
python3 main.py
```

## License

MIT License — see [LICENSE](LICENSE).
