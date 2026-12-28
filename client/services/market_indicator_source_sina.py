"""在有截止时间的独立进程内读取 AkShare 新浪分钟线，并计数真实 HTTP 请求。"""
from __future__ import annotations

import json
import sys
from contextlib import redirect_stdout
from time import perf_counter
from typing import Any


def main(symbol: str, period: str) -> None:
    """隔离 AkShare 内部原生运行时，请求计数只统计发出的 HTTP 请求头。"""
    import akshare as ak

    request_count = 0

    def record(event: str, args: tuple[Any, ...]) -> None:
        nonlocal request_count
        if event == "http.client.send" and isinstance(args[1], bytes) and args[1].startswith(b"GET "):
            request_count += 1

    sys.addaudithook(record)
    started = perf_counter()
    with redirect_stdout(sys.stderr):
        data = ak.stock_zh_a_minute(symbol=symbol, period=period, adjust="")
    json.dump({"columns": list(data.columns), "rows": data.to_numpy().tolist(), "http_requests": request_count,
               "upstream_seconds": round(perf_counter() - started, 3)}, sys.stdout, ensure_ascii=False)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
