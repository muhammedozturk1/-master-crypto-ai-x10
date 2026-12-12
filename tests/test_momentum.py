from app.backtesting.momentum import DAY, MomentumParams, run_momentum

MON = 1_704_067_200_000  # 2024-01-01 pazartesi 00:00 UTC


def _series(daily_ret: float, days: int, wiggle: float = 0.01) -> dict[int, float]:
    px, out = 100.0, {}
    for k in range(days):
        px *= 1 + daily_ret + (wiggle if k % 2 else -wiggle)
        out[MON + k * DAY] = px
    return out


def test_long_short_profits_when_trends_persist():
    closes = {f"UP{i}USDT": _series(0.01 + i * 0.001, 200) for i in range(3)}
    closes |= {f"DN{i}USDT": _series(-0.01 - i * 0.001, 200) for i in range(3)}
    closes |= {f"FL{i}USDT": _series(0.0, 200) for i in range(4)}
    btc = _series(0.002, 200)
    r = run_momentum(closes, btc, MomentumParams(), MON + 60 * DAY, MON + 200 * DAY)
    s = r["summary"]
    assert s["trades"] > 0 and s["net_profit"] > 0
    longs = r["by_side"]["long"]
    assert longs["trades"] > 0 and longs["net_profit"] > 0
    assert all(q["trades"] >= 0 for q in r["quarters"])


def test_long_only_btc_filter_stays_flat_in_btc_downtrend():
    closes = {f"C{i}USDT": _series(0.005 * (i - 4), 200) for i in range(10)}
    btc = _series(-0.01, 200)
    r = run_momentum(closes, btc, MomentumParams(variant="long_only_btc"), MON + 60 * DAY, MON + 200 * DAY)
    assert r["summary"]["trades"] == 0


def test_no_lookahead_ranking_uses_previous_close():
    # Pazartesi kapanışındaki sıçrama sıralamayı etkilememeli
    closes = {f"C{i}USDT": _series(0.0, 120) for i in range(6)}
    jump_day = MON + 63 * DAY                     # pazartesi
    closes["C0USDT"] = {d: (v * 3 if d >= jump_day else v) for d, v in closes["C0USDT"].items()}
    r = run_momentum(closes, _series(0.001, 120), MomentumParams(top_n=1), MON + 60 * DAY, MON + 64 * DAY)
    assert r["summary"]["net_profit"] < 1
