"""从同批原始报价复算 Spec 119 大盘家数，并核验财联社交易日逐轮接续。"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import date, datetime, timedelta
from decimal import Decimal
import gzip
from hashlib import sha256
import json
from pathlib import Path
from typing import Any

from demo._verify_spec119_market import _market_points, _schema_context


def verify(day: date, origin: Path, folder: Path) -> dict[str, Any]:
    """修订仅追加到专用实采库，原发布时间仍可按原口径读回。"""
    _, archive = _schema_context(origin, day)
    from client.services.db_pool import execute_query, execute_write
    from client.services.impact_market import _intraday_market
    from client.services.impact_news_archive import read_impact_news
    from client.services.impact_storage import json_text, local, naive
    from client.services.report_dates import BEIJING
    from client.services.sector_rotation_intraday import CREATE_SLOT_REVISION, _read_slots, industry_sample, read_intraday
    from client.services.trading_calendar import get_calendar

    market_slots, news_slots = _market_points(day)
    calendar = get_calendar().verified_days()
    execute_write(CREATE_SLOT_REVISION)
    result: dict[str, Any] = {"archive": archive, "date": str(day), "focus": {}}
    for key in ("10:00", "14:30"):
        path = folder / f"qmt-{key.replace(':', '')}.json.gz"
        blob = path.read_bytes()
        batch = json.loads(gzip.decompress(blob))
        slot = datetime.fromisoformat(batch["slot"])
        assert slot.date() == day and slot.strftime("%H:%M") == key
        assert 0 <= (slot - datetime.fromisoformat(batch["batch_at"])).total_seconds() <= 45
        old = execute_query("SELECT published_at,payload_json FROM sector_rotation_intraday "
                            "WHERE trade_date=%s AND board_group='industry' AND slot=%s", (day, key))[0]
        original = json.loads(old["payload_json"])
        published = local(old["published_at"])
        universe = batch["universe"]
        assert len(universe) == len(set(universe))
        raw = batch["ticks"]
        ticks = {code: {**q, "time": int(datetime.fromisoformat(q["source_at"]).timestamp()) * 1000 if q["source_at"] else 0}
                 for code, q in raw.items()}
        mapping = {c: pair[1] for c, pair in batch["directory"].items() if pair[1]}
        rebuilt = industry_sample(slot, universe, ticks, mapping)
        assert original["benchmark"] and rebuilt["benchmark"]["code"] == original["benchmark"]["code"]
        for field in ("as_of", "return_pct"):
            assert rebuilt["benchmark"][field] == original["benchmark"][field]
        assert {k: v["sample_key"] for k, v in rebuilt["boards"].items()} == {k: v["sample_key"] for k, v in original["boards"].items()}
        exchanges: dict[str, Counter] = {market: Counter() for market in ("SH", "SZ", "BJ")}
        gaps: dict[str, str] = {}
        changed: list[str] = []
        times = []
        for c in universe:
            stats = exchanges[c.split(".")[1]]
            stats["candidate_count"] += 1
            q = raw.get(c, {})
            stamp = datetime.fromisoformat(q["source_at"]) if q.get("source_at") else None
            lag = (slot - stamp).total_seconds() if stamp else None
            fresh = lag is not None and 0 <= lag <= 120
            volume, price, previous = (q.get(k) for k in ("volume", "lastPrice", "lastClose"))
            if q.get("suspended") or (fresh and volume == 0):
                stats["zero_trade_count"] += 1
                gaps[c] = "停牌" if q.get("suspended") else "同窗零成交"
            elif not fresh or volume is None or volume < 0 or not price or price < 0:
                stats["missing_count"] += 1
                gaps[c] = "报价超过120秒" if lag is not None and lag > 120 else "缺可用报价"
            else:
                times.append(stamp)
                if q.get("amount") and q["amount"] > 0:
                    stats["amount_valid_count"] += 1
                    stats["amount_cny"] += Decimal(str(q["amount"]))
                if not previous or previous < 0:
                    stats["no_base_count"] += 1
                    gaps[c] = "无有效昨收"
                    continue
                last, close = (Decimal(format(value, ".15g")) for value in (price, previous))
                direction = "up_count" if last > close else "down_count" if last < close else "flat_count"
                stats[direction] += 1
                stats["valid_count"] += 1
                if "ST" in str(batch["directory"].get(c, [""])[0]).upper():
                    stats["valid_st"] += 1
                if last == close and price != previous:
                    changed.append(c)
        metric = rebuilt["coverage"]["impact_market"]
        before = original["coverage"]["impact_market"]
        for field in ("candidate_count", "valid_count", "amount_valid_count", "amount_cny", "up_count", "down_count",
                      "flat_count", "zero_trade_count", "no_base_count", "missing_count"):
            assert sum(v[field] for v in exchanges.values()) == metric[field], field
            if field not in ("up_count", "down_count", "flat_count"):
                assert before[field] == metric[field], field
        assert before["up_count"] - metric["up_count"] == metric["flat_count"] - before["flat_count"] == len(changed)
        assert metric["source_at"] == before["source_at"] == max(times).isoformat()
        assert all(s["valid_count"] * 10 >= s["candidate_count"] * 9 for s in exchanges.values())
        checksum = sha256(blob).hexdigest()
        rule = metric["calculation_version"]
        revised_at = datetime.now(BEIJING)
        execute_write("INSERT INTO sector_rotation_intraday_revision "
                      "(trade_date,slot,board_group,original_at,published_at,input_sha256,rule_version,payload_json) "
                      "VALUES (%s,%s,'industry',%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE slot=sector_rotation_intraday_revision.slot",
                      (day, key, old["published_at"], naive(revised_at), checksum, rule, json_text(rebuilt)))
        row = execute_query("SELECT published_at,JSON_CONTAINS(payload_json,CAST(%s AS JSON)) AS covers,"
                            "JSON_CONTAINS(CAST(%s AS JSON),payload_json) AS covered FROM sector_rotation_intraday_revision "
                            "WHERE trade_date=%s AND slot=%s AND board_group='industry' AND original_at=%s AND input_sha256=%s "
                            "AND rule_version=%s", (json_text(rebuilt), json_text(rebuilt), day, key, old["published_at"], checksum, rule))[0]
        revised_at = local(row["published_at"])
        assert row["covers"] == row["covered"] == 1
        assert key not in _read_slots(day, "industry", published - timedelta(microseconds=1))
        for cutoff, expected in ((published, before), (revised_at - timedelta(microseconds=1), before), (revised_at, metric)):
            view = read_intraday(day, "industry", key, "", None, now=cutoff, calendar=calendar)
            assert _intraday_market(view)["breadth"] == expected
        result["focus"][key] = {"input_sha256": checksum, "batch_at": batch["batch_at"], "original_at": published.isoformat(),
                                "revision_at": revised_at.isoformat(), "source_range": [min(times).isoformat(), max(times).isoformat()],
                                "exchanges": exchanges, "original": before, "corrected": metric, "benchmark": original["benchmark"],
                                "gaps": gaps, "binary_flat_codes": sorted(changed)}
    now = datetime.now(BEIJING)
    records = _read_slots(day, "industry", now)
    assert set(records) == {s.strftime("%H:%M") for s in market_slots}
    result["market_slots"] = {s: {"status": _intraday_market({**r, "slot": s})["status"],
                                  "benchmark": r.get("benchmark") is not None} for s, r in records.items()}
    news = read_impact_news(day, now)
    lines = (folder / "capture-market-news.log").read_text(encoding="utf-8-sig").splitlines()
    logs = {r["slot_at"]: r for r in (json.loads(line) for line in lines if line.startswith("{")) if "slot_at" in r}
    assert set(logs) == {s.isoformat() for s in news_slots}
    assert [s["slot_at"] for s in news["scans"]] == news_slots
    prior = None
    checks = []
    for s in news["scans"]:
        log = logs[s["slot_at"].isoformat()]
        assert log["first_id"] == s["head_id"] and log["observed_at"] == s["observed_at"].isoformat()
        assert s["status"] == log["status"] == "ready" and not s["identity_gaps"] and not s["reason"]
        assert s["covered_from"] <= s["observed_at"] and s["slot_at"] <= s["observed_at"] < s["slot_at"] + timedelta(minutes=5)
        assert bool(log["prior_seen"]) == bool(s["prior_seen"]) == (prior is not None)
        checks.append({"slot_at": s["slot_at"].isoformat(), "observed_at": log["observed_at"], "head": s["head_id"],
                       "previous_head": prior, "previous_seen": bool(s["prior_seen"]), "covered_from": s["covered_from"].isoformat()})
        prior = s["head_id"]
    assert news["coverage"]["complete"] and len(news["coverage"]["segments"]) == 1 and not news["coverage"]["identity_gaps"]
    result["news"] = {"scans": checks, "distinct_items": len(news["items"]), "coverage": news["coverage"]}
    return result


def main() -> None:
    """按冻结目录和指定日期独立复算，并保存所有市场及逐轮回执。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", required=True, type=date.fromisoformat)
    parser.add_argument("--origin", required=True, type=Path)
    parser.add_argument("--evidence", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    report = verify(args.date, args.origin, args.evidence)
    from client.services.impact_storage import json_text
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(json.loads(json_text(report)), ensure_ascii=False, indent=2), encoding="utf-8")
    print(report["archive"], len(report["market_slots"]), len(report["news"]["scans"]), "核验通过")


if __name__ == "__main__":
    main()
