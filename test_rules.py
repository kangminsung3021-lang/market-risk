# -*- coding: utf-8 -*-
"""고정 규칙·백테스트 단위 테스트. 실행: python3 -m unittest -v"""

import dataclasses
import subprocess
import sys
import unittest
from datetime import date
from pathlib import Path

from rules import (
    RULES,
    BacktestRow,
    RuleParams,
    alloc_from_score,
    apply_hysteresis,
    rows_from_csv_text,
    run_backtest,
    target_allocation,
    trend_cap_from_signals,
)

BASE_DIR = Path(__file__).resolve().parent


def row(day, price, score, **kwargs):
    return BacktestRow(date=date(2024, 1, day), price=price, score=score, **kwargs)


class RuleParameterTests(unittest.TestCase):
    def test_params_are_frozen(self):
        with self.assertRaises(dataclasses.FrozenInstanceError):
            RULES.hysteresis_band_pp = 1  # type: ignore[misc]

    def test_unknown_parameter_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "알 수 없는"):
            RuleParams.from_mapping({"manual_override": 100})

    def test_risk_curve_cannot_increase_allocation(self):
        with self.assertRaisesRegex(ValueError, "늘 수 없습니다"):
            RuleParams(alloc_points=((0, 10), (100, 90)))

    def test_params_hash_is_stable_and_sensitive(self):
        self.assertEqual(RULES.sha256, RuleParams().sha256)
        changed = RuleParams(transaction_cost_bps=11)
        self.assertNotEqual(RULES.sha256, changed.sha256)


class AllocationRuleTests(unittest.TestCase):
    def test_alloc_curve_knots_and_rounding(self):
        self.assertEqual(alloc_from_score(0), 90)
        self.assertEqual(alloc_from_score(20), 70)
        self.assertEqual(alloc_from_score(40), 50)
        self.assertEqual(alloc_from_score(60), 20)
        self.assertEqual(alloc_from_score(80), 0)
        self.assertEqual(alloc_from_score(100), 0)
        self.assertEqual(alloc_from_score(10), 80)

    def test_trend_cap_is_more_conservative_bound(self):
        self.assertEqual(target_allocation(0, 50), 50)
        self.assertEqual(target_allocation(80, 100), 0)

    def test_trend_cap_missing_data_is_partial(self):
        self.assertEqual(trend_cap_from_signals([True, None]), 50)
        self.assertEqual(trend_cap_from_signals([True, True]), 25)   # [v29.62] 전량 이탈 캡 25%
        self.assertEqual(trend_cap_from_signals([True, False]), 50)
        self.assertEqual(trend_cap_from_signals([False, False]), 100)
        self.assertEqual(
            trend_cap_from_signals([True], early_reentry=True), 100
        )

    def test_trend_cap_no_data_is_partial_not_clear(self):
        self.assertEqual(trend_cap_from_signals([]), 50)


class HysteresisTests(unittest.TestCase):
    def test_small_change_is_held(self):
        self.assertEqual(apply_hysteresis(90, 0, 80), (90, 0, None))

    def test_large_change_needs_second_observation(self):
        self.assertEqual(apply_hysteresis(90, 0, 50), (90, -1, 50))
        self.assertEqual(apply_hysteresis(90, -1, 50), (50, 0, None))

    def test_direction_reversal_restarts_confirmation(self):
        self.assertEqual(apply_hysteresis(50, -1, 90), (50, 1, 90))

    def test_same_observation_does_not_confirm(self):
        self.assertEqual(
            apply_hysteresis(90, -1, 50, new_observation=False),
            (90, -1, 50),
        )


class BacktestTests(unittest.TestCase):
    def test_future_information_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "미래 정보"):
            row(2, 100, 0, available_date=date(2024, 1, 3))

    def test_unknown_csv_column_is_rejected(self):
        text = "date,price,score,manual_override\n2024-01-02,100,0,100\n2024-01-03,101,0,100\n"
        with self.assertRaisesRegex(ValueError, "알 수 없는 열"):
            rows_from_csv_text(text)

    def test_signal_earns_only_next_interval(self):
        # 첫날 점수 0이라 90%지만, 첫날 가격 자체의 상승은 입력에 없다.
        # 둘째 날 급락 신호는 셋째 날 수익에만 적용돼야 한다.
        rows = [
            row(2, 100, 0),
            row(3, 110, 100),   # 여기서 전량 이탈 신호 1회째
            row(4, 110, 100),   # 2회째 확인, 다음 구간부터 0%
            row(5, 55, 100),
        ]
        # 체결 시차 0(신호일 종가 체결)으로 옛 시간 순서를 검사한다.
        # 기본값 시차 1의 동작은 test_improvements가 따로 검사한다.
        result = run_backtest(rows, RuleParams(execution_lag_rows=0))
        # 90%로 +10% 구간을 먹고, 확인 전이라 110→110 구간도 90% 보유.
        # 110→55 하락 구간은 0%라 피한다. 비용은 90→0 변경 1회.
        expected = 1.09 * (1 - 0.9 * 0.001)
        self.assertAlmostEqual(result["final_equity"], expected)
        self.assertEqual(result["ledger"][1]["exec"], 90)
        self.assertEqual(result["ledger"][2]["exec"], 0)

    def test_transaction_cost_is_charged_on_turnover(self):
        params = RuleParams(
            initial_allocation=0,
            hysteresis_band_pp=1,
            confirmation_observations=1,
            transaction_cost_bps=100,  # 편도 1%
        )
        # [v29.62] 마지막 행의 지시는 포지션이 되지 않으므로 세 행으로 본다.
        rows = [row(2, 100, 0), row(3, 100, 0), row(4, 100, 0)]
        result = run_backtest(rows, params)
        # 0→90% 변경: 회전율 0.9 × 1% = 0.9% 비용. 가격 변화 없음.
        self.assertAlmostEqual(result["final_equity"], 0.991)
        self.assertAlmostEqual(result["turnover"], 0.9)
        self.assertEqual(result["trades"], 1)

    def test_invalid_and_buy_blocked_hold_allocation(self):
        rows = [
            row(2, 100, 80),                    # 목표 0, 대기
            row(3, 100, 80),                    # 확인되어 0
            row(4, 100, 0, valid=False),        # 무효: 유지
            row(5, 100, 0, buy_blocked=True),   # 확대 신호 1회째
            row(6, 100, 0, buy_blocked=True),   # 확인돼도 매수 차단
            row(7, 100, 0),
        ]
        result = run_backtest(rows)
        execs = [entry["exec"] for entry in result["ledger"]]
        self.assertEqual(execs, [90, 0, 0, 0, 0, 0])

    def test_buy_blocked_cancels_buy_pending_so_unblock_needs_reconfirmation(self):
        rows = [
            row(2, 100, 80),                    # 목표 0, 대기
            row(3, 100, 80),                    # 확인되어 0
            row(4, 100, 0, buy_blocked=True),   # 매수 대기 1회째지만 차단 → 취소
            row(5, 100, 0),                     # 차단 해제: 다시 1회째, 집행 안 됨
            row(6, 100, 0),                     # 2회째 → 집행
        ]
        execs = [e["exec"] for e in run_backtest(rows)["ledger"]]
        self.assertEqual(execs, [90, 0, 0, 0, 90])

    def test_buy_blocked_keeps_sell_pending(self):
        rows = [
            row(2, 100, 0),
            row(3, 100, 80, buy_blocked=True),  # 매도 대기 1회째: 유지
            row(4, 100, 80),                    # 2회째 → 매도 집행
        ]
        execs = [e["exec"] for e in run_backtest(rows)["ledger"]]
        self.assertEqual(execs, [90, 90, 0])

    def test_pending_is_discarded_after_gap(self):
        rows = [
            row(2, 100, 80),                    # 대기 1회째
            row(10, 100, 80),                   # 간격 8일 > 4일: 대기 폐기, 다시 1회째
            row(11, 100, 80),                   # 2회째 → 집행
        ]
        execs = [e["exec"] for e in run_backtest(rows)["ledger"]]
        self.assertEqual(execs, [90, 90, 0])

    def test_pending_survives_weekend_gap(self):
        rows = [row(5, 100, 80), row(8, 100, 80)]   # 금→월 3일
        execs = [e["exec"] for e in run_backtest(rows)["ledger"]]
        self.assertEqual(execs, [90, 0])

    def test_dates_must_increase(self):
        with self.assertRaisesRegex(ValueError, "strictly increasing"):
            run_backtest([row(3, 100, 0), row(2, 100, 0)])

    def test_result_is_deterministic(self):
        rows = [row(2, 100, 0), row(3, 101, 20), row(4, 99, 60), row(5, 98, 80)]
        first = run_backtest(rows, input_sha256="abc")
        second = run_backtest(rows, input_sha256="abc")
        self.assertEqual(first, second)
        self.assertEqual(first["params_sha256"], RULES.sha256)


class CliTests(unittest.TestCase):
    def test_single_command_backtest_runs_without_keys(self):
        proc = subprocess.run(
            [sys.executable, "backtest.py"],
            cwd=BASE_DIR,
            env={"PATH": "/usr/bin:/bin"},
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('"params_sha256"', proc.stdout)
        self.assertIn('"input_sha256"', proc.stdout)
        self.assertIn('"transaction_cost_bps": 10.0', proc.stdout)


if __name__ == "__main__":
    unittest.main()
