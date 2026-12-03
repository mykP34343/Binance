"""Incremental, resumable implementation of the HTF Sweep CISD strategy."""

from __future__ import annotations

import copy
import math
from datetime import datetime, timezone
from typing import Any

from .market_data import Candle


STRATEGY_ID = "HTF_SWEEP_CISD_SAFE"
STRATEGY_VERSION = "1.0"
SYMBOL = "XRPUSDT"
TIMEFRAME = "15m"

HTF_MS = 4 * 60 * 60 * 1000
MINTICK = 0.0001
COMMISSION_PCT = 0.0005
PIVOT_LEN = 3
MAX_WAIT = 100
PRE_BARS = 30
FVG_LIFE = 120
MAX_CTX_AGE = 120
WAIT_CLOSE = False
SWEEP_PREV = True
SWEEP_ANY = True
LIQ_LOOKBACK = 10
ENTRY_AT = "FVG Close"
STOP_AT = "Pivot Point"
STOP_BUFFER_ATR = 0.0
SL_MODE = "Structure"
SL_MULT = 1.5
TP_MULTIPLIERS = (1.0, 2.0, 3.0)
BE_ENABLED = False
ENTRY_MODE = "Limit"
PEND_EXPIRY = 60
REQ_PIVOT = False
REQ_OB = REQ_FVG = REQ_IFVG = REQ_BRK = REQ_UNI = False
ATR_LEN = 14
MIN_RISK_ATR = 0.15
MAX_RISK_ATR = 4.0
DISP_ATR = 0.3
MIN_FVG_ATR = 0.05
BIAS_ONLY = False
CONFLICT = "Skip both"
USE_HTF_TREND = True
HTF_EMA_LEN = 50
USE_MIN_SCORE = True
MIN_SCORE = 45
COOLDOWN_BARS = 20
MAX_PER_DAY = 3
USE_SAFE_FILTER = True
SAFE_MODE = "MODERATE"
SAFE_DAYS = (6, 0, 2, 3, 4)
SAFE_HOURS_UTC = (5, 6, 7, 8, 15, 16, 17, 19)
IST_OFFSET_MS = 5 * 60 * 60 * 1000 + 30 * 60 * 1000


class Ctx:
    def __init__(self, direction: int):
        self.dir = direction
        self.active = False
        self.trig_bar = None
        self.created_bar = None
        self.level = None
        self.level_bar = None
        self.anchor = None
        self.ext = None
        self.ext_bar = None
        self.in_run = False
        self.r_open = self.r_high = self.r_low = self.r_min_c = None
        self.r_start = self.r_ph = self.r_pl = self.r_pc = self.r_pbar = None
        self.k_open = self.k_high = self.k_low = self.k_min_c = None
        self.k_start = self.k_ph = self.k_pl = self.k_pc = self.k_pbar = None
        self.ob_x = False
        self.ob_bar = None
        self.x_l = self.x_c = None
        self.fvg = False
        self.fvg_top = self.fvg_bot = self.fvg_bar = None
        self.ifvg = False
        self.if_top = self.if_bot = self.if_bar = self.if_xbar = None
        self.ix_l = self.ix_c = None
        self.brk = False
        self.br_bar = self.br_xbar = None
        self.br_top = self.br_bot = self.br_c = self.bx_l = self.bx_c = None
        self.o_top: list[float] = []
        self.o_bot: list[float] = []
        self.o_bar: list[int] = []
        self.pv_p: list[float] = []
        self.pv_b: list[int] = []
        self.pv_l: list[float] = []
        self.pv_c: list[float] = []

    @classmethod
    def restore(cls, data: dict[str, Any], direction: int) -> Ctx:
        context = cls(direction)
        for key, value in data.items():
            if key != "dir" and hasattr(context, key):
                setattr(context, key, copy.deepcopy(value))
        return context

    def snapshot(self) -> dict[str, Any]:
        return copy.deepcopy(self.__dict__)

    def reset_found(self) -> None:
        self.ob_x = self.fvg = self.ifvg = self.brk = False

    def begin(self, level: float, level_bar: int, anchor: int, bar: int) -> None:
        self.active = True
        self.trig_bar = self.created_bar = bar
        self.level, self.level_bar, self.anchor = level, level_bar, anchor
        self.ext = self.ext_bar = None
        self.in_run = False
        self.r_open = self.r_start = None
        self.k_open = self.k_high = self.k_low = self.k_min_c = None
        self.k_start = self.k_ph = self.k_pl = self.k_pc = self.k_pbar = None
        self.o_top.clear()
        self.o_bot.clear()
        self.o_bar.clear()
        self.reset_found()

    def advance(
        self, bar: int, op: float, high: float, low: float, close: float,
        h1: float | None, l1: float | None, c1: float | None,
        h2: float | None, l2: float | None, count: bool, atr_value: float,
    ) -> None:
        atr_value = atr_value if math.isfinite(atr_value) else 0.0
        displacement = (close - op) >= DISP_ATR * atr_value
        new_ext = False
        if count and (self.ext is None or low < self.ext):
            self.ext, self.ext_bar, new_ext = low, bar, True
        if close < op:
            if not self.in_run:
                self.in_run = True
                self.r_open, self.r_high, self.r_low, self.r_min_c = op, high, low, close
                self.r_start = bar
                self.r_ph, self.r_pl, self.r_pc, self.r_pbar = h1, l1, c1, bar - 1
            else:
                self.r_high = max(self.r_high, high)
                self.r_low = min(self.r_low, low)
                self.r_min_c = min(self.r_min_c, close)
        else:
            self.in_run = False
        if new_ext:
            self.k_open, self.k_high = self.r_open, self.r_high
            self.k_low, self.k_min_c = self.r_low, self.r_min_c
            self.k_start, self.k_ph = self.r_start, self.r_ph
            self.k_pl, self.k_pc, self.k_pbar = self.r_pl, self.r_pc, self.r_pbar
            self.reset_found()
        elif self.in_run and self.r_start == self.k_start:
            self.k_min_c, self.k_low = self.r_min_c, self.r_low
        if l2 is not None and high < l2 and (l2 - high) >= MIN_FVG_ATR * atr_value:
            self.o_top.append(l2)
            self.o_bot.append(high)
            self.o_bar.append(bar - 1)
        removals = []
        for j in range(len(self.o_top) - 1, -1, -1):
            top, origin_bar = self.o_top[j], self.o_bar[j]
            in_window = count and self.ext_bar is not None and bar >= self.ext_bar
            if close > top and in_window and displacement:
                self.ifvg, self.if_xbar = True, bar
                self.if_top, self.if_bot = top, self.o_bot[j]
                self.ix_l, self.ix_c, self.if_bar = low, close, origin_bar - 1
                removals.append(j)
            elif (close > top and not in_window) or (bar - origin_bar) > FVG_LIFE:
                removals.append(j)
        for j in removals:
            self.o_top.pop(j)
            self.o_bot.pop(j)
            self.o_bar.pop(j)
        if not (count and self.ext_bar is not None and bar >= self.ext_bar):
            return
        if self.ob_x and self.k_low is not None and close < self.k_low:
            self.ob_x = False
        if self.ifvg and self.if_bot is not None and close < self.if_bot:
            self.ifvg = False
        if self.brk and self.br_bot is not None and close < self.br_bot:
            self.brk = False
        if not self.ob_x and self.k_open is not None and close > self.k_open and displacement:
            self.ob_x, self.ob_bar, self.x_l, self.x_c = True, bar, low, close
        if bar >= 2 and bar - 2 >= self.ext_bar and h2 is not None and low > h2 and (low - h2) >= MIN_FVG_ATR * atr_value:
            self.fvg, self.fvg_top, self.fvg_bot, self.fvg_bar = True, low, h2, bar - 1
        elif self.fvg and self.fvg_bot is not None and close < self.fvg_bot:
            self.fvg = False
        if not self.brk:
            if REQ_PIVOT:
                pivot = next(
                    (
                        j for j in range(len(self.pv_p) - 1, -1, -1)
                        if self.pv_b[j] < self.ext_bar and self.pv_b[j] + PIVOT_LEN <= bar
                    ),
                    None,
                )
                level, bottom, candle_close, origin = (
                    (self.pv_p[pivot], self.pv_l[pivot], self.pv_c[pivot], self.pv_b[pivot])
                    if pivot is not None else (None, None, None, None)
                )
            else:
                level, bottom, candle_close, origin = self.k_ph, self.k_pl, self.k_pc, self.k_pbar
            if level is not None and close > level and displacement:
                self.brk, self.br_xbar, self.br_bar = True, bar, origin
                self.br_top, self.br_bot, self.br_c = level, bottom, candle_close
                self.bx_l, self.bx_c = low, close


class HtfSweepCisdStrategy:
    strategy_id = STRATEGY_ID
    version = STRATEGY_VERSION

    def __init__(self, state: dict[str, Any] | None = None):
        self.state = self._initial_state()
        if state:
            self._restore(state)

    @staticmethod
    def _initial_state() -> dict[str, Any]:
        return {
            "last_processed_timestamp": None,
            "bar_index": -1,
            "atr": None,
            "previous_close": None,
            "history": [],
            "current_htf": None,
            "completed_htfs": [],
            "htf_first_done": False,
            "htf_count": 0,
            "htf_ema": None,
            "htf_ema_num": None,
            "htf_ema_den": 0.0,
            "bias": 0,
            "bull_sweep_done": False,
            "bear_sweep_done": False,
            "liquidity_high": [],
            "liquidity_low": [],
            "bull": Ctx(1).snapshot(),
            "bear": Ctx(-1).snapshot(),
            "ist_day": None,
            "setups_today": 0,
            "last_exit_bar": -99999,
        }

    def _restore(self, data: dict[str, Any]) -> None:
        for key in self.state:
            if key in data:
                self.state[key] = copy.deepcopy(data[key])
        self.state["bull"] = Ctx.restore(self.state["bull"], 1).snapshot()
        self.state["bear"] = Ctx.restore(self.state["bear"], -1).snapshot()

    def snapshot(self) -> dict[str, Any]:
        return copy.deepcopy(self.state)

    def note_exit(self, candle_timestamp: int) -> None:
        if self.state["last_processed_timestamp"] is not None:
            self.state["last_exit_bar"] = self.state["bar_index"]

    @staticmethod
    def _safe_time(timestamp: int) -> tuple[bool, int, int]:
        ist = datetime.fromtimestamp((timestamp + IST_OFFSET_MS) / 1000, tz=timezone.utc)
        utc = datetime.fromtimestamp(timestamp / 1000, tz=timezone.utc)
        return ist.weekday() in SAFE_DAYS and utc.hour in SAFE_HOURS_UTC, ist.weekday(), utc.hour

    @staticmethod
    def _trigger(trigger: dict[str, Any], level: float, level_bar: int, anchor: int, direction: int) -> None:
        if not trigger["on"] or (direction == 1 and level < trigger["level"]) or (direction == -1 and level > trigger["level"]):
            trigger["level"], trigger["level_bar"] = level, level_bar
        trigger["anchor"] = min(trigger["anchor"], anchor) if trigger["on"] else anchor
        trigger["on"] = True

    @staticmethod
    def _process_trigger(context: Ctx, trigger: dict[str, Any], bar: int) -> bool:
        if not trigger["on"]:
            return False
        level_t = context.dir * trigger["level"]
        if not context.active:
            context.begin(level_t, trigger["level_bar"], trigger["anchor"], bar)
            return True
        context.trig_bar = bar
        if level_t < context.level:
            context.level, context.level_bar = level_t, trigger["level_bar"]
        return False

    def _advance_context(self, context: Ctx, records: list[dict[str, Any]]) -> None:
        history_by_bar = {item["bar"]: item for item in self.state["history"]}
        for record in records:
            bar = record["bar"]
            op, high, low, close = record["open"], record["high"], record["low"], record["close"]
            previous = history_by_bar.get(bar - 1)
            previous2 = history_by_bar.get(bar - 2)
            h1 = previous["high"] if previous else None
            l1 = previous["low"] if previous else None
            c1 = previous["close"] if previous else None
            h2 = previous2["high"] if previous2 else None
            l2 = previous2["low"] if previous2 else None
            if context.dir == 1:
                context.advance(bar, op, high, low, close, h1, l1, c1, h2, l2, bar >= context.anchor, record["atr"])
            else:
                context.advance(
                    bar, -op, -low, -high, -close,
                    -l1 if l1 is not None else None,
                    -h1 if h1 is not None else None,
                    -c1 if c1 is not None else None,
                    -l2 if l2 is not None else None,
                    -h2 if h2 is not None else None,
                    bar >= context.anchor,
                    record["atr"],
                )

    @staticmethod
    def _build_setup(context: Ctx, close: float, atr_value: float, htf_ema: float | None) -> dict[str, Any]:
        unicorn = False
        if context.brk and context.fvg and context.br_top is not None and context.fvg_top is not None:
            unicorn = min(context.br_top, context.fvg_top) > max(context.br_bot, context.fvg_bot)
        required = (
            (REQ_OB and not context.ob_x)
            or (REQ_FVG and not context.fvg)
            or (REQ_IFVG and not context.ifvg)
            or (REQ_BRK and not context.brk)
            or (REQ_UNI and not unicorn)
        )
        entry = context.fvg_top if context.fvg else None
        stop = context.ext
        if stop is not None:
            stop -= STOP_BUFFER_ATR * (atr_value if math.isfinite(atr_value) else 0)
        score = 15 * sum((context.ob_x, context.fvg, context.ifvg, context.brk))
        score += 10 if unicorn else 0
        if USE_HTF_TREND and htf_ema is not None:
            if (context.dir == 1 and close > htf_ema) or (context.dir == -1 and close < htf_ema):
                score += 15
        stop_ok = SL_MODE != "Structure" or (stop is not None and entry is not None and entry > stop and context.dir * close > stop)
        return {"ok": not required and entry is not None and stop is not None and stop_ok, "entry": entry, "stop": stop, "score": score}

    @staticmethod
    def _plan_setup(context: Ctx, setup: dict[str, Any], candle: Candle, atr_value: float) -> dict[str, Any] | None:
        direction = context.dir
        close_t = direction * candle.close
        low_t = candle.low if direction == 1 else -candle.high
        market = ENTRY_MODE == "Market" or close_t <= setup["entry"]
        entry = close_t if market else setup["entry"]
        if SL_MODE == "Wick-Anchored":
            stop = min(low_t - atr_value * 0.25, entry - atr_value * 0.5)
        elif SL_MODE == "ATR":
            stop = entry - atr_value * SL_MULT
        else:
            stop = setup["stop"]
        risk = entry - stop
        risk_atr = risk / atr_value if atr_value else 0.0
        valid = (
            risk > 0 and close_t > stop and atr_value > 0
            and risk_atr >= MIN_RISK_ATR and risk_atr <= MAX_RISK_ATR
        )
        targets = [entry + risk * multiple for multiple in TP_MULTIPLIERS]
        rounded = [direction * round((direction * value) / MINTICK) * MINTICK for value in (entry, stop, *targets)]
        entry, stop, *targets = rounded
        if valid and not (stop < entry < targets[0] < targets[1] < targets[2]):
            valid = False
        if not valid:
            return None
        return {
            "side": "LONG" if direction == 1 else "SHORT",
            "entry_price": direction * entry,
            "stop_price": direction * stop,
            "take_profit_prices": [direction * target for target in targets],
            "risk_distance": abs(entry - stop),
            "market_entry": market,
            "score": setup["score"],
        }

    def process(self, candle: Candle) -> dict[str, Any] | None:
        if not candle.closed:
            raise ValueError("forming candles cannot be processed")
        previous_timestamp = self.state["last_processed_timestamp"]
        if previous_timestamp is not None and candle.timestamp <= previous_timestamp:
            return None
        if candle.low <= 0 or candle.high < candle.low:
            raise ValueError("invalid candle")

        bar = self.state["bar_index"] + 1
        timestamp = int(candle.timestamp)
        ist_date = datetime.fromtimestamp((timestamp + IST_OFFSET_MS) / 1000, tz=timezone.utc).date().isoformat()
        if self.state["ist_day"] != ist_date:
            self.state["ist_day"], self.state["setups_today"] = ist_date, 0
        true_range = max(
            candle.high - candle.low,
            abs(candle.high - self.state["previous_close"]) if self.state["previous_close"] is not None else 0.0,
            abs(candle.low - self.state["previous_close"]) if self.state["previous_close"] is not None else 0.0,
        )
        alpha_atr = 1.0 / ATR_LEN
        atr_value = true_range if self.state["atr"] is None else self.state["atr"] + alpha_atr * (true_range - self.state["atr"])
        self.state["atr"], self.state["previous_close"] = atr_value, candle.close
        record = {
            "bar": bar, "timestamp": timestamp, "open": candle.open, "high": candle.high,
            "low": candle.low, "close": candle.close, "atr": atr_value,
        }
        history = self.state["history"]
        history.append(record)
        if len(history) > PRE_BARS + 3:
            del history[0]

        bucket = timestamp // HTF_MS
        current_htf = self.state["current_htf"]
        new_htf = current_htf is None or bucket != current_htf["bucket"]
        if new_htf:
            if current_htf is not None and self.state["htf_first_done"]:
                completed = current_htf
                completed_htfs = self.state["completed_htfs"]
                if completed_htfs:
                    prior = completed_htfs[-1]
                    if completed["close"] > prior["high"]:
                        self.state["bias"] = 1
                    elif completed["close"] < prior["low"]:
                        self.state["bias"] = -1
                    elif completed["low"] < prior["low"] and completed["close"] > prior["low"]:
                        self.state["bias"] = 1
                    elif completed["high"] > prior["high"] and completed["close"] < prior["high"]:
                        self.state["bias"] = -1
                completed_htfs.append(completed)
                if len(completed_htfs) > 2:
                    del completed_htfs[:-2]
                self.state["htf_count"] += 1
                htf_alpha = 2.0 / (HTF_EMA_LEN + 1)
                previous_numerator = self.state["htf_ema_num"]
                previous_denominator = self.state["htf_ema_den"]
                numerator = completed["close"] + (1.0 - htf_alpha) * (previous_numerator or 0.0)
                denominator = 1.0 + (1.0 - htf_alpha) * previous_denominator
                self.state["htf_ema_num"], self.state["htf_ema_den"] = numerator, denominator
                self.state["htf_ema"] = numerator / denominator
                self.state["liquidity_high"].append({"price": completed["high"], "bar": completed["high_bar"], "index": self.state["htf_count"]})
                self.state["liquidity_low"].append({"price": completed["low"], "bar": completed["low_bar"], "index": self.state["htf_count"]})
            if current_htf is not None:
                self.state["htf_first_done"] = True
            current_htf = {
                "bucket": bucket, "open": candle.open, "high": candle.high, "low": candle.low,
                "close": candle.close, "bar": bar, "high_bar": bar, "low_bar": bar,
            }
            self.state["bull_sweep_done"] = self.state["bear_sweep_done"] = False
            self.state["current_htf"] = current_htf
        else:
            if candle.high > current_htf["high"]:
                current_htf["high"], current_htf["high_bar"] = candle.high, bar
            if candle.low < current_htf["low"]:
                current_htf["low"], current_htf["low_bar"] = candle.low, bar
            current_htf["close"] = candle.close

        bull_trigger = {"on": False, "level": None, "level_bar": None, "anchor": None}
        bear_trigger = {"on": False, "level": None, "level_bar": None, "anchor": None}
        completed_htfs = self.state["completed_htfs"]
        if not WAIT_CLOSE and completed_htfs:
            prior = completed_htfs[-1]
            if SWEEP_PREV and not self.state["bull_sweep_done"] and candle.low < prior["low"]:
                self._trigger(bull_trigger, prior["low"], prior["low_bar"], bar, 1)
                self.state["bull_sweep_done"] = True
            if SWEEP_PREV and not self.state["bear_sweep_done"] and candle.high > prior["high"]:
                self._trigger(bear_trigger, prior["high"], prior["high_bar"], bar, -1)
                self.state["bear_sweep_done"] = True

        def scan_liquidity(key: str, high: float, low: float, is_high: bool) -> tuple[float | None, int | None]:
            levels = self.state[key]
            swept, swept_bar = None, None
            remove = []
            for index in range(len(levels) - 1, -1, -1):
                level = levels[index]
                if self.state["htf_count"] - level["index"] >= LIQ_LOOKBACK:
                    remove.append(index)
                elif (high > level["price"] if is_high else low < level["price"]):
                    if swept is None or (level["price"] > swept if is_high else level["price"] < swept):
                        swept, swept_bar = level["price"], level["bar"]
                    remove.append(index)
            for index in remove:
                levels.pop(index)
            return swept, swept_bar

        swept_low, swept_low_bar = scan_liquidity("liquidity_low", candle.high, candle.low, False)
        swept_high, swept_high_bar = scan_liquidity("liquidity_high", candle.high, candle.low, True)
        if swept_low is not None and SWEEP_ANY:
            self._trigger(bull_trigger, swept_low, swept_low_bar, bar, 1)
        if swept_high is not None and SWEEP_ANY:
            self._trigger(bear_trigger, swept_high, swept_high_bar, bar, -1)

        contexts = [Ctx.restore(self.state["bull"], 1), Ctx.restore(self.state["bear"], -1)]
        started = [self._process_trigger(contexts[0], bull_trigger, bar), self._process_trigger(contexts[1], bear_trigger, bar)]
        for context, just_started in zip(contexts, started):
            if just_started:
                start_bar = max(0, context.anchor - PRE_BARS)
                replay = [item for item in history if start_bar <= item["bar"] <= bar]
                self._advance_context(context, replay)
            elif context.active:
                self._advance_context(context, [record])
        for context in contexts:
            if context.active and (bar - context.trig_bar > MAX_WAIT or bar - context.created_bar > MAX_CTX_AGE):
                context.active = False

        htf_ema = self.state["htf_ema"]
        plans = []
        for context in contexts:
            if not context.active or (BIAS_ONLY and self.state["bias"] != context.dir):
                plans.append(None)
                continue
            if USE_HTF_TREND and htf_ema is not None:
                if (context.dir == 1 and candle.close < htf_ema) or (context.dir == -1 and candle.close > htf_ema):
                    plans.append(None)
                    continue
            setup = self._build_setup(context, candle.close, atr_value, htf_ema)
            if not setup["ok"] or (USE_MIN_SCORE and setup["score"] < MIN_SCORE):
                plans.append(None)
                continue
            plan = self._plan_setup(context, setup, candle, atr_value)
            if plan is not None:
                context.active = False
                plan["accepted"] = True
            plans.append(plan)

        signal = plans[0] if plans[0] and plans[0]["accepted"] else plans[1] if plans[1] and plans[1]["accepted"] else None
        self.state["bull"], self.state["bear"] = contexts[0].snapshot(), contexts[1].snapshot()
        self.state["last_processed_timestamp"], self.state["bar_index"] = timestamp, bar
        self.state["history"] = history
        if signal is None:
            return None
        if plans[0] and plans[1]:
            if CONFLICT == "Follow HTF bias" and self.state["bias"] == 1:
                signal = plans[0]
            elif CONFLICT == "Follow HTF bias" and self.state["bias"] == -1:
                signal = plans[1]
            else:
                return {"kind": "SKIPPED", "reason": "conflicting long and short setups", "timestamp": timestamp}
        if USE_SAFE_FILTER:
            allowed, weekday_ist, hour_utc = self._safe_time(timestamp)
            if not allowed:
                return {
                    "kind": "SKIPPED", "reason": "safe time filter", "timestamp": timestamp,
                    "weekday_ist": weekday_ist, "hour_utc": hour_utc, "side": signal["side"],
                }
        if MAX_PER_DAY > 0 and self.state["setups_today"] >= MAX_PER_DAY:
            return {"kind": "SKIPPED", "reason": "daily setup limit", "timestamp": timestamp, "side": signal["side"]}
        if bar - self.state["last_exit_bar"] < COOLDOWN_BARS:
            return {"kind": "SKIPPED", "reason": "post-exit cooldown", "timestamp": timestamp, "side": signal["side"]}
        self.state["setups_today"] += 1
        return {"kind": "SIGNAL", "timestamp": timestamp, **signal}
