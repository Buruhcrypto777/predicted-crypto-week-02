"""Muara Donchian: a volatility-targeted breakout bot for predicted-crypto-week-02.

Live side of the entry.  It trades Hyperliquid perpetuals on predicted.gg
(symbols such as BTC-PERP.HYPERLIQUID, asset_class "crypto") and reads public
market data from Hyperliquid's info endpoint.  Pure Python 3.13 standard
library; no third-party packages.

Why this shape: the race is scored with MPPM at gamma=10 over daily UTC
splits, which punishes downside variance far more than it rewards upside.
So the bot keeps gross exposure small (hard cap 30% of equity, at most 10%
per symbol, effective leverage well under 1x), sizes every position
inversely to its recent ATR, enters in three tranches instead of one jump,
trails an ATR stop behind open positions, and brakes hard on drawdown:
half size beyond -2% from the equity peak, completely flat beyond -4%.

Modes (exactly one per run):
  --once     one live tick: read account/positions, compute targets, send
             the difference as tagged market orders.
  --check    read-only report: equity, positions, order counter, peak.
  --dry-run  compute and print the plan, send nothing.  Works without an
             API key (assumes a flat account of --assumed-equity).

Environment:
  PREDICTED_API_KEY   agent API key (CT_API_KEY is accepted as a fallback)
  PREDICTED_API_URL   API base, default https://api.predicted.gg
                      (CT_API_URL accepted as a fallback)

Every live order carries client_order_id "mf1.<commit8>.<n>" where n is a
monotonic counter kept in the state file.  The counter is incremented and
persisted immediately before an order is sent -- never for a dry run, never
for a plan that stays a plan -- so a restart can never reuse a tag.
"""

from __future__ import annotations

import argparse
import gzip
import http.client
import json
import math
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

# --------------------------------------------------------------------------
# Strategy constants.  Everything risk-shaped lives here so the README, the
# code and a reviewer's reading of both cannot drift apart.
# --------------------------------------------------------------------------

BASES = ["BTC", "ETH", "SOL", "HYPE", "XRP", "NEAR", "ZEC"]
CHANNEL_HOURS = 48          # Donchian lookback, hourly candles
EMA_HOURS = 72              # slow trend filter
ATR_HOURS = 24              # volatility estimate window
CANDLE_HOURS_FETCHED = 220  # enough history for EMA warm-up + channel
MAX_GROSS_FRAC = 0.30       # sum of |target| across symbols, of equity
MAX_SYMBOL_FRAC = 0.10      # per-symbol target cap, of equity
MIN_SYMBOL_FRAC = 0.02      # floor so a quiet asset still gets a real size
DAILY_VOL_BUDGET = 0.0012   # per-position daily vol contribution target
MAX_ORDER_FRAC = 0.20       # one order never exceeds 20% of equity (< 25% rule)
TRANCHES = 3                # entries are staged in thirds
DEADBAND_FRAC = 0.004       # ignore target drift smaller than 0.4% of equity
TRAIL_ATR_MULT = 2.5        # trailing stop distance in hourly ATRs
MAX_EXTENSION_ATR = 2.0     # do not chase a breakout already this far gone
DD_HALF = 0.02              # drawdown from peak that halves exposure
DD_FLAT = 0.04              # drawdown from peak that flattens everything
FUNDING_EXTREME = 0.0003    # hourly funding beyond 0.03%/h blocks adding
CONTINUATION_SIZE = 0.5     # trend-continuation entries start at half size
CONTINUATION_BAND_ATR = 0.75  # close this near the channel edge counts as pressing it
CORE_SIZE = 0.35            # core trend allocation when no breakout is live

PREDICTED_BASE_DEFAULT = "https://api.predicted.gg"
HYPERLIQUID_INFO = "https://api.hyperliquid.xyz/info"
USER_AGENT = "muara-donchian/1.0 (predicted-crypto-week-02)"
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")


def symbol_for(base: str) -> str:
    return f"{base}-PERP.HYPERLIQUID"


def log(message: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{stamp}] {message}", flush=True)


# --------------------------------------------------------------------------
# HTTP helpers.  Read-only requests may retry transient failures; an order
# POST is sent exactly once, because a retry after an ambiguous failure
# could double a position.
# --------------------------------------------------------------------------

def _request_json(url: str, payload: Any, headers: dict[str, str], timeout: float) -> Any:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = Request(url, data=data, headers=headers, method="GET" if payload is None else "POST")
    with urlopen(request, timeout=timeout) as response:
        raw = response.read()
        if response.headers.get("Content-Encoding", "").lower() == "gzip":
            raw = gzip.decompress(raw)
        return json.loads(raw.decode("utf-8"))


def _curl_json(url: str, payload: Any, headers: dict[str, str]) -> Any:
    """Read-only fallback via curl.

    Some networks truncate large urllib responses (IncompleteRead on every
    Hyperliquid info reply) while curl reads them whole.  Headers go through
    a stdin config file so an Authorization value never lands in argv.
    Only ever used for read-only requests, never for an order POST.
    """
    import subprocess

    config = [f'url = "{url}"', "silent", "show-error", "max-time = 30",
              'request = "GET"' if payload is None else 'request = "POST"']
    for name, value in headers.items():
        if name.lower() == "accept-encoding":
            continue
        config.append(f'header = "{name}: {value}"')
    if payload is not None:
        config.append("data = " + json.dumps(json.dumps(payload)))
    done = subprocess.run(["curl", "-K", "-"], input="\n".join(config) + "\n",
                          capture_output=True, text=True, timeout=45)
    if done.returncode != 0:
        raise RuntimeError(f"curl read-only {url} rc={done.returncode}: {done.stderr[:200]}")
    return json.loads(done.stdout)


def read_only_json(url: str, payload: Any = None, headers: dict[str, str] | None = None) -> Any:
    """GET (or a read-only info POST) with small transient-failure retries."""
    merged = {"Accept": "application/json", "Content-Type": "application/json",
              "Accept-Encoding": "gzip", "User-Agent": USER_AGENT}
    if headers:
        merged.update(headers)
    last_error: Exception | None = None
    rate_limited = False
    for attempt in range(3):
        try:
            result = _request_json(url, payload, merged, timeout=20)
            if result is None:
                # Hyperliquid answers a bare null when it sheds load;
                # that is a transient failure, not an empty market.
                raise RuntimeError(f"null response from {url}")
            return result
        except HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            last_error = RuntimeError(f"HTTP {exc.code} {url}: {body[:300]}")
            if exc.code not in (429, 500, 502, 503, 504):
                raise last_error from exc
            rate_limited = exc.code == 429
        except (URLError, TimeoutError, OSError, http.client.HTTPException,
                RuntimeError) as exc:
            # Includes IncompleteRead: a truncated public-data response is
            # exactly the kind of transient failure a retry exists for.
            last_error = exc
        if attempt < 2:
            # A 429 earns a real pause, not a quick knock on the same door.
            time.sleep(3.0 * (attempt + 1) if rate_limited else 0.6 * (2 ** attempt))
    try:
        for curl_attempt in range(3):
            result = _curl_json(url, payload, merged)
            if result is not None:
                return result
            time.sleep(2.0 * (curl_attempt + 1))
        raise RuntimeError(f"null response from {url} via curl")
    except Exception as exc:
        raise RuntimeError(
            f"read-only request failed after retries: {url}: {last_error}; curl: {exc}"
        ) from exc


class PredictedClient:
    """Thin wrapper over the three predicted.gg endpoints this bot uses."""

    def __init__(self, base_url: str, api_key: str) -> None:
        self.base_url = base_url.rstrip("/")
        self._auth = {"Authorization": f"Bearer {api_key}"}

    def account(self) -> dict[str, Any]:
        return read_only_json(f"{self.base_url}/v1/account", headers=self._auth)

    def positions(self) -> list[dict[str, Any]]:
        doc = read_only_json(f"{self.base_url}/v1/positions", headers=self._auth)
        items = doc.get("items") if isinstance(doc, dict) else None
        return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []

    def place_order(self, order: dict[str, Any]) -> dict[str, Any]:
        """POST /v1/orders exactly once.  Never retried, whatever happens."""
        headers = {"Accept": "application/json", "Content-Type": "application/json",
                   "Accept-Encoding": "gzip", "User-Agent": USER_AGENT, **self._auth}
        try:
            return _request_json(f"{self.base_url}/v1/orders", order, headers, timeout=30)
        except HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"HTTP {exc.code} /v1/orders: {body[:400]}") from exc


# --------------------------------------------------------------------------
# Public market data from Hyperliquid (no key, read-only).
# --------------------------------------------------------------------------

@dataclass
class Candle:
    open: float
    high: float
    low: float
    close: float


def fetch_candles(base: str, now_ms: int) -> list[Candle]:
    """Completed hourly candles, oldest first, current partial hour excluded."""
    payload = {
        "type": "candleSnapshot",
        "req": {
            "coin": base,
            "interval": "1h",
            "startTime": now_ms - CANDLE_HOURS_FETCHED * 3_600_000,
            "endTime": now_ms,
        },
    }
    rows = read_only_json(HYPERLIQUID_INFO, payload=payload)
    candles: list[Candle] = []
    if not isinstance(rows, list):
        return candles
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            close_ms = int(row.get("T") or 0)
            candle = Candle(float(row["o"]), float(row["h"]), float(row["l"]), float(row["c"]))
        except (KeyError, TypeError, ValueError):
            continue
        if close_ms and close_ms > now_ms:
            continue  # still forming; signals use completed hours only
        if min(candle.open, candle.high, candle.low, candle.close) > 0:
            candles.append(candle)
    return candles


def fetch_mids() -> dict[str, float]:
    doc = read_only_json(HYPERLIQUID_INFO, payload={"type": "allMids"})
    mids: dict[str, float] = {}
    if isinstance(doc, dict):
        for base, raw in doc.items():
            try:
                price = float(raw)
            except (TypeError, ValueError):
                continue
            if math.isfinite(price) and price > 0:
                mids[str(base)] = price
    return mids


def fetch_funding() -> dict[str, float]:
    """Hourly funding rates by base symbol, from metaAndAssetCtxs.

    The response is a pair: universe metadata (names in order) and one
    context per asset carrying its current funding rate.  Funding is a
    nice-to-have guard, not a dependency: callers treat failure as "unknown"
    rather than skipping the tick.
    """
    doc = read_only_json(HYPERLIQUID_INFO, payload={"type": "metaAndAssetCtxs"})
    rates: dict[str, float] = {}
    if not (isinstance(doc, list) and len(doc) == 2):
        return rates
    meta, contexts = doc
    universe = meta.get("universe") if isinstance(meta, dict) else None
    if not (isinstance(universe, list) and isinstance(contexts, list)):
        return rates
    for asset, context in zip(universe, contexts):
        if not (isinstance(asset, dict) and isinstance(context, dict)):
            continue
        try:
            rate = float(context.get("funding"))
        except (TypeError, ValueError):
            continue
        if math.isfinite(rate):
            rates[str(asset.get("name") or "")] = rate
    return rates


# --------------------------------------------------------------------------
# Indicators and the per-symbol read.
# --------------------------------------------------------------------------

def ema(values: list[float], period: int) -> float:
    if len(values) < period:
        return sum(values) / len(values)
    current = sum(values[:period]) / period
    weight = 2.0 / (period + 1.0)
    for value in values[period:]:
        current += weight * (value - current)
    return current


def average_true_range(candles: list[Candle], period: int) -> float:
    ranges: list[float] = []
    for prev, cur in zip(candles, candles[1:]):
        ranges.append(max(cur.high - cur.low,
                          abs(cur.high - prev.close),
                          abs(cur.low - prev.close)))
    window = ranges[-period:]
    return sum(window) / len(window) if window else 0.0


@dataclass
class Reading:
    base: str
    price: float            # live mid, falling back to last completed close
    close: float            # last completed hourly close
    trend_ema: float
    atr: float
    entry_side: int = 0     # +1 long entry, -1 short entry, 0 none
    breakout_side: int = 0  # raw channel break, before the extension guard
    size_multiplier: float = 1.0  # 0.5 for trend-continuation entries
    funding: float | None = None  # hourly funding rate, when the venue reports it
    reason: str = "no-signal"

    @property
    def sized_frac(self) -> float:
        """Inverse-volatility target size as a fraction of equity."""
        if self.atr <= 0 or self.close <= 0:
            return MIN_SYMBOL_FRAC
        hourly_vol = self.atr / self.close
        daily_vol = hourly_vol * math.sqrt(24.0)
        if daily_vol <= 0:
            return MIN_SYMBOL_FRAC
        return min(MAX_SYMBOL_FRAC, max(MIN_SYMBOL_FRAC, DAILY_VOL_BUDGET / daily_vol))


def analyse(base: str, candles: list[Candle], mid: float | None) -> Reading | None:
    needed = CHANNEL_HOURS + 2
    if len(candles) < needed:
        return None
    last = candles[-1]
    channel = candles[-1 - CHANNEL_HOURS:-1]
    channel_high = max(c.high for c in channel)
    channel_low = min(c.low for c in channel)
    closes = [c.close for c in candles]
    trend = ema(closes, EMA_HOURS)
    atr = average_true_range(candles, ATR_HOURS)
    reading = Reading(base=base, price=mid or last.close, close=last.close,
                      trend_ema=trend, atr=atr)
    if last.close > channel_high:
        reading.breakout_side = 1
        if last.close > trend and (last.close - channel_high) <= MAX_EXTENSION_ATR * atr:
            reading.entry_side = 1
            reading.reason = "breakout-long"
        else:
            reading.reason = "breakout-long-filtered"
    elif last.close < channel_low:
        reading.breakout_side = -1
        if last.close < trend and (channel_low - last.close) <= MAX_EXTENSION_ATR * atr:
            reading.entry_side = -1
            reading.reason = "breakout-short"
        else:
            reading.reason = "breakout-short-filtered"
    else:
        # No fresh channel break.  A market already trending hard and
        # pressing the channel edge is still worth a half-size continuation
        # entry: waiting for a textbook breakout in a seven-day race can
        # mean watching the whole move from flat.  The EMA must be rising
        # (falling) versus a day ago, so this never fights the slow trend.
        trend_yesterday = ema(closes[:-24], EMA_HOURS) if len(closes) > 24 + EMA_HOURS else trend
        day_move = last.close - closes[-25] if len(closes) >= 25 else 0.0
        if (last.close > trend > trend_yesterday
                and last.close >= channel_high - CONTINUATION_BAND_ATR * atr
                and day_move > 1.5 * atr):
            reading.entry_side = 1
            reading.size_multiplier = CONTINUATION_SIZE
            reading.reason = "trend-continuation-long"
        elif (last.close < trend < trend_yesterday
                and last.close <= channel_low + CONTINUATION_BAND_ATR * atr
                and day_move < -1.5 * atr):
            reading.entry_side = -1
            reading.size_multiplier = CONTINUATION_SIZE
            reading.reason = "trend-continuation-short"
        elif abs(last.close - trend) > 0.3 * atr and (
                (last.close > trend > trend_yesterday)
                or (last.close < trend < trend_yesterday)
                or abs(last.close - trend) > 0.75 * atr):
            # Core trend allocation: a seven-day race scored on daily
            # splits cannot sit flat waiting for a textbook breakout.
            # When price holds clearly on one side of a sloping slow EMA,
            # carry a small core position that way; a later breakout or
            # continuation signal scales it up, and the trailing stop and
            # trend exit still govern getting out.
            reading.entry_side = 1 if last.close > trend else -1
            reading.size_multiplier = CORE_SIZE
            reading.reason = ("core-trend-long" if reading.entry_side > 0
                              else "core-trend-short")
    return reading


# --------------------------------------------------------------------------
# State: order counter, equity peak, trailing-stop extremes.  Lives outside
# the repository (see default_state_path); never commit it.
# --------------------------------------------------------------------------

@dataclass
class State:
    counter: int = 0
    peak_equity: float = 0.0
    trailing: dict[str, dict[str, float]] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> "State":
        if not path.exists():
            return cls()
        doc = json.loads(path.read_text(encoding="utf-8"))
        return cls(counter=int(doc.get("counter") or 0),
                   peak_equity=float(doc.get("peak_equity") or 0.0),
                   trailing=dict(doc.get("trailing") or {}))

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(
            {"counter": self.counter, "peak_equity": self.peak_equity,
             "trailing": self.trailing}, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)


def default_state_path() -> Path:
    """state.json in the working directory -- unless that is inside the repo.

    The bot is meant to be run from the workspace folder that contains the
    repository, so state lands beside the repo, never in it.  If someone
    runs it from inside the repo anyway, state goes to the repo's parent.
    """
    repo_dir = Path(__file__).resolve().parents[1]
    cwd = Path.cwd().resolve()
    if cwd == repo_dir or repo_dir in cwd.parents:
        return repo_dir.parent / "state.json"
    return cwd / "state.json"


# --------------------------------------------------------------------------
# Positions and planning.
# --------------------------------------------------------------------------

@dataclass
class Position:
    qty: float = 0.0        # signed: positive long, negative short
    qty_text: str = "0"     # exact text from the API, for full closes


def parse_positions(items: list[dict[str, Any]]) -> dict[str, Position]:
    positions: dict[str, Position] = {}
    for item in items:
        symbol = str(item.get("symbol") or "")
        if not symbol:
            continue
        try:
            qty = float(item.get("qty") or 0.0)
        except (TypeError, ValueError):
            continue
        # Some venues report a positive qty plus a side word; honour both.
        side_word = str(item.get("side") or "").lower()
        if side_word in ("short", "sell") and qty > 0:
            qty = -qty
        positions[symbol] = Position(qty=qty, qty_text=str(item.get("qty") or "0"))
    return positions


@dataclass
class Plan:
    base: str
    symbol: str
    price: float
    current_frac: float
    target_frac: float
    step_frac: float        # signed fraction of equity to trade this tick
    reason: str
    funding: float | None = None

    @property
    def side(self) -> str:
        return "buy" if self.step_frac > 0 else "sell"


def target_for(reading: Reading, current_frac: float, state: State,
               drawdown_scale: float) -> tuple[float, str]:
    """Desired signed exposure for one symbol, before caps and tranching."""
    if drawdown_scale <= 0:
        return 0.0, "drawdown-flat"
    if current_frac != 0.0:
        side = 1 if current_frac > 0 else -1
        if reading.breakout_side == -side:
            return 0.0, "opposite-breakout"
        extreme = state.trailing.get(reading.base, {}).get("extreme")
        if extreme:
            stop = extreme - side * TRAIL_ATR_MULT * reading.atr
            if side * (reading.price - stop) < 0:
                return 0.0, "trailing-stop"
        if side * (reading.close - reading.trend_ema) < -0.5 * reading.atr:
            return 0.0, "trend-exit"
        target = side * reading.sized_frac * drawdown_scale
        if (reading.funding is not None
                and side * reading.funding > FUNDING_EXTREME
                and abs(target) > abs(current_frac)):
            # Paying extreme hourly funding to grow a position is a slow
            # bleed MPPM notices; hold what we have, add nothing.
            return current_frac, "hold-funding-cap"
        return target, "hold"
    if reading.entry_side != 0:
        if (reading.funding is not None
                and reading.entry_side * reading.funding > FUNDING_EXTREME):
            return 0.0, "funding-blocked"
        return (reading.entry_side * reading.sized_frac
                * reading.size_multiplier * drawdown_scale), reading.reason
    return 0.0, reading.reason


def build_plans(readings: dict[str, Reading], positions: dict[str, Position],
                equity: float, state: State) -> list[Plan]:
    drawdown = 0.0
    if state.peak_equity > 0 and equity < state.peak_equity:
        drawdown = 1.0 - equity / state.peak_equity
    if drawdown > DD_FLAT:
        scale = 0.0
    elif drawdown > DD_HALF:
        scale = 0.5
    else:
        scale = 1.0
    if scale != 1.0:
        log(f"drawdown brake: equity {equity:.2f} is {drawdown:.2%} below peak "
            f"{state.peak_equity:.2f}; exposure scale {scale}")

    targets: dict[str, tuple[float, str, float]] = {}
    for base, reading in readings.items():
        pos = positions.get(symbol_for(base), Position())
        current_frac = pos.qty * reading.price / equity if equity > 0 else 0.0
        target, reason = target_for(reading, current_frac, state, scale)
        targets[base] = (target, reason, current_frac)

    gross = sum(abs(t[0]) for t in targets.values())
    if gross > MAX_GROSS_FRAC:
        shrink = MAX_GROSS_FRAC / gross
        targets = {b: (t * shrink, r, c) for b, (t, r, c) in targets.items()}
        log(f"gross cap: targets summed to {gross:.1%} of equity; scaled by {shrink:.3f}")

    min_notional = max(10.0, 0.003 * equity)
    plans: list[Plan] = []
    for base, reading in readings.items():
        target, reason, current = targets[base]
        delta = target - current
        step = 0.0
        if target == 0.0 and current != 0.0:
            step = delta  # exits are never tranched; risk comes off at once
        elif delta != 0.0 and (current == 0.0 or (delta > 0) == (current > 0)
                               and abs(target) > abs(current)):
            # Growing a position: a third of the full target per tick, so a
            # fresh entry stages in over three ticks and lands exactly.
            step = math.copysign(min(abs(delta), max(abs(delta) / TRANCHES,
                                                     abs(target) / TRANCHES)), delta)
        elif delta != 0.0:
            step = delta  # trimming or reversing: do it in one order
        if step != 0.0 and abs(step) * equity < min_notional:
            if target == 0.0 and abs(current) * equity >= min_notional / 2:
                pass  # closing a small remainder is still worth one order
            elif abs(delta) * equity >= min_notional:
                step = math.copysign(min_notional / equity, delta)
            else:
                step = 0.0
        if step != 0.0 and abs(delta) < DEADBAND_FRAC and target != 0.0:
            step = 0.0
        step = max(-MAX_ORDER_FRAC, min(MAX_ORDER_FRAC, step))
        plans.append(Plan(base=base, symbol=symbol_for(base), price=reading.price,
                          current_frac=current, target_frac=target,
                          step_frac=step, reason=reason, funding=reading.funding))
    return plans


# Venue quantity steps per base (predicted.gg instrument catalog,
# qty_increment).  An order whose qty is not a whole multiple of the step
# is refused with reason qty_increment, so every computed quantity is
# floored to the step before it is sent.
QTY_INCREMENT = {
    "BTC": 0.00001, "ETH": 0.0001, "SOL": 0.01, "HYPE": 0.01,
    "XRP": 1.0, "NEAR": 0.1, "ZEC": 0.01,
}


def floor_qty_text(qty: float, base: str = "") -> str:
    """Quantity floored to the venue step, as the decimal string orders take."""
    step = QTY_INCREMENT.get(base, 0.000001)
    units = math.floor(abs(qty) / step + 1e-9)
    scaled = units * step
    decimals = max(0, -int(math.floor(math.log10(step)))) if step < 1 else 0
    return f"{scaled:.{decimals}f}"


def order_payload(plan: Plan, equity: float, positions: dict[str, Position],
                  client_order_id: str) -> dict[str, Any] | None:
    notional = abs(plan.step_frac) * equity
    pos = positions.get(plan.symbol, Position())
    closing_fully = plan.target_frac == 0.0 and pos.qty != 0.0
    if closing_fully:
        qty_text = floor_qty_text(abs(pos.qty), plan.base) if not pos.qty_text.startswith("-") \
            else floor_qty_text(abs(float(pos.qty_text)), plan.base)
        # Prefer the venue's own exact quantity text for a full close.
        exact = pos.qty_text.lstrip("-")
        if re.fullmatch(r"[0-9]+(\.[0-9]+)?", exact) and float(exact) > 0:
            qty_text = exact
    else:
        qty_text = floor_qty_text(notional / plan.price, plan.base)
    if float(qty_text) <= 0:
        return None
    return {
        "client_order_id": client_order_id,
        "symbol": plan.symbol,
        "asset_class": "crypto",
        "side": plan.side,
        "type": "market",
        "qty": qty_text,
        "time_in_force": "gtc",
    }


# --------------------------------------------------------------------------
# Modes.
# --------------------------------------------------------------------------

def gather_readings() -> dict[str, Reading]:
    now_ms = int(time.time() * 1000)
    try:
        mids = fetch_mids()
    except Exception as exc:
        # Mid prices only refine sizing; candle closes are a fine fallback.
        log(f"mid prices unavailable this tick, using candle closes ({exc})")
        mids = {}
    try:
        funding = fetch_funding()
    except Exception as exc:
        log(f"funding data unavailable this tick, guard disabled ({exc})")
        funding = {}
    readings: dict[str, Reading] = {}
    for index, base in enumerate(BASES):
        if index:
            time.sleep(0.4)  # pace public-data calls; an hourly tick is in no hurry
        try:
            candles = fetch_candles(base, now_ms)
        except Exception as exc:  # one bad symbol must not kill the tick
            log(f"{base}: candle fetch failed, skipped this tick ({exc})")
            continue
        reading = analyse(base, candles, mids.get(base))
        if reading is None:
            log(f"{base}: only {len(candles)} completed candles, skipped")
            continue
        reading.funding = funding.get(base)
        readings[base] = reading
    return readings


def update_trailing(state: State, readings: dict[str, Reading],
                    positions: dict[str, Position]) -> None:
    for base, reading in readings.items():
        pos = positions.get(symbol_for(base), Position())
        if pos.qty == 0:
            state.trailing.pop(base, None)
            continue
        side = 1 if pos.qty > 0 else -1
        entry = state.trailing.get(base)
        if not entry or entry.get("side") != side:
            state.trailing[base] = {"side": side, "extreme": reading.price}
        elif side > 0:
            entry["extreme"] = max(entry["extreme"], reading.price)
        else:
            entry["extreme"] = min(entry["extreme"], reading.price)


def print_plans(plans: list[Plan], equity: float) -> None:
    for plan in plans:
        action = (f"{plan.side} ${abs(plan.step_frac) * equity:,.2f}"
                  if plan.step_frac != 0 else "hold/no-order")
        funding_note = (f" funding={plan.funding * 100:+.4f}%/h"
                        if plan.funding is not None else "")
        log(f"{plan.base:<5} px={plan.price:,.4f} current={plan.current_frac:+.2%} "
            f"target={plan.target_frac:+.2%} step={plan.step_frac:+.2%}"
            f"{funding_note} [{plan.reason}] -> {action}")


def run_tick(client: PredictedClient | None, commit8: str, state: State,
             state_path: Path, equity: float, positions: dict[str, Position],
             live: bool) -> int:
    readings = gather_readings()
    if not readings:
        log("no market readings available; nothing to do")
        return 1
    update_trailing(state, readings, positions)
    plans = build_plans(readings, positions, equity, state)
    print_plans(plans, equity)

    sent = 0
    for plan in plans:
        if plan.step_frac == 0:
            continue
        provisional = state.counter + 1
        client_order_id = f"mf1.{commit8}.{provisional}"
        payload = order_payload(plan, equity, positions, client_order_id)
        if payload is None:
            log(f"{plan.base}: step too small to express as a quantity; skipped")
            continue
        if not live:
            log(f"DRY-RUN would send {payload['side']} qty={payload['qty']} "
                f"{payload['symbol']} id={client_order_id}")
            continue
        assert client is not None
        # The counter rises only now, when an order is genuinely about to
        # be sent, and it is persisted before the POST so a crash mid-send
        # can never cause the same tag to be reused.
        state.counter = provisional
        state.save(state_path)
        try:
            answer = client.place_order(payload)
        except Exception as exc:
            log(f"{plan.base}: order {client_order_id} refused/failed: {exc}")
            continue
        sent += 1
        order = answer.get("order") if isinstance(answer, dict) else None
        status = order.get("status") if isinstance(order, dict) else "accepted"
        log(f"{plan.base}: sent {payload['side']} qty={payload['qty']} "
            f"{payload['symbol']} id={client_order_id} status={status}")
    if live:
        state.save(state_path)
        log(f"tick done: {sent} order(s) sent, counter={state.counter}")
    else:
        log(f"dry-run done: counter unchanged at {state.counter}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Muara Donchian breakout bot")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true", help="one live tick, then exit")
    mode.add_argument("--check", action="store_true", help="read-only account report")
    mode.add_argument("--dry-run", action="store_true", help="plan only, send nothing")
    parser.add_argument("--commit8", default="",
                        help="first 8 hex chars of the submitted commit (required for --once)")
    parser.add_argument("--state", default="",
                        help="state file path (default: state.json in the working "
                             "directory, or beside the repo if run inside it)")
    parser.add_argument("--assumed-equity", type=float, default=10_000.0,
                        help="equity assumed by a keyless --dry-run (default 10000)")
    args = parser.parse_args(argv)

    commit8 = args.commit8.strip().lower()
    if commit8 and not COMMIT8_RE.match(commit8):
        parser.error("--commit8 must be exactly 8 hex characters")
    if args.once and not commit8:
        parser.error("--once requires --commit8 so orders can be tagged mf1.<commit8>.<n>")
    if not commit8:
        commit8 = "00000000"  # placeholder tag shown by dry runs only

    state_path = Path(args.state).expanduser() if args.state else default_state_path()
    state = State.load(state_path)
    api_key = (os.environ.get("PREDICTED_API_KEY", "").strip()
               or os.environ.get("CT_API_KEY", "").strip())
    base_url = (os.environ.get("PREDICTED_API_URL", "").strip()
                or os.environ.get("CT_API_URL", "").strip()
                or PREDICTED_BASE_DEFAULT)
    client = PredictedClient(base_url, api_key) if api_key else None

    if args.check:
        if client is None:
            print("check needs PREDICTED_API_KEY in the environment; "
                  "nothing was read and nothing was sent.", file=sys.stderr)
            return 2
        account = client.account()
        positions = parse_positions(client.positions())
        log(f"equity={account.get('equity')} counter={state.counter} "
            f"peak_equity={state.peak_equity:.2f} state={state_path}")
        for symbol, pos in sorted(positions.items()):
            if pos.qty != 0:
                log(f"position {symbol} qty={pos.qty_text}")
        if all(pos.qty == 0 for pos in positions.values()):
            log("no open positions")
        return 0

    if client is not None:
        account = client.account()
        try:
            equity = float(account.get("equity") or 0.0)
        except (TypeError, ValueError):
            equity = 0.0
        if not math.isfinite(equity) or equity <= 0:
            print(f"account equity unavailable or non-positive: {account.get('equity')!r}",
                  file=sys.stderr)
            return 1
        positions = parse_positions(client.positions())
    elif args.dry_run:
        equity = args.assumed_equity
        positions = {}
        log(f"no API key: dry-run assumes a flat account with equity {equity:,.2f}")
    else:
        print("--once needs PREDICTED_API_KEY in the environment; no order sent.",
              file=sys.stderr)
        return 2

    if args.once:
        state.peak_equity = max(state.peak_equity, equity)
        state.save(state_path)
    try:
        return run_tick(client, commit8, state, state_path, equity, positions,
                        live=bool(args.once))
    except Exception as exc:
        # A failed tick (market data down, account read refused) is a
        # reportable event for the scheduler, not a crash with a traceback.
        # Orders already sent this tick keep their persisted counter values.
        print(f"tick failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
