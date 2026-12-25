# -*- coding: utf-8 -*-
"""개선 제안 1~7의 회귀 테스트. 실행: python3 -m unittest -v"""

import json
import os
import tempfile
import unittest
from datetime import date
from pathlib import Path

import compliance
import monitor
from make_pct_table import build_report
from rules import (
    APPROVED_PARAMS_SHA256,
    RULES,
    BacktestRow,
    RuleParams,
    apply_hysteresis,
    decide,
    percentile_table,
    percentile_value,
    run_backtest,
    target_allocation,
    walk_forward_percentiles,
)

BASE_DIR = Path(__file__).resolve().parent
# 승인 해시의 리터럴 고정. 규칙을 바꾸려면 rules.py의 승인 상수,
# 이 값, CHANGELOG.md 기록을 함께 바꿔야 한다. 하나만 바꾸면 실패한다.
APPROVED_LITERAL = "76bb325a6be8fd0a20bda8cb1d1911a7ba2dcb758423ef510e0198cbb8fc9aba"


def row(day, price, score, **kwargs):
    return BacktestRow(date=date(2024, 1, day), price=price, score=score, **kwargs)


class HashPinTests(unittest.TestCase):
    """1. 해시 고정 — 규칙을 몰래 바꾸면 실패한다."""

    def test_approved_hash_matches_rules_and_literal(self):
        self.assertEqual(RULES.sha256, APPROVED_PARAMS_SHA256)
        self.assertEqual(RULES.sha256, APPROVED_LITERAL)

    def test_changelog_records_approved_hash(self):
        changelog = (BASE_DIR / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertIn(APPROVED_LITERAL, changelog)

    def test_any_param_change_breaks_pin(self):
        self.assertNotEqual(
            RuleParams(stuck_observations=4).sha256, APPROVED_LITERAL
        )
        self.assertNotEqual(
            RuleParams(execution_lag_rows=0).sha256, APPROVED_LITERAL
        )


class ConstantsInHashTests(unittest.TestCase):
    """2. 흩어진 상수가 해시 안에 있고 monitor가 거기서 읽는다."""

    def test_monitor_constants_come_from_rules(self):
        self.assertEqual(monitor.PCT_TABLE, RULES.pct_table_dict)
        self.assertEqual(monitor.PCT_N, dict(RULES.pct_n))
        self.assertEqual(monitor.PCT_UNIT, dict(RULES.pct_unit))
        self.assertEqual(monitor.FRED_MAX_AGE, RULES.fred_max_age_dict)
        self.assertEqual(monitor.TD_MAX_AGE, RULES.td_max_age_days)
        self.assertEqual(monitor.TREND_NEAR, RULES.trend_near_ratio)
        self.assertEqual(monitor.TREND_STALE_DAYS, RULES.trend_stale_days)
        self.assertEqual(
            (monitor.W_CRASH, monitor.W_BUBBLE, monitor.W_V4),
            (RULES.weight_crash, RULES.weight_bubble, RULES.weight_v4),
        )

    def test_spot_values_unchanged_from_before(self):
        self.assertEqual(RULES.pct_table_dict["인플레"][99], 12.7131)
        self.assertEqual(RULES.pct_table_dict["실질주가"][99], 226.4118)
        self.assertEqual(RULES.fred_max_age_dict["CP"], 290)
        self.assertEqual(RULES.core_us, ("SPY", "QQQ", "VIXY"))
        self.assertEqual(RULES.core_kr, ("EWY", "USD/KRW", "QQQ"))
        self.assertEqual(RULES.nfci_axis_scale, 0.7)
        self.assertTrue(RULES.kr_early_reentry_enabled)

    def test_changing_table_changes_hash(self):
        table = tuple(
            (axis, tuple((k, v + 1) if k == 99 else (k, v) for k, v in pts))
            if axis == "인플레" else (axis, pts)
            for axis, pts in RULES.pct_table
        )
        self.assertNotEqual(RuleParams(pct_table=table).sha256, RULES.sha256)

    def test_params_roundtrip_through_dict(self):
        self.assertEqual(RuleParams.from_mapping(RULES.to_dict()).sha256,
                         RULES.sha256)


class DecideTests(unittest.TestCase):
    """3. 운영·백테스트 단일 판정."""

    def test_invalid_holds_and_clears_counts(self):
        d = decide(50, 90, pending_dir=1, pending_count=1,
                   stuck_dir=1, stuck_count=3, valid=False, gap_days=1)
        self.assertEqual((d.exec_alloc, d.pending_dir, d.stuck_count),
                         (50, 0, 0))
        self.assertEqual(d.reason, "invalid_hold")

    def test_first_run_immediate_but_buy_block_still_applies(self):
        d = decide(90, 0, first_run=True, gap_days=0)
        self.assertEqual(d.exec_alloc, 0)
        d = decide(90, 100, first_run=True, buy_blocked=True, gap_days=0)
        self.assertEqual(d.exec_alloc, 90)
        self.assertTrue(d.buy_blocked_applied)

    def test_gap_discards_pending_and_stuck(self):
        for gap in (None, -1, 5, 30):
            d = decide(90, 50, pending_dir=-1, pending_count=1,
                       stuck_dir=-1, stuck_count=4, gap_days=gap)
            self.assertEqual(d.exec_alloc, 90, gap)
            self.assertEqual((d.pending_count, d.stuck_count), (1, 0), gap)

    def test_weekend_gap_keeps_pending(self):
        d = decide(90, 50, pending_dir=-1, pending_count=1, gap_days=3)
        self.assertEqual(d.exec_alloc, 50)
        self.assertEqual(d.reason, "confirmed")

    def test_confirmation_three_works_in_decide(self):
        params = RuleParams(confirmation_observations=3)
        state = {}
        execs = []
        for _ in range(3):
            d = decide(90, 50, gap_days=1, params=params, **state)
            execs.append(d.exec_alloc)
            state = {"pending_dir": d.pending_dir,
                     "pending_count": d.pending_count}
        self.assertEqual(execs, [90, 90, 50])

    def test_apply_hysteresis_refuses_confirmation_three(self):
        with self.assertRaisesRegex(ValueError, "decide"):
            apply_hysteresis(90, -1, 50,
                             params=RuleParams(confirmation_observations=3))

    def test_buy_blocked_cancels_buy_counts_keeps_sell(self):
        d = decide(50, 90, pending_dir=1, pending_count=1,
                   buy_blocked=True, gap_days=1)
        self.assertEqual((d.exec_alloc, d.pending_dir), (50, 0))
        d = decide(90, 50, pending_dir=-1, pending_count=1,
                   buy_blocked=True, gap_days=1)
        self.assertEqual(d.exec_alloc, 50)  # 매도 확인은 차단과 무관

    def test_same_observation_still_cancels_buy_pending_when_blocked(self):
        d = decide(50, 90, pending_dir=1, pending_count=1,
                   new_observation=False, buy_blocked=True, gap_days=1)
        self.assertEqual((d.exec_alloc, d.pending_dir), (50, 0))
        self.assertTrue(d.buy_blocked_applied)

    def test_backtest_ledger_matches_decide_loop(self):
        rows = [
            row(2, 100, 80), row(3, 100, 80), row(4, 100, 10),
            row(5, 100, 10), row(6, 100, 10), row(7, 100, 10),
            row(8, 100, 10), row(9, 100, 10, buy_blocked=True),
            row(10, 100, 0, valid=False), row(18, 100, 80),
            row(19, 100, 80),
        ]
        ledger = run_backtest(rows)["ledger"]
        prev, state, expected = float(RULES.initial_allocation), {}, []
        for i, r in enumerate(rows):
            gap = 0 if i == 0 else (r.date - rows[i - 1].date).days
            d = decide(prev, target_allocation(r.score, r.trend_cap),
                       valid=r.valid, buy_blocked=r.buy_blocked,
                       new_observation=r.new_observation, gap_days=gap,
                       **state)
            expected.append((d.exec_alloc, d.reason, d.pending_count,
                             d.stuck_count))
            state = {"pending_dir": d.pending_dir,
                     "pending_count": d.pending_count,
                     "stuck_dir": d.stuck_dir, "stuck_count": d.stuck_count}
            prev = d.exec_alloc
        actual = [(e["exec"], e["reason"], e["pending_count"],
                   e["stuck_count"]) for e in ledger]
        self.assertEqual(actual, expected)


class StuckGapTests(unittest.TestCase):
    """6. 15%p 미만 고착 차이 해소 (10%p × 5회)."""

    def _run(self, targets, **kwargs):
        prev, state, execs = 90.0, {}, []
        for target in targets:
            d = decide(prev, target, gap_days=1, **{**state, **kwargs})
            execs.append(d.exec_alloc)
            state = {"pending_dir": d.pending_dir,
                     "pending_count": d.pending_count,
                     "stuck_dir": d.stuck_dir, "stuck_count": d.stuck_count}
            prev = d.exec_alloc
        return execs

    def test_ten_pp_gap_executes_on_fifth_observation(self):
        self.assertEqual(self._run([80] * 6), [90, 90, 90, 90, 80, 80])

    def test_five_pp_gap_never_executes(self):
        self.assertEqual(self._run([85] * 10), [90] * 10)

    def test_direction_flip_resets_stuck_count(self):
        self.assertEqual(
            self._run([80, 80, 80, 80, 100, 80, 80, 80, 80, 80]),
            [90, 90, 90, 90, 90, 90, 90, 90, 90, 80],
        )

    def test_same_observation_does_not_count(self):
        d = decide(90, 80, stuck_dir=-1, stuck_count=4,
                   new_observation=False, gap_days=1)
        self.assertEqual((d.exec_alloc, d.stuck_count), (90, 4))

    def test_buy_blocked_cancels_buy_stuck(self):
        d = decide(80, 90, stuck_dir=1, stuck_count=4,
                   buy_blocked=True, gap_days=1)
        self.assertEqual((d.exec_alloc, d.stuck_count), (80, 0))
        self.assertTrue(d.buy_blocked_applied)

    def test_stuck_in_backtest(self):
        # 점수 10 → 목표 80%. 직전 90%와 10%p 차이로 5회째 집행.
        rows = [row(day, 100, 10) for day in range(2, 9)]
        result = run_backtest(rows, RuleParams(execution_lag_rows=0))
        self.assertEqual([e["exec"] for e in result["ledger"]],
                         [90, 90, 90, 90, 80, 80, 80])
        self.assertEqual(result["ledger"][4]["reason"], "stuck_gap_confirmed")


class ExecutionLagTests(unittest.TestCase):
    """5(일부). 체결 시차 1행이 기본값이다."""

    ROWS = [row(2, 100, 0), row(3, 110, 100), row(4, 110, 100),
            row(5, 55, 100)]

    def test_default_lag_is_one_row(self):
        self.assertEqual(RULES.execution_lag_rows, 1)

    def test_lag_one_earns_old_position_for_one_more_interval(self):
        result = run_backtest(self.ROWS)
        self.assertEqual(
            [(e["exec"], e["position"]) for e in result["ledger"]],
            [(90, 90), (90, 90), (0, 90), (0, 0)],
        )
        # 90%로 +10%, 0%, -50% 구간을 먹고, 비용은 포지션이 바뀌는
        # 마지막 행에서 차감된다.
        expected = 1.09 * 0.55 * (1 - 0.9 * 0.001)
        self.assertAlmostEqual(result["final_equity"], expected)
        self.assertEqual(result["final_allocation"], 0)
        self.assertEqual(result["final_instructed_allocation"], 0)

    def test_lag_zero_reproduces_old_timing(self):
        result = run_backtest(self.ROWS, RuleParams(execution_lag_rows=0))
        self.assertAlmostEqual(result["final_equity"], 1.09 * (1 - 0.9 * 0.001))


class WalkForwardTests(unittest.TestCase):
    """5. 눈금표 산출·확장 윈도우 재현."""

    def test_percentile_value_linear_interpolation(self):
        values = list(range(1, 101))
        self.assertEqual(percentile_value(values, 50), 50.5)
        self.assertEqual(percentile_value(values, 100), 100)
        table = percentile_table(values)
        self.assertEqual(table[80.0], 80.2)

    def test_walk_forward_uses_only_past(self):
        values = [float(i) for i in range(1, 81)]
        before = walk_forward_percentiles(values, min_history=20)
        changed = values[:40] + [9999.0] * 40
        after = walk_forward_percentiles(changed, min_history=20)
        # 미래를 바꿔도 그 이전 출력은 그대로다.
        self.assertEqual(before[:40], after[:40])
        self.assertTrue(all(p is None for p in before[:20]))
        self.assertTrue(all(p is not None for p in before[20:]))

    def test_make_pct_table_report(self):
        text = "date,axis,value\n" + "\n".join(
            f"2024-01-{day:02d},인플레,{day}" for day in range(1, 29)
        ) + "\n"
        report = build_report(text, walk_forward=True, min_history=10)
        axis = report["axes"]["인플레"]
        self.assertEqual(axis["n"], 28)
        self.assertIn("input_sha256", report)
        self.assertEqual(len(axis["walk_forward"]), 28)
        self.assertFalse(axis["matches_fixed_table"])


class ComplianceTests(unittest.TestCase):
    """4. 이행 로그."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "compliance.jsonl"

    def tearDown(self):
        self.tmp.cleanup()

    def test_instruction_dedupe_and_revision(self):
        self.assertTrue(compliance.append_instruction(
            "2026-12-23", "US", 90, path=self.path))
        self.assertFalse(compliance.append_instruction(
            "2026-12-23", "US", 90, path=self.path))
        self.assertTrue(compliance.append_instruction(
            "2026-12-23", "US", 50, path=self.path))
        self.assertEqual(len(compliance.latest_entries(self.path)), 1)

    def test_record_actual_and_summary(self):
        compliance.append_instruction("2026-12-23", "US", 90, path=self.path)
        compliance.append_instruction("2026-12-23", "KR", 0, path=self.path)
        entry = compliance.record_actual(
            "2026-12-23", "US", 85, reason="부분 체결", path=self.path)
        self.assertEqual(entry["diff_pp"], -5.0)
        result = compliance.summary(self.path)
        self.assertEqual(result["instructions"], 2)
        self.assertEqual(result["recorded"], 1)
        self.assertEqual(result["unrecorded"], 1)
        self.assertEqual(result["deviation_days"], 1)
        self.assertEqual(result["max_abs_diff_pp"], 5.0)
        self.assertEqual(result["adherence_rate"], 0.0)

    def test_record_without_instruction_fails(self):
        with self.assertRaisesRegex(ValueError, "지시 기록이 없습니다"):
            compliance.record_actual("2026-12-23", "US", 90, path=self.path)


class StateFileTests(unittest.TestCase):
    """7. state.json이 현재 코드·규칙과 어긋나지 않는다."""

    # [v29.60] CI는 monitor.py 실행 전에 테스트를 돈다(MR_PRE_RUN=1).
    #   그 시점의 state.json은 직전 실행이 만든 파일이라, 규칙·버전을
    #   바꾼 커밋이 들어온 날에는 어긋나는 것이 정상이다. 여기서 멈추면
    #   state.json을 새로 만들 monitor.py가 영영 돌지 못한다. 그래서
    #   실행 전 단계에서만 건너뛴다. 규칙 자체는 HashPinTests가 본다.
    @unittest.skipIf(os.environ.get("MR_PRE_RUN") == "1",
                     "CI 실행 전 단계: state.json은 곧 monitor.py가 다시 만든다")
    def test_state_matches_code_and_rules(self):
        state = json.loads(
            (BASE_DIR / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["_schema"], 8)
        self.assertEqual(state["version"], monitor.VERSION)
        self.assertEqual(state["rules_sha256"], RULES.sha256)
        self.assertEqual(state["rules"]["stuck_gap_pp"], RULES.stuck_gap_pp)



class CpSpreadFreshnessTests(unittest.TestCase):
    """[v29.60] 자금시장 축(CPSPREAD)도 신선도 한도 안에 있다."""

    def test_cpspread_has_age_limit(self):
        self.assertEqual(RULES.fred_max_age_dict["CPSPREAD"], 10)
        self.assertEqual(monitor.FRED_MAX_AGE["CPSPREAD"], 10)


class PendingCarryOverTests(unittest.TestCase):
    """[v29.60] 대기·고착 카운트는 버전이 아니라 규칙 해시로 이어받는다."""

    def test_same_rules_other_version_carries(self):
        prev = {"ver": "v0.0-old", "rules_sha256": RULES.sha256}
        self.assertTrue(monitor.pending_carries_over(prev))

    def test_rules_change_drops(self):
        prev = {"ver": monitor.VERSION, "rules_sha256": "0" * 64}
        self.assertFalse(monitor.pending_carries_over(prev))

    def test_history_without_hash_drops(self):
        prev = {"ver": monitor.VERSION}
        self.assertFalse(monitor.pending_carries_over(prev))

    def test_no_history(self):
        self.assertFalse(monitor.pending_carries_over(None))


if __name__ == "__main__":
    unittest.main()


class RegionOverrideTests(unittest.TestCase):
    """[v29.61] 지역별 규칙, 단기 추세 캡, 환율 복귀 판정."""

    def test_region_values(self):
        us, kr = RULES.for_region("US"), RULES.for_region("KR")
        self.assertEqual((us.pct_hi, us.nfci_axis_scale), (90.0, 1.0))
        self.assertEqual(us.short_trend_ma_days, 0)
        self.assertFalse(us.fx_reentry_gate)
        self.assertEqual(kr.pct_hi, 95.0)
        self.assertEqual(kr.alloc_points, RULES.alloc_points)   # 곡선은 기본 그대로
        self.assertEqual((kr.short_trend_ma_days, kr.short_trend_cap), (50, 50.0))
        self.assertTrue(kr.fx_reentry_gate)
        # 기본 필드는 바뀌지 않았다(표시 전용 축 등이 쓴다)
        self.assertEqual((RULES.pct_hi, RULES.nfci_axis_scale), (99.0, 0.7))

    def test_overrides_are_in_hash_and_roundtrip(self):
        self.assertNotEqual(RuleParams(region_overrides=()).sha256, APPROVED_LITERAL)
        again = RuleParams.from_mapping(RULES.to_dict())
        self.assertEqual(again, RULES)
        self.assertEqual(again.sha256, RULES.sha256)

    def test_unknown_override_rejected(self):
        with self.assertRaises(ValueError):
            RuleParams(region_overrides=(("US", (("no_such", 1),)),))
        with self.assertRaises(ValueError):
            RuleParams(region_overrides=(("JP", (("pct_hi", 90.0),)),))
        with self.assertRaises(ValueError):
            RuleParams(region_overrides=(("US", (("pct_hi", 70.0),)),))  # pct_lo 80보다 작다

    def test_short_trend_cap(self):
        from rules import apply_short_trend_cap
        kr = RULES.for_region("KR")
        self.assertEqual(apply_short_trend_cap(100, [True], params=kr), 50.0)
        self.assertEqual(apply_short_trend_cap(0, [True], params=kr), 0.0)
        self.assertEqual(apply_short_trend_cap(100, [False], params=kr), 100.0)
        self.assertEqual(apply_short_trend_cap(100, [None], params=kr), 100.0)
        self.assertEqual(apply_short_trend_cap(100, [True], params=RULES.for_region("US")), 100.0)

    def test_eom_change(self):
        eom = {"202608": ("20260831", 1400.0), "202611": ("20261130", 1330.0)}
        self.assertAlmostEqual(monitor._eom_change(eom, "202611", 3), 1330.0 / 1400.0 - 1)
        self.assertIsNone(monitor._eom_change(eom, "202611", 12))

    def test_monitor_uses_region_rules(self):
        from rules import alloc_from_score, pct_score
        self.assertEqual(monitor.alloc(10, "KR"), alloc_from_score(10, RULES.for_region("KR")))
        tab = RULES.pct_table_dict["자금시장"]
        self.assertEqual(monitor._pct_score("자금시장", 0.70),
                         pct_score(tab, 0.70, RULES.for_region("US")))
        self.assertEqual(monitor._axis_params("주택가격").pct_hi, 95.0)
        self.assertEqual(monitor._axis_params("인플레").pct_hi, 90.0)
