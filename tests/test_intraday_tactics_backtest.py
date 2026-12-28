"""分时做T战术层回测指标测试（spec 63 §12）。"""
from client.services.intraday_tactics_backtest import evaluate_cases


def _case(day, prices, nxt):
    return {"date": day, "next_return_pct": nxt,
            "intra": {"prices": prices, "avg_prices": prices,
                      "amounts": [1000.0 + i for i in range(len(prices))],
                      "pre_close": prices[0], "open": prices[0]}}


def test_evaluate_cases_outputs_required_metrics():
    cases = []
    for i in range(30):
        prices = [10.0 + j * (0.02 if i % 2 == 0 else -0.02) for j in range(80)]
        cases.append(_case(f"2026-01-{i + 1:02d}", prices, 0.5 if i % 2 == 0 else -0.5))
    result = evaluate_cases(cases, purge=2)
    assert result["days"] == 30
    assert {"style_stats", "texture_stats", "train", "test", "passed"} <= set(result)
    assert result["style_stats"]
    assert result["texture_stats"]
    assert result["train"]["count"] >= 0
    assert result["test"]["count"] >= 0
