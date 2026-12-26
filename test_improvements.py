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
APPROVED_LITERAL = "8cad546e8c344d7d927ead41aacf97bf615a8260a8c292347b9e1ee7acb74369"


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
            [(90, 90), (90, 90), (0, 90), (0, 90)],
        )
        # 90%로 +10%, 0%, -50% 구간을 먹는다. [v29.62] 마지막 행의 지시는
        # 뒤에 수익 구간이 없어 포지션이 되지 않고, 비용도 빼지 않는다.
        expected = 1.09 * 0.55
        self.assertAlmostEqual(result["final_equity"], expected)
        self.assertEqual(result["final_allocation"], 90)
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
        self.assertEqual(kr.short_trend_ma_days, 0)   # [v29.62] 50일선 캡 뺐다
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
        on = RuleParams(short_trend_ma_days=50, short_trend_cap=50.0, region_overrides=())
        self.assertEqual(apply_short_trend_cap(100, [True], params=on), 50.0)
        self.assertEqual(apply_short_trend_cap(0, [True], params=on), 0.0)
        self.assertEqual(apply_short_trend_cap(100, [False], params=on), 100.0)
        self.assertEqual(apply_short_trend_cap(100, [None], params=on), 100.0)
        for rg in ("US", "KR"):   # [v29.62] 운영에서는 어느 지역도 켜지 않는다
            self.assertEqual(apply_short_trend_cap(100, [True], params=RULES.for_region(rg)), 100.0)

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


class ScoreToDecisionTests(unittest.TestCase):
    """[v29.62] 점수 계산(monitor) → 배분 곡선 → decide() 연결을 검사한다."""

    def setUp(self):
        self._saved = {k: getattr(monitor, k) for k in ("FR", "EC", "F", "FAILS", "FALLBACKS")}
        monitor.FR, monitor.EC, monitor.F = {}, {}, {}
        monitor.FAILS, monitor.FALLBACKS = [], []

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(monitor, k, v)

    @staticmethod
    def _monthly(values, last=(2026, 11)):
        """과거→현재 값 목록을 FRED 모양(최신순 hist/hdates)으로."""
        y, m = last
        dates = []
        for k in range(len(values) - 1, -1, -1):
            t = y * 12 + (m - 1) - k
            dates.append("%04d-%02d-01" % (t // 12, t % 12 + 1))
        return {"hist": list(reversed(values)), "hdates": list(reversed(dates)),
                "date": dates[-1], "cur": values[-1]}

    def test_us_inflation_axis_to_decision(self):
        # CPI 전년비 9.79% = 눈금 95분위. 미국 만점 90분위라 100점.
        monitor.FR["CPIAUCSL"] = self._monthly([100.0] + [100.0] * 11 + [109.79])
        score, parts = monitor.us_crash_v29()
        self.assertEqual(round(score), 100)
        self.assertEqual(parts[0][0], "인플레")
        target = min(monitor.alloc(score, "US"), 100)
        self.assertEqual(target, 0.0)
        d = decide(90.0, target, params=RULES.for_region("US"), gap_days=1)
        self.assertEqual((d.exec_alloc, d.pending_dir, d.reason), (90.0, -1, "pending_confirmation"))
        d2 = decide(90.0, target, pending_dir=d.pending_dir, pending_count=d.pending_count,
                    params=RULES.for_region("US"), gap_days=1)
        self.assertEqual(d2.exec_alloc, 0.0)

    def test_nan_axis_is_missing_not_calm(self):
        monitor.FR["CPIAUCSL"] = self._monthly([100.0] * 12 + [float("nan")])
        score, parts = monitor.us_crash_v29()
        self.assertIsNone(parts[0][2])          # 원값 None = 미측정
        self.assertTrue(any("NaN" in f for f in monitor.FAILS))

    def test_kr_fx_reentry_gate(self):
        base = {"yoy": 20.0, "date": "202611", "asof_day": "20261130"}
        monitor.EC["usdkrw_eom"] = dict(base, mom3=0.01)     # 원화 약세 지속
        s_on, parts = monitor.kr_crash_v29(0.0)
        self.assertEqual(round(s_on), 100)
        monitor.EC["usdkrw_eom"] = dict(base, mom3=-0.02)    # 3개월 원화 강세
        s_off, parts = monitor.kr_crash_v29(0.0)
        self.assertEqual(s_off, 0.0)
        self.assertEqual(dict((p[0], p[1]) for p in parts)["환율"], 0.0)
        monitor.EC["usdkrw_eom"] = dict(base, mom3=None)     # 모르면 끄지 않는다
        self.assertEqual(round(monitor.kr_crash_v29(0.0)[0]), 100)


class RoundingAndComplianceTests(unittest.TestCase):
    """[v29.62] 반올림 규칙과 이행 로그 같은 날 지시 변경."""

    def test_half_goes_to_lower_allocation(self):
        from rules import alloc_from_score
        self.assertEqual(alloc_from_score(45), 40.0)   # 42.5 → 40
        self.assertEqual(alloc_from_score(55), 25.0)   # 27.5 → 25 (전에는 30)
        self.assertEqual(alloc_from_score(46), 40.0)   # 41 → 40
        self.assertEqual(alloc_from_score(44), 45.0)   # 44 → 45

    def test_nan_percentile_is_missing(self):
        from rules import percentile_of
        self.assertIsNone(percentile_of({50: 1.0, 100: 2.0}, float("nan")))

    def test_same_day_instruction_change_keeps_actual(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.jsonl"
            compliance.append_instruction("2026-12-26", "US", 50, path=path)
            compliance.record_actual("2026-12-26", "US", 50, path=path)
            compliance.append_instruction("2026-12-26", "US", 0, path=path)
            s = compliance.summary(path)
            self.assertEqual((s["recorded"], s["unrecorded"]), (1, 0))
            self.assertEqual(s["deviations"][0]["diff_pp"], 50.0)

    def test_initial_allocation_from_rules(self):
        src = (BASE_DIR / "monitor.py").read_text(encoding="utf-8")
        self.assertNotIn("prev['exec'] if prev else 90\n", src)


class CashInterestTests(unittest.TestCase):
    """[v29.62] 현금 부분 이자와 옛(현금 0%) 결과를 함께 낸다."""

    def test_cash_interest_on_uninvested_part(self):
        params = RuleParams(initial_allocation=0, region_overrides=())
        rows = [BacktestRow(date=date(2024, 1, 1), price=100, score=100, cash_rate=3.65),
                BacktestRow(date=date(2024, 1, 11), price=100, score=100, cash_rate=3.65)]
        r = run_backtest(rows, params)
        # 비중 0%, 10일, 연 3.65% → 0.1%
        self.assertAlmostEqual(r["final_equity"], 1.001)
        self.assertAlmostEqual(r["final_equity_cash0"], 1.0)
        self.assertTrue(r["cash_rate_used"])

    def test_csv_accepts_cash_rate(self):
        from rules import rows_from_csv_text
        rows = rows_from_csv_text("date,price,score,cash_rate\n2024-01-02,100,0,4.5\n2024-01-03,101,0,4.5\n")
        self.assertEqual(rows[0].cash_rate, 4.5)


class AuditFixTests(unittest.TestCase):
    """v29.62 전수 점검에서 고친 것."""

    def test_dashboard_rules_hash_matches_approved(self):
        html = (BASE_DIR / "시장_분석_대시보드_v29_15.html").read_text(encoding="utf-8")
        self.assertIn("const RULES_SHA256 = '%s';" % APPROVED_PARAMS_SHA256, html)

    def test_dashboard_has_no_visible_version_tags_in_header(self):
        html = (BASE_DIR / "시장_분석_대시보드_v29_15.html").read_text(encoding="utf-8")
        head = html.split("<script>", 1)[0]
        import re
        visible = re.sub(r"<!--.*?-->", "", head, flags=re.S)
        self.assertNotRegex(visible, r"\[v29\.\d+\]")

    def test_fmt_asof_normalizes(self):
        self.assertEqual(monitor._fmt_asof("202610"), "2026-10")
        self.assertEqual(monitor._fmt_asof("20261224"), "2026-12-24")
        self.assertEqual(monitor._fmt_asof("2026-12-24"), "2026-12-24")
        self.assertIsNone(monitor._fmt_asof(None))

    def test_pct_table_rejects_nan(self):
        with self.assertRaises(ValueError):
            build_report("date,axis,value\n2020-01-01,인플레,1\n2020-02-01,인플레,nan\n",
                         walk_forward=False, min_history=1)

    def test_monitor_target_uses_rules_single_source(self):
        # 목표 = min(곡선, 캡)은 rules.target_allocation 하나로 정한다.
        from rules import target_allocation
        us = RULES.for_region("US")
        self.assertEqual(target_allocation(0, 25, params=us), 25)
        self.assertEqual(target_allocation(55, 100, params=us), 25)   # 가운데 → 낮은 쪽

    def test_holiday_note_is_not_alloc_failure(self):
        # 주말·휴일에 Actions 가 빨간불이 되던 것(12-20·12-21 실측).
        self.assertFalse(monitor.alloc_related(
            '휴장일:US 오늘 시세가 어제와 같다(기준 종가 740.23) — 휴장일로 보고 확인을 진행하지 않았다'))
        self.assertTrue(monitor.alloc_related('2일확인:직전 실행이 6일 전(2026-12-01) — 대기 방향을 버리고 확인을 다시 받는다'))


class HeatBoostTests(unittest.TestCase):
    """v29.63 한국 과열 증폭."""

    def test_kr_only(self):
        from rules import heat_boost_active
        self.assertEqual(RULES.for_region("KR").heat_boost_threshold, 80.0)
        self.assertEqual(RULES.for_region("US").heat_boost_threshold, 0.0)
        self.assertFalse(heat_boost_active(99, RULES.for_region("US")))

    def test_boost_lowers_start_only_when_hot(self):
        from rules import boosted_params
        kr = RULES.for_region("KR")
        self.assertEqual(boosted_params(80, kr).pct_lo, 70.0)
        self.assertEqual(boosted_params(79.9, kr).pct_lo, kr.pct_lo)
        self.assertEqual(boosted_params(None, kr).pct_lo, kr.pct_lo)
        self.assertEqual(boosted_params(float("nan"), kr).pct_lo, kr.pct_lo)
        self.assertEqual(boosted_params(90, kr).pct_hi, kr.pct_hi)

    def test_monitor_kr_axes_use_boost(self):
        saved = monitor.HEAT_KR
        try:
            monitor.HEAT_KR = {"axes": [{"score": 90}, {"score": 75}]}
            self.assertEqual(monitor._axis_params("경상수지").pct_lo, 70.0)
            self.assertEqual(monitor._axis_params("인플레").pct_lo, RULES.for_region("US").pct_lo)
            monitor.HEAT_KR = {"axes": [{"score": 44}, {"score": 70}]}
            self.assertEqual(monitor._axis_params("경상수지").pct_lo, 80.0)
            # [v29.67] 과열 자료가 없으면 증폭을 켠 것으로 본다(결측을 평온으로 읽지 않음)
            monitor.HEAT_KR = None
            self.assertEqual(monitor._axis_params("원달러").pct_lo, 70.0)
        finally:
            monitor.HEAT_KR = saved

    def test_boost_raises_score_for_same_value(self):
        from rules import pct_score, boosted_params
        kr = RULES.for_region("KR")
        tab = RULES.pct_table_dict["경상수지"]
        v = (tab[70] + tab[80]) / 2   # 약 75백분위: 평소 0점, 과열이면 점수가 붙는다
        self.assertEqual(pct_score(tab, v, kr), 0.0)
        self.assertGreater(pct_score(tab, v, boosted_params(85, kr)), 0.0)

    def test_heat_saved_in_history_entry(self):
        su, sk = monitor.HEAT, monitor.HEAT_KR
        try:
            monitor.HEAT = {"axes": [{"name": "가격 선행", "score": 89}, {"name": "안전자산 외면", "score": 85}]}
            monitor.HEAT_KR = {"axes": [{"name": "가격 선행", "score": 90}, {"name": "안전자산 외면", "score": 74}]}
            self.assertEqual(monitor.heat_hist_entry("US"), {"lead": 89, "safe": 85})
            kr = monitor.heat_hist_entry("KR")
            self.assertEqual((kr["lead"], kr["safe"], kr["avg"], kr["boost"]), (90, 74, 82.0, True))
            monitor.HEAT_KR = None
            kr = monitor.heat_hist_entry("KR")
            # [v29.67] 과열을 못 받은 날은 증폭을 켠 것으로 계산한다
            self.assertEqual((kr["lead"], kr["avg"], kr["boost"]), (None, None, True))
        finally:
            monitor.HEAT, monitor.HEAT_KR = su, sk


class RulesReplayTests(unittest.TestCase):
    """v29.63 규칙이 바뀌면 최근 이력을 지금 규칙으로 다시 계산한다."""

    def _entries(self, caps, pxs, raw_cpi=3.0):
        out = []
        for i, (cap, px) in enumerate(zip(caps, pxs)):
            out.append({"date": "2026-12-%02d" % (i + 1), "exec": 0.0, "cap": cap, "px": px,
                        "axes_detail": [["인플레", 0, raw_cpi, None], ["금융환경", 0, 0.05, None],
                                        ["자금시장", 0, 0.05, None]]})
        return out

    def test_replay_matches_backtest_engine(self):
        from rules import run_backtest, BacktestRow
        saved = monitor.TODAY
        try:
            monitor.TODAY = "2026-12-31"
            es = self._entries([0, 0, 50, 50, 0, 0, 0], [100, 101, 102, 103, 99, 99, 98])
            st = monitor.replay_region(es, "US")
            rows = []
            prev = None
            for e in es:
                rows.append(BacktestRow(date=date.fromisoformat(e["date"]), price=float(e["px"]),
                                        score=round(monitor.rescore_entry(e, "US"), 4),
                                        trend_cap=float(monitor.recap_entry(e, "US")),
                                        new_observation=not (prev is not None and e["px"] == prev)))
                prev = e["px"]
            last = run_backtest(rows, RULES.for_region("US"))["ledger"][-1]
            for k in ("exec", "pending_dir", "pending_count", "stuck_dir", "stuck_count"):
                self.assertEqual(st[k], last[k], k)
            # 옛 규칙 캡 0 은 지금 규칙의 전량 이탈 캡(25)으로 옮겨진다.
            self.assertEqual(st["exec"], 25.0)
        finally:
            monitor.TODAY = saved

    def test_replay_excludes_today(self):
        saved = monitor.TODAY
        try:
            es = self._entries([0, 0, 0], [100, 101, 102])
            monitor.TODAY = es[-1]["date"]
            st = monitor.replay_region(es, "US")
            self.assertEqual(st["date"], es[-2]["date"])
        finally:
            monitor.TODAY = saved

    def test_recap_uses_flags_when_recorded(self):
        us = RULES.for_region("US")
        self.assertEqual(monitor.recap_entry({"cap": 0}, "US"), us.trend_cap_all_below)
        self.assertEqual(monitor.recap_entry({"cap": 50}, "US"), 50.0)
        e = {"cap": 0, "tflags": {"below200": [True, False], "early": False}}
        self.assertEqual(monitor.recap_entry(e, "US"), us.trend_cap_partial)
        e = {"tflags": {"below200": [True], "early": True}}
        self.assertEqual(monitor.recap_entry(e, "KR"), RULES.for_region("KR").trend_cap_clear)

    def test_needs_replay_once(self):
        self.assertFalse(monitor.needs_replay(None))
        self.assertTrue(monitor.needs_replay({"exec": 0}))
        self.assertTrue(monitor.needs_replay({"exec": 0, "state_basis": "옛해시"}))
        self.assertFalse(monitor.needs_replay({"exec": 0, "state_basis": RULES.sha256}))

    def test_rescore_kr_boost_and_fx_gate_from_record(self):
        tab = RULES.pct_table_dict["원달러"]
        v = (tab[70] + tab[80]) / 2
        e = {"axes_detail": [["환율", 0, v, None]]}
        self.assertEqual(monitor.rescore_entry(e, "KR"), 0.0)
        e_hot = dict(e, heat={"avg": 85})
        self.assertGreater(monitor.rescore_entry(e_hot, "KR"), 0.0)
        e_gate = dict(e_hot, fx_mom3=-0.02)
        self.assertEqual(monitor.rescore_entry(e_gate, "KR"), 0.0)
        self.assertEqual(monitor.rescore_entry({"axes_detail": []}, "KR", us_score=40), 40.0)

    def test_brief_shows_change_and_pending_after_replay(self):
        c = {"label": "🇺🇸 미국", "exec": 25.0, "prev": 0.0, "pending": 50.0, "target": 50.0,
             "decide_reason": "rules_replayed_inside_hysteresis_band"}
        t = monitor.brief_action(c)
        self.assertIn("0% → 25%", t)
        self.assertIn("50%", t)
        self.assertIn("규칙 변경", t)


class MissingAxisFloorTests(unittest.TestCase):
    """[v29.65] 붕괴 축 결측은 평온이 아니다: max(마지막 점수, 50점)으로 보고 줄인다."""

    def setUp(self):
        self._fr, self._ec = monitor.FR, monitor.EC
        self._fb = list(monitor.FALLBACKS)

    def tearDown(self):
        monitor.FR, monitor.EC = self._fr, self._ec
        monitor.FALLBACKS[:] = self._fb

    def test_floor_value_in_rules(self):
        self.assertEqual(RULES.missing_axis_floor, 50.0)
        from rules import missing_axis_score
        self.assertEqual(missing_axis_score(None), 50.0)
        self.assertEqual(missing_axis_score(80.0), 80.0)
        self.assertEqual(missing_axis_score(float("nan")), 50.0)
        self.assertEqual(missing_axis_score(30.0, RuleParams(missing_axis_floor=0.0)), 0.0)

    def test_us_all_fred_missing_reduces_instead_of_freezing(self):
        # 실제 운영 함수: FRED가 통째로 빠진 날
        monitor.FR = {}
        score, axes = monitor.us_crash_v29()
        self.assertEqual(score, 0.0)                       # 종전: 평온
        self.assertTrue(all(a[2] is None for a in axes))
        hist = [{'date': '2000-01-01', 'axes_detail': [['자금시장', 80.0, 1.2, None]]}]
        fl, fax = monitor.apply_missing_floor('US', score, axes, hist)
        self.assertEqual(fl, 80.0)                         # 마지막 점수가 더 높으면 그 값
        self.assertTrue(all(a[2] is None for a in fax))    # 원값은 결측 표시 그대로
        fl2, _ = monitor.apply_missing_floor('US', score, axes, [])
        self.assertEqual(fl2, 50.0)
        # 무효(직전 배분 묶기)로 가지 않는다
        miss = [a[0] for a in fax if a[2] is None]
        self.assertEqual(monitor.axis_hold_flags('US', fax, miss), (False, False))
        # 50점이면 배분 상한 35%, 매수 차단 중에도 줄이는 쪽은 이틀 확인 뒤 집행
        P = RULES.for_region('US')
        tgt = target_allocation(fl2, 100.0, params=P)
        self.assertEqual(tgt, 35.0)
        d1 = decide(90.0, tgt, valid=True, buy_blocked=True, gap_days=1, params=P)
        d2 = decide(d1.exec_alloc, tgt, pending_dir=d1.pending_dir, pending_count=d1.pending_count,
                    valid=True, buy_blocked=True, gap_days=1, params=P)
        self.assertEqual(d2.exec_alloc, 35.0)
        # 종전 규칙(무효 → 보류)이었다면 90%에 묶였다
        self.assertEqual(decide(90.0, tgt, valid=False, params=P).exec_alloc, 90.0)

    def test_kr_own_axes_missing_and_us_transfer(self):
        monitor.EC = {}
        score, axes = monitor.kr_crash_v29(50.0)           # 미국 결측 바닥값이 전이된 경우
        own = [a for a in axes if a[0] != '미국전이']
        self.assertTrue(all(a[2] is None for a in own))
        fl, fax = monitor.apply_missing_floor('KR', score, axes, [])
        self.assertEqual(fl, 50.0)
        us = [a for a in fax if a[0] == '미국전이'][0]
        self.assertEqual(us[1], 50.0)                      # 미국전이는 미국 점수 그대로
        miss = [a[0] for a in fax if a[2] is None and a[0] != '미국전이']
        self.assertEqual(monitor.axis_hold_flags('KR', fax, miss), (False, False))

    def test_no_missing_is_unchanged(self):
        axes = [('인플레', 12.0, 3.1, None), ('금융환경', 0.0, 0.1, None), ('자금시장', 0.0, 0.05, None)]
        self.assertEqual(monitor.apply_missing_floor('US', 12.0, axes, []), (12.0, axes))

    def test_floor_off_keeps_old_behavior(self):
        axes = [('인플레', 0.0, None, None)]
        P = RuleParams(missing_axis_floor=0.0)
        self.assertEqual(monitor.apply_missing_floor('US', 0.0, axes, [], params=P), (0.0, axes))

    def test_last_score_skips_missing_days(self):
        hist = [{'date': '2000-01-03', 'axes_detail': [['인플레', 50.0, None, None]]},
                {'date': '2000-01-02', 'axes_detail': [['인플레', 64.0, 5.1, None]]}]
        self.assertEqual(monitor._last_axis_score(hist, '인플레'), 64.0)

    def test_replay_rescore_treats_missing_as_floor(self):
        e = {'date': '2000-01-01', 'axes_detail': [['인플레', 0, None, None], ['금융환경', 0, 0.0, None]]}
        self.assertEqual(monitor.rescore_entry(e, 'US'), 50.0)


class KrRateHeatAxisTests(unittest.TestCase):
    """[v29.65] 한국 금리과열 축: 국고채 6개월 상승과 코스피 1년 수익이 둘 다 높을 때만."""

    def setUp(self):
        self._saved_ec = monitor.HEAT_KR_EC
        self._fails = list(monitor.FAILS)

    def tearDown(self):
        monitor.HEAT_KR_EC = self._saved_ec
        monitor.FAILS[:] = self._fails

    @staticmethod
    def _ec(ktb_now, ktb_6m, kospi_now, kospi_1y, last_day=date(2026, 9, 22)):
        t0 = last_day.year * 12 + last_day.month - 1
        ktb = [('%04d%02d' % ((t0 - k) // 12, (t0 - k) % 12 + 1), ktb_now if k == 0 else ktb_6m)
               for k in range(6, -1, -1)]
        from datetime import timedelta as _td
        days = [last_day - _td(days=k) for k in range(370, -1, -1)]
        kospi = [(d.strftime('%Y%m%d'), kospi_1y if d <= last_day - _td(days=365) else kospi_now) for d in days]
        return {'ktb3': ktb, 'kospi': kospi}

    def test_only_kr_has_axis(self):
        self.assertTrue(RULES.for_region('KR').rate_heat_axis)
        self.assertFalse(RULES.for_region('US').rate_heat_axis)
        self.assertIn('국고채급등', RULES.pct_table_dict)
        self.assertIn('코스피과열', RULES.pct_table_dict)

    def test_both_high_fires(self):
        ec = self._ec(3.0, 1.5, 200.0, 100.0)            # +1.5%p, +100%
        sc_, pct, det = monitor.kr_rate_heat(ec, today=date(2026, 9, 23))
        self.assertGreater(pct, 95.0)
        self.assertEqual(sc_, 100.0)
        self.assertEqual(det['rate'], 1.5)

    def test_one_high_only_is_calm(self):
        ec = self._ec(3.0, 1.5, 105.0, 100.0)            # 금리만 급등, 코스피 +5%
        sc_, pct, _ = monitor.kr_rate_heat(ec, today=date(2026, 9, 23))
        self.assertEqual(sc_, 0.0)
        ec = self._ec(1.5, 1.5, 200.0, 100.0)            # 과열만
        sc_, pct, _ = monitor.kr_rate_heat(ec, today=date(2026, 9, 23))
        self.assertEqual(sc_, 0.0)

    def test_missing_or_stale_is_missing_not_calm(self):
        sc_, pct, _ = monitor.kr_rate_heat({}, today=date(2026, 9, 23))
        self.assertIsNone(pct)
        ec = self._ec(3.0, 1.5, 200.0, 100.0)
        sc_, pct, _ = monitor.kr_rate_heat(ec, today=date(2026, 12, 30))   # 석 달 묵음
        self.assertIsNone(pct)
        axes = [('금리과열', 0.0, None, None), ('미국전이', 0.0, None, None)]
        fl, _ = monitor.apply_missing_floor('KR', 0.0, axes, [])
        self.assertEqual(fl, 50.0)

    def test_kr_crash_includes_axis(self):
        monitor.HEAT_KR_EC = self._ec(3.0, 1.5, 200.0, 100.0, last_day=date.today())
        _ec_bak = monitor.EC
        try:
            monitor.EC = {}
            score, parts = monitor.kr_crash_v29(0.0)
        finally:
            monitor.EC = _ec_bak
        names = [p[0] for p in parts]
        self.assertIn('금리과열', names)
        self.assertEqual(score, 100.0)

    def test_replay_rescore_uses_axis(self):
        e = {'date': '2026-09-23', 'axes_detail': [['금리과열', 100.0, 97.0, None]]}
        self.assertEqual(monitor.rescore_entry(e, 'KR'), 100.0)
        e2 = {'date': '2026-09-23', 'axes_detail': [['금리과열', 0.0, 70.0, None]]}
        self.assertEqual(monitor.rescore_entry(e2, 'KR'), 0.0)
        # 미국 이력에는 이 축이 없다
        self.assertEqual(monitor.rescore_entry(e, 'US'), 0.0)



class ReviewFixesV2967Tests(unittest.TestCase):
    """[v29.67] 코드 검토에서 나온 세 가지."""

    def setUp(self):
        self._notes = list(monitor.DATA_NOTES)
        self._fb = list(monitor.FALLBACKS)
        self._heat = monitor.HEAT_KR

    def tearDown(self):
        monitor.DATA_NOTES[:] = self._notes
        monitor.FALLBACKS[:] = self._fb
        monitor.HEAT_KR = self._heat

    # 1. 물가 발표 일정
    def test_cpi_not_stale_before_scheduled_release(self):
        from rules import monthly_release_stale
        due = dict(RULES.monthly_release_due)["CPIAUCSL"]
        # BLS 2027 일정: 2026-12 CPI는 2027-01-13. 그 전날 최신 관측은 2026-11.
        rel = {(2026, 11): date(2026, 12, 10), (2026, 12): date(2027, 1, 13), (2027, 1): date(2027, 2, 11),
               (2027, 2): date(2027, 3, 10), (2027, 3): date(2027, 4, 13), (2027, 4): date(2027, 5, 12),
               (2027, 5): date(2027, 6, 10), (2027, 6): date(2027, 7, 14), (2027, 7): date(2027, 8, 11),
               (2027, 8): date(2027, 9, 14), (2027, 9): date(2027, 10, 14), (2027, 10): date(2027, 11, 10),
               (2027, 11): date(2027, 12, 10)}
        from datetime import timedelta as _td
        d = date(2026, 12, 27); stale_days = 0
        while d <= date(2027, 12, 31):
            seen = max(m for m, r in rel.items() if r + _td(days=1) <= d)
            stale_days += monthly_release_stale(date(seen[0], seen[1], 1), d, due)
            d += _td(days=1)
        self.assertEqual(stale_days, 0)
        # 옛 70일 한도였다면 묵음으로 판정되는 날이 있었다
        self.assertGreater((date(2027, 1, 12) - date(2026, 11, 1)).days, 70)

    def test_cpi_real_delay_still_caught(self):
        from rules import monthly_release_stale
        due = dict(RULES.monthly_release_due)["CPIAUCSL"]
        # 2025 정부 폐쇄: 9월 값이 최신인 채 12월 18일까지 감
        self.assertTrue(monthly_release_stale(date(2025, 9, 1), date(2025, 11, 28), due))
        self.assertFalse(monthly_release_stale(date(2025, 9, 1), date(2025, 11, 27), due))
        # 2013 폐쇄: 8월 값이 최신인 채 10월 30일까지
        self.assertTrue(monthly_release_stale(date(2013, 8, 1), date(2013, 10, 30), due))

    # 2. 규칙 변경 재계산
    def test_replay_respects_past_buy_block(self):
        def ent(d, px, blocked):
            return {'date': d, 'px': px, 'exec': 0.0, 'invalid': False, 'blocked_in': blocked,
                    'axes_detail': [['인플레', 0.0, 2.0, None], ['금융환경', 0.0, 0.0, None], ['자금시장', 0.0, 0.1, None]],
                    'tflags': {'below200': [False, False], 'early': False}}
        es = [ent('2026-01-0%d' % k, 100 + k, True) for k in range(1, 6)]
        st = monitor.replay_region(es, 'US')
        self.assertEqual(float(st['exec']), 0.0)        # 매수 차단 날뿐이라 0%에서 못 올라간다
        es2 = [dict(e, blocked_in=False) for e in es]
        st2 = monitor.replay_region(es2, 'US')
        self.assertGreater(float(st2['exec']), 0.0)

    def test_old_entries_infer_block_from_missing_axis(self):
        e = {'axes_detail': [['인플레', 50.0, None, None], ['미국전이', 0.0, None, None]]}
        self.assertTrue(monitor.entry_blocked(e))
        e = {'axes_detail': [['인플레', 0.0, 2.0, None], ['미국전이', 0.0, None, None]]}
        self.assertFalse(monitor.entry_blocked(e))

    def test_replay_starts_from_held_allocation(self):
        def ent(d, px, ex):
            return {'date': d, 'px': px, 'exec': ex, 'invalid': False, 'blocked_in': False,
                    'axes_detail': [['인플레', 0.0, 2.0, None], ['금융환경', 0.0, 0.0, None], ['자금시장', 0.0, 0.1, None]],
                    'tflags': {'below200': [False, True], 'early': False}}
        # 실제 보유 40%, 목표 50%(밴드 안). 90%에서 출발하면 50%로 끝났다.
        es = [ent('2026-01-0%d' % k, 100 + k, 40.0) for k in range(1, 5)]
        st = monitor.replay_region(es, 'US')
        self.assertEqual(float(st['target']), 50.0)
        self.assertEqual(float(st['exec']), 40.0)

    # 3. 과열 결측·이상값
    def test_heat_missing_boost_is_recorded(self):
        monitor.HEAT_KR = None
        self.assertEqual(monitor._axis_params("경상수지").pct_lo, 70.0)
        self.assertTrue(any('과열 자료 없음' in n for n in monitor.DATA_NOTES))

    def test_rescore_heat_missing_only_when_recorded(self):
        e_old = {'axes_detail': [['대외수지', 0, 7000.0, None]]}            # 과열 기록 없는 옛 줄
        e_new = {'axes_detail': [['대외수지', 0, 7000.0, None]], 'heat': {'avg': None}}
        self.assertLess(monitor.rescore_entry(e_old, 'KR'), monitor.rescore_entry(e_new, 'KR'))

    def test_outlier_alert(self):
        axes = [('대외수지', 0.0, -422618.4, None), ('환율', 0.0, -8.44, None), ('미국전이', 0.0, None, None)]
        notes = monitor.axis_outliers('KR', axes)
        self.assertEqual(len(notes), 1)
        self.assertIn('대외수지', notes[0])
        self.assertEqual(monitor.axis_outliers('US', [('인플레', 0.0, 3.7, None)]), [])
