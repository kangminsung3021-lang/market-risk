# -*- coding: utf-8 -*-
"""market-risk의 고정 배분 규칙과 재현 가능한 백테스트 엔진.

이 모듈은 네트워크·파일·환경변수를 읽지 않는다. 운영(monitor.py)과
백테스트(backtest.py)가 같은 순수 함수를 쓰므로, 검증한 규칙과 실제
지시에 쓰는 규칙이 갈라지지 않는다.

핵심 계약
---------
* 규칙 파라미터는 ``RuleParams`` 한 곳에만 있고 객체는 불변이다.
* 환경변수·CLI·설정 파일로 운영 규칙을 몰래 바꾸는 경로는 없다.
  실험용 파라미터를 만들 수는 있지만 결과에 전체 값과 해시를 남긴다.
* 신호는 해당 날짜까지 공개된 자료로만 만든다. ``available_date``가
  신호일보다 늦은 입력은 거부한다.
* 날짜 t 종가 뒤에 정한 배분은 t→t+1 구간 수익에만 적용한다.
  같은 날 가격 움직임을 신호로 잡아 같은 날 수익을 먹는 look-ahead를
  구조적으로 막는다.
* 배분 변경에는 회전율 비례 거래비용(수수료+슬리피지)을 부과한다.
* 운영과 백테스트의 배분 판정은 ``decide()`` 하나뿐이다. 무효·매수
  차단·간격 폐기·첫 실행·고착 차이 해소를 양쪽이 각자 구현하지 않는다.
* 승인된 규칙 해시(``APPROVED_PARAMS_SHA256``)와 실제 해시가 다르면
  테스트와 CI가 실패한다. 규칙을 바꾸려면 해시와 CHANGELOG를 함께
  바꿔야 한다.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import statistics
from dataclasses import asdict, dataclass, fields, replace
from datetime import date
from pathlib import Path
from typing import Mapping, Sequence


def _finite(name: str, value: float) -> float:
    value = float(value)
    if not math.isfinite(value):
        raise ValueError(f"{name}은(는) 유한한 숫자여야 합니다: {value!r}")
    return value


def _freeze(value):
    """덮어쓰기 값을 해시 가능한 불변 형태로 바꾼다(리스트 → 튜플)."""
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(v) for v in value)
    if isinstance(value, bool) or isinstance(value, int):
        return value
    if isinstance(value, float):
        return float(value)
    return value


def _thaw(value):
    if isinstance(value, tuple):
        return [_thaw(v) for v in value]
    return value


@dataclass(frozen=True)
class RuleParams:
    """운영 규칙의 단일 출처. 기본값이 곧 고정된 운영 규칙이다."""

    # 붕괴 점수 → 주식 비중(%) 곡선의 마디.
    alloc_points: tuple[tuple[float, float], ...] = (
        (0.0, 90.0),
        (20.0, 70.0),
        (40.0, 50.0),
        (60.0, 20.0),
        (80.0, 0.0),
        (100.0, 0.0),
    )
    alloc_step_pp: float = 5.0

    # 고정 백분위 눈금: 상위 20%(80백분위)부터 점수, 상위 1%에서 만점.
    pct_lo: float = 80.0
    pct_hi: float = 99.0

    # 히스테리시스: 이 폭 이상 바뀌는 신호는 같은 방향으로
    # confirmation_observations회 관측돼야 집행한다. 작은 변화는
    # 직전 실행 배분을 유지해 잦은 매매와 감정 개입을 막는다.
    hysteresis_band_pp: float = 15.0
    confirmation_observations: int = 2
    max_pending_gap_days: int = 4

    # 추세필터 캡(%). 자료가 불완전하면 전량 이탈/전량 허용으로
    # 단정하지 않고 부분 캡을 쓴다.
    # [v29.62] 전량 이탈 캡 0→25%. 평시 비용 대부분이 200일선 캡에서
    #   나왔다. 25%면 과거 하락 통과 수는 그대로(미국 15/15, 한국 22/26)이고
    #   평시 비용이 미국 연 −2.63→−2.10%p, 한국 −5.22→−3.71%p로 준다.
    #   대가로 미국 최대낙폭이 −21→−24%로 커진다(CHANGELOG v29.62).
    trend_cap_all_below: float = 25.0
    trend_cap_partial: float = 50.0
    trend_cap_incomplete: float = 50.0
    trend_cap_clear: float = 100.0

    # 거래비용: 편도 회전율 100%당 10bp(0.10%). 기존 검증 주석의
    # 거래비용 0.1%와 같은 값이다. 수수료와 슬리피지를 합친 값으로 본다.
    transaction_cost_bps: float = 10.0

    # 이력이 없을 때의 기준 배분(%). 운영 첫 실행은 목표를 바로 쓰지만,
    # 백테스트 시작 상태는 이 값으로 명시해 재현 가능하게 둔다.
    initial_allocation: float = 90.0

    # 고착 차이 해소: 밴드 미만이라도 stuck_gap_pp 이상 벌어진 상태가
    # 같은 방향으로 stuck_observations회 새 관측 연속되면 집행한다.
    # 배분 단위가 5%p라 밴드(15) 미만 차이는 5 또는 10뿐이다. 그래서
    # 기준은 10%p로 둔다 — 5%p 차이는 곡선 한 칸의 흔들림으로 보고
    # 영원히 집행하지 않는 쪽이 원래 설계 의도다. 10%p가 5회(거래일
    # 기준 약 1주) 지속되면 일시적 흔들림이 아니라 목표가 옮겨간
    # 것으로 본다. 이 값들은 백테스트로 최적화한 값이 아니다. 바꾸려면
    # 해시·CHANGELOG와 함께 바꾸고 근거를 남긴다.
    stuck_gap_pp: float = 10.0
    stuck_observations: int = 5

    # 백테스트 체결 시차(행 수). 신호일 종가 뒤에 정한 지시는 다음날
    # 아침에 체결되므로, 기본값 1은 지시가 다음 행 종가부터 포지션이
    # 되어 그 다음 구간 수익을 먹는 것으로 모사한다. 0으로 두면 옛
    # 방식(신호일 종가 체결)이다. 운영 지시 자체는 시차와 무관하다.
    execution_lag_rows: int = 1

    # ── 점수·가드에 닿는 상수 (전부 해시 안) ──────────────────────
    # 아래 값들은 예전에 monitor.py에 흩어져 있어 해시 밖이었다.
    # 눈금표·신선도 한도·핵심 티커를 몰래 바꿔도 해시가 그대로였다.
    # 이제 전부 여기 있고, monitor.py는 여기서 읽어 쓴다.

    # 고정 백분위 눈금표: (축, ((백분위, 원값), ...)). 전체 역사 분포.
    pct_table: tuple = (
        ("인플레", ((50, 2.8654), (60, 3.3408), (70, 3.9766), (80, 5.1978),
                    (85, 6.0790), (90, 7.3966), (95, 9.7904), (97, 10.9478),
                    (99, 12.7131), (100, 14.5923))),
        ("금융환경", ((50, -0.0270), (60, 0.0534), (70, 0.1590), (80, 0.3282),
                      (85, 0.5007), (90, 0.8791), (95, 1.3616), (97, 1.9069),
                      (99, 2.6497), (100, 3.7700))),
        ("자금시장", ((50, 0.1800), (60, 0.2400), (70, 0.3200), (80, 0.4200),
                      (85, 0.4900), (90, 0.5800), (95, 0.8700), (97, 1.1100),
                      (99, 1.6374), (100, 3.7300))),
        ("경상수지", ((50, -10408.0000), (60, -3948.7400), (70, -222.4000),
                      (80, 2900.5200), (85, 5419.5800), (90, 6468.8000),
                      (95, 10014.1500), (97, 14626.2480), (99, 23752.4700),
                      (100, 26802.4000))),
        ("원달러", ((50, 1.4649), (60, 3.6505), (70, 6.0856), (80, 7.9189),
                    (85, 9.0155), (90, 12.6604), (95, 17.1883), (97, 35.6406),
                    (99, 57.1741), (100, 89.8484))),
        ("주택가격", ((50, 2.0821), (60, 3.0646), (70, 4.6223), (80, 8.2783),
                      (85, 11.1575), (90, 14.0898), (95, 16.4104), (97, 17.1363),
                      (99, 19.7429), (100, 21.9355))),
        ("실질주가", ((50, 107.6737), (60, 121.0765), (70, 126.4499),
                      (80, 132.5885), (85, 138.1357), (90, 146.4587),
                      (95, 161.1232), (97, 180.2279), (99, 226.4118),
                      (100, 421.8000))),
        # [v29.65] 한국 금리과열 축의 두 재료. 산출: 국고채 3년 월평균의
        #   6개월 변화(%p, 1995-11~)와 코스피 365일 수익률(%, 1996-01~).
        ("국고채급등", ((50, -0.1230), (60, 0.0802), (70, 0.2600), (80, 0.4500), (85, 0.5832), (90, 0.7840), (95, 1.2400), (97, 1.7047), (99, 3.3500), (100, 5.4800))),
        ("코스피과열", ((50, 4.4379), (60, 9.1192), (70, 17.5557), (80, 28.5530), (85, 38.5432), (90, 49.0205), (95, 75.4150), (97, 114.1739), (99, 187.6861), (100, 229.2947))),
    )
    # 눈금표를 만든 표본 수와 단위. 화면 표시용이지만 표와 한 몸이다.
    pct_n: tuple = (
        ("인플레", 942), ("금융환경", 2850), ("자금시장", 6727),
        ("경상수지", 547), ("원달러", 547), ("주택가격", 475),
        ("실질주가", 546),
        ("국고채급등", 373), ("코스피과열", 7790),
    )
    pct_unit: tuple = (
        ("인플레", "개월"), ("금융환경", "주"), ("자금시장", "일"),
        ("경상수지", "개월"), ("원달러", "개월"), ("주택가격", "개월"),
        ("실질주가", "개월"),
        ("국고채급등", "개월"), ("코스피과열", "일"),
    )

    # 신선도 한도(캘린더 일수). 이보다 묵으면 결측으로 본다.
    # [v29.60] CPSPREAD(자금시장 축 = DCPF3M − DTB3)를 넣었다. 전에는
    #   목록에 없어 신선도 검사를 건너뛰었다. 두 일별 계열 중 하나만
    #   멈춰도 교집합 날짜가 멈추는데, 그 묵은 값으로 축이 계속 계산되고
    #   결측 가드(매수 차단)도 걸리지 않았다. 다른 일별 계열과 같은 10일.
    fred_max_age: tuple = (
        ("SP500", 10), ("VIXCLS", 10), ("T10Y2Y", 10), ("BAMLH0A0HYM2", 10),
        ("CPSPREAD", 10),
        ("NFCI", 21), ("ICSA", 21), ("WM2NS", 70), ("CPIAUCSL", 70),
        ("RSXFS", 70), ("PCEPILFE", 100), ("UMCSENT", 100), ("CP", 290),
    )
    td_max_age_days: int = 8

    # 추세 경계 근접 판정(표시·경고용, 배분 자체는 바꾸지 않는다).
    trend_near_ratio: float = 0.01
    trend_stale_days: int = 2

    # 핵심 티커 결측 가드. 전부 없으면 점수 무효, 일부 없으면 매수 차단.
    core_us: tuple = ("SPY", "QQQ", "VIXY")
    core_kr: tuple = ("EWY", "USD/KRW", "QQQ")

    # 한국 조기 재진입: 200일선 하회여도 50·20일선 동시 회복이면 캡 해제.
    kr_early_reentry_enabled: bool = True

    # 금융환경(NFCI) 축 축소 계수. 소급 구간이 길어 0.7배로 줄여 쓴다.
    nfci_axis_scale: float = 0.7

    # 종합점수 가중치. 붕괴만 배분에 닿고 거품·선행경보는 0이다.
    # 0이라는 사실 자체가 감시 대상이라 해시 안에 둔다.
    weight_crash: float = 1.0
    weight_bubble: float = 0.0
    weight_v4: float = 0.0

    # ── [v29.61] 단기 추세 캡·환율 복귀 판정·지역별 덮어쓰기 ─────────
    # 목적("흔적이 있는 위기는 일찍, 없는 위기는 늦게라도 줄인다")에 맞춰
    # 과거 하락 구간(미국 1972~ 15개, 한국 1995~ 26개, 반등 25% 기준)으로
    # 고른 값이다. 전부 통과에 맞춘 극단값 대신 한 칸 흔들어도 덜 무너지는
    # 쪽을 골랐다. 근거와 비교표는 CHANGELOG v29.61.
    #
    # short_trend_ma_days: 0이면 끈다. 켜면 추세 기준 지수가 전부 이 일수
    #   이동평균 아래일 때 캡을 short_trend_cap으로 더 낮춘다. monitor.py가
    #   이미 계산하는 20·50일선만 쓸 수 있다.
    short_trend_ma_days: int = 0
    short_trend_cap: float = 100.0
    # fx_reentry_gate: 켜면 원달러 월말환율이 3개월 전보다 낮을 때(원화가
    #   다시 강해지는 중) 환율 축 점수를 0으로 둔다. 전년 대비는 위기가
    #   끝난 뒤에도 1년 가까이 높게 남아(1998·2009) 복귀를 막았다.
    fx_reentry_gate: bool = False
    # [v29.63] 과열 증폭: 과열 카드 두 축의 평균이 heat_boost_threshold 이상인
    #   날에만 그 지역 고유 축의 점수 시작 백분위를 heat_boost_pct_lo로 낮춘다
    #   (붕괴 신호에 더 일찍 반응). 0이면 꺼짐. 과열이 낮은 날은 지금과 같다.
    #   한국만 켠다: 통과 22→24, 연수익·최대낙폭·평시 비용은 거의 같다.
    #   미국은 네 방식 모두 연수익이 낮아져 켜지 않는다(CHANGELOG v29.63).
    heat_boost_threshold: float = 0.0
    heat_boost_pct_lo: float = 70.0
    # [v29.65] 붕괴 축 결측 처리. 신선도 한도를 넘겨 결측이 된 축은
    #   0점(평온)이 아니라 max(마지막으로 잰 점수, missing_axis_floor)로 본다.
    #   50점이면 배분 상한이 35%라 결측 중에는 비중을 줄인다. 결측 중
    #   매수 차단은 그대로 두고, 미국 물가·금융환경이 빠졌을 때 직전 배분을
    #   묶던 '판단 보류'는 쓰지 않는다(위기 중에 팔지 못했다). 0이면 끈다.
    #   근거: 누락 14가지 방안 × 빈도·길이 9가지 × 지표 조합 × 미국·한국·
    #   다른 나라 6곳 시험에서 하락 통과와 최대낙폭이 가장 좋았다(CHANGELOG v29.65).
    missing_axis_floor: float = 50.0
    # [v29.65] 금리과열 축(한국만 켬): 국고채 3년 6개월 상승과 코스피 1년
    #   수익률이 **둘 다** 높을 때만 켜진다. 두 백분위 중 낮은 쪽을 그 지역의
    #   점수 시작·만점 백분위(과열 증폭 없이)로 점수화한다. 금리가 빠르게
    #   오르는데 주가가 비싸면 무너지기 쉽다(미국 1987과 같은 구도).
    #   한국 2026-02·2026-09 두 하락을 잡고, 흔들기 18가지에서 다른 위기를
    #   하나도 나쁘게 하지 않았다. 근거가 그 두 건이라 과적합 위험은 남는다
    #   (사용자 결정). 미국판은 평시 매도와 다른 나라 낙폭이 나빠져 기각.
    rate_heat_axis: bool = False
    # [v29.67] 월간 발표 계열의 신선도는 일수가 아니라 발표 일정으로 본다.
    #   (계열, 마감일): 관측월 m 다음 달(m+1) 값은 m+2월 마감일까지 나와야 한다.
    #   그날이 지나도 m이 최신이면 결측이다. 70일 한도는 미국 물가 발표 직전
    #   1~5일마다(2027년 8번) 묵은 값으로 판정해 가짜 매도를 냈다. BLS 발표는
    #   보통 10~14일이라 27일 마감이면 2주 가까이 늦어진 발표만 결측이 된다
    #   (2013·2025 정부 폐쇄 때의 실제 지연은 잡힌다).
    monthly_release_due: tuple = (("CPIAUCSL", 27),)
    # [v29.67] 한국 과열 값이 없으면 증폭을 켠 것으로 본다(결측을 평온으로
    #   읽지 않는다). 전에는 조용히 꺼졌다.
    heat_missing_boost: bool = False

    # 지역별 덮어쓰기: (지역, ((필드, 값), ...)). 배분·점수·추세 판정은
    # for_region(지역)이 돌려주는 규칙으로 한다. 기본 필드 값은 덮어쓰지
    # 않은 항목과 화면 표시 전용 축(실질주가 등)에 쓰인다.
    #   US: 만점 백분위 99→90, 금융환경 축 계수 0.7→1.0.
    #   KR: 만점 백분위 99→95, 환율 복귀 판정 켬.
    #   [v29.62] 한국 EWY 50일선 캡은 뺐다(사용자 결정). 2026년 하락을 보고
    #   고른 장치라 과적합에 가장 가깝고 평시 비용을 키웠다. 장치 자체는
    #   남겨 두되(short_trend_ma_days=0) 어느 지역에도 켜지 않는다.
    region_overrides: tuple = (
        ("US", (("pct_hi", 90.0), ("nfci_axis_scale", 1.0))),
        ("KR", (("pct_hi", 95.0),
                ("fx_reentry_gate", True),
                ("heat_boost_threshold", 80.0),
                ("rate_heat_axis", True),
                ("heat_missing_boost", True))),
    )

    def __post_init__(self) -> None:
        points = tuple((float(x), float(y)) for x, y in self.alloc_points)
        object.__setattr__(self, "alloc_points", points)
        if len(points) < 2:
            raise ValueError("alloc_points는 최소 두 마디가 필요합니다")
        if points[0][0] != 0.0 or points[-1][0] != 100.0:
            raise ValueError("alloc_points는 점수 0에서 시작해 100에서 끝나야 합니다")
        if any(b[0] <= a[0] for a, b in zip(points, points[1:])):
            raise ValueError("alloc_points의 점수는 strictly increasing이어야 합니다")
        if any(not (0.0 <= y <= 100.0) for _, y in points):
            raise ValueError("alloc_points의 배분은 0~100%여야 합니다")
        if any(b[1] > a[1] for a, b in zip(points, points[1:])):
            raise ValueError("위험 점수가 오를 때 주식 비중이 늘 수 없습니다")

        numeric = (
            "alloc_step_pp", "pct_lo", "pct_hi", "hysteresis_band_pp",
            "trend_cap_all_below", "trend_cap_partial",
            "trend_cap_incomplete", "trend_cap_clear",
            "transaction_cost_bps", "initial_allocation",
        )
        for name in numeric:
            _finite(name, getattr(self, name))
        if self.alloc_step_pp <= 0:
            raise ValueError("alloc_step_pp는 양수여야 합니다")
        if not (0.0 <= self.pct_lo < self.pct_hi <= 100.0):
            raise ValueError("pct_lo < pct_hi이고 둘 다 0~100이어야 합니다")
        if not (0.0 < self.hysteresis_band_pp <= 100.0):
            raise ValueError("hysteresis_band_pp는 0 초과 100 이하여야 합니다")
        if self.confirmation_observations < 1:
            raise ValueError("confirmation_observations는 1 이상이어야 합니다")
        if self.max_pending_gap_days < 0:
            raise ValueError("max_pending_gap_days는 음수일 수 없습니다")
        for name in (
            "trend_cap_all_below", "trend_cap_partial",
            "trend_cap_incomplete", "trend_cap_clear", "initial_allocation",
        ):
            if not (0.0 <= getattr(self, name) <= 100.0):
                raise ValueError(f"{name}은(는) 0~100%여야 합니다")
        if self.transaction_cost_bps < 0:
            raise ValueError("transaction_cost_bps는 음수일 수 없습니다")
        _finite("stuck_gap_pp", self.stuck_gap_pp)
        if self.stuck_gap_pp <= 0:
            raise ValueError("stuck_gap_pp는 양수여야 합니다")
        # stuck_gap_pp가 밴드 이상이면 고착 해소는 발동하지 않는다.
        # 밴드를 좁힌 실험 파라미터까지 막지는 않는다. 운영 기본값은
        # 10 < 15라 발동한다.
        if self.stuck_observations < 1:
            raise ValueError("stuck_observations는 1 이상이어야 합니다")
        if self.execution_lag_rows < 0:
            raise ValueError("execution_lag_rows는 음수일 수 없습니다")
        # 눈금표는 축마다 백분위·원값이 함께 오름차순이어야 보간이 성립한다.
        for axis, points in self.pct_table:
            pts = tuple((float(k), float(v)) for k, v in points)
            if len(pts) < 2:
                raise ValueError(f"pct_table[{axis}]는 최소 두 마디가 필요합니다")
            if any(b[0] <= a[0] for a, b in zip(pts, pts[1:])):
                raise ValueError(f"pct_table[{axis}]의 백분위는 오름차순이어야 합니다")
            if any(b[1] < a[1] for a, b in zip(pts, pts[1:])):
                raise ValueError(f"pct_table[{axis}]의 원값은 내림차순일 수 없습니다")
        for name, pairs in (("fred_max_age", self.fred_max_age),
                            ("pct_n", self.pct_n)):
            for key, value in pairs:
                if float(value) <= 0:
                    raise ValueError(f"{name}[{key}]는 양수여야 합니다")
        if self.td_max_age_days <= 0 or self.trend_stale_days < 0:
            raise ValueError("신선도 한도는 양수여야 합니다")
        _finite("trend_near_ratio", self.trend_near_ratio)
        _finite("nfci_axis_scale", self.nfci_axis_scale)
        if not self.core_us or not self.core_kr:
            raise ValueError("core_us/core_kr은 비어 있을 수 없습니다")
        if self.short_trend_ma_days not in (0, 20, 50):
            raise ValueError("short_trend_ma_days는 0, 20, 50 중 하나여야 합니다")
        _finite("heat_boost_threshold", self.heat_boost_threshold)
        _finite("heat_boost_pct_lo", self.heat_boost_pct_lo)
        if not (0.0 <= self.heat_boost_threshold <= 100.0):
            raise ValueError("heat_boost_threshold는 0~100이어야 합니다")
        if not (0.0 <= self.heat_boost_pct_lo < self.pct_hi):
            raise ValueError("heat_boost_pct_lo는 0 이상, pct_hi 미만이어야 합니다")
        for _sid, _due in self.monthly_release_due:
            if not (1 <= int(_due) <= 28):
                raise ValueError("monthly_release_due의 마감일은 1~28이어야 합니다")
        _finite("missing_axis_floor", self.missing_axis_floor)
        if not (0.0 <= self.missing_axis_floor <= 100.0):
            raise ValueError("missing_axis_floor는 0~100이어야 합니다")
        _finite("short_trend_cap", self.short_trend_cap)
        if not (0.0 <= self.short_trend_cap <= 100.0):
            raise ValueError("short_trend_cap은 0~100%여야 합니다")
        overrides = tuple(
            (str(region), tuple((str(k), _freeze(v)) for k, v in pairs))
            for region, pairs in self.region_overrides
        )
        object.__setattr__(self, "region_overrides", overrides)
        names = {f.name for f in fields(self)} - {"region_overrides"}
        seen = set()
        for region, pairs in overrides:
            if region not in ("US", "KR"):
                raise ValueError(f"region_overrides의 지역은 US/KR만 됩니다: {region}")
            if region in seen:
                raise ValueError(f"region_overrides에 {region}이 두 번 있습니다")
            seen.add(region)
            for key, _ in pairs:
                if key not in names:
                    raise ValueError(f"region_overrides[{region}]에 알 수 없는 필드: {key}")
            self.for_region(region)   # 덮어쓴 결과도 같은 검사를 통과해야 한다

    @classmethod
    def from_mapping(cls, values: Mapping[str, object]) -> "RuleParams":
        """알 수 없는 키를 거부한다.

        오타 난 설정이 조용히 무시되거나, 반대로 문서에 없는 수동
        개입 스위치가 생기는 것을 막기 위해서다.
        """
        allowed = {f.name for f in fields(cls)}
        unknown = sorted(set(values) - allowed)
        if unknown:
            raise ValueError(f"알 수 없는 규칙 파라미터: {', '.join(unknown)}")
        data = dict(values)
        if "alloc_points" in data:
            data["alloc_points"] = tuple(tuple(p) for p in data["alloc_points"])  # type: ignore[arg-type]
        if "pct_table" in data:
            raw = data["pct_table"]
            items = raw.items() if isinstance(raw, Mapping) else raw
            data["pct_table"] = tuple(
                (axis, tuple(tuple(p) for p in points)) for axis, points in items
            )
        for name in ("pct_n", "pct_unit", "fred_max_age", "monthly_release_due"):
            if name in data:
                raw = data[name]
                items = raw.items() if isinstance(raw, Mapping) else raw
                data[name] = tuple(tuple(p) for p in items)
        for name in ("core_us", "core_kr"):
            if name in data:
                data[name] = tuple(data[name])  # type: ignore[arg-type]
        if "region_overrides" in data:
            raw = data["region_overrides"]
            items = raw.items() if isinstance(raw, Mapping) else raw
            data["region_overrides"] = tuple(
                (region, tuple((pairs.items() if isinstance(pairs, Mapping) else pairs)))
                for region, pairs in items
            )
        return cls(**data)  # type: ignore[arg-type]

    def to_dict(self) -> dict:
        data = asdict(self)
        data["alloc_points"] = [list(p) for p in self.alloc_points]
        data["pct_table"] = {
            axis: [[k, v] for k, v in points] for axis, points in self.pct_table
        }
        data["pct_n"] = dict(self.pct_n)
        data["pct_unit"] = dict(self.pct_unit)
        data["fred_max_age"] = dict(self.fred_max_age)
        data["monthly_release_due"] = dict(self.monthly_release_due)
        data["core_us"] = list(self.core_us)
        data["core_kr"] = list(self.core_kr)
        data["region_overrides"] = {
            region: {k: _thaw(v) for k, v in pairs}
            for region, pairs in self.region_overrides
        }
        return data

    def for_region(self, region: str) -> "RuleParams":
        """지역 규칙. 덮어쓰기가 없는 지역은 기본 규칙 그대로다."""
        pairs = dict(self.region_overrides).get(region, ())
        data = dict(pairs)
        if not data and not self.region_overrides:
            return self
        return replace(self, region_overrides=(), **data)

    # monitor.py가 dict 모양으로 읽는 편의 접근자. 값의 출처는 위 필드다.
    @property
    def pct_table_dict(self) -> dict:
        return {axis: dict(points) for axis, points in self.pct_table}

    @property
    def fred_max_age_dict(self) -> dict:
        return dict(self.fred_max_age)

    @property
    def sha256(self) -> str:
        raw = json.dumps(
            self.to_dict(), ensure_ascii=False, sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()


# 운영에서 쓰는 고정 파라미터. 바꾸려면 코드 변경과 백테스트 재실행이
# 필요하고, 결과의 params_sha256이 달라져 변경 사실이 드러난다.
RULES = RuleParams()

# 승인된 운영 규칙의 해시. 규칙 값을 바꾸면 이 상수와 CHANGELOG.md의
# 기록을 함께 바꿔야 테스트·CI가 통과한다. 해시만 몰래 바꾸는 것도
# 테스트가 리터럴 값으로 다시 고정하므로 드러난다.
APPROVED_PARAMS_SHA256 = "8cad546e8c344d7d927ead41aacf97bf615a8260a8c292347b9e1ee7acb74369"


def clip(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, _finite("value", value)))


def alloc_from_score(score: float, params: RuleParams = RULES) -> float:
    """붕괴 점수를 주식 비중(%)으로 바꾼다. 기존 alloc()과 같은 식."""
    s = clip(score, 0.0, 100.0)
    points = params.alloc_points
    stock = points[-1][1]
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        if s <= x1:
            stock = y0 + (s - x0) / (x1 - x0) * (y1 - y0)
            break
    # [v29.62] 반올림 규칙을 명시한다: 가장 가까운 칸, 정확히 가운데면
    #   **낮은 비중 쪽**. 전에는 round()의 은행가 반올림이라 점수 45는
    #   40%로, 55는 30%로 가운데 처리 방향이 오락가락했다.
    step = params.alloc_step_pp
    q = stock / step
    lower = math.floor(q + 1e-9)
    return (lower + 1 if q - lower > 0.5 + 1e-9 else lower) * step


def apply_hysteresis(
    prev_exec: float,
    prev_dir: int,
    target: float,
    *,
    new_observation: bool = True,
    params: RuleParams = RULES,
) -> tuple[float, int, float | None]:
    """히스테리시스/2일 확인. ``(실행 배분, 대기 방향, 대기 목표)``.

    기존 two_day()의 의미를 그대로 옮겼다.

    * 밴드(기본 15%p) 미만 변화: 직전 실행 배분 유지, 대기 취소.
    * 밴드 이상 첫 신호: 집행하지 않고 방향만 기록.
    * 같은 방향 신호가 confirmation_observations회째: 목표 집행.
    * 새 관측이 아니면(휴장일 등 같은 자료 반복) 확인 횟수를 세지 않는다.

    현재 운영 규칙의 확인 횟수는 2다. 이 함수는 그 경우 기존 동작과
    동일하다. 확인 횟수가 3 이상이면 prev_dir만으로 횟수를 셀 수 없어
    조용히 틀리게 동작하므로, 그 경우 ``decide()``를 쓰라고 거부한다.
    운영·백테스트의 실제 판정은 ``decide()`` 하나다.
    """
    if params.confirmation_observations > 2:
        raise ValueError(
            "confirmation_observations>=3에서는 apply_hysteresis로 횟수를 "
            "셀 수 없습니다. decide()를 쓰십시오"
        )
    prev_exec = _finite("prev_exec", prev_exec)
    target = _finite("target", target)
    if prev_dir not in (-1, 0, 1):
        raise ValueError("prev_dir은 -1, 0, 1 중 하나여야 합니다")
    if not new_observation:
        return prev_exec, prev_dir, (target if prev_dir else None)
    if abs(target - prev_exec) >= params.hysteresis_band_pp:
        direction = -1 if target < prev_exec else 1
        if prev_dir == direction and params.confirmation_observations <= 2:
            return target, 0, None
        return prev_exec, direction, target
    return prev_exec, 0, None


@dataclass(frozen=True)
class Decision:
    """decide()의 결과. 다음 관측에 그대로 넘길 상태까지 포함한다."""

    exec_alloc: float
    pending_dir: int = 0
    pending_count: int = 0
    pending_target: float | None = None
    stuck_dir: int = 0
    stuck_count: int = 0
    reason: str = ""
    buy_blocked_applied: bool = False


def decide(
    prev_exec: float,
    target: float,
    *,
    pending_dir: int = 0,
    pending_count: int = 0,
    stuck_dir: int = 0,
    stuck_count: int = 0,
    valid: bool = True,
    buy_blocked: bool = False,
    new_observation: bool = True,
    first_run: bool = False,
    gap_days: int | None = None,
    params: RuleParams = RULES,
) -> Decision:
    """배분 판정의 단일 출처. 운영과 백테스트가 이 함수만 부른다.

    입력 준비(점수·캡·결측 목록·이력에서 prev 값 꺼내기)는 호출자가
    하고, 상태 전이는 전부 여기서 한다.

    * ``gap_days``: 직전 관측과의 달력 간격. None(날짜를 못 읽음),
      음수, ``max_pending_gap_days`` 초과면 '연속 관측' 전제가 깨진
      것으로 보고 대기·고착 카운트를 버린다. 보유 배분은 유지한다.
      백테스트 첫 행처럼 간격 개념이 없으면 호출자가 간격 안의 값을
      넘긴다.
    * ``valid=False``: 점수 무효. 지시 없이 직전 배분 유지, 대기·고착
      취소. 신뢰할 수 없는 목표로 카운트를 쌓지 않는다.
    * ``first_run=True``: 비교할 이력이 없다. 2일 확인은 '어제 대비
      급변'을 거르는 장치라 적용 대상이 아니므로 목표를 바로 쓴다.
      단 매수 차단은 그대로 걸린다(아래).
    * 밴드 이상 변화: 같은 방향 ``confirmation_observations``회 새
      관측에서 집행. 새 관측이 아니면(휴장일 반복) 세지 않는다.
    * 밴드 미만이지만 ``stuck_gap_pp`` 이상: 같은 방향으로
      ``stuck_observations``회 새 관측 지속되면 집행(고착 해소).
      그보다 작은 차이는 곡선 한 칸 흔들림으로 보고 유지한다.
    * ``buy_blocked``: 결측 상태의 목표는 위험이 과소평가된 값이다.
      비중 확대 집행을 막고, 매수 방향 대기·고착 카운트를 집행 여부와
      무관하게 취소한다. 차단이 풀린 날 곧바로 '확인 완료'가 되는
      우회를 막기 위해서다. 매도 방향은 유지한다 — 결측이어도
      방어는 지연 없이 진행돼야 한다.
    """
    prev_exec = _finite("prev_exec", prev_exec)
    target = _finite("target", target)
    for name, direction in (("pending_dir", pending_dir), ("stuck_dir", stuck_dir)):
        if direction not in (-1, 0, 1):
            raise ValueError(f"{name}은 -1, 0, 1 중 하나여야 합니다")
    if pending_count < 0 or stuck_count < 0:
        raise ValueError("카운트는 음수일 수 없습니다")
    if pending_dir == 0:
        pending_count = 0
    if stuck_dir == 0:
        stuck_count = 0

    # 간격 폐기. first_run이면 버릴 대기가 애초에 없으므로 건너뛴다.
    if not first_run and (
        gap_days is None or gap_days < 0 or gap_days > params.max_pending_gap_days
    ):
        pending_dir = pending_count = 0
        stuck_dir = stuck_count = 0

    if not valid:
        return Decision(prev_exec, reason="invalid_hold")

    if first_run:
        exec_alloc, reason = target, "first_run"
        pending_dir = pending_count = stuck_dir = stuck_count = 0
        pending_target = None
    elif not new_observation:
        # 확인 횟수는 세지 않지만, 매수 차단의 대기 취소는 아래에서
        # 그대로 적용한다. 휴장일이라고 결측 가드까지 쉬지는 않는다.
        exec_alloc, reason = prev_exec, "same_observation_hold"
        pending_target = target if pending_dir else None
    else:
        diff = target - prev_exec
        if abs(diff) >= params.hysteresis_band_pp:
            direction = -1 if diff < 0 else 1
            count = pending_count + 1 if pending_dir == direction else 1
            stuck_dir = stuck_count = 0
            if count >= params.confirmation_observations:
                exec_alloc, reason = target, "confirmed"
                pending_dir = pending_count = 0
                pending_target = None
            else:
                exec_alloc, reason = prev_exec, "pending_confirmation"
                pending_dir, pending_count, pending_target = direction, count, target
        elif abs(diff) >= params.stuck_gap_pp:
            direction = -1 if diff < 0 else 1
            count = stuck_count + 1 if stuck_dir == direction else 1
            pending_dir = pending_count = 0
            pending_target = None
            if count >= params.stuck_observations:
                exec_alloc, reason = target, "stuck_gap_confirmed"
                stuck_dir = stuck_count = 0
            else:
                exec_alloc, reason = prev_exec, "stuck_gap_pending"
                stuck_dir, stuck_count = direction, count
        else:
            exec_alloc, reason = prev_exec, "inside_hysteresis_band"
            pending_dir = pending_count = stuck_dir = stuck_count = 0
            pending_target = None

    blocked_applied = False
    if buy_blocked:
        if exec_alloc > prev_exec:
            exec_alloc = prev_exec
            blocked_applied = True
        if pending_dir > 0:
            pending_dir = pending_count = 0
            pending_target = None
            blocked_applied = True
        if stuck_dir > 0:
            stuck_dir = stuck_count = 0
            blocked_applied = True
        if blocked_applied:
            reason = "buy_blocked"

    return Decision(
        exec_alloc, pending_dir, pending_count, pending_target,
        stuck_dir, stuck_count, reason, blocked_applied,
    )


def trend_cap_from_signals(
    below_flags: Sequence[bool | None],
    *,
    early_reentry: bool = False,
    params: RuleParams = RULES,
) -> float:
    """200일선 하회 여부 목록을 캡(%)으로 바꾼다.

    ``None``은 결측이다. 하나라도 결측이거나 목록이 비어 있으면(자료
    없음) 부분 캡을 쓴다. 전부
    하회하면 전량 이탈 캡, 일부만 하회하면 부분 캡, 전부 상회하면
    캡 없음이다. 한국 조기 재진입처럼 별도 조건이 성립한 경우에만
    호출자가 early_reentry=True를 넘긴다.
    """
    if not below_flags:
        # 자료가 하나도 없는 것은 '전부 상회'가 아니다. 모르면 캡 없음으로
        # 단정하지 않고 결측과 같은 부분 캡을 쓴다.
        return params.trend_cap_incomplete
    if any(flag is None for flag in below_flags):
        return params.trend_cap_incomplete
    below = sum(1 for flag in below_flags if flag)
    if below == len(below_flags):
        if early_reentry:
            return params.trend_cap_clear
        return params.trend_cap_all_below
    if below:
        return params.trend_cap_partial
    return params.trend_cap_clear


def apply_short_trend_cap(
    cap: float,
    short_below_flags: Sequence[bool | None],
    *,
    params: RuleParams = RULES,
) -> float:
    """[v29.61] 단기 추세 캡. 기준 지수가 전부 단기선 아래면 캡을 더 낮춘다.

    꺼져 있거나(short_trend_ma_days=0) 자료가 하나라도 없으면 캡을
    바꾸지 않는다. 결측 처리는 200일선 판정(부분 캡)이 이미 맡는다.
    """
    cap = clip(cap, 0.0, 100.0)
    if not params.short_trend_ma_days or not short_below_flags:
        return cap
    if any(flag is None for flag in short_below_flags):
        return cap
    if all(short_below_flags):
        return min(cap, params.short_trend_cap)
    return cap


def target_allocation(
    score: float,
    trend_cap: float,
    *,
    params: RuleParams = RULES,
) -> float:
    """점수 곡선과 추세 캡 중 더 보수적인 값을 목표로 삼는다."""
    cap = clip(trend_cap, 0.0, 100.0)
    return min(alloc_from_score(score, params), cap)


@dataclass(frozen=True)
class BacktestRow:
    """백테스트 입력 한 줄.

    date: 신호일(종가 뒤 판단)
    available_date: score/trend_cap 산출에 쓴 가장 늦은 자료의 공개일.
        date보다 늦으면 미래 정보이므로 거부한다.
    price: 신호일 종가. 배분은 다음 행 가격까지의 수익에만 적용된다.
    valid=False: 점수 무효. 직전 배분을 유지한다.
    buy_blocked=True: 핵심 자료 결측 등. 비중 확대를 막는다.
    new_observation=False: 휴장일처럼 같은 자료의 반복. 확인을 세지 않는다.
    """

    date: date
    price: float
    score: float
    trend_cap: float = 100.0
    available_date: date | None = None
    valid: bool = True
    buy_blocked: bool = False
    new_observation: bool = True
    # [v29.62] 현금 부분 연 이자율(%). 예: 국채 3개월. 기본 0이면 옛 결과와 같다.
    cash_rate: float = 0.0

    def __post_init__(self) -> None:
        _finite("price", self.price)
        _finite("cash_rate", self.cash_rate)
        if not (-5.0 <= self.cash_rate <= 50.0):
            raise ValueError(f"{self.date}: cash_rate는 연 % 단위로 −5~50이어야 합니다")
        _finite("score", self.score)
        _finite("trend_cap", self.trend_cap)
        if self.price <= 0:
            raise ValueError(f"{self.date}: price는 양수여야 합니다")
        if not (0.0 <= self.score <= 100.0):
            raise ValueError(f"{self.date}: score는 0~100이어야 합니다")
        if not (0.0 <= self.trend_cap <= 100.0):
            raise ValueError(f"{self.date}: trend_cap은 0~100이어야 합니다")
        available = self.available_date or self.date
        if available > self.date:
            raise ValueError(
                f"{self.date}: available_date {available}가 신호일보다 늦습니다. "
                "미래 정보를 쓸 수 없습니다"
            )


def _parse_bool(raw: str, *, field: str, line: int) -> bool:
    value = raw.strip().lower()
    if value in ("1", "true", "yes", "y"):
        return True
    if value in ("0", "false", "no", "n"):
        return False
    raise ValueError(f"CSV {line}행 {field}: true/false여야 합니다: {raw!r}")


def rows_from_csv_text(text: str) -> list[BacktestRow]:
    """CSV 텍스트를 검증해 읽는다. 필수 열은 date, price, score."""
    reader = csv.DictReader(io.StringIO(text))
    if reader.fieldnames is None:
        raise ValueError("CSV 헤더가 없습니다")
    headers = [h.strip() for h in reader.fieldnames]
    required = {"date", "price", "score"}
    missing = sorted(required - set(headers))
    if missing:
        raise ValueError(f"CSV 필수 열이 없습니다: {', '.join(missing)}")
    allowed = required | {
        "trend_cap", "available_date", "valid", "buy_blocked",
        "new_observation", "cash_rate",
    }
    unknown = sorted(set(headers) - allowed)
    if unknown:
        # 수동 override 열 같은 것이 몰래 들어오는 것을 막는다.
        raise ValueError(f"CSV에 알 수 없는 열이 있습니다: {', '.join(unknown)}")

    rows: list[BacktestRow] = []
    for line, raw in enumerate(reader, start=2):
        if raw is None or all(not (v or "").strip() for v in raw.values()):
            continue
        try:
            row_date = date.fromisoformat((raw.get("date") or "").strip())
            available_raw = (raw.get("available_date") or "").strip()
            rows.append(BacktestRow(
                date=row_date,
                price=float(raw["price"]),
                score=float(raw["score"]),
                trend_cap=float(raw.get("trend_cap") or 100.0),
                available_date=(
                    date.fromisoformat(available_raw) if available_raw else None
                ),
                valid=_parse_bool(raw.get("valid") or "true", field="valid", line=line),
                buy_blocked=_parse_bool(
                    raw.get("buy_blocked") or "false", field="buy_blocked", line=line
                ),
                new_observation=_parse_bool(
                    raw.get("new_observation") or "true",
                    field="new_observation", line=line,
                ),
                cash_rate=float(raw.get("cash_rate") or 0.0),
            ))
        except ValueError as exc:
            raise ValueError(f"CSV {line}행: {exc}") from exc
    validate_rows(rows)
    return rows


def validate_rows(rows: Sequence[BacktestRow]) -> None:
    if len(rows) < 2:
        raise ValueError("백테스트에는 최소 두 행이 필요합니다")
    for prev, cur in zip(rows, rows[1:]):
        if cur.date <= prev.date:
            raise ValueError(
                f"날짜가 strictly increasing이어야 합니다: {prev.date} → {cur.date}"
            )


def load_rows(path: str | Path) -> tuple[list[BacktestRow], str]:
    """파일을 읽고 입력 해시를 함께 돌려준다."""
    raw = Path(path).read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    return rows_from_csv_text(raw.decode("utf-8-sig")), digest


def replay_state(rows: Sequence["BacktestRow"], params: RuleParams = RULES) -> dict | None:
    """[v29.63] 지나간 관측을 지금 규칙으로 다시 돌린 마지막 상태.

    규칙이 바뀌면 운영 이력의 실행 배분은 옛 규칙의 결과다. 그 값을 새 규칙의
    출발점으로 쓰면 새 규칙 배분이 이틀 확인을 처음부터 다시 받느라 늦게
    반영된다(12-26 실측: 한국 0%가 남음). 그래서 최근 관측을 새 규칙으로
    다시 돌려 '처음부터 이 규칙이었다면 지금 어디였나'를 구한다.
    엔진은 run_backtest 그대로다 — 운영 재계산과 백테스트가 갈라지지 않게.
    두 행 미만이면 None.
    """
    if len(rows) < 2:
        return None
    ledger = run_backtest(rows, params)["ledger"]
    return dict(ledger[-1])


def run_backtest(
    rows: Sequence[BacktestRow],
    params: RuleParams = RULES,
    *,
    input_sha256: str | None = None,
) -> dict:
    """고정 규칙 백테스트를 실행한다.

    시간 순서가 핵심이다.

    1. 행 t에서 공개된 자료로 목표를 계산하고 ``decide()``로 지시
       배분을 정한다. 운영과 같은 함수다.
    2. 지시는 ``execution_lag_rows``행 뒤에 포지션이 된다. 기본값
       1이면 t의 지시는 t+1 종가부터 보유해 t+1→t+2 구간 수익을
       먹는다. 다음날 아침 체결의 갭을 보수적으로 반영한 것이다.
       0이면 옛 방식(t 종가 체결, t→t+1 수익)이다.
    3. 포지션이 실제로 바뀌는 시점에 거래비용을 차감한다.
    4. 현금 수익은 0으로 둔다.

    원장의 ``exec``는 그날의 지시, ``position``은 그날 구간 수익을
    먹는 실제 보유 비중이다. 시차가 있으면 둘은 다르다.
    """
    validate_rows(rows)

    equity = 1.0
    equity_cash0 = 1.0   # [v29.62] 현금 수익 0 가정의 옛 결과도 함께 낸다
    buy_hold_equity = 1.0
    peak = 1.0
    max_drawdown = 0.0
    prev_exec = float(params.initial_allocation)
    position = float(params.initial_allocation)
    pending_dir = pending_count = 0
    stuck_dir = stuck_count = 0
    # (효력이 생기는 행 번호, 지시 배분) 큐.
    scheduled: list[tuple[int, float]] = []
    turnover = 0.0
    total_cost = 0.0
    trades = 0
    daily_returns: list[float] = []
    ledger: list[dict] = []

    for index, row in enumerate(rows):
        equity_before = equity
        target = target_allocation(row.score, row.trend_cap, params=params)

        # 시작 상태는 initial_allocation으로 명시돼 있다. 첫 신호도 같은
        # decide()를 거친다. 운영 첫 실행의 즉시 반영과 달리, 백테스트는
        # 시작 배분을 알고 있으므로 first_run 예외를 두지 않는다.
        gap_days = (
            0 if index == 0
            else (row.date - rows[index - 1].date).days
        )
        decision = decide(
            prev_exec, target,
            pending_dir=pending_dir, pending_count=pending_count,
            stuck_dir=stuck_dir, stuck_count=stuck_count,
            valid=row.valid, buy_blocked=row.buy_blocked,
            new_observation=row.new_observation,
            first_run=False, gap_days=gap_days, params=params,
        )
        exec_alloc = decision.exec_alloc
        pending_dir, pending_count = decision.pending_dir, decision.pending_count
        stuck_dir, stuck_count = decision.stuck_dir, decision.stuck_count
        scheduled.append((index + params.execution_lag_rows, exec_alloc))

        # 오늘 효력이 생기는 지시를 포지션에 반영하고 비용을 차감한다.
        change_pp = 0.0
        cost_rate = 0.0
        due = [alloc for when, alloc in scheduled if when == index]
        scheduled = [(when, alloc) for when, alloc in scheduled if when > index]
        # [v29.62] 마지막 행에서는 지시가 포지션이 되지 않는다. 뒤에 수익
        #   구간이 없으니 비용만 빼고 끝나는 왜곡을 막는다.
        if due and index + 1 >= len(rows):
            due = []
        if due:
            new_position = due[-1]
            change_pp = new_position - position
            cost_rate = (
                abs(change_pp) / 100.0 * params.transaction_cost_bps / 10000.0
            )
            if change_pp != 0:
                trades += 1
                turnover += abs(change_pp) / 100.0
                total_cost += equity * cost_rate
                equity *= (1.0 - cost_rate)
                equity_cash0 *= (1.0 - cost_rate)
            position = new_position

        interval_return = None
        if index + 1 < len(rows):
            price_return = rows[index + 1].price / row.price - 1.0
            interval_return = (position / 100.0) * price_return
            equity_cash0 *= (1.0 + interval_return)
            # 현금 부분 이자: 신호일의 연 이자율 × 달력 일수 / 365
            days_held = (rows[index + 1].date - row.date).days
            interval_return += ((100.0 - position) / 100.0
                                * row.cash_rate / 100.0 * days_held / 365.0)
            equity *= (1.0 + interval_return)
            buy_hold_equity *= (1.0 + price_return)
            daily_returns.append(equity / equity_before - 1.0)
            peak = max(peak, equity)
            max_drawdown = min(max_drawdown, equity / peak - 1.0)

        ledger.append({
            "date": row.date.isoformat(),
            "available_date": (row.available_date or row.date).isoformat(),
            "price": row.price,
            "score": row.score,
            "trend_cap": row.trend_cap,
            "target": target,
            "exec": exec_alloc,
            "position": position,
            "pending_dir": pending_dir,
            "pending_count": pending_count,
            "pending_target": decision.pending_target,
            "stuck_dir": stuck_dir,
            "stuck_count": stuck_count,
            "reason": decision.reason,
            "turnover_pp": abs(change_pp),
            "cost_rate": cost_rate,
            "next_interval_return": interval_return,
            "equity": equity,
            "equity_cash0": equity_cash0,
        })
        prev_exec = exec_alloc

    days = (rows[-1].date - rows[0].date).days
    years = days / 365.25 if days > 0 else 0.0
    # 1년 미만 구간을 연환산하면 작은 움직임이 거대한 CAGR로 부풀려진다.
    # 짧은 샘플에서는 총수익만 보고 CAGR은 내지 않는다.
    cagr = (equity ** (1.0 / years) - 1.0) if years >= 1 and equity > 0 else None
    cagr_cash0 = (equity_cash0 ** (1.0 / years) - 1.0) if years >= 1 and equity_cash0 > 0 else None
    buy_hold_cagr = (
        buy_hold_equity ** (1.0 / years) - 1.0
        if years >= 1 and buy_hold_equity > 0 else None
    )
    volatility = (
        statistics.stdev(daily_returns) * math.sqrt(252)
        if len(daily_returns) >= 2 else None
    )

    return {
        "schema": 2,
        "params": params.to_dict(),
        "params_sha256": params.sha256,
        "input_sha256": input_sha256,
        "rows": len(rows),
        "start": rows[0].date.isoformat(),
        "end": rows[-1].date.isoformat(),
        "initial_allocation": params.initial_allocation,
        # final_allocation은 마지막 구간을 먹은 실제 포지션,
        # final_instructed_allocation은 마지막 지시다. 시차가 있으면
        # 마지막 지시는 아직 포지션이 되지 않았을 수 있다.
        "final_allocation": position,
        "final_instructed_allocation": prev_exec,
        "execution_lag_rows": params.execution_lag_rows,
        "final_equity": equity,
        "total_return": equity - 1.0,
        "cagr": cagr,
        # [v29.62] 현금 수익 0 가정의 결과. cash_rate가 전부 0이면 위와 같다.
        "final_equity_cash0": equity_cash0,
        "cagr_cash0": cagr_cash0,
        "cash_rate_used": any(r.cash_rate for r in rows),
        "max_drawdown": max_drawdown,
        "annualized_volatility": volatility,
        "buy_hold_final_equity": buy_hold_equity,
        "buy_hold_total_return": buy_hold_equity - 1.0,
        "buy_hold_cagr": buy_hold_cagr,
        "trades": trades,
        "turnover": turnover,
        "total_cost": total_cost,
        "transaction_cost_bps": params.transaction_cost_bps,
        "ledger": ledger,
    }


# ── 눈금표 산출·walk-forward ─────────────────────────────────────
# 고정 눈금표는 전체 역사 분포라, 과거 시점의 점수를 그 표로 재면
# 표본 내(in-sample) 평가가 된다. 아래 함수들은 같은 계산을
# '그 시점까지의 자료만'으로 다시 할 수 있게 한다. 원자료 이력이
# 저장소에 없으면 과거 수치를 재현할 수는 없지만, 이력이 주어지면
# 표 산출과 확장 윈도우 평가를 한 명령으로 재현할 수 있다.

DEFAULT_PERCENTILES = (50, 60, 70, 80, 85, 90, 95, 97, 99, 100)


def percentile_value(values: Sequence[float], percentile: float) -> float:
    """선형 보간 백분위. 눈금표 산출 방식(선형보간)과 같다."""
    vals = sorted(_finite("value", v) for v in values)
    if not vals:
        raise ValueError("백분위를 낼 자료가 없습니다")
    if not (0.0 <= percentile <= 100.0):
        raise ValueError("percentile은 0~100이어야 합니다")
    if len(vals) == 1:
        return vals[0]
    rank = percentile / 100.0 * (len(vals) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return vals[int(rank)]
    return vals[lo] + (vals[hi] - vals[lo]) * (rank - lo)


def percentile_table(
    values: Sequence[float],
    percentiles: Sequence[float] = DEFAULT_PERCENTILES,
) -> dict:
    """원값 이력에서 눈금표 한 축을 만든다."""
    return {float(p): percentile_value(values, p) for p in percentiles}


def percentile_of(table: Mapping[float, float], value: float) -> float | None:
    """원값 → 백분위. 눈금표를 선형 보간한다. monitor._pct_of와 같은 식."""
    if not table or value is None:
        return None
    # [v29.62] NaN·무한대는 결측이다. 전에는 NaN이 모든 비교에서 거짓이라
    #   100분위(만점)로 떨어져 표시 없이 전량 매도로 갔다.
    try:
        if not math.isfinite(float(value)):
            return None
    except (TypeError, ValueError):
        return None
    ks = sorted(table)
    if value <= table[ks[0]]:
        return float(ks[0])
    for a, b in zip(ks, ks[1:]):
        if value <= table[b]:
            lo, hi = table[a], table[b]
            if hi == lo:
                return float(b)
            return a + (value - lo) / (hi - lo) * (b - a)
    return 100.0


def heat_boost_active(heat: float | None, params: RuleParams = RULES) -> bool:
    """[v29.63] 과열 증폭이 켜지는 날인가. 꺼진 규칙이거나 과열 값이 없으면 False.

    과열 값이 없을 때 켜지 않는 것은 '없는 값을 위험으로 읽지 않기' 위해서가
    아니라, 증폭은 덧붙인 장치라 자료가 없으면 원래 규칙으로 돌아가는 것이
    가장 덜 놀라운 동작이기 때문이다.
    """
    if not params.heat_boost_threshold or heat is None:
        return False
    try:
        h = float(heat)
    except (TypeError, ValueError):
        return False
    return math.isfinite(h) and h >= params.heat_boost_threshold


def boosted_params(heat: float | None, params: RuleParams = RULES,
                   *, heat_known: bool = False) -> RuleParams:
    """과열 증폭이 켜진 날이면 점수 시작 백분위를 낮춘 규칙을, 아니면 그대로.

    [v29.67] heat_known=True(그날 과열을 재려 했다는 기록이 있음)인데 값이
    없으면, heat_missing_boost가 켜진 지역은 증폭을 켠 것으로 본다. 기록이
    없는 옛 이력(heat_known=False)은 추측하지 않고 종전처럼 끈다.
    """
    missing_on = (heat_known and params.heat_missing_boost and params.heat_boost_threshold
                  and not _finite_or_none(heat))
    if missing_on or heat_boost_active(heat, params):
        return replace(params, pct_lo=params.heat_boost_pct_lo, region_overrides=())
    return params


def _finite_or_none(v) -> bool:
    try:
        return v is not None and math.isfinite(float(v))
    except (TypeError, ValueError):
        return False


def monthly_release_stale(obs: date, today: date, due_day: int) -> bool:
    """[v29.67] 관측월 obs가 최신인 채로 다음 달 값의 발표 마감(m+2월 due_day)을 넘겼나."""
    t = obs.year * 12 + obs.month - 1 + 2
    deadline = date(t // 12, t % 12 + 1, int(due_day))
    return today > deadline


def missing_axis_score(last_score: float | None,
                       params: RuleParams = RULES) -> float:
    """[v29.65] 결측이 된 붕괴 축의 점수. 마지막으로 잰 점수와 바닥값 중 큰 값.

    바닥값이 0이면(꺼짐) 종전처럼 0점이다.
    """
    floor = float(params.missing_axis_floor or 0.0)
    if floor <= 0:
        return 0.0
    try:
        last = float(last_score) if last_score is not None else 0.0
    except (TypeError, ValueError):
        last = 0.0
    if not math.isfinite(last):
        last = 0.0
    return clip(max(last, floor), 0.0, 100.0)


def rate_heat_percentile(rate_value: float | None, heat_value: float | None,
                         params: RuleParams = RULES) -> float | None:
    """[v29.65] 금리과열 축의 백분위: 두 재료 백분위 중 낮은 쪽. 하나라도 없으면 None."""
    t = params.pct_table_dict
    a = percentile_of(t.get("국고채급등") or {}, rate_value) if rate_value is not None else None
    b = percentile_of(t.get("코스피과열") or {}, heat_value) if heat_value is not None else None
    if a is None or b is None:
        return None
    return min(a, b)


def rate_heat_score(pct: float | None, params: RuleParams = RULES) -> float:
    """[v29.65] 금리과열 백분위 → 0~100 점수. 과열 증폭은 쓰지 않는다."""
    if pct is None:
        return 0.0
    try:
        p = float(pct)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(p):
        return 0.0
    return clip((p - params.pct_lo) / (params.pct_hi - params.pct_lo), 0, 1) * 100


def pct_score(table: Mapping[float, float], value: float,
              params: RuleParams = RULES) -> float:
    """백분위 → 0~100 점수. pct_lo 미만은 0."""
    p = percentile_of(table, value)
    if p is None:
        return 0.0
    return clip((p - params.pct_lo) / (params.pct_hi - params.pct_lo), 0, 1) * 100


def walk_forward_percentiles(
    values: Sequence[float],
    *,
    min_history: int = 60,
) -> list[float | None]:
    """확장 윈도우 백분위. i번째 값은 i번째 이전 자료만으로 잰다.

    미래 자료를 바꿔도 과거 출력이 바뀌지 않는다. 표본이
    ``min_history``개 미만인 구간은 None이다 — 짧은 표본의 백분위를
    확정값처럼 내지 않는다.
    """
    if min_history < 2:
        raise ValueError("min_history는 2 이상이어야 합니다")
    out: list[float | None] = []
    history: list[float] = []
    for value in values:
        v = _finite("value", value)
        if len(history) >= min_history:
            table = percentile_table(history)
            out.append(percentile_of(table, v))
        else:
            out.append(None)
        history.append(v)
    return out
