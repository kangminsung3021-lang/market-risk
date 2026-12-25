# -*- coding: utf-8 -*-
"""지시 이행 로그 — 규칙을 실제로 따랐는지 숫자로 남긴다.

monitor.py는 지시만 낸다. "감정으로 바꾸지 못하게"의 실제 위험은
지시를 무시하는 사람 쪽에 있는데, 지금까지 그걸 기록하는 곳이
없었다. 이 모듈이 그 기록이다.

기록 방식
---------
* monitor.py가 실행마다 지역별 지시를 ``compliance.jsonl``에 한 줄씩
  덧붙인다. 같은 날 같은 지시면 다시 적지 않고, 지시가 바뀌면
  새 줄을 덧붙인다(옛 줄은 지우지 않는다).
* 실제 보유 비중은 사람이 아래 명령으로 기록한다.

      python3 compliance.py record --region US --actual 85
      python3 compliance.py record --region KR --actual 0 --reason "휴장"
      python3 compliance.py summary

* ``actual``이 비어 있는 줄은 '아직 기록 안 함'이다. 지시를 따랐다고
  간주하지 않는다. 요약은 기록된 줄만으로 이탈을 센다.

파일은 기본으로 저장소에 올리지 않는다(.gitignore). 실제 보유 비중이
공개 저장소에 올라가는 것은 배분 지시 공개와 다른 문제다. 올릴지는
사람이 정한다.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_PATH = BASE_DIR / "compliance.jsonl"
KST = timezone(timedelta(hours=9))
REGIONS = ("US", "KR")


def _check_alloc(name: str, value) -> float:
    value = float(value)
    if not math.isfinite(value) or not (0.0 <= value <= 100.0):
        raise ValueError(f"{name}은 0~100 사이 숫자여야 합니다: {value!r}")
    return value


def read_entries(path: str | Path = DEFAULT_PATH) -> list[dict]:
    """JSONL을 읽는다. 파일이 없으면 빈 목록, 깨진 줄은 오류로 알린다."""
    path = Path(path)
    if not path.exists():
        return []
    entries = []
    for lineno, line in enumerate(
        path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path} {lineno}행이 JSON이 아닙니다: {exc}") from exc
        if not isinstance(entry, dict):
            raise ValueError(f"{path} {lineno}행이 객체가 아닙니다")
        entries.append(entry)
    return entries


def _append(path: Path, entry: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")
        f.flush()
        try:
            os.fsync(f.fileno())
        except OSError:
            pass


def append_instruction(
    date: str,
    region: str,
    instructed: float,
    *,
    target: float | None = None,
    prev_exec: float | None = None,
    score: float | None = None,
    rules_sha256: str | None = None,
    path: str | Path = DEFAULT_PATH,
) -> bool:
    """오늘 지시를 기록한다. 같은 날 같은 지시면 False(중복 아님)."""
    if region not in REGIONS:
        raise ValueError(f"region은 {REGIONS} 중 하나여야 합니다: {region!r}")
    instructed = _check_alloc("instructed", instructed)
    path = Path(path)
    carried = None
    for entry in reversed(read_entries(path)):
        if entry.get("date") == date and entry.get("region") == region:
            if entry.get("instructed") == instructed:
                return False
            # [v29.62] 같은 날 지시가 바뀌었는데 실제 보유가 이미 기록돼
            #   있으면 그 값을 새 줄에 넘긴다. 전에는 새 줄이 actual 없이
            #   붙어 그날이 '미기록'으로 세였다. 차이는 새 지시 기준으로 잰다.
            if entry.get("actual") is not None:
                carried = float(entry["actual"])
            break
    _append(path, {
        "date": date,
        "region": region,
        "instructed": instructed,
        "target": target,
        "prev_exec": prev_exec,
        "score": score,
        "rules_sha256": rules_sha256,
        "actual": carried,
        "diff_pp": None if carried is None else round(carried - instructed, 4),
        "reason": None if carried is None else "지시 변경 전에 기록한 실제 보유",
        "recorded_at": datetime.now(KST).isoformat(timespec="seconds"),
    })
    return True


def record_actual(
    date: str,
    region: str,
    actual: float,
    *,
    reason: str | None = None,
    path: str | Path = DEFAULT_PATH,
) -> dict:
    """실제 보유 비중을 기록한다. 그날 지시 줄이 있어야 한다.

    옛 줄을 고치지 않고 actual이 채워진 새 줄을 덧붙인다. 기록을
    사후에 조용히 바꾸는 경로를 만들지 않기 위해서다.
    """
    if region not in REGIONS:
        raise ValueError(f"region은 {REGIONS} 중 하나여야 합니다: {region!r}")
    actual = _check_alloc("actual", actual)
    path = Path(path)
    base = None
    for entry in reversed(read_entries(path)):
        if entry.get("date") == date and entry.get("region") == region:
            base = entry
            break
    if base is None:
        raise ValueError(
            f"{date} {region} 지시 기록이 없습니다. monitor.py를 먼저 돌리십시오"
        )
    entry = dict(base)
    entry["actual"] = actual
    entry["diff_pp"] = round(actual - float(base["instructed"]), 4)
    entry["reason"] = reason
    entry["recorded_at"] = datetime.now(KST).isoformat(timespec="seconds")
    _append(path, entry)
    return entry


def latest_entries(path: str | Path = DEFAULT_PATH) -> list[dict]:
    """(날짜, 지역)별 마지막 줄만. 요약은 이 기준으로 센다."""
    latest: dict[tuple, dict] = {}
    for entry in read_entries(path):
        latest[(entry.get("date"), entry.get("region"))] = entry
    return [latest[key] for key in sorted(latest, key=lambda k: (str(k[0]), str(k[1])))]


def summary(path: str | Path = DEFAULT_PATH) -> dict:
    """이행 요약. actual이 없는 줄은 '미기록'으로 따로 센다."""
    entries = latest_entries(path)
    recorded = [e for e in entries if e.get("actual") is not None]
    deviations = [
        e for e in recorded if abs(float(e.get("diff_pp") or 0.0)) > 0.0
    ]
    return {
        "instructions": len(entries),
        "recorded": len(recorded),
        "unrecorded": len(entries) - len(recorded),
        "deviation_days": len(deviations),
        "max_abs_diff_pp": (
            max(abs(float(e["diff_pp"])) for e in recorded) if recorded else None
        ),
        "adherence_rate": (
            (len(recorded) - len(deviations)) / len(recorded) if recorded else None
        ),
        # [v29.62] 첫 화면용: 지역별 가장 최근 지시와 실제 보유 차이.
        "latest": {
            rg: {k: e.get(k) for k in ("date", "instructed", "actual", "diff_pp")}
            for rg in REGIONS
            for e in [next((x for x in reversed(entries) if x.get("region") == rg), None)]
            if e is not None
        },
        # [v29.62] 지시 기준 평균 현금 비중(%). 이 부분은 단기 국채·MMF에 두면
        #   이자가 붙는다. 백테스트도 국채 3개월 금리를 붙인 결과를 함께 낸다.
        "avg_cash_pct": (
            round(sum(100.0 - float(e["instructed"]) for e in entries) / len(entries), 1)
            if entries else None
        ),
        "deviations": [
            {
                "date": e.get("date"), "region": e.get("region"),
                "instructed": e.get("instructed"), "actual": e.get("actual"),
                "diff_pp": e.get("diff_pp"), "reason": e.get("reason"),
            }
            for e in deviations
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="지시 이행 로그")
    parser.add_argument("--path", type=Path, default=DEFAULT_PATH)
    sub = parser.add_subparsers(dest="command", required=True)
    rec = sub.add_parser("record", help="실제 보유 비중 기록")
    rec.add_argument("--region", choices=REGIONS, required=True)
    rec.add_argument("--actual", type=float, required=True, help="실제 주식 비중(%)")
    rec.add_argument(
        "--date",
        default=datetime.now(KST).strftime("%Y-%m-%d"),
        help="지시 날짜 (기본: 오늘)",
    )
    rec.add_argument("--reason", default=None, help="지시와 다르게 한 이유")
    sub.add_parser("summary", help="이행 요약 출력")
    args = parser.parse_args(argv)
    try:
        if args.command == "record":
            entry = record_actual(
                args.date, args.region, args.actual,
                reason=args.reason, path=args.path,
            )
            print(json.dumps(entry, ensure_ascii=False, indent=2, sort_keys=True))
        else:
            print(json.dumps(
                summary(args.path), ensure_ascii=False, indent=2, sort_keys=True
            ))
    except (OSError, ValueError) as exc:
        print(f"이행 로그 실패: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
