"""导入或离线复算已冻结的 Spec 119 强势行业报告。"""
from __future__ import annotations

import argparse
from pathlib import Path

from client.services.industry_replay_engine import compare, prepare_boards


def main() -> None:
    """使用现有归档目录导入一次，或分步复算。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("boards", "compare", "import"))
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    if args.stage == "import":
        from client.services.industry_replay import import_industry_replay

        print(import_industry_replay(args.root))
    else:
        job = prepare_boards if args.stage == "boards" else compare
        job(args.root)
        print("行业榜已复算" if args.stage == "boards" else "名单与收益已复算")


if __name__ == "__main__":
    main()
