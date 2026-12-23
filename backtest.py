# -*- coding: utf-8 -*-
"""market-risk 백테스트 단일 명령 진입점.

사용법:
    python3 backtest.py
    python3 backtest.py --input data/backtest_sample.csv
    python3 backtest.py --input my_history.csv --output result.json

API 키가 필요 없다. 입력 CSV와 규칙 파라미터의 SHA-256을 결과에
남기므로, 같은 입력과 같은 코드에서는 같은 결과가 나온다.

입력 열:
    date,price,score[,trend_cap,available_date,valid,buy_blocked,new_observation]

score는 그 날짜까지 공개된 자료로 계산한 붕괴 점수여야 한다.
available_date가 date보다 늦으면 미래 정보로 보고 거부한다.
배분은 다음 행까지의 가격 수익에만 적용된다.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from rules import RULES, load_rows, run_backtest

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_INPUT = BASE_DIR / "data" / "backtest_sample.csv"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="market-risk 고정 규칙 백테스트")
    parser.add_argument(
        "--input", type=Path, default=DEFAULT_INPUT,
        help="입력 CSV (기본: data/backtest_sample.csv)",
    )
    parser.add_argument(
        "--output", type=Path, default=None,
        help="결과 JSON을 저장할 경로. 없으면 표준출력으로만 낸다",
    )
    parser.add_argument(
        "--ledger", action="store_true",
        help="일별 원장까지 출력한다. 기본 출력은 요약만 낸다",
    )
    args = parser.parse_args(argv)

    try:
        rows, input_sha256 = load_rows(args.input)
        result = run_backtest(rows, RULES, input_sha256=input_sha256)
    except (OSError, ValueError) as exc:
        print(f"백테스트 실패: {exc}", file=sys.stderr)
        return 2

    output = result if args.ledger else {
        key: value for key, value in result.items() if key != "ledger"
    }
    text = json.dumps(output, ensure_ascii=False, indent=2, sort_keys=True)
    print(text)
    if args.output is not None:
        args.output.write_text(text + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
