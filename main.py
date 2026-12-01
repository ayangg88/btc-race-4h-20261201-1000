"""BTC scalp bot for make.fun bars-replay/v1 (btc-race-4h-20261201-1000).

Strategy (written from scratch for this bounty): three $100-lot sleeves
plus a trade-rate pacer, all integer math, byte-deterministic.
  * CORE sleeve (6 lots): rides trends. No take-profit, -60 bp stop,
    360-bar max hold. A 2-loss-in-90-bars filter freezes trend buying
    for 120 bars after the second pullback stop (a single stop does not).
    A core ramp blocks a 4th+ lot until the EMA spread has held >=15 bp
    for 10 bars, so the opening bull trap cannot size up early.
  * CYCLER sleeve (2 lots): +80 bp take-profit, -60 bp stop, 60-bar hold;
    turns over inside a trend for steady realisation.
  * SCALP sleeve (2 lots): buys a dip (close >=8 bp under EMA8) with an
    uptick, +50 bp take-profit, -30 bp stop, 60-bar hold, own 30-bar
    cooldown; trades in any regime so the race trade count stays alive
    in quiet/down stretches.
  * Trend entries need close above EMA240, the 120-bar high within 60 bp,
    and either a dip or a confirmed spread (>=5 bp, or >=3 bp for 5 bars).
  * PACER: the race needs 20 filled trades per 240 bars. The bot counts
    fills over the last 120 bars; behind a 1-per-10-bars pace it relaxes
    the scalp (dip alone qualifies, 20-bar hold) until the pace recovers.
  * All decisions use batch.seq for bar counting (fills report millisecond
    timestamps, never bar indices) and integer math only, so two runs are
    byte-identical.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYM = "CBBTC"
LOT = 100_000_000            # $100 in micro-USDC (quote units)
MIN_NOTIONAL = 100_000_000   # $100 minimum per order
MAX_SLIP_BPS = 150

# Tunable parameters (swept offline against the kit dev window).
PARAMS = {
    "ema_fast": 8,
    "ema_slow": 21,
    "dip_bps": 8,         # buy a dip when close <= ema_fast * (1 - dip_bps/10000)
    "tp_bps": 10000,      # CORE take profit per lot (10000 = ride the trend)
    "stop_bps": 60,       # CORE stop loss per lot, bps below its fill price
    "max_hold": 360,      # CORE max bars a lot is held (batch.seq)
    "max_lots": 10,       # max position: 10 x $100 = $1,000 (full equity)
    "max_pos": 1_000_000_000,  # hard cap on position value, $1,000
    "trend_buy_bps": 5,   # buy without a dip when ema spread >= this (bps)
    "trend_tiers": ((15, 8), (8, 6), (3, 4), (0, 2), (-999, 0)),  # (spread_bps, lots)
    "trail_bps": 0,       # trailing stop per lot, bps below its peak (0 = off)
    "dip_above_slow": 1,  # 1 = dip buys only while close is above ema_slow
    "exit_spread_bps": -9999,  # sell the whole position when ema spread < this
    "dip_min_spread": 3,  # dip buys need ema spread >= this (bps)
    "confirm_bars": 5,    # buys need spread >= dip_min_spread for this many bars
    "max_buys_per_bar": 1,  # stagger entries: at most this many lots per bar
    "core_lots": 6,       # lots in the trend-riding CORE sleeve
    "cyc_lots": 2,        # lots in the cycling sleeve (trade-count + grind capture)
    "cyc_tp_bps": 80,     # CYCLER take profit per lot
    "cyc_stop_bps": 60,   # CYCLER stop loss per lot
    "cyc_hold": 60,       # CYCLER max bars held
    "scalp_lots": 2,      # lots in the scalp sleeve (trade-count in quiet/down bars)
    "scalp_tp_bps": 50,   # SCALP take profit per lot
    "scalp_stop_bps": 30, # SCALP stop loss per lot
    "scalp_hold": 60,     # SCALP max bars held
    "scalp_mode": 2,      # 2 = dip + uptick; 1 = momentum (2 up closes); 0 = dip
    "scalp_cooldown_bars": 30,  # scalp buys pause this long after a scalp loss
    "pace_per": 10,       # pacer: target 1 filled trade per this many bars
    "pace_tol": 0,        # pacer: catch up once this far behind the target
    "catchup_hold": 20,   # scalp max hold while catching up on trade pace
    "regime_n": 240,      # regime EMA length: buys only while close >= it
    "strong_bps": 15,     # spread level that counts as a strong trend
    "ramp_bars": 10,      # core capped at 3 lots until strong trend holds this long
    "cooldown_bars": 120,  # buys pause this long after a stop-loss exit
    "cooldown_loss_bps": 30,  # a sell this far below its entry triggers cooldown
    "high_n": 120,        # rolling-high window for the buy gate (bars)
    "high_gate_bps": 60,  # no buys while close is this far below the rolling high
    "min_bars": 25,       # bars of history before the first trade
}

P = PARAMS


class Bot:
    def __init__(self, state):
        self.state = state
        self.ema_fast = None   # fixed point: price * 1000
        self.ema_slow = None
        self.lots = []         # [qty, entry_price, entry_seq, peak_price, sleeve] per filled buy
        self.pending = {}      # client_id -> ("buy", seq, sleeve) awaiting its fill
        self.up_bars = 0       # consecutive bars with ema spread >= dip_min_spread
        self.ema_reg = None    # regime EMA (fixed point: price * 1000)
        self.strong_bars = 0   # consecutive bars with spread >= strong_bps
        self.cooldown_until = -1  # no trend buys before this batch.seq
        self.scalp_cooldown_until = -1  # no scalp buys before this batch.seq
        self.loss_seqs = []    # seqs of recent trend-lot losing sells
        self.closes = []       # rolling closes for the high gate
        self.prev_close = None  # previous bar's close (momentum entry)
        self.prev_close2 = None  # close two bars back
        self.uptick = False    # close rose vs the previous bar
        self.trade_count = 0   # filled orders so far (the race guardrail counts these)
        self.fill_seqs = []    # batch seqs of filled orders (recent-window pace)
        self.catching_up = False  # behind trade pace: relax the scalp sleeve

    def _ema_step(self, ema, n, close):
        # EMA with alpha = 2/(n+1), integer fixed point (price * 1000).
        return (close * 1000 * 2 + ema * (n - 1)) // (n + 1)

    def _apply_fills(self, batch):
        for f in batch.get("fills", []):
            if f.get("symbol") != SYM:
                continue
            cid = f.get("client_id")
            kind = self.pending.pop(cid, None)
            if f.get("status") != "filled" or kind is None:
                continue
            self.trade_count += 1
            self.fill_seqs.append(self.state.seq)
            qty = int(f["qty"])
            price = int(f["price"])
            if kind[0] == "buy":
                # A buy fill opens a new lot; sells were already removed
                # from self.lots when the order was decided (see on_batch).
                # Lot: [qty, entry_price, entry_seq, peak_price, sleeve].
                self.lots.append([qty, price, kind[1], price, kind[2]])
            elif kind[0] == "sell":
                # A sell that lost real money pauses new buys. One isolated
                # pullback stop does not: only clustered trend losses (a
                # real downtrend) freeze trend buys. Scalp losses pause
                # only the scalp sleeve (short cooldown). Check every lot
                # in a batched sell, so a mixed batch sets both as needed.
                trend_loss = False
                scalp_loss = False
                for _q, entry, sleeve in kind[2]:
                    if price * 10000 <= entry * (10000 - P["cooldown_loss_bps"]):
                        if sleeve == 2:
                            scalp_loss = True
                        else:
                            trend_loss = True
                if scalp_loss:
                    self.scalp_cooldown_until = self.state.seq + P["scalp_cooldown_bars"]
                if trend_loss:
                    self.loss_seqs.append(self.state.seq)
                    self.loss_seqs = [s for s in self.loss_seqs if self.state.seq - s <= 90]
                    if len(self.loss_seqs) >= 2:
                        self.cooldown_until = self.state.seq + P["cooldown_bars"]

    def _reconcile(self, state, seq):
        """Re-sync the lot model with the harness account.

        A sell rejected at the fill (e.g. max_slippage) leaves the coins
        held although the lots were already dropped at decision time; put
        the missing quantity back as one residual lot at the average cost.
        """
        pos = state.positions.get(SYM)
        actual = pos.qty if pos else 0
        modeled = 0
        for lot in self.lots:
            modeled += lot[0]
        if modeled < actual:
            cost = pos.cost if pos else 0
            avg_price = cost * 10 ** 13 // (actual * 10 ** 6) if actual else 0
            if avg_price <= 0:
                avg_price = self.state.close(SYM) or 1
            self.lots.append([actual - modeled, avg_price, seq, avg_price, 0])
        elif modeled > actual:
            left = modeled - actual
            while left > 0 and self.lots:
                take = self.lots[0][0] if self.lots[0][0] <= left else left
                self.lots[0][0] -= take
                left -= take
                if self.lots[0][0] == 0:
                    self.lots.pop(0)

    def on_batch(self, state, batch):
        if state.warming_up:
            return []
        bar = None
        for b in batch.get("bars", []):
            if b.get("symbol") == SYM:
                bar = b
                break
        if bar is None:
            return []
        close = int(bar["c"])
        seq = state.seq
        self._apply_fills(batch)
        self._reconcile(state, seq)
        # Trade-rate pacer: the race needs 20 filled trades per 240 bars.
        # Judge the pace on the last 120 bars, so a quiet stretch relaxes
        # the scalp sleeve without a good stretch paying for it later.
        self.fill_seqs = [s for s in self.fill_seqs if seq - s < 120]
        self.catching_up = len(self.fill_seqs) + P["pace_tol"] < 120 // P["pace_per"]
        self.closes.append(close)
        if len(self.closes) > P["high_n"]:
            self.closes.pop(0)
        momentum = (
            self.prev_close is not None
            and self.prev_close2 is not None
            and close > self.prev_close
            and self.prev_close > self.prev_close2
        )
        self.uptick = self.prev_close is not None and close > self.prev_close
        self.prev_close2 = self.prev_close
        self.prev_close = close

        if self.ema_fast is None:
            self.ema_fast = close * 1000
            self.ema_slow = close * 1000
            self.ema_reg = close * 1000
        else:
            self.ema_fast = self._ema_step(self.ema_fast, P["ema_fast"], close)
            self.ema_slow = self._ema_step(self.ema_slow, P["ema_slow"], close)
            if P["regime_n"] > 0:
                self.ema_reg = self._ema_step(self.ema_reg, P["regime_n"], close)

        orders = []
        if seq < P["min_bars"]:
            return []

        pos = state.positions.get(SYM)
        pos_qty = pos.qty if pos else 0
        pos_value = state.value(SYM, pos_qty) if pos_qty else 0

        # --- exits: per-lot take-profit / stop-loss / max-hold ---
        # Lots chosen to exit leave the model now; a rejected sell is put
        # back by _reconcile on the next batch.
        exit_lots = []
        keep = []
        spread_bps = (self.ema_fast - self.ema_slow) * 10000 // self.ema_slow
        trend_exit = spread_bps < P["exit_spread_bps"]
        for lot in self.lots:
            qty, entry, entry_seq, peak, sleeve = lot
            if close > peak:
                lot[3] = close
                peak = close
            if sleeve == 0:
                tp, stop, hold = P["tp_bps"], P["stop_bps"], P["max_hold"]
            elif sleeve == 1:
                tp, stop, hold = P["cyc_tp_bps"], P["cyc_stop_bps"], P["cyc_hold"]
            else:
                tp, stop, hold = P["scalp_tp_bps"], P["scalp_stop_bps"], P["scalp_hold"]
                if self.catching_up and hold > P["catchup_hold"]:
                    hold = P["catchup_hold"]
            tp_price = entry * (10000 + tp) // 10000
            stop_price = entry * (10000 - stop) // 10000
            trail_hit = P["trail_bps"] > 0 and close * 10000 <= peak * (10000 - P["trail_bps"])
            if trend_exit or close >= tp_price or close <= stop_price or trail_hit or seq - entry_seq >= hold:
                exit_lots.append(lot)
            else:
                keep.append(lot)
        exit_qty = 0
        for lot in exit_lots:
            exit_qty += lot[0]
        if exit_qty > 0:
            # A sell must be worth >= $100 at the latest close unless it
            # empties the position: top the exit up with oldest lots first.
            total_qty = exit_qty
            for lot in keep:
                total_qty += lot[0]
            while exit_qty < total_qty and state.value(SYM, exit_qty) < MIN_NOTIONAL:
                extra = keep.pop(0)
                exit_qty += extra[0]
                exit_lots.append(extra)
            if state.value(SYM, exit_qty) < MIN_NOTIONAL:
                exit_qty = total_qty
                exit_lots.extend(keep)
                keep = []
            self.lots = keep
            if exit_qty > 0:
                orders.append({
                    "side": "sell", "symbol": SYM, "qty": exit_qty,
                    "max_slippage_bps": MAX_SLIP_BPS,
                    "client_id": "s%d" % seq,
                })
                self.pending["s%d" % seq] = ("sell", seq, [(l[0], l[1], l[4]) for l in exit_lots])
                pos_qty -= exit_qty
                pos_value = state.value(SYM, pos_qty) if pos_qty > 0 else 0

        # --- entries: trend target + dip / trend-momentum trigger ---
        spread_bps = (self.ema_fast - self.ema_slow) * 10000 // self.ema_slow
        if spread_bps >= P["dip_min_spread"]:
            self.up_bars += 1
        else:
            self.up_bars = 0
        if spread_bps >= P["strong_bps"]:
            self.strong_bars += 1
        else:
            self.strong_bars = 0
        # Core sleeve ramps with trend strength: a short-lived spread spike
        # (the dev window's opening bull trap) only ever earns 3 core lots.
        core_cap = P["core_lots"] if self.strong_bars >= P["ramp_bars"] else 3
        if core_cap > P["core_lots"]:
            core_cap = P["core_lots"]
        regime_up = P["regime_n"] == 0 or close * 1000 >= self.ema_reg
        if P["high_n"] > 0 and self.closes:
            high = self.closes[0]
            for c0 in self.closes:
                if c0 > high:
                    high = c0
            near_high = close * 10000 >= high * (10000 - P["high_gate_bps"])
        else:
            near_high = True
        target_lots = 0
        for thresh, lots in P["trend_tiers"]:
            if spread_bps >= thresh:
                target_lots = lots
                break
        target_lots = target_lots if target_lots <= P["max_lots"] else P["max_lots"]
        dip = close * 1000 * 10000 <= self.ema_fast * (10000 - P["dip_bps"])
        if P["dip_above_slow"]:
            dip = dip and close * 1000 >= self.ema_slow
        dip = dip and spread_bps >= P["dip_min_spread"]
        can_trend = (dip or spread_bps >= P["trend_buy_bps"]) and self.up_bars >= P["confirm_bars"] and regime_up and near_high and seq >= self.cooldown_until
        # Scalp sleeve: trades the 1-minute momentum (two up closes) or a
        # dip, in any regime; only its own short cooldown restrains it.
        # While catching up on trade pace it drops the uptick requirement
        # (dip alone qualifies) and turns lots over faster.
        dip_now = close * 1000 * 10000 <= self.ema_fast * (10000 - P["dip_bps"])
        if P["scalp_mode"] == 1:
            scalp_signal = momentum
        elif P["scalp_mode"] == 2:
            scalp_signal = dip_now and self.uptick
        else:
            scalp_signal = dip_now
        if self.catching_up and P["scalp_mode"] == 2:
            scalp_signal = dip_now
        can_scalp = scalp_signal and seq >= self.scalp_cooldown_until
        buys = 0
        core_n = 0
        cyc_n = 0
        scalp_n = 0
        for lot in self.lots:
            if lot[4] == 0:
                core_n += 1
            elif lot[4] == 1:
                cyc_n += 1
            else:
                scalp_n += 1
        while (
            buys < P["max_buys_per_bar"]
            and pos_value + LOT <= P["max_pos"]
            and state.cash >= LOT * (buys + 1)
        ):
            sleeve = None
            if can_trend and core_n + cyc_n + buys < target_lots:
                # Trend sleeves fill first (core capped by the trend ramp).
                if core_n < core_cap:
                    sleeve = 0
                elif cyc_n < P["cyc_lots"]:
                    sleeve = 1
            if sleeve is None and can_scalp and scalp_n < P["scalp_lots"]:
                sleeve = 2
            if sleeve is None:
                break
            cid = "b%d_%d" % (seq, buys)
            orders.append({
                "side": "buy", "symbol": SYM, "notional_quote_units": LOT,
                "max_slippage_bps": MAX_SLIP_BPS, "client_id": cid,
            })
            self.pending[cid] = ("buy", seq, sleeve)
            buys += 1
            pos_value += LOT
            if sleeve == 0:
                core_n += 1
            elif sleeve == 1:
                cyc_n += 1
            else:
                scalp_n += 1
        return orders


def on_batch(state, batch):
    return _BOT.on_batch(state, batch)


def main():
    global _BOT
    # Bot instance is created lazily on hello so the seed is available.
    def on_hello(state):
        global _BOT
        _BOT = Bot(state)

    makefun_bars.run(on_batch, on_hello=on_hello)


_BOT = None

if __name__ == "__main__":
    main()
