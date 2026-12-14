"""Sharpest 6h paper trader for the agent-fun/replay/v2 protocol.

Strategy in one paragraph: this bot only buys pump.fun coins that are
already moving. A coin must show real SOL reserves in the curve, a
broad set of recent buyers, buy-dominated recent flow and a clear
price rise over roughly the last 300 slots, without having already
dumped far from its peak or gone fully vertical. The revision tightens
every gate a notch -- more real reserves, broader and more buy-heavy
flow, a higher momentum floor with a lower ceiling, and a smaller
tolerated pullback -- because a marginal signal rarely survives the
round-trip fees. That momentum filter
is the whole edge hypothesis: most new coins bleed out, so the bot
pays the round-trip fees only where other buyers are demonstrably
arriving. Exits are deliberately impatient -- a tight stop, a fixed
take-profit, a trailing stop once a trade is well in profit, and a
time stop that recycles the five position slots -- because in this
market a slow position is usually a dying one. Position size is
capped by the harness order cap, by a per-trade stake limit and by a
total exposure limit, and it shrinks if equity falls. Late in the
window the entry filters loosen in steps if too few distinct coins
have been traded, so the minimum-coins guardrail is met with small
trades rather than missed.

The bot is deterministic (no clock, no randomness, sorted candidate
order), uses only the Python standard library, opens no network
connections, and speaks the replay protocol directly: it reads the
hello message, then for every batch message it updates its view of
each curve and replies with one orders message echoing the batch
seq, and it stops on done. Prices are virtual_quote_reserves /
virtual_token_reserves from trade events and marks; slot numbers are
the only clock.
"""

import json
import math
import sys
from collections import deque

LAMPORTS = 1_000_000_000

# --- entry filters (normal mode) -------------------------------------------
MIN_REAL_SOL = 8.0            # liquidity floor: curve must hold real SOL
MAX_REAL_SOL = 75.0           # beyond this the easy multiple is usually gone
MIN_AGE_SLOTS = 400           # let the first chaotic trades settle
MAX_AGE_SLOTS = 7_500         # roughly the first hour of a coin's life
MIN_TRADES = 30               # enough history to judge flow
RECENT_WINDOW = 20            # trades used for buy-ratio / breadth
MIN_BUY_RATIO = 0.68          # recent flow must be buy dominated
MIN_UNIQUE_BUYERS = 12        # breadth: not one wallet painting the tape
MIN_RECENT_BUY_SOL = 1.5      # recent buy volume floor, in SOL
MOMENTUM_SLOTS = 300          # lookback for the momentum measurement
MIN_MOMENTUM = 0.18           # price must be up at least this over lookback
MAX_MOMENTUM = 1.40           # ...but not already vertical (avoid chasing)
MAX_PULLBACK = 0.12           # price must still be near its peak

# --- sizing and risk caps ----------------------------------------------------
BASE_STAKE_LAMPORTS = 65_000_000        # 0.065 SOL
STRONG_STAKE_LAMPORTS = 100_000_000     # 0.10 SOL on the strongest signals
MIN_STAKE_LAMPORTS = 35_000_000         # below this, fees eat the trade
MAX_EXPOSURE_LAMPORTS = 700_000_000     # 0.70 SOL total across open positions
ORDER_CAP_FRACTION = 0.95               # stay safely under the harness size cap
BUY_SLIPPAGE_BPS = 3_000
SELL_SLIPPAGE_BPS = 5_000              # exits keep room: getting out matters

# --- exits -------------------------------------------------------------------
STOP_LOSS = -0.06             # cut losers fast; median coin keeps falling
TAKE_PROFIT = 0.32            # bank a strong move before it round-trips
TRAIL_ARM = 0.22              # trailing stop arms after this gain
TRAIL_DROP = 0.12             # ...and fires on this fall from the peak
SOFT_HOLD_SLOTS = 1_500       # ~10 min: leave if not clearly working
SOFT_HOLD_MIN_RETURN = 0.12
HARD_HOLD_SLOTS = 3_600       # ~24 min: always recycle the slot
DECAY_HOLD_SLOTS = 450        # early exit if flow dies while underwater
RESERVE_COLLAPSE = 0.50       # real reserves under this share of entry level

# --- guardrail insurance -----------------------------------------------------
# The final window is 6 hours (about 54k slots). If distinct traded
# coins lag the 20-coin guardrail, loosen filters in steps and trade
# smaller. On a longer dev window this only fires while the count is
# still short, so it does not distort normal trading.
LOOSEN_STEPS = (
    # (elapsed_slots, distinct_below, min_real, min_trades, min_buy_ratio,
    #  min_momentum, min_stake_lamports)
    (27_000, 14, 4.0, 14, 0.58, 0.08, 30_000_000),
    (40_500, 20, 2.5, 10, 0.52, 0.02, 25_000_000),
    (48_600, 20, 1.2, 5, 0.40, -0.10, 15_000_000),
)


def as_int(value, default=0):
    """Coerce a protocol field to int, tolerating strings and junk.

    The harness sends lamport amounts as decimal strings, but a
    malformed, missing, boolean or non-finite value must degrade to
    ``default`` instead of raising and costing a whole batch reply.
    """
    if isinstance(value, bool) or value is None:
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(number):
        return default
    return int(number)


def as_list(value):
    """Return ``value`` if it is a list, else an empty list."""
    return value if isinstance(value, list) else []


def as_dict(value):
    """Return ``value`` if it is a dict, else an empty dict."""
    return value if isinstance(value, dict) else {}


class Coin:
    """Everything remembered about one mint."""

    __slots__ = (
        "mint", "created_slot", "price", "peak_price", "real_sol",
        "trades", "complete", "recent",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.created_slot = slot
        self.price = 0.0
        self.peak_price = 0.0
        self.real_sol = 0.0
        self.trades = 0
        self.complete = False
        # (slot, price, is_buy, user, quote_sol) for recent trades
        self.recent = deque(maxlen=160)

    def observe_price(self, price, real_sol):
        """Record a price/reserve observation, ignoring junk values.

        Non-finite or non-positive prices never overwrite the last
        good price, so a single corrupt mark cannot poison momentum,
        pullback or exit maths for the rest of the window.
        """
        if isinstance(price, (int, float)) and math.isfinite(price) and price > 0:
            self.price = float(price)
            if price > self.peak_price:
                self.peak_price = float(price)
        if isinstance(real_sol, (int, float)) and math.isfinite(real_sol) \
                and real_sol >= 0:
            self.real_sol = float(real_sol)


class Trader:
    """Stateful replay-protocol trader: one instance per hello.

    Caps and fees from the hello are clamped to sane ranges so a
    surprising harness value (zero positions, a negative fee, an
    order cap above 100% of reserves) can only make the bot more
    conservative, never reckless or crash-prone.
    """

    def __init__(self, hello):
        hello = as_dict(hello)
        caps = as_dict(hello.get("caps"))
        self.max_positions = max(0, as_int(caps.get("max_open_positions"), 5))
        self.max_orders = max(0, as_int(caps.get("max_orders_per_batch"), 16))
        self.order_bps = min(10_000, max(
            0, as_int(caps.get("max_order_bps_of_real_reserve"), 100)))
        fees = as_dict(hello.get("fees"))
        self.tx_fee = max(0, as_int(fees.get("base_fee_lamports"), 5_000)) \
            + max(0, as_int(fees.get("priority_fee_lamports"), 100_000))
        self.capital = max(0, as_int(
            as_dict(hello.get("capital")).get("lamports"), 10 * LAMPORTS))
        self.coins = {}
        self.positions = {}       # mint -> {"tokens": int, "cost": int}
        self.entries = {}         # mint -> entry record for open/pending buys
        self.pending = {}         # client_id -> order dict
        self.cash = self.capital
        self.first_slot = None
        self.slot = 0
        self.next_id = 1
        self.traded_mints = set()   # mints with a filled buy (guardrail count)
        self.attempts = {}          # mint -> (count, last_attempt_slot)

    # -- protocol plumbing ----------------------------------------------------

    def client_id(self):
        """Next deterministic order id (``o1``, ``o2``, ...)."""
        cid = "o%d" % self.next_id
        self.next_id += 1
        return cid

    def coin(self, mint, slot):
        """Fetch the record for ``mint``, creating it on first sight."""
        c = self.coins.get(mint)
        if c is None:
            c = Coin(mint, slot)
            self.coins[mint] = c
        return c

    @staticmethod
    def curve_price(msg):
        """Virtual-reserve price of a curve message, or 0 if unusable."""
        msg = as_dict(msg)
        vt = as_int(msg.get("virtual_token_reserves"))
        vq = as_int(msg.get("virtual_quote_reserves"))
        if vt <= 0 or vq <= 0:
            return 0.0
        price = vq / vt
        return price if math.isfinite(price) else 0.0

    def apply_batch(self, batch):
        """Fold one batch into local state; return mints that traded.

        Fills are applied before the account snapshot so entry records
        carry the real fill price; the snapshot itself is authoritative
        for cash and open positions. Entries with a missing mint or a
        non-dict shape are skipped rather than aborting the batch.
        """
        batch = as_dict(batch)
        self.slot = as_int(batch.get("slot"), self.slot)
        if self.first_slot is None:
            self.first_slot = self.slot
        for fill in as_list(batch.get("fills")):
            if isinstance(fill, dict):
                self.apply_fill(fill)
        account = as_dict(batch.get("account"))
        self.cash = max(0, as_int(account.get("cash_lamports"), self.cash))
        self.positions = {}
        for pos in as_list(account.get("positions")):
            if not isinstance(pos, dict) or not pos.get("mint"):
                continue
            tokens = as_int(pos.get("token_amount"))
            if tokens > 0:
                self.positions[pos["mint"]] = {
                    "tokens": tokens,
                    "cost": max(0, as_int(pos.get("cost_lamports"))),
                }
        for mark in as_list(batch.get("marks")):
            if not isinstance(mark, dict) or not mark.get("mint"):
                continue
            c = self.coin(mark["mint"], as_int(mark.get("slot"), self.slot))
            real = max(0, as_int(mark.get("real_quote_reserves"))) / LAMPORTS
            c.observe_price(self.curve_price(mark), real)
        touched = []
        for event in as_list(batch.get("events")):
            if not isinstance(event, dict):
                continue
            mint = event.get("mint")
            if not mint or not isinstance(mint, str):
                continue
            slot = as_int(event.get("slot"), self.slot)
            c = self.coin(mint, slot)
            kind = event.get("event")
            if kind == "CreateEvent":
                # Keep the earliest creation slot if a create repeats.
                c.created_slot = min(c.created_slot, slot)
                c.observe_price(self.curve_price(event), 0.0)
            elif kind == "TradeEvent":
                price = self.curve_price(event)
                real = max(0, as_int(event.get("real_quote_reserves"))) / LAMPORTS
                c.observe_price(price, real)
                c.trades += 1
                quote = max(0, as_int(event.get("quote_amount"))) / LAMPORTS
                c.recent.append(
                    (slot, price, bool(event.get("is_buy")), event.get("user"), quote)
                )
                touched.append(mint)
            elif kind == "CompleteEvent":
                c.complete = True
        return touched

    def apply_fill(self, fill):
        """Reconcile one fill against the pending order it answers.

        A refused buy frees its entry record so the mint may be
        retried (subject to the attempt cap); a refused sell leaves
        the position and its entry record untouched so the exit logic
        simply tries again next batch. Unknown client ids are ignored.
        """
        cid = fill.get("client_id")
        order = self.pending.pop(cid, None)
        mint = fill.get("mint")
        if not mint or not isinstance(mint, str):
            return
        if fill.get("status") != "filled":
            if order is not None and order["side"] == "buy":
                self.entries.pop(mint, None)
            return
        if fill.get("side") == "buy":
            self.traded_mints.add(mint)
            entry = self.entries.get(mint)
            tokens = as_int(fill.get("token_amount"))
            quote = as_int(fill.get("quote_lamports"))
            if entry is not None and tokens > 0 and quote > 0:
                # Effective entry price actually paid, fees included in
                # the quote amount the harness reports for the fill.
                entry["fill_price"] = quote / tokens
                entry["filled_slot"] = as_int(fill.get("slot"), self.slot)
        elif fill.get("side") == "sell":
            self.entries.pop(mint, None)

    # -- measurements ---------------------------------------------------------

    def momentum(self, coin):
        """Price change versus the last trade at least MOMENTUM_SLOTS ago."""
        if coin.price <= 0 or not coin.recent:
            return None
        target = self.slot - MOMENTUM_SLOTS
        reference = None
        for slot, price, _buy, _user, _quote in coin.recent:
            if slot <= target and price > 0:
                reference = price
            elif slot > target:
                break
        if reference is None or reference <= 0:
            # No trade old enough to anchor the lookback: momentum
            # since birth is not the signal being traded, so wait.
            return None
        change = coin.price / reference - 1.0
        return change if math.isfinite(change) else None

    def flow(self, coin):
        """(buy ratio, unique buyers, buy SOL) over the recent window."""
        recent = list(coin.recent)[-RECENT_WINDOW:]
        if not recent:
            return 0.0, 0, 0.0
        buys = [r for r in recent if r[2]]
        ratio = len(buys) / len(recent)
        # Only string user ids count toward breadth; anything else is
        # malformed input, not a distinct buyer.
        users = {r[3] for r in buys if isinstance(r[3], str) and r[3]}
        volume = sum(r[4] for r in buys if math.isfinite(r[4]) and r[4] > 0)
        return ratio, len(users), volume

    def equity(self):
        """Cash plus open positions marked at last seen curve price.

        A position with no usable price is carried at cost, so the
        drawdown brake never fires (or fails to fire) on a guess.
        """
        total = float(self.cash)
        for mint, pos in self.positions.items():
            coin = self.coins.get(mint)
            if coin is not None and coin.price > 0:
                total += pos["tokens"] * coin.price
            else:
                total += pos["cost"]
        return total

    def free_cash(self):
        """Cash not already promised to pending orders and their fees."""
        free = self.cash
        for order in self.pending.values():
            free -= self.tx_fee
            if order["side"] == "buy":
                free -= order["quote_lamports"]
        return free

    def committed(self):
        """Mints occupying a position slot: held plus pending buys."""
        mints = set(self.positions)
        for order in self.pending.values():
            if order["side"] == "buy":
                mints.add(order["mint"])
        return mints

    def exposure(self):
        """Lamports at risk: open stakes (or cost) plus pending buys."""
        total = 0
        for mint, pos in self.positions.items():
            entry = self.entries.get(mint)
            total += entry["stake"] if entry else pos["cost"]
        for order in self.pending.values():
            if order["side"] == "buy":
                total += order["quote_lamports"]
        return total

    def loosen_level(self):
        """Active guardrail-loosening step, or None in normal mode.

        The most permissive step whose elapsed-time and distinct-coin
        conditions both hold wins; once the distinct count reaches a
        step's threshold that step switches itself off again.
        """
        elapsed = self.slot - (self.first_slot or self.slot)
        distinct = len(self.traded_mints | set(self.positions))
        level = None
        for step in LOOSEN_STEPS:
            if elapsed >= step[0] and distinct < step[1]:
                level = step
        return level

    # -- decisions --------------------------------------------------------------

    def exit_orders(self, budget):
        """Sell orders for positions hitting any exit rule.

        Rules are checked hardest-first (stop, take-profit, trail,
        then time/flow/reserve decay) and each sell is for the full
        token balance: partial exits would pay the fixed fees twice
        on a position this size. Mints with a sell already pending,
        a completed curve, or no usable price are left alone -- the
        harness cannot fill them sensibly this batch anyway.
        """
        if budget <= 0:
            return []
        orders = []
        pending_sells = {
            o["mint"] for o in self.pending.values() if o["side"] == "sell"
        }
        for mint in sorted(self.positions):
            if len(orders) >= budget:
                break
            if mint in pending_sells:
                continue
            coin = self.coins.get(mint)
            pos = self.positions[mint]
            if coin is None or coin.complete or coin.price <= 0:
                continue
            entry = self.entries.get(mint)
            if entry is not None:
                entry_price = entry.get("fill_price") or entry["decision_price"]
                entry_slot = entry.get("filled_slot") or entry["decision_slot"]
                entry_real = entry["real_sol"]
                peak = max(entry.get("peak_price", 0.0), coin.price)
                entry["peak_price"] = peak
            else:
                # Position we did not record (should not happen): fall
                # back to the account's cost basis.
                entry_price = pos["cost"] / pos["tokens"] if pos["tokens"] else 0.0
                entry_slot = self.slot
                entry_real = coin.real_sol
                peak = coin.price
            if entry_price <= 0:
                continue
            ret = coin.price / entry_price - 1.0
            held = self.slot - entry_slot
            ratio, _users, _vol = self.flow(coin)
            reason = None
            if ret <= STOP_LOSS:
                reason = "stop"
            elif ret >= TAKE_PROFIT:
                reason = "take"
            elif peak / entry_price - 1.0 >= TRAIL_ARM and coin.price <= peak * (1.0 - TRAIL_DROP):
                reason = "trail"
            elif held >= HARD_HOLD_SLOTS:
                reason = "hard-time"
            elif held >= SOFT_HOLD_SLOTS and ret < SOFT_HOLD_MIN_RETURN:
                reason = "soft-time"
            elif held >= DECAY_HOLD_SLOTS and ret < 0.0 and ratio < 0.40:
                reason = "flow-decay"
            elif ret < 0.0 and entry_real > 0 and coin.real_sol < entry_real * RESERVE_COLLAPSE:
                reason = "reserve-collapse"
            if reason is None:
                continue
            orders.append({
                "side": "sell",
                "client_id": self.client_id(),
                "mint": mint,
                "token_amount": str(pos["tokens"]),
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
        return orders

    def entry_candidate(self, coin, level):
        """Return (score, stake_lamports) if the coin passes, else None."""
        if coin.complete or coin.price <= 0 or coin.peak_price <= 0:
            return None
        mint = coin.mint
        if mint in self.positions or mint in self.traded_mints:
            return None
        if mint in self.entries:
            return None  # a buy is already in flight for this mint
        count, last_attempt = self.attempts.get(mint, (0, -10**9))
        if count >= 2 or self.slot - last_attempt < 900:
            return None
        age = self.slot - coin.created_slot
        if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
            return None
        if level is None:
            min_real, min_trades = MIN_REAL_SOL, MIN_TRADES
            min_ratio, min_mom = MIN_BUY_RATIO, MIN_MOMENTUM
            min_stake = MIN_STAKE_LAMPORTS
            min_users, min_volume = MIN_UNIQUE_BUYERS, MIN_RECENT_BUY_SOL
        else:
            _elapsed, _below, min_real, min_trades, min_ratio, min_mom, min_stake = level
            min_users, min_volume = 4, 0.3
        if coin.real_sol < min_real or coin.real_sol > MAX_REAL_SOL:
            return None
        if coin.trades < min_trades:
            return None
        if coin.price < coin.peak_price * (1.0 - MAX_PULLBACK):
            return None
        mom = self.momentum(coin)
        if mom is None or mom < min_mom or mom > MAX_MOMENTUM:
            return None
        ratio, users, volume = self.flow(coin)
        if ratio < min_ratio or users < min_users or volume < min_volume:
            return None
        strong = coin.real_sol >= 18.0 and mom >= 0.30 and ratio >= 0.72 \
            and users >= 14
        stake = STRONG_STAKE_LAMPORTS if strong else BASE_STAKE_LAMPORTS
        # Drawdown brake: shrink stakes if equity has fallen materially,
        # and stop normal entries altogether after a deeper fall. The
        # guardrail-loosening path is exempt from the hard stop so the
        # distinct-coin minimum can still be met with tiny trades.
        equity = self.equity()
        if not math.isfinite(equity):
            return None
        if equity < self.capital * 0.88:
            stake //= 2
        if equity < self.capital * 0.80 and level is None:
            return None
        cap = int(coin.real_sol * LAMPORTS * self.order_bps / 10_000 * ORDER_CAP_FRACTION)
        stake = min(stake, cap)
        if stake < min_stake:
            return None
        # Score favours momentum confirmed by broad, buy-heavy flow in
        # a liquid curve; ties break on mint for determinism.
        score = mom + 0.5 * (ratio - 0.5) + 0.01 * min(users, 20)
        score += 0.002 * min(coin.real_sol, 50.0)
        if not math.isfinite(score) or stake <= 0:
            return None
        return score, stake

    def entry_orders(self, touched, budget):
        """Buy orders for the best candidates touched in this batch.

        Only mints that traded in this batch are considered, so every
        entry is priced on fresh flow. Candidates are taken in score
        order until the order budget, free position slots, free cash
        or the total exposure cap runs out, whichever comes first.
        """
        if budget <= 0:
            return []
        slots_free = self.max_positions - len(self.committed())
        if slots_free <= 0:
            return []
        level = self.loosen_level()
        seen = set()
        candidates = []
        for mint in touched:
            if mint in seen:
                continue
            seen.add(mint)
            coin = self.coins.get(mint)
            if coin is None:
                continue
            judged = self.entry_candidate(coin, level)
            if judged is not None:
                score, stake = judged
                candidates.append((-score, mint, stake))
        candidates.sort()
        orders = []
        free = self.free_cash()
        exposure = self.exposure()
        for _neg_score, mint, stake in candidates:
            if len(orders) >= budget or slots_free <= 0:
                break
            if free < stake + self.tx_fee:
                continue
            if exposure + stake > MAX_EXPOSURE_LAMPORTS:
                continue
            coin = self.coins[mint]
            orders.append({
                "side": "buy",
                "client_id": self.client_id(),
                "mint": mint,
                "quote_lamports": str(stake),
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            self.entries[mint] = {
                "decision_price": coin.price,
                "decision_slot": self.slot,
                "real_sol": coin.real_sol,
                "stake": stake,
                "peak_price": coin.price,
            }
            count, _last = self.attempts.get(mint, (0, 0))
            self.attempts[mint] = (count + 1, self.slot)
            free -= stake + self.tx_fee
            exposure += stake
            slots_free -= 1
        return orders

    def on_batch(self, batch):
        """Process one batch and return its orders, exits first.

        Exits get first claim on the per-batch order budget: freeing
        a dying position matters more than opening a new one. Every
        returned order is recorded as pending so later batches can
        reconcile its fill and avoid double-committing cash or slots.
        """
        touched = self.apply_batch(batch)
        orders = self.exit_orders(self.max_orders)
        orders += self.entry_orders(touched, self.max_orders - len(orders))
        for order in orders:
            record = dict(order)
            if record["side"] == "buy":
                record["quote_lamports"] = int(record["quote_lamports"])
            self.pending[record["client_id"]] = record
        return orders


def main():
    """Run the JSON-lines replay protocol until ``done`` or EOF.

    Blank and non-JSON lines are skipped, every batch gets exactly
    one reply echoing its seq (an empty order list if anything in
    the batch raised), and a batch arriving before hello is answered
    empty rather than crashing the run.
    """
    trader = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        kind = msg.get("type")
        if kind == "hello":
            trader = Trader(msg)
        elif kind == "batch":
            seq = msg.get("seq", 0)
            orders = []
            if trader is not None:
                try:
                    orders = trader.on_batch(msg)
                except Exception as exc:  # never leave a batch unanswered
                    print("batch error: %r" % (exc,), file=sys.stderr)
                    orders = []
            out.write(json.dumps(
                {"type": "reply", "seq": seq, "orders": orders},
                separators=(",", ":"),
            ) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
