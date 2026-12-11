from app.backtesting.engine import BacktestParams


def test_research_no_halt_flag_defaults_off():
    assert BacktestParams().research_no_halt is False
    assert BacktestParams(research_no_halt=True).research_no_halt is True
