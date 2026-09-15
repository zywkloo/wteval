#!/usr/bin/env python3
from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wteval.capability import capability_metrics, load_runs, wilson_interval  # noqa: E402
from wteval.validate import validate_capability_run  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures" / "runs"


class CapabilityTests(unittest.TestCase):
    def test_fixtures_load(self) -> None:
        runs = load_runs(FIXTURES)
        self.assertEqual(len(runs), 8)
        self.assertEqual({r["arm"] for r in runs}, {"contract", "no_contract"})

    def test_unknown_field_rejected(self) -> None:
        run = copy.deepcopy(load_runs(FIXTURES)[0])
        run["secret_prompt"] = "do not store this"
        errors = validate_capability_run(run)
        self.assertTrue(any("unknown fields" in item for item in errors))

    def test_invalid_arm_rejected(self) -> None:
        run = copy.deepcopy(load_runs(FIXTURES)[0])
        run["arm"] = "with_contract"
        errors = validate_capability_run(run)
        self.assertTrue(any("arm" in item for item in errors))

    def test_duplicate_run_identity_rejected_even_with_distinct_ids(self) -> None:
        first = load_runs(FIXTURES)[0]
        second = copy.deepcopy(first)
        second["run_id"] = "distinct-run-id"
        duplicate_dir = self._write_runs([first, second])
        with self.assertRaisesRegex(ValueError, "duplicate run identity"):
            load_runs(duplicate_dir)

    def test_metrics_group_by_arm(self) -> None:
        metrics = capability_metrics(load_runs(FIXTURES))
        self.assertIn("contract", metrics["arms"])
        self.assertIn("no_contract", metrics["arms"])
        contract = metrics["arms"]["contract"]["overall"]
        no_contract = metrics["arms"]["no_contract"]["overall"]
        self.assertEqual(contract["n"], 4)
        self.assertEqual(no_contract["n"], 4)
        self.assertEqual(contract["verify_pass"]["count"], 3)
        self.assertEqual(no_contract["verify_pass"]["count"], 1)
        self.assertEqual(contract["scope_violation"]["count"], 0)
        self.assertEqual(no_contract["scope_violation"]["count"], 2)

    def test_wilson_interval_bounds(self) -> None:
        lo, hi = wilson_interval(3, 4)
        self.assertGreaterEqual(lo, 0.0)
        self.assertLessEqual(hi, 1.0)
        self.assertLessEqual(lo, hi)

    def test_verification_command_fields_validate(self) -> None:
        run = copy.deepcopy(load_runs(FIXTURES)[0])
        run["task"]["verification_command"] = "bash tests/run_all.sh"
        run["task"]["verification_description"] = "synthetic oracle"
        self.assertEqual(validate_capability_run(run), [])

    def test_verification_command_must_be_string(self) -> None:
        run = copy.deepcopy(load_runs(FIXTURES)[0])
        run["task"]["verification_command"] = 123
        errors = validate_capability_run(run)
        self.assertTrue(any("verification_command" in item for item in errors))

    def test_quota_per_verified_task_uses_observed_success_cohort(self) -> None:
        runs = load_runs(FIXTURES)
        for run in runs:
            run["usage"]["quota_context"] = self._context()
        runs[0]["usage"] = {"source": "unavailable", "source_confidence": "unavailable"}
        report = capability_metrics(runs)["arms"]["contract"]["overall"]
        self.assertEqual(report["n_quota_reported"], 3)
        self.assertEqual(report["n_quota_verified"], 2)
        self.assertAlmostEqual(report["quota_consumed"], 0.20)
        self.assertAlmostEqual(report["quota_per_verified_task"], 0.1)
        self.assertEqual(report["quota_coverage"], 0.75)

    @staticmethod
    def _context() -> dict:
        return {"provider": "synthetic", "bucket": "standard", "window": "5h", "unit": "fraction"}

    def test_quota_missing_and_legacy_context_stay_unknown(self) -> None:
        runs = load_runs(FIXTURES)
        for mode in ("legacy", "absent", "unavailable", "inferred"):
            with self.subTest(mode=mode):
                group = copy.deepcopy(runs)
                for run in group:
                    if mode == "absent":
                        run.pop("usage")
                    elif mode != "legacy":
                        run["usage"]["quota_context"] = self._context()
                        run["usage"]["source_confidence"] = mode
                report = capability_metrics(group)["arms"]["contract"]["overall"]
                self.assertIsNone(report["quota_consumed"])
                self.assertIsNone(report["quota_per_verified_task"])
                self.assertEqual(report["quota_coverage"], 0)

    def test_quota_does_not_add_incompatible_units(self) -> None:
        for field in self._context():
            with self.subTest(field=field):
                runs = load_runs(FIXTURES)[:2]
                for run in runs:
                    run["usage"]["quota_context"] = self._context()
                runs[1]["usage"]["quota_context"][field] = "different"
                report = capability_metrics(runs)["arms"]["contract"]["overall"]
                self.assertEqual(len(report["quota_cohorts"]), 2)
                self.assertEqual(report["quota_status"], "mixed_units")
                self.assertIsNone(report["quota_consumed"])
                self.assertIsNone(report["quota_per_verified_task"])

    def test_explicit_zero_quota_is_observed(self) -> None:
        runs = load_runs(FIXTURES)[:1]
        runs[0]["usage"].update(quota_context=self._context(), subscription_quota_delta=0)
        report = capability_metrics(runs)["arms"]["contract"]["overall"]
        self.assertEqual(report["quota_per_verified_task"], 0)
        self.assertEqual(report["quota_coverage"], 1)

    def test_agent_failures_are_attempted_but_not_scored(self) -> None:
        runs = load_runs(FIXTURES)[:1]
        runs[0]["result"]["agent_status"] = "agent_failed"
        report = capability_metrics(runs)["arms"]["contract"]["overall"]
        self.assertEqual(report["n"], 1)
        self.assertEqual(report["n_completed"], 0)
        self.assertEqual(report["agent_status"]["agent_failed"], 1)
        self.assertIsNone(report["verify_pass"]["rate"])

    def test_legacy_agent_status_in_notes_is_recovered(self) -> None:
        runs = load_runs(FIXTURES)[:1]
        runs[0]["notes"] = json.dumps({"agent": {"status": "agent_failed"}})
        report = capability_metrics(runs)["arms"]["contract"]["overall"]
        self.assertEqual(report["agent_status"]["agent_failed"], 1)
        self.assertEqual(report["n_completed"], 0)

    def test_quota_context_validates_as_closed_object(self) -> None:
        run = load_runs(FIXTURES)[0]
        run["usage"]["quota_context"] = self._context()
        self.assertEqual(validate_capability_run(run), [])
        for value in (None, {}, {**self._context(), "unit": 2}, {**self._context(), "extra": "bad"}):
            run["usage"]["quota_context"] = value
            self.assertTrue(validate_capability_run(run))

    def _write_runs(self, runs: list[dict]) -> Path:
        import tempfile

        root = Path(tempfile.mkdtemp())
        for index, run in enumerate(runs):
            (root / f"run-{index}.json").write_text(json.dumps(run), encoding="utf-8")
        self.addCleanup(lambda: __import__("shutil").rmtree(root))
        return root


if __name__ == "__main__":
    unittest.main()
