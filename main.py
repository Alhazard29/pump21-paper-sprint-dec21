"""Deterministic pump.fun paper-trading bot for make.fun's pumpfun-replay/v2.

Paper money only: this program speaks the agent-fun/replay/v2 protocol on
stdin/stdout through the vendored SDK shim (vendor/makefun_bot.py). It makes
no network calls, holds no keys, and signs nothing. Every decision is a pure
function of the replay events seen so far and the current slot: no wall
clock, no randomness, no file reads. Two runs over the same window therefore
produce byte-identical order logs.

Strategy (risk-managed momentum / mean-reversion hybrid)
---------------------------------------------------------
Capital is 10 paper SOL, at most 5 positions may be open at once, and one
order may spend at most 1% of a curve's real quote reserve, so position
building is deliberately staged:

* Momentum leg (main): very young coins (a few to ~180 slots old) that
  already show broad, organic demand -- several distinct non-creator
  buyers, no single buyer dominating, a modest creator buy, the creator
  not selling, sell volume small next to buy volume, and price already up
  moderately from creation but not vertical. The first buy is small; the
  position is pyramided only while price keeps confirming, up to a hard
  per-coin cost cap.
* Mean-reversion leg (small): older, deeper curves that have pulled back
  22-50% from their peak and started recovering, with many distinct
  buyers and no creator dump. Smaller target size, tighter stop.
* Exits, checked every batch for every held coin: hard stop-loss,
  creator-sell exit, partial take-profit, a trailing stop once a position
  is well in profit, a quiet-market exit when trading dries up, and time
  stops so capital recycles and round trips actually close.
* Portfolio guards: a per-coin cost cap, a cash floor, a cap on total
  orders, stake halving after a 15% equity drawdown, and no new entries
  after a 25% drawdown (except tiny guardrail-completion trades). Entry
  filters loosen adaptively if too few round trips have closed, because
  the harness guardrail asks for round trips on at least 20 coins.

Revision note: synthetic stress testing (see README) showed the first
version's -13% stop with an 18% trailing stop whipsawed out of runners
while still riding fades too long. The shipped parameters therefore cut
losers faster (-9%), give winners more room (26% trailing drawdown, half
off at +30%), require one more distinct buyer and a lower sell ratio to
enter, pyramid only above +20% with calm sell flow, and exit early when
cumulative sell flow dominates.

Fees matter: the replay charges roughly 1.25% per side plus a fixed
transaction fee, so the bot trades selectively, sizes in stages, and does
not churn tiny positions.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- sizing / portfolio caps -------------------------------------------------
TARGET_COST_LAMPORTS = 450_000_000        # 0.45 SOL max cost per momentum coin
MR_TARGET_COST_LAMPORTS = 300_000_000     # 0.30 SOL max cost per reversion coin
FIRST_BUY_LAMPORTS = 180_000_000          # first staged buy, before pyramiding
MIN_BUY_LAMPORTS = 12_000_000             # above the 0.01 SOL round-trip floor
CASH_FLOOR_LAMPORTS = 800_000_000         # keep 0.8 SOL uncommitted
MAX_TOTAL_ORDERS = 700
MAX_ADDS_PER_COIN = 3
ADD_SPACING_SLOTS = 30

# --- momentum entry filter ---------------------------------------------------
MOM_MIN_AGE_SLOTS = 2
MOM_MAX_AGE_SLOTS = 180
MOM_MIN_BUYERS = 5
MOM_MIN_TRADES = 6
MOM_MIN_BUY_VOLUME = 800_000_000          # 0.8 SOL of buys seen
MOM_MIN_PRICE_RISE = 1.08                 # vs creation price
MOM_MAX_PRICE_RISE = 5.0
MOM_MAX_CREATOR_SHARE = 0.45
MOM_MAX_SINGLE_SHARE = 0.50
MOM_MAX_SELL_RATIO = 0.30
CREATOR_MIN_BUY = 20_000_000              # 0.02 SOL
CREATOR_MAX_BUY = 2_500_000_000           # 2.5 SOL

# --- mean-reversion entry filter ---------------------------------------------
MR_MIN_AGE_SLOTS = 500
MR_MAX_AGE_SLOTS = 30_000
MR_MIN_REAL_RESERVE = 20 * SOL
MR_MIN_BUYERS = 15
MR_MIN_DRAWDOWN = 0.22                    # from peak price
MR_MAX_DRAWDOWN = 0.50
MR_MIN_RECOVERY = 1.06                    # price vs trough since the peak
MR_MAX_SELL_RATIO = 0.45

# --- exits -------------------------------------------------------------------
STOP_LOSS = -0.09
MR_STOP_LOSS = -0.08
TAKE_PROFIT_PARTIAL = 0.30                # sell half once, at +30%
TRAIL_ARM = 0.25                          # trailing stop arms at +25% peak
TRAIL_DRAWDOWN = 0.26                     # exit 26% below the peak mark
QUIET_SLOTS = 400                         # no trades for this long -> exit if flat
TIME_STOP_SLOTS = 3_000                   # exit if not up 8% by then
HARD_TIME_STOP_SLOTS = 12_000

BUY_SLIPPAGE_BPS = 2_500
SELL_SLIPPAGE_BPS = 3_000


def price_of(curve):
    """Mark price in lamports per token base unit, or None if unknown."""
    if curve is None or curve.virtual_token_reserves <= 0:
        return None
    if curve.virtual_quote_reserves <= 0:
        return None
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def exit_action(pnl_ratio, peak_pnl_ratio, held_slots, quiet_slots,
                creator_sold, took_partial, leg, sell_ratio=0.0):
    """Pure exit decision: returns 'sell_all', 'sell_half' or None.

    pnl_ratio is mark value / cost - 1 for the whole position. This helper
    is shared by the live bot and the synthetic stress test, so the tested
    logic is the shipped logic.
    """
    if creator_sold:
        return "sell_all"
    # Distribution pressure: once sellers dominate cumulative flow and the
    # position is not comfortably in profit, do not wait for the stop.
    if sell_ratio >= 0.60 and pnl_ratio < 0.10:
        return "sell_all"
    stop = MR_STOP_LOSS if leg == "reversion" else STOP_LOSS
    if pnl_ratio <= stop:
        return "sell_all"
    if peak_pnl_ratio >= TRAIL_ARM and pnl_ratio <= (1.0 + peak_pnl_ratio) * (1.0 - TRAIL_DRAWDOWN) - 1.0:
        return "sell_all"
    if held_slots >= HARD_TIME_STOP_SLOTS:
        return "sell_all"
    if held_slots >= TIME_STOP_SLOTS and pnl_ratio < 0.08:
        return "sell_all"
    if quiet_slots >= QUIET_SLOTS and pnl_ratio < 0.15:
        return "sell_all"
    if not took_partial and pnl_ratio >= TAKE_PROFIT_PARTIAL:
        return "sell_half"
    return None


def momentum_score(buyers, buy_volume_lamports, price_rise, sell_ratio):
    """Deterministic ranking score for same-batch momentum candidates."""
    return (math.log1p(buy_volume_lamports / SOL) * 2.0
            + min(buyers, 20) * 0.15
            + min(price_rise, 3.0) * 0.4
            - sell_ratio * 1.5)


class CoinStats:
    """Everything the bot remembers about one mint, from events only."""

    __slots__ = (
        "mint", "created_slot", "creator", "create_price", "peak_price",
        "trough_after_peak", "buyers", "buyer_volume", "buy_volume",
        "sell_volume", "creator_buy", "creator_sold", "trades",
        "last_trade_slot", "leg", "entry_slot", "adds", "last_add_slot",
        "peak_pnl", "took_partial", "bought_lamports",
    )

    def __init__(self, mint):
        self.mint = mint
        self.created_slot = None
        self.creator = None
        self.create_price = None
        self.peak_price = None
        self.trough_after_peak = None
        self.buyers = set()
        self.buyer_volume = {}
        self.buy_volume = 0
        self.sell_volume = 0
        self.creator_buy = 0
        self.creator_sold = False
        self.trades = 0
        self.last_trade_slot = None
        self.leg = None
        self.entry_slot = None
        self.adds = 0
        self.last_add_slot = -10 ** 9
        self.peak_pnl = 0.0
        self.took_partial = False
        self.bought_lamports = 0


class Bot:
    def __init__(self):
        self.coins = {}
        self.first_slot = None
        self.orders_sent = 0
        self.closed_round_trips = set()
        self.ever_bought = set()
        self.peak_equity = None

    # -- event bookkeeping ----------------------------------------------------
    def _coin(self, mint):
        coin = self.coins.get(mint)
        if coin is None:
            coin = CoinStats(mint)
            self.coins[mint] = coin
        return coin

    def observe(self, batch):
        touched = []
        for event in batch["events"]:
            mint = event["mint"]
            coin = self._coin(mint)
            touched.append(mint)
            kind = event["event"]
            if kind == "CreateEvent":
                coin.created_slot = event["slot"]
                coin.creator = event.get("creator") or event.get("user")
                vt = int(event["virtual_token_reserves"])
                vq = int(event["virtual_quote_reserves"])
                if vt > 0 and vq > 0:
                    coin.create_price = vq / vt
                    coin.peak_price = coin.create_price
                    coin.trough_after_peak = coin.create_price
            elif kind == "TradeEvent":
                amount = int(event.get("quote_amount") or event.get("sol_amount") or 0)
                user = event.get("user")
                coin.trades += 1
                coin.last_trade_slot = event["slot"]
                if event.get("is_buy"):
                    coin.buy_volume += amount
                    if user:
                        coin.buyers.add(user)
                        coin.buyer_volume[user] = coin.buyer_volume.get(user, 0) + amount
                    if coin.creator is not None and user == coin.creator:
                        coin.creator_buy += amount
                else:
                    coin.sell_volume += amount
                    if coin.creator is not None and user == coin.creator:
                        coin.creator_sold = True
                vt = int(event["virtual_token_reserves"])
                vq = int(event["virtual_quote_reserves"])
                if vt > 0 and vq > 0:
                    price = vq / vt
                    if coin.create_price is None:
                        coin.create_price = price
                    if coin.peak_price is None or price > coin.peak_price:
                        coin.peak_price = price
                        coin.trough_after_peak = price
                    elif coin.trough_after_peak is None or price < coin.trough_after_peak:
                        coin.trough_after_peak = price
        return touched

    def prune(self, slot, held):
        """Drop stale, unheld coins so memory stays bounded over 6 hours."""
        if len(self.coins) < 4000:
            return
        stale = [mint for mint, coin in self.coins.items()
                 if mint not in held
                 and coin.last_trade_slot is not None
                 and slot - coin.last_trade_slot > 40_000]
        for mint in stale:
            del self.coins[mint]

    # -- portfolio helpers ------------------------------------------------------
    def equity(self, state):
        total = state.cash
        for mint, holding in state.positions.items():
            price = price_of(state.curves.get(mint))
            if price is not None:
                total += int(holding.token_amount * price)
        return total

    def pending_mints(self, state):
        return {p.order["mint"] for p in state.pending.values()}

    def loosen_level(self, slot):
        """0 = strict filters; higher when round trips lag the clock.

        The final window is 6 hours (tens of thousands of slots) and the
        guardrail wants round trips on 20+ coins, so a bot that is too
        picky early must widen its net rather than finish unqualified.
        """
        if self.first_slot is None:
            return 0
        elapsed = slot - self.first_slot
        done = len(self.closed_round_trips)
        if elapsed > 25_000 and done < 12:
            return 2
        if elapsed > 12_000 and done < 6:
            return 1
        return 0

    # -- entry filters ----------------------------------------------------------
    def momentum_candidate(self, state, coin, slot, loosen):
        if coin.created_slot is None or coin.creator_sold:
            return None
        age = slot - coin.created_slot
        max_age = MOM_MAX_AGE_SLOTS * (1 + loosen)
        if age < MOM_MIN_AGE_SLOTS or age > max_age:
            return None
        curve = state.curves.get(coin.mint)
        price = price_of(curve)
        if price is None or not coin.create_price:
            return None
        rise = price / coin.create_price
        if rise < MOM_MIN_PRICE_RISE or rise > MOM_MAX_PRICE_RISE:
            return None
        buyers = len([b for b in coin.buyers if b != coin.creator])
        if buyers < max(3, MOM_MIN_BUYERS - loosen):
            return None
        if coin.trades < MOM_MIN_TRADES:
            return None
        if coin.buy_volume < MOM_MIN_BUY_VOLUME // (1 + loosen):
            return None
        if coin.creator_buy < CREATOR_MIN_BUY or coin.creator_buy > CREATOR_MAX_BUY:
            return None
        if coin.buy_volume > 0 and coin.creator_buy / coin.buy_volume > MOM_MAX_CREATOR_SHARE:
            return None
        non_creator = [v for u, v in coin.buyer_volume.items() if u != coin.creator]
        if non_creator and coin.buy_volume > 0:
            if max(non_creator) / coin.buy_volume > MOM_MAX_SINGLE_SHARE:
                return None
        sell_ratio = coin.sell_volume / coin.buy_volume if coin.buy_volume else 1.0
        if sell_ratio > MOM_MAX_SELL_RATIO:
            return None
        return momentum_score(buyers, coin.buy_volume, rise, sell_ratio)

    def reversion_candidate(self, state, coin, slot):
        if coin.created_slot is None or coin.creator_sold:
            return None
        age = slot - coin.created_slot
        if age < MR_MIN_AGE_SLOTS or age > MR_MAX_AGE_SLOTS:
            return None
        curve = state.curves.get(coin.mint)
        price = price_of(curve)
        if price is None or not coin.peak_price or not coin.trough_after_peak:
            return None
        if curve.real_quote_reserves < MR_MIN_REAL_RESERVE:
            return None
        if len(coin.buyers) < MR_MIN_BUYERS:
            return None
        drawdown = 1.0 - price / coin.peak_price
        if drawdown < MR_MIN_DRAWDOWN or drawdown > MR_MAX_DRAWDOWN:
            return None
        if price / coin.trough_after_peak < MR_MIN_RECOVERY:
            return None
        if coin.buy_volume <= 0 or coin.sell_volume / coin.buy_volume > MR_MAX_SELL_RATIO:
            return None
        if coin.last_trade_slot is None or slot - coin.last_trade_slot > 120:
            return None
        return drawdown  # deeper (within bounds) ranks first

    # -- main batch handler -----------------------------------------------------
    def on_batch(self, state, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        touched = self.observe(batch)

        # Round-trip bookkeeping from fills: a sell fill on a coin we bought
        # at least the guardrail minimum closes a round trip.
        for fill in batch["fills"]:
            if fill.get("side") == "sell" and fill.get("status") == "filled":
                coin = self.coins.get(fill["mint"])
                if coin is not None and coin.bought_lamports >= 10_000_000:
                    self.closed_round_trips.add(fill["mint"])

        caps = state.hello["caps"]
        max_orders = caps["max_orders_per_batch"]
        tx_fee = state.tx_fee_lamports()
        free_cash = state.free_cash_lamports()
        pending = self.pending_mints(state)
        orders = []

        equity = self.equity(state)
        if self.peak_equity is None or equity > self.peak_equity:
            self.peak_equity = equity
        equity_drawdown = 1.0 - equity / self.peak_equity if self.peak_equity else 0.0
        stake_scale = 0.5 if equity_drawdown >= 0.15 else 1.0
        entries_blocked = equity_drawdown >= 0.25 and len(self.closed_round_trips) >= 20

        # 1) Exits first: freeing a slot and cash matters more than entries.
        for mint in sorted(state.positions):
            if len(orders) >= max_orders or self.orders_sent >= MAX_TOTAL_ORDERS:
                break
            if mint in pending:
                continue
            holding = state.positions[mint]
            curve = state.curves.get(mint)
            price = price_of(curve)
            if price is None or curve.complete or holding.cost_lamports <= 0:
                continue
            coin = self._coin(mint)
            mark_value = holding.token_amount * price
            pnl = mark_value / holding.cost_lamports - 1.0
            if pnl > coin.peak_pnl:
                coin.peak_pnl = pnl
            held_slots = slot - coin.entry_slot if coin.entry_slot is not None else 0
            quiet = slot - coin.last_trade_slot if coin.last_trade_slot is not None else 0
            sell_ratio = (coin.sell_volume / coin.buy_volume
                          if coin.buy_volume else 0.0)
            action = exit_action(pnl, coin.peak_pnl, held_slots, quiet,
                                 coin.creator_sold, coin.took_partial,
                                 coin.leg or "momentum", sell_ratio)
            if action is None:
                continue
            if action == "sell_half":
                amount = holding.token_amount // 2
                coin.took_partial = True
            else:
                amount = holding.token_amount
            if amount <= 0:
                continue
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": int(amount),
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            self.orders_sent += 1
            free_cash -= tx_fee

        # 2) Pyramiding winners that are confirming.
        for mint in sorted(state.positions):
            if len(orders) >= max_orders or self.orders_sent >= MAX_TOTAL_ORDERS:
                break
            if mint in pending or any(o["mint"] == mint for o in orders):
                continue
            coin = self.coins.get(mint)
            if coin is None or coin.leg != "momentum" or coin.creator_sold:
                continue
            if coin.adds >= MAX_ADDS_PER_COIN or slot - coin.last_add_slot < ADD_SPACING_SLOTS:
                continue
            holding = state.positions[mint]
            price = price_of(state.curves.get(mint))
            if price is None or holding.cost_lamports <= 0:
                continue
            pnl = holding.token_amount * price / holding.cost_lamports - 1.0
            if pnl < 0.20:
                continue
            if coin.buy_volume and coin.sell_volume / coin.buy_volume > 0.40:
                continue
            target = int(TARGET_COST_LAMPORTS * stake_scale)
            room = target - holding.cost_lamports
            cap = state.max_buy_lamports(mint)
            amount = min(cap, room, FIRST_BUY_LAMPORTS)
            if amount < MIN_BUY_LAMPORTS:
                continue
            if free_cash - amount - tx_fee < CASH_FLOOR_LAMPORTS:
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": int(amount),
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            self.orders_sent += 1
            coin.adds += 1
            coin.last_add_slot = slot
            coin.bought_lamports += int(amount)
            free_cash -= amount + tx_fee

        # 3) New entries from coins touched by this batch, best score first.
        if not entries_blocked and self.orders_sent < MAX_TOTAL_ORDERS:
            loosen = self.loosen_level(slot)
            slots_free = caps["max_open_positions"] - state.committed_position_count()
            # Positions we just decided to sell still occupy their slot until
            # the fill lands, so they do not free capacity this batch.
            candidates = []
            seen = set()
            for mint in touched:
                if mint in seen or mint in state.positions or mint in pending:
                    continue
                seen.add(mint)
                coin = self.coins.get(mint)
                if coin is None:
                    continue
                score = self.momentum_candidate(state, coin, slot, loosen)
                leg = "momentum"
                if score is None:
                    score = self.reversion_candidate(state, coin, slot)
                    leg = "reversion"
                    if score is not None:
                        score = score - 10.0  # momentum ranks ahead
                if score is not None:
                    candidates.append((score, mint, leg))
            candidates.sort(key=lambda item: (-item[0], item[1]))
            for _score, mint, leg in candidates:
                if slots_free <= 0 or len(orders) >= max_orders:
                    break
                if self.orders_sent >= MAX_TOTAL_ORDERS:
                    break
                cap = state.max_buy_lamports(mint)
                first = FIRST_BUY_LAMPORTS if leg == "momentum" else MR_TARGET_COST_LAMPORTS // 2
                amount = min(cap, int(first * stake_scale))
                if amount < MIN_BUY_LAMPORTS:
                    continue
                if free_cash - amount - tx_fee < CASH_FLOOR_LAMPORTS:
                    continue
                coin = self.coins[mint]
                coin.leg = leg
                coin.entry_slot = slot
                coin.adds = 0
                coin.last_add_slot = slot
                coin.peak_pnl = 0.0
                coin.took_partial = False
                coin.bought_lamports += int(amount)
                self.ever_bought.add(mint)
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": int(amount),
                               "max_slippage_bps": BUY_SLIPPAGE_BPS})
                self.orders_sent += 1
                free_cash -= amount + tx_fee
                slots_free -= 1

        self.prune(slot, set(state.positions))
        return orders


def main():
    bot = Bot()
    makefun_bot.run(bot.on_batch)


if __name__ == "__main__":
    main()
