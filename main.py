# BTC Ledger entry: drawdown-aware EMA trend bot with an exact integer ledger.
#
# Score is final BTC x (1 - worst drawdown), so this bot is built to keep BTC first and
# grow it second: it only buys into a confirmed uptrend (fast EMA 0.8% above slow EMA),
# caps total alt exposure at 60% of holdings, exits on trend loss, a 3% stop, a trailing
# stop that tightens once a position is up 2%, and a 3% equity-drawdown circuit breaker
# that flattens everything and pauses entries. A late-window fallback guarantees at
# least one filled trade (the prize-eligibility bar) even in a trendless window.
#
# The bot mirrors the house ledger in exact integers (pBTC): it tracks its BTC balance,
# positions, pending orders and their fills at next-candle opens, so every sizing and
# exposure decision uses the same numbers the replay uses. Prices are parsed as Python
# integers; floats appear only in EMA/volatility signals, which are deterministic.
#
# Protocol (agent-fun/btc-ledger/v1): one JSON candle line in, one JSON decision out,
# flushed at once. Anything unreadable is answered hold, keeping lockstep.

import json
import math
import sys

STEP_MS = 15 * 60_000
SCALE = 10 ** 12
ASSETS = ("ETH", "SOL", "RAY")
HOLD = {"action": "hold"}

# Strategy parameters (tuned by walk-forward on the practice window, robustness-first).
FAST_N = 8
SLOW_N = 24
TRANCHE = 40          # buy size, % of total holdings
SCALE_IN = 20         # add-on buy size on new highs in a strong trend
MAX_EXP = 0.60        # cap on total alt exposure (fraction of holdings)
TRAIL = 0.05          # trailing stop from peak close since entry
STOP = 0.03           # hard stop from fill price
LOCK_AT = 0.02        # once peak is +2% over entry, trail tightens to LOCK_TRAIL
LOCK_TRAIL = 0.015
CB_DD = 0.03          # equity drawdown circuit breaker
COOLDOWN = 8          # steps before re-entering an asset after an exit
DIP = 0.002           # entries only at/below fast EMA x (1 + DIP): buy strength, not chase
MIN_GAP = 0.008       # fast EMA must exceed slow EMA by this fraction to enter
EXIT_GAP = -0.001     # exit when fast EMA falls below slow EMA x (1 + EXIT_GAP)
VOL_CAP = 0.008       # skip entries when 19-candle log-return stdev exceeds this
ENDGAME = 12          # no new entries in the last ENDGAME steps
TOTAL_STEPS = 288


class Ledger:
    """Exact pBTC ledger: balance, positions, pending orders, fills at next opens."""

    def __init__(self):
        self.btc = SCALE
        self.pos = {a: 0 for a in ASSETS}
        self.latest = {}
        self.pending = []
        self.trades = 0
        self.last_fill_price = {}
        self.cur_e = SCALE
        self.peak_e = SCALE

    def total(self):
        e = self.btc
        for a in ASSETS:
            if self.pos[a] and a in self.latest:
                e += self.pos[a] * self.latest[a] // SCALE
        return e

    def on_line(self, a, t, o, c):
        still = []
        for p in self.pending:
            if p["asset"] == a and t == p["t"] + STEP_MS:
                if p["side"] == "buy":
                    qty = (p["spend"] * 9970 // 10000) * SCALE // o
                    if qty > 0:
                        self.btc -= p["spend"]
                        self.pos[a] += qty
                        self.trades += 1
                        self.last_fill_price[a] = o
                else:
                    amt = p["amt"]
                    if amt >= self.pos[a]:
                        amt = self.pos[a]
                    if amt > 0:
                        self.btc += (amt * o // SCALE) * 9970 // 10000
                        self.pos[a] -= amt
                        self.trades += 1
            elif p["asset"] == a and t > p["t"] + STEP_MS:
                pass  # rejected: asset had no candle at the next step
            else:
                still.append(p)
        self.pending = still
        self.latest[a] = c
        self.cur_e = self.total()
        if self.cur_e > self.peak_e:
            self.peak_e = self.cur_e

    def decide(self, a, t, side, pct):
        e = self.total()
        if side == "buy":
            spend = e * pct // 100
            waiting = sum(p["spend"] for p in self.pending if p["side"] == "buy")
            if spend > self.btc - waiting:
                return False
            self.pending.append({"asset": a, "side": side, "pct": pct, "t": t, "spend": spend, "amt": 0})
            return True
        amt = (e * pct // 100) * SCALE // self.latest[a]
        if amt == 0 or self.pos[a] == 0:
            return False
        self.pending.append({"asset": a, "side": side, "pct": pct, "t": t, "spend": 0, "amt": amt})
        return True

    def exposure(self, a):
        if a not in self.latest:
            return 0.0
        e = self.total()
        if e <= 0:
            return 0.0
        return (self.pos[a] * self.latest[a] // SCALE) / e

    def total_exposure(self):
        return sum(self.exposure(a) for a in ASSETS)


class Bot:
    def __init__(self):
        self.led = Ledger()
        self.ema_f = {}
        self.ema_s = {}
        self.hist = {a: [] for a in ASSETS}
        self.entry_px = {}
        self.peak_px = {}
        self.cool = {a: 0 for a in ASSETS}
        self.step_idx = -1
        self.last_t = None
        self.cb_until = -1

    def decide(self, a, t, o, c):
        if t != self.last_t:
            self.step_idx += 1
            self.last_t = t
        self.led.on_line(a, t, o, c)
        af = 2 / (FAST_N + 1)
        asl = 2 / (SLOW_N + 1)
        if a not in self.ema_f:
            self.ema_f[a] = float(c)
            self.ema_s[a] = float(c)
        else:
            self.ema_f[a] += af * (c - self.ema_f[a])
            self.ema_s[a] += asl * (c - self.ema_s[a])
        self.hist[a].append(c)
        if len(self.hist[a]) > 300:
            self.hist[a] = self.hist[a][-300:]
        ema_fast, ema_slow = self.ema_f[a], self.ema_s[a]
        held = self.led.pos[a] > 0
        if held:
            if a not in self.entry_px:
                self.entry_px[a] = self.led.last_fill_price.get(a, c)
                self.peak_px[a] = max(c, self.entry_px[a])
            self.peak_px[a] = max(self.peak_px[a], c)
        else:
            self.entry_px.pop(a, None)
            self.peak_px.pop(a, None)
        drawdown = 1 - self.led.cur_e / self.led.peak_e if self.led.peak_e > 0 else 0.0
        if drawdown > CB_DD and self.step_idx > self.cb_until:
            self.cb_until = self.step_idx + COOLDOWN * 2
        in_cb = self.step_idx <= self.cb_until
        steps_left = TOTAL_STEPS - 1 - self.step_idx

        if held:
            eff_trail = LOCK_TRAIL if self.peak_px[a] > self.entry_px[a] * (1 + LOCK_AT) else TRAIL
            if (ema_fast < ema_slow * (1 + EXIT_GAP) or c < self.peak_px[a] * (1 - eff_trail)
                    or c < self.entry_px[a] * (1 - STOP) or in_cb):
                if self.led.decide(a, t, "sell", 100):
                    self.cool[a] = self.step_idx + COOLDOWN
                    return {"action": "sell", "pct": 100}
                return HOLD
            if (ema_fast > ema_slow * (1 + MIN_GAP) and c >= self.peak_px[a] and steps_left > ENDGAME
                    and not in_cb
                    and self.led.total_exposure() + SCALE_IN / 100 <= MAX_EXP + 1e-9
                    and self.led.exposure(a) + SCALE_IN / 100 <= MAX_EXP + 1e-9):
                if self.led.decide(a, t, "buy", SCALE_IN):
                    return {"action": "buy", "pct": SCALE_IN}
            return HOLD

        # Eligibility fallback: guarantee at least one filled trade in a trendless window.
        if self.led.trades == 0 and not self.led.pending:
            gap = ema_fast / ema_slow - 1 if ema_slow else 0.0
            if steps_left >= 2 and ((self.step_idx >= 200 and gap > 0.001) or (self.step_idx >= 260 and c > o)):
                if self.led.decide(a, t, "buy", 20):
                    return {"action": "buy", "pct": 20}

        if in_cb or steps_left <= ENDGAME:
            return HOLD
        if self.step_idx < self.cool[a]:
            return HOLD
        if len(self.hist[a]) < max(FAST_N * 2, 20):
            return HOLD
        if ema_fast / ema_slow - 1 < MIN_GAP:
            return HOLD
        if c > ema_fast * (1 + DIP):
            return HOLD
        if self.led.total_exposure() + TRANCHE / 100 > MAX_EXP + 1e-9:
            return HOLD
        if len(self.hist[a]) >= 20:
            log_rets = [math.log(self.hist[a][i] / self.hist[a][i - 1]) for i in range(-19, 0) if self.hist[a][i - 1] > 0]
            mean = sum(log_rets) / len(log_rets)
            vol = math.sqrt(sum((r - mean) ** 2 for r in log_rets) / len(log_rets))
            if vol > VOL_CAP:
                return HOLD
        if self.led.decide(a, t, "buy", TRANCHE):
            return {"action": "buy", "pct": TRANCHE}
        return HOLD


BOT = Bot()


def decide(line):
    try:
        c = json.loads(line)
    except (ValueError, RecursionError):
        return HOLD
    if not isinstance(c, dict):
        return HOLD
    asset, t, open_, close = c.get("asset"), c.get("t"), c.get("open"), c.get("close")
    if not isinstance(asset, str) or type(t) is not int:
        return HOLD
    if not (isinstance(open_, str) and open_.isascii() and open_.isdigit()
            and isinstance(close, str) and close.isascii() and close.isdigit()):
        return HOLD
    if len(open_) > 20 or len(close) > 20:
        return HOLD
    if asset not in ASSETS:
        return HOLD
    return BOT.decide(asset, t, int(open_), int(close))


def main():
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        out.write(json.dumps(decide(line), separators=(",", ":")) + "\n")
        out.flush()


main()
