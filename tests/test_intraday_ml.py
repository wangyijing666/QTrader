"""个股详情 ML 拐点的行情对齐与只读 API 契约。"""
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock, call

import pandas as pd
import pytest
from flask import Flask

from client.app.market_api import market_bp
from client.services import intraday_ml
from client.services.report_dates import BEIJING

pytestmark = pytest.mark.unit


def test_minute_frame_uses_completed_session_bars_and_share_volume() -> None:
    raw = {
        "dates": ["20261119093100", "20261120093000", "20261120093100", "20261120093200"],
        "open": [10.0, 10.1, 10.1, 10.2], "high": [10.1, 10.2, 10.2, 10.3],
        "low": [9.9, 10.0, 10.0, 10.1], "close": [10.0, 10.1, 10.2, 10.3],
        "volume": [1, 2, 3, 4], "amount": [1000, 2020, 3060, 4120],
    }

    frame = intraday_ml._bar_frame("600519", raw, minute=True)
    today = intraday_ml._minute_session(frame, date(2026, 11, 20), cutoff=571)

    assert today["hhmm"].tolist() == ["09:31"]
    assert today["volume"].tolist() == [300.0]
    assert today["amount"].tolist() == [3060.0]


def test_cutoff_excludes_unfinished_bar() -> None:
    now = datetime(2026, 11, 20, 10, 30, 15, tzinfo=BEIJING)

    assert intraday_ml._completed_cutoff(date(2026, 11, 20), "1031", now) == 630
    assert intraday_ml._completed_cutoff(date(2026, 11, 19), "1500", now) == 900


def test_rank_batches_qmt_reads_and_ignores_other_sessions() -> None:
    codes = tuple(f"600{i:03d}.SH" for i in range(41))
    source = Mock()

    def bars(batch: list[str], period: str, count: int) -> dict:
        return {code: {"dates": ["20261119", "20261120"], "amount": [i + 1, 1000]}
                for i, code in enumerate(batch, start=codes.index(batch[0]))}

    source.get_unadjusted_bars.side_effect = bars

    result = intraday_ml._reference_amounts(source, codes, date(2026, 11, 19))

    assert source.get_unadjusted_bars.call_args_list == [call(list(codes[:40]), "1d", 5), call(list(codes[40:]), "1d", 5)]
    assert result[codes[0]] == 1.0
    assert result[codes[-1]] == 41.0
    assert intraday_ml._amount_rank(result, codes[0], 1000) == pytest.approx(1 / 41)
    assert intraday_ml._amount_rank(result, codes[-1], 1) == 1.0


def test_outside_training_pool_uses_real_prior_amount_and_keeps_probability(monkeypatch: pytest.MonkeyPatch) -> None:
    """池外股票的真实成交额加入参照截面，低于阈值时仍返回概率。"""
    code = "603178.SH"
    day, prior = date(2026, 11, 20), date(2026, 11, 19)
    pool = ("600519.SH", "600036.SH")
    calendar = Mock()
    calendar.verified_days.return_value.through.return_value = [prior, day]
    monkeypatch.setattr(intraday_ml, "get_calendar", lambda: calendar)
    bundle = Mock(universe=pool, config={"quality": {"min_bars_per_day": 2}}, buy_threshold=0.8, sell_threshold=0.9)
    monkeypatch.setattr(intraday_ml, "_load_models", lambda _path: bundle)
    source = Mock(spec=intraday_ml.QmtSharedSource)
    manager = Mock()
    manager.get_active.return_value = source
    monkeypatch.setattr(intraday_ml, "DataSourceManager", lambda: manager)

    def bars(dates: list[str], amount: float) -> dict:
        return {"dates": dates, "open": [10.0] * len(dates), "high": [10.1] * len(dates),
                "low": [9.9] * len(dates), "close": [10.0] * len(dates), "volume": [10.0] * len(dates),
                "amount": [amount] * len(dates)}

    minute = ["20261119093100", "20261119093200", "20261120093100", "20261120093200"]
    history = pd.bdate_range(end=prior, periods=21).strftime("%Y%m%d").tolist()

    def read(codes: list[str], period: str, _count: int) -> dict:
        if period == "1m":
            return {code: bars(minute, 150), intraday_ml._INDEX: bars(minute, 150)}
        if codes == [code]:
            return {code: bars(history, 150)}
        return {pool[0]: bars(["20261119"], 100), pool[1]: bars(["20261119"], 200)}

    source.get_unadjusted_bars.side_effect = read
    predict = Mock(return_value=(pd.DataFrame({"hhmm": ["09:32"], "buy_prob": [0.2], "sell_prob": [0.6]}),
                                 pd.DataFrame()))
    monkeypatch.setattr(intraday_ml, "_predict", predict)

    result = intraday_ml.get_intraday_ml_markers(code, day, "0932")

    assert predict.call_args.args[-1] == pytest.approx(2 / 3)
    assert result["in_training_pool"] is False and result["markers"] == []
    assert result["probability"]["points"] == [{"time": "09:32", "buy_prob": 0.2, "sell_prob": 0.6}]
    assert source.get_unadjusted_bars.call_args_list[-1] == call(list(pool), "1d", 5)


def test_outside_training_pool_rejects_missing_prior_amount() -> None:
    with pytest.raises(intraday_ml.IntradayMlUnavailable, match="上一交易日成交额"):
        intraday_ml._amount_rank({"600519.SH": 100.0}, "603178.SH", float("nan"))


def test_markers_api_passes_chart_date_and_minute(monkeypatch: pytest.MonkeyPatch) -> None:
    app = Flask(__name__)
    app.register_blueprint(market_bp, url_prefix="/api/local/market")
    observed: list[tuple[str, date, str]] = []

    def inference(code: str, trade_date: date, until: str) -> dict:
        observed.append((code, trade_date, until))
        return {"code": code, "trade_date": trade_date.isoformat(), "through": "10:31",
                "markers": [{"time": "10:15", "signal": "buy", "score": 0.85}],
                "probability": {"buy_threshold": 0.83, "sell_threshold": 0.88, "points": [
                    {"time": "10:15", "buy_prob": 0.85, "sell_prob": 0.12},
                    {"time": "10:31", "buy_prob": 0.42, "sell_prob": 0.35},
                ]}}

    monkeypatch.setattr(intraday_ml, "get_intraday_ml_markers", inference)
    client = app.test_client()
    endpoint = "/api/local/market/intraday-ml/markers"

    invalid = client.get(endpoint, query_string={"code": "600519.SH", "date": "2026-11-20", "until": "99:99"})
    response = client.get(endpoint, query_string={"code": "600519.SH", "date": "2026-11-20", "until": "1031"})

    assert invalid.status_code == 400
    assert observed == [("600519.SH", date(2026, 11, 20), "1031")]
    assert response.status_code == 200
    data = response.get_json()["data"]
    assert data["markers"][0] == {"time": "10:15", "signal": "buy", "score": 0.85}
    assert data["probability"]["points"][-1] == {"time": "10:31", "buy_prob": 0.42, "sell_prob": 0.35}


def test_prediction_retains_scores_without_any_threshold_candidates() -> None:
    day = date(2026, 11, 20)
    rows = pd.DataFrame({"code": ["600519", "600519"], "date": [pd.Timestamp(day)] * 2,
                         "minute": [571, 572], "hhmm": ["09:31", "09:32"]})
    bundle = Mock()
    bundle.config = {"quality": {"min_bars_per_day": 238}, "labels": {
        "zigzag_threshold": 0.02, "tolerance_bars": 3, "tolerance_price": 0.005,
    }, "signal": {"nms_bars": 3, "top_k": 1}}
    bundle.assemble_stock.return_value = rows
    bundle.features = ["d_amount_rank"]
    bundle.buy_threshold = 0.83
    bundle.sell_threshold = 0.88
    bundle.buy.predict.return_value = [0.1, 0.2]
    bundle.sell.predict.return_value = [0.4, 0.3]
    bundle.generate_signals.return_value = pd.DataFrame()

    scores, candidates = intraday_ml._predict(bundle, rows, rows, rows, day, 0.5)

    assert candidates.empty
    assert scores[["hhmm", "buy_prob", "sell_prob"]].to_dict("records") == [
        {"hhmm": "09:31", "buy_prob": 0.1, "sell_prob": 0.4},
        {"hhmm": "09:32", "buy_prob": 0.2, "sell_prob": 0.3},
    ]


def test_unsupported_symbol_does_not_load_model() -> None:
    with pytest.raises(intraday_ml.IntradayMlUnsupported, match="沪深"):
        intraday_ml.get_intraday_ml_markers("000001.SH", date(2026, 11, 20), "1500")


def test_model_digest_required(tmp_path: Path) -> None:
    """只处理预先信任、内容未发生变化的模型。"""
    path = tmp_path / "buy_model.txt"
    path.write_bytes(b"approved")
    approved = sha256(path.read_bytes()).hexdigest()
    with pytest.raises(intraday_ml.IntradayMlUnavailable):
        intraday_ml._trusted_text(tmp_path, "buy", "")
    assert intraday_ml._trusted_text(tmp_path, "buy", approved) == "approved"
    path.write_bytes(b"changed")
    with pytest.raises(intraday_ml.IntradayMlUnavailable):
        intraday_ml._trusted_text(tmp_path, "buy", approved)
