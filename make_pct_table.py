# -*- coding: utf-8 -*-
"""눈금표 산출과 walk-forward 평가를 재현하는 도구.

고정 눈금표(rules.py의 pct_table)는 전체 역사 분포라 과거 평가가
표본 내가 된다. 이 도구는 원값 이력이 주어지면

1. 같은 방식(선형 보간)으로 눈금표를 다시 만들고,
2. 확장 윈도우(walk-forward)로 각 시점의 백분위를 그 시점 이전
   자료만으로 다시 잰다.

사용법:
    python3 make_pct_table.py history.csv
    python3 make_pct_table.py history.csv --walk-forward --min-history 60

입력 CSV 열: date,axis,value
  date  자료 시점 (오름차순, 축별로 따로 정렬 검사)
  axis  축 이름 (예: 인플레)
  value 그 시점의 원값. 공개 시점이 아니라 자료 시점이다. 발표
        지연은 입력 쪽에서 이미 반영돼 있어야 한다.

출력 JSON에는 입력 해시가 들어간다. 같은 입력이면 같은 표가 나온다.
원자료 이력 자체가 저장소에 없으면 과거 수치는 재현할 수 없다.
이 도구가 보장하는 것은 이력이 주어졌을 때의 산출이다.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
import sys
from datetime import date
from pathlib import Path

from rules import RULES, percentile_table, walk_forward_percentiles


def read_history(text: str) -> dict[str, list[tuple[date, float]]]:
    reader = csv.DictReader(io.StringIO(text))
    if reader.fieldnames is None:
        raise ValueError("CSV 헤더가 없습니다")
    headers = [h.strip() for h in reader.fieldnames]
    if set(headers) != {"date", "axis", "value"}:
        raise ValueError(
            f"CSV 열은 date,axis,value여야 합니다: {', '.join(headers)}"
        )
    by_axis: dict[str, list[tuple[date, float]]] = {}
    for line, raw in enumerate(reader, start=2):
        if raw is None or all(not (v or "").strip() for v in raw.values()):
            continue
        try:
            day = date.fromisoformat((raw.get("date") or "").strip())
            axis = (raw.get("axis") or "").strip()
            value = float(raw["value"])
        except (TypeError, ValueError) as exc:
            raise ValueError(f"CSV {line}행: {exc}") from exc
        if not axis:
            raise ValueError(f"CSV {line}행: axis가 비었습니다")
        if not math.isfinite(value):
            # [v29.62] 'nan'·'inf' 도 float() 를 통과한다. 그대로 두면 눈금표
            #   정렬과 보간이 조용히 깨진다.
            raise ValueError(f"CSV {line}행: value가 유한한 숫자가 아닙니다")
        by_axis.setdefault(axis, []).append((day, value))
    if not by_axis:
        raise ValueError("자료가 없습니다")
    for axis, rows in by_axis.items():
        for prev, cur in zip(rows, rows[1:]):
            if cur[0] <= prev[0]:
                raise ValueError(
                    f"{axis}: 날짜가 strictly increasing이어야 합니다: "
                    f"{prev[0]} → {cur[0]}"
                )
    return by_axis


def build_report(text: str, *, walk_forward: bool, min_history: int) -> dict:
    by_axis = read_history(text)
    report: dict = {
        "input_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "rules_sha256": RULES.sha256,
        "axes": {},
    }
    for axis, rows in sorted(by_axis.items()):
        values = [v for _, v in rows]
        entry: dict = {
            "n": len(values),
            "start": rows[0][0].isoformat(),
            "end": rows[-1][0].isoformat(),
            "table": {
                str(int(p) if float(p).is_integer() else p): v
                for p, v in percentile_table(values).items()
            },
        }
        # 현재 고정 표와 다르면 그 사실을 숨기지 않는다.
        fixed = RULES.pct_table_dict.get(axis)
        if fixed is not None:
            entry["matches_fixed_table"] = all(
                abs(entry["table"][str(k)] - v) < 1e-9
                for k, v in fixed.items()
                if str(k) in entry["table"]
            )
        if walk_forward:
            pcts = walk_forward_percentiles(values, min_history=min_history)
            entry["walk_forward"] = [
                {"date": day.isoformat(), "value": value, "percentile": pct}
                for (day, value), pct in zip(rows, pcts)
            ]
        report["axes"][axis] = entry
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="눈금표 산출·walk-forward 재현")
    parser.add_argument("input", type=Path, help="date,axis,value CSV")
    parser.add_argument("--walk-forward", action="store_true",
                        help="확장 윈도우 백분위까지 출력")
    parser.add_argument("--min-history", type=int, default=60,
                        help="walk-forward 최소 표본 (기본 60)")
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args(argv)
    try:
        text = args.input.read_text(encoding="utf-8-sig")
        report = build_report(
            text, walk_forward=args.walk_forward,
            min_history=args.min_history,
        )
    except (OSError, ValueError) as exc:
        print(f"눈금표 산출 실패: {exc}", file=sys.stderr)
        return 2
    out = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True)
    print(out)
    if args.output is not None:
        args.output.write_text(out + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
