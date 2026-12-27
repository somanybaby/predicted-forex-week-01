#!/usr/bin/env python3
"""Steady Harbor Forex — predicted.gg FX paper-trading bot (stdlib only).

EMA(9)/EMA(21) crossover + RSI(14) small-size trend follower across 8 major/cross FX pairs,
governed by New York trading-day (17:00 America/New_York) PnL guardrails.
"""

from __future__ import annotations

import json
import os
import signal
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, time as dt_time, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from typing import Any, Optional
from zoneinfo import ZoneInfo


# ---------------------------------------------------------------------------
# Constants & Strategy Specification
# ---------------------------------------------------------------------------

API_BASE = "https://api.predicted.gg"
KRAKEN_OHLC_URL = "https://api.kraken.com/0/public/OHLC"
ASSET_CLASS = "fx"
ORDER_TYPE_MARKET = "market"
TIME_IN_FORCE_GTC = "gtc"

NY_TZ = ZoneInfo("America/New_York")

# Competition schedule boundaries
WINDOW_START_UTC = datetime(2026, 12, 27, 18, 38, 0, tzinfo=timezone.utc)
HOLIDAY_START_NY = datetime(2026, 12, 31, 17, 0, 0, tzinfo=NY_TZ)
HOLIDAY_END_NY = datetime(2027, 1, 3, 17, 0, 0, tzinfo=NY_TZ)
INSURANCE_START_NY = datetime(2026, 12, 31, 12, 0, 0, tzinfo=NY_TZ)
FINAL_NO_NEW_ENTRIES_NY = datetime(2027, 1, 4, 16, 30, 0, tzinfo=NY_TZ)
# Begin final flatten at 16:45 NY so all positions clear before the 16:50 NY deadline
FINAL_FLATTEN_START_NY = datetime(2027, 1, 4, 16, 45, 0, tzinfo=NY_TZ)
DAILY_BLACKOUT_START = dt_time(16, 55, 0)
DAILY_BLACKOUT_END = dt_time(17, 15, 0)

# Sizing & risk caps
ENTRY_NOTIONAL_RATIO = Decimal("0.03")          # 3% of equity per trade (~$3,000)
MAX_TOTAL_NOTIONAL_RATIO = Decimal("0.10")      # 10% of equity across all open positions
HARD_SINGLE_ORDER_RATIO = Decimal("0.25")       # 25% of equity platform hard cap

# Signal & exit parameters (5-minute candles)
EMA_FAST = 9
EMA_SLOW = 21
RSI_PERIOD = 14
RSI_LONG_MAX = 70.0
RSI_SHORT_MIN = 30.0
MIN_CLOSED_BARS = 30
CANDLE_INTERVAL_MINUTES = 5
CANDLE_INTERVAL_SECONDS = CANDLE_INTERVAL_MINUTES * 60

TAKE_PROFIT_PCT = Decimal("0.0030")             # +0.30% from entry price
STOP_LOSS_PCT = Decimal("0.0022")               # -0.22% from entry price
MAX_HOLD_SECONDS = 240 * 60                     # 240 minutes max hold
REENTRY_COOLDOWN_SECONDS = 900.0                # 900 seconds post-exit cooldown

# Fill-count insurance parameters
INSURANCE_SYMBOL = "EUR-USD.KRAKEN"
INSURANCE_NOTIONAL_USD = Decimal("1000")
INSURANCE_MIN_FILLS = 10

# New York trading-day governor thresholds
GOVERNOR_PROFIT_LOCK = Decimal("0.008")         # +0.8% -> lock (no new entries, exits allowed)
GOVERNOR_LOSS_BRAKE = Decimal("-0.004")         # -0.4% -> brake (no new entries)
GOVERNOR_KILL_SWITCH = Decimal("-0.015")        # -1.5% -> kill (flatten all + stop for NY day)

# Loop & polling timings
CYCLE_SECONDS = 20.0
INSTRUMENT_REFRESH_SECONDS = 3600.0
INSTRUMENT_RETRY_SECONDS = 60.0
FILL_CONFIRM_TIMEOUT_SECONDS = 4.0
FILL_CONFIRM_INTERVAL_SECONDS = 0.4
KRAKEN_SPACING_SECONDS = 0.12

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


@dataclass(frozen=True)
class PairSpec:
    symbol: str
    kraken_pair: str
    base_ccy: str
    quote_ccy: str


UNIVERSE: tuple[PairSpec, ...] = (
    PairSpec("EUR-USD.KRAKEN", "EURUSD", "EUR", "USD"),
    PairSpec("GBP-USD.KRAKEN", "GBPUSD", "GBP", "USD"),
    PairSpec("AUD-USD.KRAKEN", "AUDUSD", "AUD", "USD"),
    PairSpec("USD-CAD.KRAKEN", "USDCAD", "USD", "CAD"),
    PairSpec("USD-JPY.MASSIVE_FX", "USDJPY", "USD", "JPY"),
    PairSpec("USD-CHF.MASSIVE_FX", "USDCHF", "USD", "CHF"),
    PairSpec("EUR-JPY.MASSIVE_FX", "EURJPY", "EUR", "JPY"),
    PairSpec("EUR-GBP.MASSIVE_FX", "EURGBP", "EUR", "GBP"),
)

PAIR_BY_SYMBOL: dict[str, PairSpec] = {p.symbol: p for p in UNIVERSE}
TRACKED_SYMBOLS: list[str] = [p.symbol for p in UNIVERSE]


@dataclass(frozen=True)
class RuntimeConfig:
    api_key: str
    tag_prefix: str
    state_file: str
    log_file: str
    dry: bool

    @classmethod
    def from_env(cls) -> "RuntimeConfig":
        return cls(
            api_key=os.environ.get("CT_API_KEY", "").strip(),
            tag_prefix=os.environ.get("TAG_PREFIX", "").strip(),
            state_file=os.environ.get("STATE_FILE", "state.json").strip() or "state.json",
            log_file=os.environ.get("LOG_FILE", "bot.log").strip() or "bot.log",
            dry=os.environ.get("DRY", "").strip() == "1",
        )


# ---------------------------------------------------------------------------
# Numeric & Time Helpers
# ---------------------------------------------------------------------------

def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def ny_now() -> datetime:
    return datetime.now(NY_TZ)


def ny_trading_day_key(now_ny: datetime) -> str:
    """Return the NY FX trading day label (each segment starts after 17:00 NY)."""
    if now_ny.time() >= dt_time(17, 0, 0):
        return (now_ny.date() + timedelta(days=1)).isoformat()
    return now_ny.date().isoformat()


def order_blackout_reason(now_ny: datetime) -> Optional[str]:
    """Return a reason string when ALL orders (open & close) are prohibited."""
    if HOLIDAY_START_NY <= now_ny < HOLIDAY_END_NY:
        return "holiday_closure"
    tod = now_ny.time()
    if DAILY_BLACKOUT_START <= tod < DAILY_BLACKOUT_END:
        return "daily_rollover_blackout"
    return None


def parse_decimal(value: Any) -> Optional[Decimal]:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        d = Decimal(text)
    except (InvalidOperation, ValueError):
        return None
    if not d.is_finite():
        return None
    return d


def fmt_decimal(value: Decimal) -> str:
    """Format Decimal as a plain non-scientific string with trailing zeros trimmed."""
    if value == 0:
        return "0"
    rendered = format(value.normalize(), "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return rendered or "0"


def floor_step(value: Decimal, step: Optional[Decimal]) -> Decimal:
    if step is None or step <= 0:
        return value
    units = (value / step).to_integral_value(rounding=ROUND_DOWN)
    return units * step


def parse_iso_timestamp(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def split_fx_pair(symbol: str) -> tuple[str, str]:
    """Extract (base, quote) from symbols like 'EUR-USD.KRAKEN' or 'USD-JPY.MASSIVE_FX'."""
    if symbol in PAIR_BY_SYMBOL:
        spec = PAIR_BY_SYMBOL[symbol]
        return spec.base_ccy, spec.quote_ccy
    core = symbol.split(".", 1)[0]
    if "-" in core:
        parts = core.split("-", 1)
        return parts[0].upper(), parts[1].upper()
    return "", ""


# ---------------------------------------------------------------------------
# Logger & Persistent State
# ---------------------------------------------------------------------------

class BotLogger:
    def __init__(self, log_file: str) -> None:
        self.log_file = log_file

    def write(self, message: str) -> None:
        stamp = utc_now().strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        line = f"{stamp} {message}"
        try:
            print(line, flush=True)
        except Exception:
            pass
        if not self.log_file:
            return
        try:
            parent = os.path.dirname(os.path.abspath(self.log_file))
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(self.log_file, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception:
            pass


class StateStore:
    def __init__(self, path: str, logger: BotLogger) -> None:
        self.path = path
        self.logger = logger
        self.data: dict[str, Any] = self._load()
        self._ensure_schema()

    def _load(self) -> dict[str, Any]:
        if not os.path.exists(self.path):
            return {}
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                return loaded
        except Exception as exc:
            self.logger.write(f"ERROR state load failed ({self.path}): {exc}")
        return {}

    def _ensure_schema(self) -> None:
        defaults: dict[str, Any] = {
            "seq": 0,
            "ny_segment": None,
            "segment_equity_start": None,
            "profit_lock": False,
            "loss_brake": False,
            "kill_switch": False,
            "positions": {},
            "cooldowns": {},
            "last_signal_bar": {},
            "counted_order_ids": [],
            "window_fills": 0,
        }
        for key, default_val in defaults.items():
            if key not in self.data:
                self.data[key] = default_val
            elif default_val is not None and not isinstance(self.data[key], type(default_val)):
                self.data[key] = default_val
        if not isinstance(self.data.get("positions"), dict):
            self.data["positions"] = {}
        if not isinstance(self.data.get("cooldowns"), dict):
            self.data["cooldowns"] = {}
        if not isinstance(self.data.get("last_signal_bar"), dict):
            self.data["last_signal_bar"] = {}
        if not isinstance(self.data.get("counted_order_ids"), list):
            self.data["counted_order_ids"] = []
        self.data["seq"] = int(self.data.get("seq") or 0)
        self.data["window_fills"] = max(
            int(self.data.get("window_fills") or 0),
            len(self.data["counted_order_ids"]),
        )

    def save(self) -> None:
        try:
            parent = os.path.dirname(os.path.abspath(self.path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp_path = f"{self.path}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as fh:
                json.dump(self.data, fh, indent=2, sort_keys=True)
            os.replace(tmp_path, self.path)
        except Exception as exc:
            self.logger.write(f"ERROR state save failed ({self.path}): {exc}")

    def next_client_order_id(self, tag_prefix: str) -> Optional[str]:
        if not tag_prefix:
            self.logger.write("ERROR ORDER refused: TAG_PREFIX is empty")
            return None
        self.data["seq"] = int(self.data.get("seq", 0)) + 1
        self.save()
        return f"{tag_prefix}.{self.data['seq']}"

    def record_fill(self, order_id: Optional[str] = None) -> int:
        counted: list[str] = self.data.setdefault("counted_order_ids", [])
        if order_id:
            if order_id not in counted:
                counted.append(order_id)
                self.data["window_fills"] = max(int(self.data.get("window_fills", 0)) + 1, len(counted))
                self.save()
        else:
            self.data["window_fills"] = int(self.data.get("window_fills", 0)) + 1
            self.save()
        return int(self.data["window_fills"])

    @property
    def window_fills(self) -> int:
        return max(
            int(self.data.get("window_fills", 0)),
            len(self.data.get("counted_order_ids", [])),
        )


# ---------------------------------------------------------------------------
# HTTP & API Clients
# ---------------------------------------------------------------------------

def _http_json(
    method: str,
    url: str,
    headers: Optional[dict[str, str]] = None,
    payload: Optional[dict[str, Any]] = None,
    timeout: float = 12.0,
    max_attempts: int = 3,
) -> Any:
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    body_bytes: Optional[bytes] = None
    if payload is not None:
        body_bytes = json.dumps(payload).encode("utf-8")
        req_headers["Content-Type"] = "application/json"

    last_exc: Optional[Exception] = None
    for attempt in range(max_attempts):
        request = urllib.request.Request(url, data=body_bytes, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as resp:
                text = resp.read().decode("utf-8", errors="replace")
                if not text.strip():
                    return {}
                return json.loads(text)
        except urllib.error.HTTPError as exc:
            last_exc = exc
            err_snippet = ""
            try:
                err_snippet = exc.read().decode("utf-8", errors="replace")[:240]
            except Exception:
                pass
            if exc.code in (429, 503) and attempt + 1 < max_attempts:
                retry_hdr = exc.headers.get("Retry-After") if exc.headers else None
                try:
                    delay = min(15.0, max(1.0, float(retry_hdr))) if retry_hdr else float(2 ** (attempt + 1))
                except ValueError:
                    delay = float(2 ** (attempt + 1))
                time.sleep(delay)
                continue
            if 400 <= exc.code < 500:
                raise RuntimeError(f"HTTP {exc.code} {method} {url}: {err_snippet}") from exc
            if attempt + 1 < max_attempts:
                time.sleep(float(1 << attempt))
                continue
            raise RuntimeError(f"HTTP {exc.code} {method} {url}: {err_snippet}") from exc
        except Exception as exc:
            last_exc = exc
            if attempt + 1 < max_attempts:
                time.sleep(0.5 * (attempt + 1))
                continue
            raise
    if last_exc is not None:
        raise last_exc
    raise RuntimeError(f"HTTP request exhausted retries: {method} {url}")


class PredictedClient:
    def __init__(self, cfg: RuntimeConfig, logger: BotLogger) -> None:
        self.cfg = cfg
        self.logger = logger

    def _auth_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.cfg.api_key}",
            "User-Agent": USER_AGENT,
        }

    def _extract_items(self, data: Any, fallback_key: str) -> list[dict[str, Any]]:
        if isinstance(data, list):
            return [x for x in data if isinstance(x, dict)]
        if isinstance(data, dict):
            for key in ("items", fallback_key, "data"):
                seq = data.get(key)
                if isinstance(seq, list):
                    return [x for x in seq if isinstance(x, dict)]
        return []

    def get_account(self) -> dict[str, Any]:
        if not self.cfg.api_key:
            raise RuntimeError("CT_API_KEY is not configured")
        resp = _http_json("GET", f"{API_BASE}/v1/account", headers=self._auth_headers())
        return resp if isinstance(resp, dict) else {}

    def get_fx_positions(self, known_fx_symbols: set[str]) -> dict[str, dict[str, Any]]:
        if not self.cfg.api_key:
            raise RuntimeError("CT_API_KEY is not configured")
        resp = _http_json("GET", f"{API_BASE}/v1/positions", headers=self._auth_headers())
        raw_list = self._extract_items(resp, "positions")
        positions: dict[str, dict[str, Any]] = {}
        for item in raw_list:
            sym = str(item.get("symbol") or item.get("ticker") or "").strip()
            if not sym:
                continue
            item_cls = item.get("asset_class")
            if item_cls is not None and str(item_cls).lower() != ASSET_CLASS:
                continue
            if item_cls is None and sym not in known_fx_symbols and sym not in PAIR_BY_SYMBOL:
                continue

            qty: Optional[Decimal] = None
            for qty_key in ("qty", "quantity", "size"):
                if qty_key in item and item[qty_key] is not None:
                    qty = parse_decimal(item[qty_key])
                    if qty is not None:
                        break
            if qty is None or qty == 0:
                continue

            side_raw = str(item.get("side") or "").lower()
            if qty > 0 and side_raw == "short":
                qty = -qty
            side = "long" if qty > 0 else "short"

            avg_price: Optional[Decimal] = None
            for px_key in ("avg_cost", "avg_entry_price", "average_entry_price", "avg_price", "entry_price"):
                candidate = parse_decimal(item.get(px_key))
                if candidate is not None and candidate > 0:
                    avg_price = candidate
                    break

            mark_price: Optional[Decimal] = None
            for mk_key in ("mark_price", "current_price", "market_price"):
                candidate = parse_decimal(item.get(mk_key))
                if candidate is not None and candidate > 0:
                    mark_price = candidate
                    break

            market_value = parse_decimal(item.get("market_value")) or parse_decimal(item.get("notional"))
            opened_dt = parse_iso_timestamp(item.get("opened_at") or item.get("created_at"))

            positions[sym] = {
                "symbol": sym,
                "qty": qty,
                "side": side,
                "avg_price": avg_price,
                "mark_price": mark_price,
                "market_value": abs(market_value) if market_value is not None else None,
                "opened_ts": opened_dt.timestamp() if opened_dt is not None else None,
            }
        return positions

    def get_fx_instruments(self) -> dict[str, dict[str, Any]]:
        if not self.cfg.api_key:
            raise RuntimeError("CT_API_KEY is not configured")
        catalog: dict[str, dict[str, Any]] = {}
        cursor: Optional[str] = None
        seen_cursors: set[str] = set()
        for _ in range(50):
            url = f"{API_BASE}/v1/instruments?asset_class={ASSET_CLASS}"
            if cursor:
                url += f"&cursor={urllib.parse.quote(cursor, safe='')}"
            resp = _http_json("GET", url, headers=self._auth_headers())
            items = self._extract_items(resp, "instruments")
            for item in items:
                sym = str(item.get("symbol") or "").strip()
                if not sym:
                    continue
                status = str(item.get("status") or "").lower()
                tradable = bool(item.get("tradable", False))
                min_qty = parse_decimal(item.get("min_qty")) or Decimal("1")
                qty_inc = parse_decimal(item.get("qty_increment")) or Decimal("1")
                px_inc = parse_decimal(item.get("price_increment"))
                catalog[sym] = {
                    "symbol": sym,
                    "status": status,
                    "tradable": tradable,
                    "active_tradable": (status == "active" and tradable),
                    "min_qty": min_qty,
                    "qty_increment": qty_inc,
                    "price_increment": px_inc,
                }
            if not isinstance(resp, dict):
                break
            next_cursor = resp.get("next_cursor")
            has_more = bool(resp.get("has_more"))
            if not has_more or not next_cursor or str(next_cursor) in seen_cursors:
                break
            cursor = str(next_cursor)
            seen_cursors.add(cursor)
        return catalog

    def get_orders(self, status: str = "all") -> list[dict[str, Any]]:
        if not self.cfg.api_key:
            raise RuntimeError("CT_API_KEY is not configured")
        url = f"{API_BASE}/v1/orders?status={urllib.parse.quote(status, safe='')}"
        resp = _http_json("GET", url, headers=self._auth_headers())
        return self._extract_items(resp, "orders")

    def get_order(self, order_id: str) -> dict[str, Any]:
        if not self.cfg.api_key:
            raise RuntimeError("CT_API_KEY is not configured")
        resp = _http_json(
            "GET",
            f"{API_BASE}/v1/orders/{urllib.parse.quote(order_id, safe='')}",
            headers=self._auth_headers(),
        )
        if isinstance(resp, dict) and isinstance(resp.get("order"), dict):
            return resp["order"]
        return resp if isinstance(resp, dict) else {}

    def send_fx_market_order(
        self,
        coid: str,
        symbol: str,
        side: str,
        qty: Decimal,
    ) -> Optional[dict[str, Any]]:
        if side not in ("buy", "sell"):
            self.logger.write(f"ERROR ORDER refused {symbol}: invalid side={side!r}")
            return None
        if qty <= 0:
            self.logger.write(f"ERROR ORDER refused {symbol}: non-positive qty={qty}")
            return None

        qty_str = fmt_decimal(qty)
        payload = {
            "client_order_id": coid,
            "symbol": symbol,
            "asset_class": ASSET_CLASS,  # Hardcoded "fx"
            "side": side,
            "type": ORDER_TYPE_MARKET,
            "time_in_force": TIME_IN_FORCE_GTC,
            "qty": qty_str,
        }

        if self.cfg.dry:
            self.logger.write(
                f"DRY ORDER {coid} {symbol} {side} {qty_str} payload={json.dumps(payload, sort_keys=True)}"
            )
            return {
                "order": {
                    "id": f"dry-{coid}",
                    "status": "filled",
                    "filled_qty": qty_str,
                    **payload,
                }
            }

        if not self.cfg.api_key:
            self.logger.write(f"ERROR ORDER refused {coid} {symbol}: CT_API_KEY is empty")
            return None

        resp = _http_json(
            "POST",
            f"{API_BASE}/v1/orders",
            headers=self._auth_headers(),
            payload=payload,
            max_attempts=1,  # Never auto-retry order POSTs blindly
        )
        order_obj = resp.get("order") if isinstance(resp, dict) and isinstance(resp.get("order"), dict) else resp
        order_id = order_obj.get("id") if isinstance(order_obj, dict) else None
        status = order_obj.get("status") if isinstance(order_obj, dict) else None
        self.logger.write(
            f"ORDER sent {coid} {symbol} {side} {qty_str} id={order_id} status={status}"
        )
        return resp if isinstance(resp, dict) else {"order": {}}


class KrakenFeed:
    @staticmethod
    def fetch_5m_ohlc(kraken_pair: str) -> tuple[list[tuple[int, float]], Optional[Decimal]]:
        """Fetch 5-minute candles from Kraken public OHLC.

        Returns (closed_bars, latest_price) where closed_bars is a list of
        (bar_open_epoch_sec, close_float) strictly excluding the currently forming bar,
        and latest_price is the freshest close Decimal (including the forming bar).
        """
        url = f"{KRAKEN_OHLC_URL}?pair={urllib.parse.quote(kraken_pair, safe='')}&interval={CANDLE_INTERVAL_MINUTES}"
        payload = _http_json("GET", url, timeout=6.0, max_attempts=2)
        if not isinstance(payload, dict):
            raise RuntimeError(f"Kraken malformed response for {kraken_pair}")
        errors = payload.get("error")
        if isinstance(errors, list) and errors:
            raise RuntimeError(f"Kraken API error for {kraken_pair}: {errors}")

        result = payload.get("result")
        if not isinstance(result, dict):
            raise RuntimeError(f"Kraken missing result for {kraken_pair}")

        raw_candles: Optional[list[Any]] = None
        if isinstance(result.get(kraken_pair), list):
            raw_candles = result[kraken_pair]
        else:
            for key, val in result.items():
                if key != "last" and isinstance(val, list):
                    raw_candles = val
                    break
        if not raw_candles:
            raise RuntimeError(f"Kraken returned empty candles for {kraken_pair}")

        now_sec = int(time.time())
        closed_bars: list[tuple[int, float]] = []
        latest_ts = -1
        latest_price: Optional[Decimal] = None

        for row in raw_candles:
            if not isinstance(row, list) or len(row) < 5:
                continue
            try:
                bar_ts = int(row[0])
                close_dec = parse_decimal(row[4])
                if close_dec is None or close_dec <= 0:
                    continue
                if bar_ts >= latest_ts:
                    latest_ts = bar_ts
                    latest_price = close_dec
                if bar_ts + CANDLE_INTERVAL_SECONDS <= now_sec:
                    closed_bars.append((bar_ts, float(close_dec)))
            except (ValueError, TypeError):
                continue

        closed_bars.sort(key=lambda pair: pair[0])
        return closed_bars, latest_price


# ---------------------------------------------------------------------------
# Technical Indicators & Signal Logic
# ---------------------------------------------------------------------------

def ema_values(series: list[float], period: int) -> list[float]:
    if len(series) < period:
        return []
    alpha = 2.0 / (period + 1.0)
    seed = sum(series[:period]) / period
    out = [seed]
    ema = seed
    for price in series[period:]:
        ema = alpha * price + (1.0 - alpha) * ema
        out.append(ema)
    return out


def rsi_wilder(series: list[float], period: int = RSI_PERIOD) -> Optional[float]:
    if len(series) <= period:
        return None
    gains: list[float] = []
    losses: list[float] = []
    for idx in range(1, len(series)):
        delta = series[idx] - series[idx - 1]
        gains.append(delta if delta > 0.0 else 0.0)
        losses.append(-delta if delta < 0.0 else 0.0)

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for idx in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[idx]) / period
        avg_loss = (avg_loss * (period - 1) + losses[idx]) / period

    if avg_loss == 0.0:
        return 100.0 if avg_gain > 0.0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def detect_crossover_signal(
    bars: list[tuple[int, float]],
) -> tuple[Optional[str], Optional[int], Optional[float]]:
    """5m EMA9/EMA21 crossover with RSI14 filter."""
    if len(bars) < MIN_CLOSED_BARS:
        return None, None, None
    closes = [close for _, close in bars]
    ema_fast = ema_values(closes, EMA_FAST)
    ema_slow = ema_values(closes, EMA_SLOW)
    if len(ema_fast) < 2 or len(ema_slow) < 2:
        return None, None, None
    rsi = rsi_wilder(closes, RSI_PERIOD)
    if rsi is None:
        return None, None, None

    # Align the last two points of fast and slow EMAs (both end at closes[-1])
    fast_prev, fast_curr = ema_fast[-2], ema_fast[-1]
    slow_prev, slow_curr = ema_slow[-2], ema_slow[-1]
    bar_ts = bars[-1][0]

    if fast_prev <= slow_prev and fast_curr > slow_curr and rsi < RSI_LONG_MAX:
        return "long", bar_ts, rsi
    if fast_prev >= slow_prev and fast_curr < slow_curr and rsi > RSI_SHORT_MIN:
        return "short", bar_ts, rsi
    return None, bar_ts, rsi


def detect_insurance_trend_signal(
    bars: list[tuple[int, float]],
) -> tuple[Optional[str], Optional[int], Optional[float]]:
    """Trend-aligned continuation signal for EUR-USD fill-count insurance (never signal-less)."""
    if len(bars) < MIN_CLOSED_BARS:
        return None, None, None
    closes = [close for _, close in bars]
    ema_fast = ema_values(closes, EMA_FAST)
    ema_slow = ema_values(closes, EMA_SLOW)
    if len(ema_fast) < 2 or len(ema_slow) < 2:
        return None, None, None
    rsi = rsi_wilder(closes, RSI_PERIOD)
    if rsi is None:
        return None, None, None

    fast_prev, fast_curr = ema_fast[-2], ema_fast[-1]
    slow_curr = ema_slow[-1]
    last_close = closes[-1]
    bar_ts = bars[-1][0]

    if fast_curr > slow_curr and fast_curr > fast_prev and last_close > fast_curr and 50.0 < rsi < 68.0:
        return "long", bar_ts, rsi
    if fast_curr < slow_curr and fast_curr < fast_prev and last_close < fast_curr and 32.0 < rsi < 50.0:
        return "short", bar_ts, rsi
    return None, bar_ts, rsi


# ---------------------------------------------------------------------------
# FX USD Conversion & Position Sizing
# ---------------------------------------------------------------------------

def base_currency_usd_rate(symbol: str, prices: dict[str, Decimal]) -> Optional[Decimal]:
    """Return the USD value of 1 unit of `symbol`'s base currency."""
    base, quote = split_fx_pair(symbol)
    if not base or not quote:
        return None
    if base == "USD":
        return Decimal("1")
    if quote == "USD":
        direct = prices.get(symbol)
        if direct is not None and direct > 0:
            return direct
        for sym, px in prices.items():
            b, q = split_fx_pair(sym)
            if b == base and q == "USD" and px > 0:
                return px
        return None

    # Cross pairs (e.g. EUR-JPY, EUR-GBP): convert base currency (EUR) to USD
    for sym, px in prices.items():
        b, q = split_fx_pair(sym)
        if b == base and q == "USD" and px > 0:
            return px
    pair_px = prices.get(symbol)
    if pair_px is not None and pair_px > 0:
        for sym, px in prices.items():
            b, q = split_fx_pair(sym)
            if b == quote and q == "USD" and px > 0:
                return pair_px * px
            if b == "USD" and q == quote and px > 0:
                return pair_px / px
    return None


def estimate_position_notional_usd(
    symbol: str,
    pos: dict[str, Any],
    prices: dict[str, Decimal],
) -> Decimal:
    qty = abs(pos["qty"])
    rate = base_currency_usd_rate(symbol, prices)
    if rate is not None and rate > 0:
        return qty * rate
    base, quote = split_fx_pair(symbol)
    if base == "USD":
        return qty
    ref_px = pos.get("mark_price") or pos.get("avg_price")
    if quote == "USD" and ref_px is not None and ref_px > 0:
        return qty * ref_px
    if pos.get("market_value") is not None:
        return abs(pos["market_value"])
    return Decimal("0")


def size_order_quantity(
    symbol: str,
    target_notional_usd: Decimal,
    prices: dict[str, Decimal],
    inst_spec: dict[str, Any],
) -> tuple[Optional[Decimal], Optional[Decimal]]:
    """Convert USD notional into base-currency qty rounded down to qty_increment."""
    rate = base_currency_usd_rate(symbol, prices)
    if rate is None or rate <= 0:
        return None, None
    raw_qty = target_notional_usd / rate
    qty_inc = inst_spec.get("qty_increment") or Decimal("1")
    min_qty = inst_spec.get("min_qty") or Decimal("1")
    qty = floor_step(raw_qty, qty_inc)
    if qty < min_qty or qty <= 0:
        return None, None
    actual_notional = qty * rate
    return qty, actual_notional


# ---------------------------------------------------------------------------
# Main Bot Controller
# ---------------------------------------------------------------------------

class SteadyHarborForexBot:
    def __init__(self, cfg: RuntimeConfig) -> None:
        self.cfg = cfg
        self.logger = BotLogger(cfg.log_file)
        self.state = StateStore(cfg.state_file, self.logger)
        self.api = PredictedClient(cfg, self.logger)
        self.instruments: dict[str, dict[str, Any]] = {}
        self.instruments_loaded = False
        self.last_instrument_refresh = 0.0
        self.last_fill_sync = 0.0
        self._stop_requested = False

    def request_stop(self, *_args: Any) -> None:
        self._stop_requested = True

    def _extract_equity(self, account: dict[str, Any]) -> Optional[Decimal]:
        eq = parse_decimal(account.get("equity"))
        if eq is not None:
            return eq
        domains = account.get("domains")
        if isinstance(domains, list):
            for entry in domains:
                if isinstance(entry, dict) and str(entry.get("domain") or "").lower() in ("fx", "forex"):
                    dom_eq = parse_decimal(entry.get("domain_equity"))
                    if dom_eq is not None:
                        return dom_eq
        return None

    def refresh_instruments_if_due(self, force: bool = False) -> None:
        if not self.cfg.api_key:
            return
        now = time.time()
        interval = INSTRUMENT_REFRESH_SECONDS if self.instruments_loaded else INSTRUMENT_RETRY_SECONDS
        if not force and (now - self.last_instrument_refresh) < interval:
            return
        self.last_instrument_refresh = now
        try:
            catalog = self.api.get_fx_instruments()
            self.instruments = catalog
            self.instruments_loaded = True
            active_tracked = [
                s for s in TRACKED_SYMBOLS
                if catalog.get(s, {}).get("active_tradable", False)
            ]
            inactive_tracked = [s for s in TRACKED_SYMBOLS if s not in active_tracked]
            self.logger.write(
                f"INSTRUMENTS refreshed total={len(catalog)} "
                f"active_tracked={len(active_tracked)} close_only={inactive_tracked}"
            )
        except Exception as exc:
            self.logger.write(f"ERROR instruments refresh failed: {exc}")

    def sync_window_fills_if_due(self, force: bool = False) -> None:
        if not self.cfg.api_key:
            return
        now = time.time()
        if not force and (now - self.last_fill_sync) < INSTRUMENT_REFRESH_SECONDS:
            return
        self.last_fill_sync = now
        try:
            orders = self.api.get_orders(status="all")
            added = 0
            for order in orders:
                if str(order.get("asset_class") or "").lower() != ASSET_CLASS:
                    continue
                filled_qty = parse_decimal(order.get("filled_qty")) or Decimal("0")
                if filled_qty <= 0:
                    continue
                ts = (
                    parse_iso_timestamp(order.get("filled_at"))
                    or parse_iso_timestamp(order.get("updated_at"))
                    or parse_iso_timestamp(order.get("accepted_at"))
                    or parse_iso_timestamp(order.get("created_at"))
                )
                if ts is not None and ts < WINDOW_START_UTC:
                    continue
                oid = str(order.get("id") or "").strip()
                if oid and oid not in self.state.data["counted_order_ids"]:
                    self.state.record_fill(oid)
                    added += 1
            if added:
                self.logger.write(
                    f"FILLS synced added={added} window_fills={self.state.window_fills}"
                )
        except Exception as exc:
            self.logger.write(f"ERROR fills sync failed: {exc}")

    def reconcile_positions(
        self,
        platform_positions: dict[str, dict[str, Any]],
        price_map: dict[str, Decimal],
    ) -> None:
        """Align local position state strictly to platform positions."""
        local_positions: dict[str, Any] = self.state.data["positions"]
        cooldowns: dict[str, Any] = self.state.data["cooldowns"]
        changed = False
        now_ts = time.time()

        # Drop any local position that no longer exists on platform
        for sym in list(local_positions.keys()):
            if sym not in platform_positions:
                self.logger.write(f"RECONCILE removed stale local position {sym} (closed on platform)")
                local_positions.pop(sym, None)
                cooldowns[sym] = now_ts
                changed = True

        # Add or update positions present on platform
        for sym, pos in platform_positions.items():
            side = pos["side"]
            qty_str = fmt_decimal(abs(pos["qty"]))
            avg_px = pos.get("avg_price")
            fallback_px = price_map.get(sym) or pos.get("mark_price")
            existing = local_positions.get(sym)

            if not isinstance(existing, dict) or existing.get("side") != side:
                entry_px = avg_px or fallback_px
                entry_ts = pos.get("opened_ts") or now_ts
                local_positions[sym] = {
                    "side": side,
                    "qty": qty_str,
                    "entry_price": fmt_decimal(entry_px) if entry_px is not None else None,
                    "entry_ts": float(entry_ts),
                }
                self.logger.write(
                    f"RECONCILE adopted platform position {sym} side={side} qty={qty_str} "
                    f"entry_price={local_positions[sym]['entry_price']}"
                )
                changed = True
            else:
                if existing.get("qty") != qty_str:
                    existing["qty"] = qty_str
                    changed = True
                if avg_px is not None:
                    avg_str = fmt_decimal(avg_px)
                    if existing.get("entry_price") != avg_str:
                        existing["entry_price"] = avg_str
                        changed = True
                elif existing.get("entry_price") is None and fallback_px is not None:
                    existing["entry_price"] = fmt_decimal(fallback_px)
                    changed = True

        if changed:
            self.state.save()

    def fetch_and_reconcile_positions(
        self,
        price_map: dict[str, Decimal],
    ) -> Optional[dict[str, dict[str, Any]]]:
        """Fetch live FX positions from platform and reconcile local state immediately."""
        if not self.cfg.api_key:
            return None
        try:
            known_fx = set(TRACKED_SYMBOLS) | set(self.instruments.keys())
            positions = self.api.get_fx_positions(known_fx)
            self.reconcile_positions(positions, price_map)
            return positions
        except Exception as exc:
            self.logger.write(f"ERROR positions fetch failed: {exc}")
            return None

    def update_governor(
        self,
        now_ny: datetime,
        equity: Optional[Decimal],
        positions_count: int,
    ) -> tuple[bool, bool, bool]:
        segment_key = ny_trading_day_key(now_ny)
        if self.state.data.get("ny_segment") != segment_key:
            self.state.data["ny_segment"] = segment_key
            self.state.data["profit_lock"] = False
            self.state.data["loss_brake"] = False
            self.state.data["kill_switch"] = False
            self.state.data["segment_equity_start"] = (
                fmt_decimal(equity) if (equity is not None and equity > 0) else None
            )
            self.state.save()
            self.logger.write(
                f"SEGMENT new ny_day={segment_key} equity_start={self.state.data['segment_equity_start']}"
            )

        eq_start = parse_decimal(self.state.data.get("segment_equity_start"))
        if eq_start is None and equity is not None and equity > 0:
            eq_start = equity
            self.state.data["segment_equity_start"] = fmt_decimal(equity)
            self.state.save()

        day_return: Optional[Decimal] = None
        if equity is not None and eq_start is not None and eq_start > 0:
            day_return = (equity - eq_start) / eq_start
            changed = False
            if day_return >= GOVERNOR_PROFIT_LOCK and not self.state.data.get("profit_lock"):
                self.state.data["profit_lock"] = True
                changed = True
                self.logger.write(
                    f"GOVERNOR TRIGGER profit_lock day_pnl_pct={day_return * Decimal('100'):.4f}%"
                )
            if day_return <= GOVERNOR_LOSS_BRAKE and not self.state.data.get("loss_brake"):
                self.state.data["loss_brake"] = True
                changed = True
                self.logger.write(
                    f"GOVERNOR TRIGGER loss_brake day_pnl_pct={day_return * Decimal('100'):.4f}%"
                )
            if day_return <= GOVERNOR_KILL_SWITCH and not self.state.data.get("kill_switch"):
                self.state.data["kill_switch"] = True
                self.state.data["loss_brake"] = True
                changed = True
                self.logger.write(
                    f"GOVERNOR TRIGGER kill_switch day_pnl_pct={day_return * Decimal('100'):.4f}%"
                )
            if changed:
                self.state.save()

        profit_lock = bool(self.state.data.get("profit_lock"))
        loss_brake = bool(self.state.data.get("loss_brake"))
        kill_switch = bool(self.state.data.get("kill_switch"))

        eq_disp = fmt_decimal(equity) if equity is not None else "NA"
        pnl_disp = f"{day_return * Decimal('100'):.4f}%" if day_return is not None else "NA"
        self.logger.write(
            f"GOVERNOR equity={eq_disp} day_pnl_pct={pnl_disp} positions={positions_count} "
            f"ny_day={segment_key} lock={int(profit_lock)} brake={int(loss_brake)} kill={int(kill_switch)} "
            f"fills={self.state.window_fills}"
        )
        return profit_lock, loss_brake, kill_switch

    def confirm_order_fill(
        self,
        coid: str,
        symbol: str,
        side: str,
        requested_qty: Decimal,
        fallback_price: Optional[Decimal],
        submit_resp: dict[str, Any],
    ) -> tuple[Decimal, Optional[Decimal], str, Optional[str]]:
        order_obj = (
            submit_resp.get("order")
            if isinstance(submit_resp.get("order"), dict)
            else submit_resp
        )
        order_id = str(order_obj.get("id") or "").strip() or None
        status = str(order_obj.get("status") or "accepted").lower()
        filled_qty = parse_decimal(order_obj.get("filled_qty")) or Decimal("0")
        avg_price = parse_decimal(order_obj.get("avg_fill_price")) or parse_decimal(order_obj.get("filled_avg_price"))

        if self.cfg.dry:
            px_str = fmt_decimal(fallback_price) if fallback_price is not None else "NA"
            self.logger.write(
                f"ORDER filled {coid} {symbol} {side} qty={fmt_decimal(requested_qty)} "
                f"avg_price={px_str} status=dry_filled id={order_id}"
            )
            return requested_qty, fallback_price, "dry_filled", order_id

        terminal_states = {"filled", "cancelled", "canceled", "rejected", "expired"}
        if order_id and status not in terminal_states:
            deadline = time.time() + FILL_CONFIRM_TIMEOUT_SECONDS
            while time.time() < deadline:
                time.sleep(FILL_CONFIRM_INTERVAL_SECONDS)
                try:
                    latest = self.api.get_order(order_id)
                except Exception as exc:
                    self.logger.write(f"ERROR order poll failed id={order_id}: {exc}")
                    continue
                status = str(latest.get("status") or status).lower()
                fq = parse_decimal(latest.get("filled_qty"))
                if fq is not None:
                    filled_qty = fq
                ap = parse_decimal(latest.get("avg_fill_price")) or parse_decimal(latest.get("filled_avg_price"))
                if ap is not None and ap > 0:
                    avg_price = ap
                if status in terminal_states:
                    break

        if filled_qty > 0:
            effective_px = avg_price if (avg_price is not None and avg_price > 0) else fallback_price
            px_str = fmt_decimal(effective_px) if effective_px is not None else "NA"
            self.logger.write(
                f"ORDER filled {coid} {symbol} {side} qty={fmt_decimal(filled_qty)} "
                f"avg_price={px_str} status={status} id={order_id}"
            )
            self.state.record_fill(order_id)
            return filled_qty, effective_px, status, order_id

        self.logger.write(
            f"ORDER unfilled {coid} {symbol} {side} status={status} filled_qty=0 id={order_id}"
        )
        return Decimal("0"), avg_price or fallback_price, status, order_id

    def close_symbol(
        self,
        symbol: str,
        reason: str,
        price_map: dict[str, Decimal],
    ) -> bool:
        """Reconcile with platform right before sending a market close order."""
        fresh_positions = self.fetch_and_reconcile_positions(price_map)
        if fresh_positions is None:
            self.logger.write(f"ERROR close skipped {symbol} ({reason}): pre-order reconcile failed")
            return False
        pos = fresh_positions.get(symbol)
        if pos is None:
            self.logger.write(f"CLOSE skipped {symbol} ({reason}): already flat on platform")
            return True

        qty_abs = abs(pos["qty"])
        close_side = "sell" if pos["qty"] > 0 else "buy"
        coid = self.state.next_client_order_id(self.cfg.tag_prefix)
        if coid is None:
            return False

        self.logger.write(
            f"EXIT trigger {symbol} reason={reason} side={close_side} qty={fmt_decimal(qty_abs)}"
        )
        try:
            resp = self.api.send_fx_market_order(coid, symbol, close_side, qty_abs)
        except Exception as exc:
            self.logger.write(f"ERROR close order failed {coid} {symbol}: {exc}")
            return False
        if resp is None:
            return False

        ref_px = price_map.get(symbol) or pos.get("mark_price")
        filled_qty, _, _, _ = self.confirm_order_fill(coid, symbol, close_side, qty_abs, ref_px, resp)
        if filled_qty >= qty_abs:
            self.state.data["positions"].pop(symbol, None)
            self.state.data["cooldowns"][symbol] = time.time()
            self.state.save()
            return True
        if filled_qty > 0:
            remaining = qty_abs - filled_qty
            if symbol in self.state.data["positions"]:
                self.state.data["positions"][symbol]["qty"] = fmt_decimal(remaining)
                self.state.save()
            self.logger.write(
                f"EXIT partial {symbol} filled={fmt_decimal(filled_qty)} remaining={fmt_decimal(remaining)}"
            )
        return False

    def flatten_all_positions(
        self,
        positions: dict[str, dict[str, Any]],
        reason: str,
        price_map: dict[str, Decimal],
    ) -> None:
        for sym in list(positions.keys()):
            self.close_symbol(sym, reason, price_map)

    def fetch_market_data(self) -> tuple[dict[str, list[tuple[int, float]]], dict[str, Decimal]]:
        bars_map: dict[str, list[tuple[int, float]]] = {}
        price_map: dict[str, Decimal] = {}
        for idx, spec in enumerate(UNIVERSE):
            if idx > 0 and KRAKEN_SPACING_SECONDS > 0:
                time.sleep(KRAKEN_SPACING_SECONDS)
            try:
                bars, latest_px = KrakenFeed.fetch_5m_ohlc(spec.kraken_pair)
                bars_map[spec.symbol] = bars
                if latest_px is not None and latest_px > 0:
                    price_map[spec.symbol] = latest_px
            except Exception as exc:
                self.logger.write(
                    f"ERROR kline fetch failed {spec.symbol} ({spec.kraken_pair}): {exc}"
                )
        return bars_map, price_map

    def monitor_open_positions(
        self,
        positions: dict[str, dict[str, Any]],
        price_map: dict[str, Decimal],
    ) -> None:
        now_ts = time.time()
        local_positions = self.state.data["positions"]
        for sym in list(positions.keys()):
            pos = positions[sym]
            meta = local_positions.get(sym) or {}
            entry_px = pos.get("avg_price") or parse_decimal(meta.get("entry_price"))
            entry_ts = float(meta.get("entry_ts") or pos.get("opened_ts") or now_ts)
            mark_px = price_map.get(sym) or pos.get("mark_price")

            held_seconds = max(0.0, now_ts - entry_ts)
            exit_reason: Optional[str] = None

            if entry_px is not None and entry_px > 0 and mark_px is not None and mark_px > 0:
                if pos["side"] == "long":
                    pnl_pct = (mark_px - entry_px) / entry_px
                else:
                    pnl_pct = (entry_px - mark_px) / entry_px
                if pnl_pct >= TAKE_PROFIT_PCT:
                    exit_reason = "take_profit"
                elif pnl_pct <= -STOP_LOSS_PCT:
                    exit_reason = "stop_loss"

            if exit_reason is None and held_seconds >= MAX_HOLD_SECONDS:
                exit_reason = "max_hold"

            if exit_reason is not None:
                self.close_symbol(sym, exit_reason, price_map)

    def scan_and_open_entries(
        self,
        now_ny: datetime,
        equity: Decimal,
        bars_map: dict[str, list[tuple[int, float]]],
        price_map: dict[str, Decimal],
    ) -> None:
        now_ts = time.time()
        cooldowns = self.state.data["cooldowns"]
        last_sig_bar = self.state.data["last_signal_bar"]
        insurance_eligible_time = INSURANCE_START_NY <= now_ny < FINAL_NO_NEW_ENTRIES_NY

        for spec in UNIVERSE:
            sym = spec.symbol

            # Must be active & tradable in the live FX instruments catalog (close-only if removed)
            inst_spec = self.instruments.get(sym)
            if not inst_spec or not inst_spec.get("active_tradable", False):
                continue

            # Single position per symbol (quick local check before deeper evaluation)
            if sym in self.state.data["positions"]:
                continue

            # Post-exit 900s cooldown
            last_exit = cooldowns.get(sym)
            if last_exit is not None and (now_ts - float(last_exit)) < REENTRY_COOLDOWN_SECONDS:
                continue

            bars = bars_map.get(sym)
            if not bars:
                continue

            direction, bar_ts, rsi_val = detect_crossover_signal(bars)
            mode = "crossover"
            target_notional = equity * ENTRY_NOTIONAL_RATIO

            # Fill-count insurance on EUR-USD.KRAKEN after 2026-12-31 12:00 NY if fills < 10
            if (
                direction is None
                and sym == INSURANCE_SYMBOL
                and insurance_eligible_time
                and self.state.window_fills < INSURANCE_MIN_FILLS
            ):
                direction, bar_ts, rsi_val = detect_insurance_trend_signal(bars)
                mode = "fill_insurance"
                target_notional = INSURANCE_NOTIONAL_USD

            if direction is None or bar_ts is None:
                continue

            # Avoid duplicate entries on the same closed 5m bar
            if last_sig_bar.get(sym) == bar_ts:
                continue

            # Pre-order reconciliation: platform positions are authoritative
            fresh_positions = self.fetch_and_reconcile_positions(price_map)
            if fresh_positions is None:
                self.logger.write(f"ERROR entry skipped {sym}: pre-order reconcile failed")
                continue
            if sym in fresh_positions:
                continue

            # Enforce hard notional caps against live reconciled positions
            open_notional = sum(
                (estimate_position_notional_usd(s, p, price_map) for s, p in fresh_positions.items()),
                Decimal("0"),
            )
            max_single_notional = equity * HARD_SINGLE_ORDER_RATIO
            max_total_notional = equity * MAX_TOTAL_NOTIONAL_RATIO
            remaining_headroom = max_total_notional - open_notional
            if remaining_headroom <= 0:
                self.logger.write(
                    f"ENTRY skip {sym}: total exposure cap reached "
                    f"(open={open_notional:.2f} max={max_total_notional:.2f})"
                )
                break

            capped_target = min(target_notional, max_single_notional)
            qty, actual_notional = size_order_quantity(sym, capped_target, price_map, inst_spec)
            if qty is None or actual_notional is None:
                self.logger.write(
                    f"ENTRY skip {sym}: cannot size valid qty (target={capped_target:.2f})"
                )
                continue

            if actual_notional > max_single_notional:
                self.logger.write(
                    f"ENTRY skip {sym}: notional {actual_notional:.2f} exceeds 25% hard cap {max_single_notional:.2f}"
                )
                continue
            if open_notional + actual_notional > max_total_notional:
                self.logger.write(
                    f"ENTRY skip {sym}: open {open_notional:.2f} + order {actual_notional:.2f} "
                    f"> 10% portfolio cap {max_total_notional:.2f}"
                )
                continue

            coid = self.state.next_client_order_id(self.cfg.tag_prefix)
            if coid is None:
                return

            order_side = "buy" if direction == "long" else "sell"
            self.logger.write(
                f"ENTRY signal {sym} mode={mode} dir={direction} rsi={rsi_val:.2f} "
                f"qty={fmt_decimal(qty)} notional_usd={actual_notional:.2f}"
            )
            try:
                resp = self.api.send_fx_market_order(coid, sym, order_side, qty)
            except Exception as exc:
                self.logger.write(f"ERROR entry order failed {coid} {sym}: {exc}")
                continue
            if resp is None:
                continue

            ref_px = price_map.get(sym)
            filled_qty, fill_px, _, _ = self.confirm_order_fill(
                coid, sym, order_side, qty, ref_px, resp
            )
            last_sig_bar[sym] = bar_ts
            if filled_qty > 0:
                self.state.data["positions"][sym] = {
                    "side": direction,
                    "qty": fmt_decimal(filled_qty),
                    "entry_price": fmt_decimal(fill_px) if fill_px is not None else None,
                    "entry_ts": time.time(),
                }
            self.state.save()

    def run_cycle(self) -> None:
        now_ny = ny_now()

        # 1. Refresh FX instruments hourly (or retry every 60s until first load)
        self.refresh_instruments_if_due()
        self.sync_window_fills_if_due()

        # 2. Fetch account equity & live FX positions from platform
        equity: Optional[Decimal] = None
        positions: dict[str, dict[str, Any]] = {}
        if self.cfg.api_key:
            try:
                account = self.api.get_account()
                equity = self._extract_equity(account)
            except Exception as exc:
                self.logger.write(f"ERROR account fetch failed: {exc}")

            fetched_pos = self.fetch_and_reconcile_positions({})
            if fetched_pos is not None:
                positions = fetched_pos
        else:
            self.logger.write("ERROR CT_API_KEY not set: skipping predicted.gg account/positions fetch")

        # 3. Update NY-day governor and emit mandatory per-cycle GOVERNOR log line
        profit_lock, loss_brake, kill_switch = self.update_governor(
            now_ny=now_ny,
            equity=equity,
            positions_count=len(positions),
        )

        # 4. Pull 5-minute OHLC bars from Kraken for all 8 FX pairs
        bars_map, price_map = self.fetch_market_data()

        # Re-update any missing entry price from freshly fetched Kraken spot price
        if positions and price_map:
            self.reconcile_positions(positions, price_map)

        # 5. Session order blackout guardrails (daily 16:55-17:15 NY & Dec 31 17:00 - Jan 3 17:00 NY)
        blocked_reason = order_blackout_reason(now_ny)
        if blocked_reason is not None:
            self.logger.write(
                f"SESSION orders blocked reason={blocked_reason} ny_time={now_ny.isoformat()}"
            )
            return

        # 6. Mandatory flatten: governor kill switch or competition end-of-window flatten (< 16:50 NY)
        if kill_switch:
            if positions:
                self.flatten_all_positions(positions, "governor_kill_switch", price_map)
            return

        if now_ny >= FINAL_FLATTEN_START_NY:
            if positions:
                self.flatten_all_positions(positions, "final_window_flatten", price_map)
            return

        # 7. Monitor open positions for TP / SL / max-hold (runs even under profit_lock / loss_brake / close-only)
        if positions:
            self.monitor_open_positions(positions, price_map)

        # 8. Entry gates
        if profit_lock or loss_brake or kill_switch:
            return
        if now_ny >= FINAL_NO_NEW_ENTRIES_NY:
            return
        if not self.cfg.api_key:
            return
        if not self.instruments_loaded:
            self.logger.write("ENTRY paused: FX instruments catalog not yet loaded")
            return
        if equity is None or equity <= 0:
            self.logger.write("ENTRY paused: account equity unavailable")
            return

        # Re-check equity & governor immediately prior to entries
        try:
            fresh_acct = self.api.get_account()
            fresh_eq = self._extract_equity(fresh_acct)
            if fresh_eq is not None and fresh_eq > 0:
                equity = fresh_eq
                eq_start = parse_decimal(self.state.data.get("segment_equity_start"))
                if eq_start is not None and eq_start > 0:
                    ret = (equity - eq_start) / eq_start
                    if ret <= GOVERNOR_KILL_SWITCH:
                        self.state.data["kill_switch"] = True
                        self.state.data["loss_brake"] = True
                        self.state.save()
                        self.logger.write("GOVERNOR kill_switch tripped on pre-entry check")
                        fresh_pos = self.fetch_and_reconcile_positions(price_map) or {}
                        if fresh_pos:
                            self.flatten_all_positions(fresh_pos, "governor_kill_switch", price_map)
                        return
                    if ret <= GOVERNOR_LOSS_BRAKE:
                        self.state.data["loss_brake"] = True
                        self.state.save()
                        self.logger.write("GOVERNOR loss_brake tripped on pre-entry check")
                        return
                    if ret >= GOVERNOR_PROFIT_LOCK:
                        self.state.data["profit_lock"] = True
                        self.state.save()
                        self.logger.write("GOVERNOR profit_lock tripped on pre-entry check")
                        return
        except Exception as exc:
            self.logger.write(f"ERROR pre-entry account refresh failed: {exc}")

        # 9. Scan 8 pairs for crossover signals (plus EUR-USD fill-count insurance)
        self.scan_and_open_entries(now_ny, equity, bars_map, price_map)

    def run_forever(self) -> None:
        self.logger.write(
            f"START dry={1 if self.cfg.dry else 0} "
            f"tag_prefix={self.cfg.tag_prefix} "
            f"symbols={','.join(TRACKED_SYMBOLS)}"
        )
        self.refresh_instruments_if_due(force=True)
        self.sync_window_fills_if_due(force=True)

        while not self._stop_requested:
            cycle_start = time.monotonic()
            try:
                self.run_cycle()
            except Exception as exc:
                self.logger.write(f"ERROR unhandled cycle exception: {exc}")
            elapsed = time.monotonic() - cycle_start
            sleep_for = max(0.0, CYCLE_SECONDS - elapsed)
            deadline = time.monotonic() + sleep_for
            while not self._stop_requested and time.monotonic() < deadline:
                time.sleep(min(0.5, deadline - time.monotonic()))


def main() -> None:
    cfg = RuntimeConfig.from_env()
    bot = SteadyHarborForexBot(cfg)
    signal.signal(signal.SIGTERM, bot.request_stop)
    signal.signal(signal.SIGINT, bot.request_stop)
    bot.run_forever()


if __name__ == "__main__":
    main()
