from app.backtesting.engine import BacktestParams


def test_research_no_halt_flag_defaults_off():
    assert BacktestParams().research_no_halt is False
    assert BacktestParams(research_no_halt=True).research_no_halt is True


def test_range_reversion_disabled_live_by_default():
    from app.config import Settings
    off = Settings().disabled_strategies
    assert "range_reversion" in off and "range_reversion_mid" in off


def test_range_reversion_signal_on_band_reclaim():
    """Mantık testi: göstergeler elle verilir (yapay mumla ADX/RSI'yı aynı anda tutturmak zor)."""
    from decimal import Decimal
    from types import SimpleNamespace
    from app.bots.base import MarketContext
    from app.bots.bot01_technical import TechnicalBot
    n = 30
    O = [100.0] * n; H = [100.2] * n; L = [99.8] * n; C = [100.0] * n
    O[-2], H[-2], L[-2], C[-2] = 99.0, 99.1, 97.4, 97.6       # alt bandın dışına sarkma
    O[-1], H[-1], L[-1], C[-1] = 97.7, 98.4, 97.5, 98.3       # güçlü dönüş, kapanış bandın içinde
    f = {"i": n - 1, "O": O, "H": H, "L": L, "C": C,
         "atr": [0.6] * n, "adx": [15.0] * n, "rsi": [25.0] * n,
         "bb_mid": [100.0] * n, "bb_up": [102.0] * n, "bb_lo": [98.0] * n}
    candles = [SimpleNamespace(start_ms=1_700_000_000_000 + k * 3_600_000, interval="60") for k in range(n)]
    ctx = MarketContext(symbol="TESTUSDT", timeframe="1h", candles=candles, spread_pct=0.02,
                        extra={"research": True})
    live = MarketContext(symbol="TESTUSDT", timeframe="1h", candles=candles, spread_pct=0.02)
    assert all(x.strategy_id != "range_reversion_mid" for x in TechnicalBot()._range_reversion(live, f, "FLAT"))
    sigs = TechnicalBot()._range_reversion(ctx, f, "FLAT")
    ids = {s.strategy_id: s for s in sigs}
    assert "range_reversion_mid" in ids
    s = ids["range_reversion_mid"]
    assert s.action.value == "AL" and float(s.stop_loss) < 97.4 and float(s.take_profit) == 100.0
    # güçlü trendde (ADX≥20) ya da üst ZD ters yöndeyken sinyal yok
    assert TechnicalBot()._range_reversion(ctx, {**f, "adx": [25.0] * n}, "FLAT") == []
    assert TechnicalBot()._range_reversion(ctx, f, "DOWN") == []


def test_htf_gate_blocks_counter_trend_and_weak_trend():
    from types import SimpleNamespace
    from app.bots import base
    from app.domain.signals import Action
    sig = lambda sid, act: SimpleNamespace(strategy_id=sid, action=act)
    ctx = SimpleNamespace(htf_candles=[object()] * 60)
    orig_t, orig_a = base.htf_trend, base.htf_adx
    try:
        base.htf_trend, base.htf_adx = (lambda c: "UP"), (lambda c: 30.0)
        out = base.htf_gate_filter(ctx, [sig("donchian_breakout", Action.AL), sig("donchian_breakout", Action.SAT),
                                         sig("range_reversion", Action.AL)], 25.0)
        assert [(s.strategy_id, s.action) for s in out] == [("donchian_breakout", Action.AL)]
        base.htf_adx = lambda c: 18.0
        out = base.htf_gate_filter(ctx, [sig("donchian_breakout", Action.AL), sig("range_reversion", Action.SAT)], 25.0)
        assert [s.strategy_id for s in out] == ["range_reversion"]
    finally:
        base.htf_trend, base.htf_adx = orig_t, orig_a
