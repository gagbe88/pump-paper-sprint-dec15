"""Pump.fun 6H Paper Sprint (Dec 15): selective early momentum with fast recycling.

The bot watches every new bonding curve, keeps a short rolling picture of its real SOL
reserves and of the buys and sells that moved them, and only opens a position once a coin
shows several batches of rising reserves with more buyers than sellers. Positions are
closed on a take profit, a stop, a time limit or a stagnation check, and the slot is
recycled into the next candidate.

Paper money only. The strategy reads the replay protocol and nothing else: no clock, no
network, no random source.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script directory off sys.path)

SOL = makefun_bot.LAMPORTS_PER_SOL
BPS = makefun_bot.BPS

# Sizing. The market caps a buy at one percent of the curve's real SOL reserves, so a
# stake only lands once the coin holds at least 3 SOL of real reserves.
STAKE_LAMPORTS = 3 * SOL // 100
MIN_STAKE_LAMPORTS = SOL // 40
MAX_SLIPPAGE_BPS = 10_000

# Exits, in basis points of the position cost.
TAKE_PROFIT_BPS = 3_500
STOP_LOSS_BPS = 1_500
MAX_HOLD_SLOTS = 6_000
STAGNANT_SLOTS = 3_000
STAGNANT_RETURN_BPS = 0
REENTRY_COOLDOWN_SLOTS = 600
# Enter on a buyer's trade, never on a seller's: a sell is the tape turning against the entry.
ENTRY_ON_BUY_EVENT = True

# Traction filter. Every threshold has to clear before a coin is bought.
MIN_REAL_RESERVES = 3 * SOL
# A curve already deep into its run is a late entry: the buy is likely to be the top and the
# curve can complete under us, so coins past this reserve level are left alone.
MAX_REAL_RESERVES = 60 * SOL
MIN_TRADE_BATCHES = 3
MIN_AGE_SLOTS = 8
MAX_AGE_SLOTS = 2_400
FLOW_BATCHES = 3
MIN_FLOW_BUYS = 6
MIN_BUY_SHARE_BPS = 6_000
MIN_FLOW_BUYERS = 10
MIN_GROWTH_BPS = 4_500
MIN_NEAR_GROWTH_BPS = 0
MIN_TOTAL_BUYERS = 10

MAX_TRACKED_BUYERS = 400
MAX_FLOW_HISTORY = 8

tracks = {}
last_exit_slot = {}


def _track(mint, slot):
    track = tracks.get(mint)
    if track is None:
        track = {
            "first_slot": slot,
            "last_slot": slot,
            "flow": [],
            "real_reserves": 0,
            "trades": 0,
            "buyers": set(),
            "complete": False,
            "entry_slot": -1,
            "high_reserves": 0,
            "high_slot": slot,
        }
        tracks[mint] = track
    return track


def _new_flow(track, slot, reserves, price):
    track["flow"].append(
        {"slot": slot, "buys": 0, "sells": 0, "buyers": set(), "reserves": reserves, "price": price}
    )
    if len(track["flow"]) > MAX_FLOW_HISTORY:
        track["flow"].pop(0)


def _observe(batch):
    """Fold this batch's records into the per coin picture."""
    for event in batch["events"]:
        mint = event["mint"]
        kind = event["event"]
        if kind == "CreateEvent":
            track = _track(mint, batch["slot"])
            track["first_slot"] = batch["slot"]
            quote = int(event["virtual_quote_reserves"])
            tokens = int(event["virtual_token_reserves"])
            if not track["flow"] or track["flow"][-1]["slot"] != batch["slot"]:
                _new_flow(track, batch["slot"], 0, quote * BPS // tokens if tokens else 0)
            continue
        track = tracks.get(mint)
        if track is None:
            continue
        if kind == "CompleteEvent":
            track["complete"] = True
            continue
        reserves = int(event["real_quote_reserves"])
        quote = int(event["virtual_quote_reserves"])
        tokens = int(event["virtual_token_reserves"])
        price = quote * BPS // tokens if tokens else 0
        flow = track["flow"]
        if not flow or flow[-1]["slot"] != batch["slot"]:
            _new_flow(track, batch["slot"], reserves, price)
            flow = track["flow"]
        current = flow[-1]
        current["reserves"] = reserves
        current["price"] = price
        track["real_reserves"] = reserves
        track["last_slot"] = batch["slot"]
        track["trades"] += 1
        if event["is_buy"]:
            current["buys"] += 1
            current["buyers"].add(event["user"])
            if len(track["buyers"]) < MAX_TRACKED_BUYERS:
                track["buyers"].add(event["user"])
        else:
            current["sells"] += 1


def _buy_share_bps(flow):
    buys = sum(item["buys"] for item in flow)
    sells = sum(item["sells"] for item in flow)
    total = buys + sells
    if total == 0:
        return 0
    return buys * BPS // total


def _flow_buyers(flow):
    buyers = set()
    for item in flow:
        buyers.update(item["buyers"])
    return len(buyers)


def _traction(track, slot):
    """True when the coin has shown sustained buying, not one spike."""
    if track["complete"] or len(track["buyers"]) < MIN_TOTAL_BUYERS:
        return False
    if slot - track["first_slot"] < MIN_AGE_SLOTS:
        return False
    if track["real_reserves"] < MIN_REAL_RESERVES:
        return False
    if track["real_reserves"] > MAX_REAL_RESERVES:
        return False
    flow = track["flow"]
    if len(flow) < MIN_TRADE_BATCHES:
        return False
    recent = flow[-FLOW_BATCHES:]
    if sum(item["buys"] for item in recent) < MIN_FLOW_BUYS:
        return False
    if _buy_share_bps(recent) < MIN_BUY_SHARE_BPS:
        return False
    if _flow_buyers(recent) < MIN_FLOW_BUYERS:
        return False
    if len(flow) <= FLOW_BATCHES:
        return False
    earlier = flow[-1 - FLOW_BATCHES]["reserves"]
    if earlier <= 0:
        return False
    if (track["real_reserves"] - earlier) * BPS < earlier * MIN_GROWTH_BPS:
        return False
    if MIN_NEAR_GROWTH_BPS > 0:
        near = flow[-3]["reserves"]
        if near <= 0:
            return False
        if (track["real_reserves"] - near) * BPS < near * MIN_NEAR_GROWTH_BPS:
            return False
    return True


def _position_return_bps(state, mint, position):
    curve = state.curves.get(mint)
    if curve is None or curve.virtual_token_reserves <= 0:
        return None
    tokens = position.token_amount
    quote = tokens * curve.virtual_quote_reserves // (curve.virtual_token_reserves + tokens)
    fees = state.hello["fees"]
    fee_bps = int(fees["protocol_bps_fallback"]) + int(fees["creator_bps_fallback"])
    proceeds = quote - quote * fee_bps // BPS
    cost = position.cost_lamports
    if cost <= 0:
        return None
    return (proceeds - cost) * BPS // cost


def _should_exit(state, mint, position, slot):
    track = tracks.get(mint)
    result = _position_return_bps(state, mint, position)
    if result is None:
        return False
    if result >= TAKE_PROFIT_BPS or result <= -STOP_LOSS_BPS:
        return True
    entry_slot = track["entry_slot"] if track is not None and track["entry_slot"] >= 0 else slot
    if slot - entry_slot >= MAX_HOLD_SLOTS:
        return True
    if track is None:
        return False
    reserves = track["real_reserves"]
    if reserves > track["high_reserves"]:
        track["high_reserves"] = reserves
        track["high_slot"] = slot
    if slot - track["high_slot"] >= STAGNANT_SLOTS and result < STAGNANT_RETURN_BPS:
        return True
    return False


def on_hello(state):
    tracks.clear()
    last_exit_slot.clear()


def on_batch(state, batch):
    _observe(batch)
    slot = batch["slot"]
    caps = state.hello["caps"]
    tx_fee = state.tx_fee_lamports()
    free_cash = state.free_cash_lamports()
    open_slots = caps["max_open_positions"] - state.committed_position_count()
    pending_sells = set()
    pending_buys = set()
    for pending in state.pending.values():
        if pending.order["side"] == "sell":
            pending_sells.add(pending.order["mint"])
        else:
            pending_buys.add(pending.order["mint"])

    orders = []
    for mint in sorted(state.positions):
        if mint in pending_sells or len(orders) >= caps["max_orders_per_batch"]:
            continue
        position = state.positions[mint]
        if _should_exit(state, mint, position, slot):
            orders.append(
                {
                    "side": "sell",
                    "mint": mint,
                    "token_amount": position.token_amount,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                }
            )
            pending_sells.add(mint)
            last_exit_slot[mint] = slot

    for event in batch["events"]:
        if len(orders) >= caps["max_orders_per_batch"] or open_slots <= 0:
            break
        if event["event"] != "TradeEvent":
            continue
        if ENTRY_ON_BUY_EVENT and not event["is_buy"]:
            continue
        mint = event["mint"]
        if mint in pending_buys or mint in state.positions:
            continue
        track = tracks.get(mint)
        if track is None:
            continue
        if slot - last_exit_slot.get(mint, -REENTRY_COOLDOWN_SLOTS) < REENTRY_COOLDOWN_SLOTS:
            continue
        if not _traction(track, slot):
            continue
        cap = state.max_buy_lamports(mint)
        amount = min(STAKE_LAMPORTS, cap)
        if amount < MIN_STAKE_LAMPORTS or free_cash < amount + tx_fee:
            continue
        orders.append(
            {
                "side": "buy",
                "mint": mint,
                "quote_lamports": amount,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            }
        )
        free_cash -= amount + tx_fee
        open_slots -= 1
        pending_buys.add(mint)
        track["entry_slot"] = slot
        track["high_reserves"] = track["real_reserves"]
        track["high_slot"] = slot
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch, on_hello=on_hello)
