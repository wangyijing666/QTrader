"""QMT 成交与券商实收流水的对账验收。"""
from datetime import date
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest

from client.services.broker_settlement import SettlementTrade, load_trades, save_trades
from client.services.db_pool import execute_write
from client.services.qmt_broker_cash import reconcile_exports


def _write_exports(directory: Path, account: str, *, extra_sale: bool = False) -> None:
    """按终端实际导出的两种表头生成测试记录。"""
    stock = directory / "Stock"
    stock.mkdir()
    deals = (
        "资金账号,证券市场,证券代码,证券名称,成交编号,操作,成交价格,成交数量,成交日期,成交时间,手续费,成交金额\n"
        f"{account},SH,603533,掌阅科技,A,买入,29.00,400,20261116,10:42:19,3.48,11600.00\n"
        f"{account},SH,603533,掌阅科技,B,卖出,26.20,400,20261117,13:56:57,7.44,10480.00\n"
    )
    if extra_sale:
        deals += f"{account},SH,603178,圣龙股份,C,卖出,14.54,100,20261117,14:10:29,5.00,1454.00\n"
    (stock / "Deal.csv").write_text(deals, encoding="gb18030")
    cash = (
        "资金账号\t发生日期\t发生时间\t流水序号\t业务名称\t发生金额\t剩余金额\t币种\t证券代码\n"
        f"{account}\t20261116\t19:17:32\t1\t证券买入\t-11605.120\t36393.27\t人民币\t\n"
        f"{account}\t20261117\t19:13:59\t2\t证券卖出\t10469.660\t46862.93\t人民币\t\n"
    )
    (directory / "FundFlow.txt").write_text(cash.rstrip("\n"), encoding="gb18030")


def test_qmt_exports_reconcile_actual_cash_and_replay_safely(tmp_path: Path) -> None:
    """盘后实扣费用按分入账，重扫无变更，既有分项凭证仍可读取。"""
    account = f"test-qmt-cash-{uuid4().hex}"
    day = date(2026, 11, 17)
    _write_exports(tmp_path, account)
    detailed = [SettlementTrade(
        day.isoformat(), "603533.SH", "", "卖出", 400,
        Decimal("10480"), Decimal("10.34"), Decimal("5"), Decimal("5.24"), Decimal("0.10"), None,
    )]
    try:
        assert reconcile_exports(tmp_path, account, day) == 2
        assert reconcile_exports(tmp_path, account, day) == 0
        trades = load_trades(account, day.isoformat())["603533.SH"]
        assert [(trade.fees, trade.commission) for trade in trades] == [(Decimal("10.34"), None), (Decimal("5.12"), None)]

        save_trades(account, detailed)

        assert reconcile_exports(tmp_path, account, day) == 0
        assert load_trades(account, day.isoformat())["603533.SH"][0] == detailed[0]
    finally:
        execute_write("DELETE FROM broker_settlement_day WHERE account_id=%s", (account,))


def test_qmt_exports_leave_unlabelled_multi_stock_cash_pending(tmp_path: Path) -> None:
    """同日同方向有两只股票时，无股票代码的入账不能自动分配。"""
    account = f"test-qmt-cash-{uuid4().hex}"
    day = date(2026, 11, 17)
    _write_exports(tmp_path, account, extra_sale=True)
    try:
        assert reconcile_exports(tmp_path, account, day) == 1
        trades = load_trades(account, day.isoformat())["603533.SH"]
        assert [trade.day for trade in trades] == ["2026-11-16"]
    finally:
        execute_write("DELETE FROM broker_settlement_day WHERE account_id=%s", (account,))


@pytest.mark.parametrize("change", ["other-account", "truncated", "duplicate", "conflicting"])
def test_qmt_exports_reject_unsafe_cash_and_deduplicate(tmp_path: Path, change: str) -> None:
    """隔离其他账号，拒绝半写文件与冲突流水，重叠快照只入账一次。"""
    account = f"test-qmt-cash-{uuid4().hex}"
    day = date(2026, 11, 17)
    _write_exports(tmp_path, account)
    cash = tmp_path / "FundFlow.txt"
    content = cash.read_text(encoding="gb18030")
    if change == "other-account":
        cash.write_text(content.replace(account, account + "-other"), encoding="gb18030")
    elif change == "truncated":
        cash.write_bytes(cash.read_bytes().rsplit(b"\t", 2)[0])
    else:
        copy = tmp_path / "old_stkFundFlow.txt"
        copy.write_text(content.replace("10469.660", "10469.650") if change == "conflicting" else content,
                        encoding="gb18030")
    try:
        if change == "truncated":
            with pytest.raises(ValueError, match="不完整"):
                reconcile_exports(tmp_path, account, day)
            assert load_trades(account, day.isoformat()) == {}
        else:
            assert reconcile_exports(tmp_path, account, day) == {
                "other-account": 0, "duplicate": 2, "conflicting": 1,
            }[change]
    finally:
        execute_write("DELETE FROM broker_settlement_day WHERE account_id=%s", (account,))
