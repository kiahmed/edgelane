"""Debit play selection (spec §8.3, §8.4) on synthetic Tradier-shaped chains."""
from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

from app.path_a.contracts import Decision, EventType
from app.path_a.plays import (
    OptionLeg, leg_from_row, near_the_money, net_quote, pick_expiration, pick_play,
    premarket_idea, spread_pct,
)

ET = ZoneInfo("America/New_York")
TODAY = date(2026, 12, 15)          # a Tuesday
NOW = datetime(2026, 12, 15, 10, 0, tzinfo=ET)


def dec(direction="up", state="go", conviction=85, move=3.0, ticker="NVDA") -> Decision:
    return Decision(ticker, NOW, state, direction, conviction, "impulse", move, 30, [], "t")


def row(strike, side, exp="2026-12-18", bid=None, ask=None, spot=100.0, oi=500, vol=50,
        width=0.04, last=None, **kw):
    """A Tradier options_chain row, priced off a crude intrinsic + time value."""
    intrinsic = max(0.0, spot - strike) if side == "call" else max(0.0, strike - spot)
    mid = intrinsic + max(0.15, 2.0 - 0.35 * abs(spot - strike))
    if bid is None:
        bid = round(mid * (1 - width / 2), 2)
    if ask is None:
        ask = round(mid * (1 + width / 2), 2)
    r = {"symbol": f"NVDA{exp.replace('-', '')[2:]}{side[0].upper()}{int(strike * 1000):08d}",
         "underlying": "NVDA", "strike": strike, "option_type": side,
         "expiration_date": exp, "bid": bid, "ask": ask, "bidsize": 20, "asksize": 25,
         "volume": vol, "open_interest": oi, "last": last if last is not None else round(mid, 2),
         "greeks": {"delta": 0.5, "mid_iv": 0.6}}
    r.update(kw)
    return r


def chain(spot=100.0, exps=("2026-12-15", "2026-12-18", "2026-12-24"), width=0.04, **kw):
    out = []
    for e in exps:
        for k in range(90, 111):
            for side in ("call", "put"):
                out.append(row(float(k), side, e, spot=spot, width=width, **kw))
    return out


# ------------------------------------------------------------- expiries ----

def test_nearest_expiry_respects_min_dte_and_0dte_setting():
    ch = chain()
    assert pick_expiration(ch, TODAY) == "2026-12-18"           # 0DTE off by default
    assert pick_expiration(ch, TODAY, {"allow_0dte": True}) == "2026-12-15"
    assert pick_expiration(ch, TODAY, {"min_dte": 5}) == "2026-12-24"
    assert pick_expiration(ch, TODAY, {"min_dte": 5, "max_dte": 7}) is None


def test_near_the_money_picks_nearest_and_breaks_ties_otm():
    legs = [OptionLeg("a", 99.0, "call", "x", "buy", 1, 1.1),
            OptionLeg("b", 101.0, "call", "x", "buy", 1, 1.1)]
    assert near_the_money(legs, 100.0, "call").strike == 101.0
    legs_p = [OptionLeg("a", 99.0, "put", "x", "buy", 1, 1.1),
              OptionLeg("b", 101.0, "put", "x", "buy", 1, 1.1)]
    assert near_the_money(legs_p, 100.0, "put").strike == 99.0
    assert near_the_money(legs, 100.6, "call").strike == 101.0


def test_leg_from_row_reads_tradier_and_path_b_shapes():
    lg = leg_from_row(row(100.0, "call"))
    assert (lg.side, lg.expiration, lg.ask_size, lg.open_interest) == ("call", "2026-12-18", 25, 500)
    assert lg.delta == 0.5 and lg.iv == 0.6
    pb = {"strike": 100, "side": "put", "expiration": "2026-12-18", "bid": 1, "ask": 1.1}
    assert leg_from_row(pb).side == "put"
    assert leg_from_row({"strike": 1}) is None


# ---------------------------------------------------------------- singles ----

def test_up_go_picks_a_single_long_call_near_the_money():
    idea = pick_play(dec("up"), chain(spot=100.4), 100.4, today=TODAY,
                     event_type=EventType.EARNINGS)
    assert idea.tradable, idea.reasons
    assert idea.play_type == "long_call"
    assert len(idea.legs) == 1 and idea.legs[0].side == "call"
    assert idea.legs[0].strike == 100.0 and idea.expiration == "2026-12-18" and idea.dte == 3
    assert idea.ask == idea.legs[0].ask and idea.bid == idea.legs[0].bid
    assert idea.contracts >= 1
    assert idea.contracts * idea.ask * 100 <= idea.budget_usd


def test_down_go_picks_a_long_put():
    idea = pick_play(dec("down"), chain(spot=99.6), 99.6, today=TODAY)
    assert idea.play_type == "long_put" and idea.legs[0].side == "put"
    assert idea.legs[0].strike == 100.0


def test_no_direction_is_none_and_non_go_is_skipped():
    assert pick_play(dec("none"), chain(), 100.0, today=TODAY) is None
    idea = pick_play(dec("up", state="watch"), chain(), 100.0, today=TODAY)
    assert not idea.tradable and "not go" in idea.skip_reason
    idea = pick_play(dec("up", state="watch"), chain(), 100.0, today=TODAY, check_trigger=False)
    assert idea.tradable
    idea = pick_play(dec("up"), chain(), 100.0, today=TODAY, event_type=EventType.NONE)
    assert not idea.tradable and "no chase" in idea.skip_reason


def test_liquidity_gates_oi_volume_and_bid():
    idea = pick_play(dec(), chain(oi=10), 100.0, today=TODAY)
    assert not idea.tradable and "OI" in idea.skip_reason
    idea = pick_play(dec(), chain(vol=0), 100.0, today=TODAY, settings={"min_volume": 10})
    assert not idea.tradable and "volume" in idea.skip_reason
    ch = [row(100.0, "call", bid=0.0, ask=0.05), row(101.0, "call", bid=0.0, ask=0.05)]
    idea = pick_play(dec(), ch, 100.0, today=TODAY)
    assert not idea.tradable


def test_budget_too_small_skips_with_reason():
    idea = pick_play(dec(), chain(), 100.0, today=TODAY, max_loss_per_trade_usd=50)
    assert idea.contracts == 0 and not idea.tradable and "budget" in idea.skip_reason


def test_no_expiry_in_range_skips():
    idea = pick_play(dec(), chain(exps=("2027-03-19",)), 100.0, today=TODAY)
    assert not idea.tradable and "no expiry" in idea.skip_reason


# -------------------------------------------------------------- verticals ----

def test_high_iv_rank_gives_a_debit_vertical_to_the_target():
    idea = pick_play(dec("up", move=3.0), chain(), 100.0, today=TODAY, iv_rank=90)
    assert idea.play_type == "debit_call_vertical", idea.reasons
    long_lg, short_lg = idea.legs
    assert (long_lg.action, short_lg.action) == ("buy", "sell")
    assert long_lg.strike == 100.0 and short_lg.strike == 103.0   # spot × 1.03
    assert idea.ask == round(long_lg.ask - short_lg.bid, 4)
    assert idea.bid == round(long_lg.bid - short_lg.ask, 4)
    assert 0 < idea.ask < short_lg.strike - long_lg.strike
    assert idea.tradable and idea.max_spread_pct == 0.20 and idea.spread_pct > 0.10


def test_wide_single_spread_gives_a_put_vertical():
    # The ATM single is 12 % wide → vertical; its legs pass the looser leg gate,
    # and the net vertical must still pass the play gate.
    ch = chain(width=0.12)
    idea = pick_play(dec("down", move=4.0), ch, 100.0, today=TODAY,
                     settings={"max_vertical_spread_pct": 0.5})
    assert idea.play_type == "debit_put_vertical"
    assert idea.legs[1].strike == 96.0 and idea.legs[1].side == "put"
    assert idea.tradable


def test_vertical_too_wide_net_is_skipped():
    idea = pick_play(dec("up"), chain(width=0.2), 100.0, today=TODAY)
    assert idea.play_type == "debit_call_vertical"
    assert not idea.tradable and "spread" in idea.skip_reason


# --------------------------------------------------------------- net quote ----

def test_net_quote_single_vertical_and_live_overrides():
    a = OptionLeg("L", 100, "call", "x", "buy", 2.0, 2.1)
    b = OptionLeg("S", 103, "call", "x", "sell", 0.8, 0.85)
    assert net_quote([a]) == (2.0, 2.1)
    assert net_quote([a, b]) == (round(2.0 - 0.85, 4), round(2.1 - 0.8, 4))
    assert net_quote([a, b], {"L": (3.0, 3.1), "S": (1.0, 1.05)}) == (1.95, 2.1)
    assert net_quote([a, b], {"L": (None, 3.1)}) is None
    assert net_quote([{"symbol": "L", "strike": 100, "side": "call", "expiration": "x",
                       "action": "buy", "bid": 1.0, "ask": 1.2}]) == (1.0, 1.2)
    assert abs(spread_pct(1.0, 1.1) - 0.1 / 1.05) < 1e-12
    assert spread_pct(None, 1.0) is None and spread_pct(1.2, 1.0) is None


# -------------------------------------------------------------- pre-market ----

def test_premarket_idea_only_for_extended_names_inside_the_window():
    pm = datetime(2026, 12, 15, 8, 0, tzinfo=ET)
    ch = chain(spot=100.0, bid=0.0, ask=0.0)            # stale pre-market quotes
    idea = premarket_idea(dec(), ch, 100.0, today=TODAY, now=pm, trigger_price=104.2,
                          extended_hours_tickers="AAPL, nvda ,TSLA")
    assert idea is not None and idea.premarket and idea.manual_only
    assert idea.trigger_price == 104.2
    assert idea.legs[0].strike == 104.0                  # strikes around the trigger
    assert idea.ask == idea.legs[0].ref_premium          # priced at the prior close
    assert idea.tradable and "prior close" in idea.reasons[0]
    assert premarket_idea(dec(), ch, 100.0, today=TODAY, now=pm,
                          extended_hours_tickers="AAPL") is None
    assert premarket_idea(dec(), ch, 100.0, today=TODAY,
                          now=datetime(2026, 12, 15, 7, 0, tzinfo=ET),
                          extended_hours_tickers=["NVDA"]) is None
    assert premarket_idea(dec(), ch, 100.0, today=TODAY,
                          now=datetime(2026, 12, 15, 9, 30, tzinfo=ET),
                          extended_hours_tickers=["NVDA"]) is None


def test_premarket_idea_still_gates_open_interest():
    pm = datetime(2026, 12, 15, 9, 0, tzinfo=ET)
    idea = premarket_idea(dec(), chain(oi=5), 100.0, today=TODAY, now=pm,
                          extended_hours_tickers=["NVDA"])
    assert idea is not None and not idea.tradable and "OI" in idea.skip_reason


def test_plays_imports_no_broker_or_path_b_code():
    import ast
    import app.path_a.plays as m
    tree = ast.parse(open(m.__file__).read())
    mods = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    mods |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert all(not (x or "").startswith(("app.simmer", "app.order", "app.routes",
                                         "app.tradier", "app.webull", "app.broker"))
               for x in mods), mods
