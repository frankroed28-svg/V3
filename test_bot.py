import asyncio
import json
import math
import random
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import bot
import model as m

CFG = bot.CFG


def test_hawkes_matches_formula():
    h = m.Hawkes(.06, .1, 0)
    for t in (100, 103, 104):
        h.add(t, -1)
    lam, mu = h.read(110)
    assert lam == pytest.approx(mu + sum(.06 * math.exp(-.1 * (110 - t)) for t in (100, 103, 104)))
    assert h.net < 0


def test_one_liquidation_is_not_a_cascade_but_a_burst_is():
    h = m.Hawkes(.06, .1, 0)
    h.add(1000, -1)
    lam, mu = h.read(1000)
    assert lam < m.cascade_threshold(mu, CFG)
    h.add(1001, -1); h.add(1002, -1)
    lam, mu = h.read(1002)
    assert lam >= m.cascade_threshold(mu, CFG)


def test_direction():
    assert m.ofi(10, 30) == -.5
    assert m.direction(1, .5, -.5, -.1, CFG) == -1
    assert m.direction(1, .5, -.5, .1, CFG) == 0
    assert m.direction(.1, .5, -.5, -.1, CFG) == 0


@pytest.mark.parametrize("left", [200, 30])
def test_probability_against_simulation(left):
    rnd, sig, s0, k = random.Random(1), 1e-4, 100.0, 99.97
    ups = 0
    for _ in range(4000):
        x, path = 0.0, []
        for _ in range(left):
            x += rnd.gauss(0, sig)
            path.append(s0 * math.exp(x))
        tail = ([99.95] * (60 - left) + path)[-60:]
        ups += sum(tail) / 60 >= k
    assert m.prob_up(s0, k, left, sig, 99.95, basis_bp=0) == pytest.approx(ups / 4000, abs=.03)


def test_fee_and_walk():
    assert 100 * m.fee_per_share(.5, .05) == pytest.approx(1.25)
    shares, paid, fees = m.walk([(.52, 100), (.50, 10), (.60, 100)], 20, .60, .025, .05)
    assert paid + fees == pytest.approx(20)
    assert paid / shares < .52
    assert m.walk([(.58, 100)], 20, .60, .025, .05)[0] == 0


def test_stake_is_capped():
    kelly = {"kelly": .25, "max_bet": .02}
    assert m.stake(.9, .5, 1000, kelly) == 20
    assert m.stake(.52, .5, 1000, kelly) == pytest.approx(10)
    fixed = {"kelly": .25, "max_bet": .2, "fixed_bet": True}
    assert m.stake(.55, .5, 1000, fixed) == 200
    assert m.stake(.4, .5, 1000, fixed) == 0


def raw_market(**kw):
    return {"outcomes": '["Up","Down"]', "clobTokenIds": '["u","d"]', "feesEnabled": True,
            "feeSchedule": {"rate": .05, "exponent": 1}, "orderMinSize": 5, "acceptingOrders": True,
            "resolutionSource": "https://data.chain.link/streams/btc-usd-twap-60s-streams", **kw}


def test_winner_only_when_final():
    assert bot.parse_winner(raw_market(closed=False, outcomePrices='["1","0"]')) is None
    assert bot.parse_winner(raw_market(closed=True, outcomePrices='["0.6","0.4"]')) is None
    assert bot.parse_winner(raw_market(closed=True, outcomePrices='["0","1"]')) == "down"


def test_missing_fee_blocks_trading():
    with pytest.raises(ValueError):
        bot.parse_market(raw_market(feeSchedule=None))


def test_exchange_liquidation_sides(tmp_path, monkeypatch):
    b = make_bot(tmp_path, monkeypatch)
    b.on_bybit({"topic": "allLiquidation.BTCUSDT", "data": [{"s": "BTCUSDT", "S": "Buy"}]})
    b.on_binance({"e": "forceOrder", "o": {"s": "BTCUSDT", "S": "SELL"}})
    msg = {"arg": {"channel": "liquidation-orders"}, "data": [{"instId": "BTC-USDT-SWAP", "details": [
        {"ts": "1", "bkPx": "1", "sz": "1", "side": "sell"}]}]}
    b.on_okx(msg); b.on_okx(msg)
    b.on_gate({"event": "update", "result": [{"contract": "BTC_USDT"}]})
    h = b.a["BTC"].hawkes
    assert len(h.events) == 4  # OKX-dubletten tæller ikke
    assert h.net == pytest.approx(-.18, abs=.001)


def make_bot(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATA", tmp_path)
    acc = bot.Account(tmp_path / "state.json")
    monkeypatch.setattr(bot, "Account", lambda: acc)
    return bot.Bot()


def test_whole_trade_from_cascade_to_settlement(tmp_path, monkeypatch):
    b = make_bot(tmp_path, monkeypatch)
    now = 1_800_000_100.0
    start = int(now) // 300 * 300
    now = start + 100.0
    monkeypatch.setattr(bot.time, "time", lambda: now)
    monkeypatch.setitem(bot.CFG, "latency_sec", 0)
    a, rnd, x = b.a["BTC"], random.Random(2), 50000.0
    for s in range(int(now) - 700, int(now)):
        x *= 1 + rnd.gauss(0, 5e-5)
        a.prices.add(s, x)
    a.mid, a.mid_t = a.prices.mean(start - 60, start), now
    a.ofi, a.ofi_t = -.8, now
    for _ in range(5):
        a.hawkes.add(now, -1)

    def fake(url, **q):
        if url == bot.CLOB:
            assert q["token_id"] == "d"
            return {"asks": [{"price": ".50", "size": "500"}], "bids": [{"price": ".49", "size": "500"}]}
        return [raw_market(closed="closed" in q, outcomePrices='["0","1"]')]
    monkeypatch.setattr(bot, "fetch", fake)
    h = bot.datetime.fromtimestamp(now, bot.DK).hour
    monkeypatch.setitem(bot.CFG, "pause_hours", [h, h + 1])
    assert asyncio.run(b.hunt("BTC", start)) == "aftenpause"
    monkeypatch.setitem(bot.CFG, "pause_hours", [18, 24])
    monkeypatch.setitem(bot.CFG, "min_model_gap", .99)
    assert asyncio.run(b.hunt("BTC", start)) == "for lille uenighed med markedet"
    monkeypatch.setitem(bot.CFG, "min_model_gap", .10)
    monkeypatch.setitem(bot.CFG, "max_price", .45)
    assert asyncio.run(b.hunt("BTC", start)) == "pris for høj eller lav"
    monkeypatch.setitem(bot.CFG, "max_price", .85)
    assert asyncio.run(b.hunt("BTC", start)) is None
    assert b.acc.s["open"][0]["p"] == pytest.approx((b.acc.s["open"][0]["p_raw"] + .495) / 2)
    pos = b.acc.s["open"][0]
    assert pos["side"] == "down" and 5 <= pos["cost"] <= CFG["start_usd"] * CFG["max_bet"] + 1e-4
    assert b.acc.s["cash"] == pytest.approx(CFG["start_usd"] - pos["cost"])
    b.acc.s = json.loads((tmp_path / "state.json").read_text())  # genstart
    pos = b.acc.s["open"][0]
    b.acc.settle(pos, "down")
    assert b.acc.s["cash"] == pytest.approx(CFG["start_usd"] - pos["cost"] + pos["shares"])
    assert "1 (1 vundet)" in bot.status(b.acc.s, {"OKX": "forbundet"})


def test_15_minute_mode_is_separate():
    import os, subprocess
    code = "import bot; print(bot.TF, bot.STEP, bot.DATA.name, bot.CFG['entry_max_left'])"
    env = {**os.environ, "V3_MODE": "15m"}
    out = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).parent, env=env,
                         capture_output=True, text=True, check=True).stdout.split()
    assert out == ["15m", "900", "data15", "300"]


def test_lag_mode_buys_only_when_market_lags(tmp_path, monkeypatch):
    b = make_bot(tmp_path, monkeypatch)
    start = 1_800_000_000
    now = start + 270.0  # 30 sekunder tilbage
    monkeypatch.setattr(bot.time, "time", lambda: now)
    monkeypatch.setitem(bot.CFG, "latency_sec", 0)
    for k, v in {"lag_min_p": .75, "min_edge": .04, "max_price": .95, "basis_bp": 3}.items():
        monkeypatch.setitem(bot.CFG, k, v)
    a, rnd = b.a["BTC"], random.Random(3)
    for s in range(int(now) - 700, int(now)):  # roligt, men prisen ligger 0,2 % over start
        a.prices.add(s, (50000 if s < start else 50100) * (1 + rnd.gauss(0, 2e-5)))
    a.mid, a.mid_t = 50100.0, now
    ask = {"v": ".80"}

    def fake(url, **q):
        if url == bot.CLOB:
            assert q["token_id"] == "u"
            return {"asks": [{"price": ask["v"], "size": "500"}], "bids": []}
        return [raw_market()]
    monkeypatch.setattr(bot, "fetch", fake)
    ask["v"] = ".97"  # markedet har allerede fulgt med
    assert asyncio.run(b.snipe("BTC", start)) == "markedet var med"
    ask["v"] = ".80"
    assert asyncio.run(b.snipe("BTC", start)) is None
    pos = b.acc.s["open"][0]
    assert pos["side"] == "up" and pos["p"] > .9 and pos["price"] == pytest.approx(.80)
    a.mid = 50000.5  # helt lige: ingen handel
    assert asyncio.run(b.snipe("ETH", start)) in ("varmer op", "gammel pris")
