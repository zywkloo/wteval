from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from admit_history import (  # noqa: E402
    DEFAULT_EXTENSION_GROUPS,
    candidate_reason,
    decide,
    find_duplicates,
    group_extension,
    load_extension_groups,
    minimize_extension,
    parse_changes,
    partition,
    repair_changes,
    summarize_jest,
    task_statement,
    verification_command,
)


def _attempt(status: str, kind: str | None = None) -> dict:
    return {"status": status, "kind": kind or status}


def _admitted(commit: str, subject: str, signature: list[str], date: str = "2026-06-01T00:00:00Z") -> dict:
    return {"commit": commit, "subject": subject, "date": date, "status": "admitted",
            "content_signature": signature}


class TestAdmitHistory(unittest.TestCase):
    def test_parse_changes_keeps_rename_source(self) -> None:
        changes = parse_changes("M\tapps/web/src/a.ts\nR087\tapps/web/src/old.ts\tapps/web/src/new.ts\nD\tdocs/x.md\n")
        self.assertEqual(changes, [
            ("M", "apps/web/src/a.ts", None),
            ("R", "apps/web/src/new.ts", "apps/web/src/old.ts"),
            ("D", "docs/x.md", None),
        ])

    def test_partition_separates_tests_sources_dependencies_and_others(self) -> None:
        changes = [
            ("M", "apps/web/src/imports/rules.ts", None),
            ("A", "apps/web/__tests__/imports.test.ts", None),
            ("M", "apps/web/__tests__/helpers/factory.ts", None),
            ("A", "apps/web/__tests__/helpers/factory.test.ts", None),
            ("M", "packages/pricing/src/rates.ts", None),
            ("M", "docs/imports.md", None),
            ("M", "contracts/imports.json", None),
            ("M", "apps/web/package.json", None),
        ]
        parts = partition(changes, "apps/web")
        self.assertEqual([p for _s, p, _o in parts["sources"]],
                         ["apps/web/src/imports/rules.ts", "packages/pricing/src/rates.ts"])
        self.assertEqual(len(parts["tests"]), 3)
        self.assertEqual(parts["runnable"], ["apps/web/__tests__/imports.test.ts"])
        self.assertEqual([p for _s, p, _o in parts["others"]], ["docs/imports.md", "contracts/imports.json"])
        self.assertEqual([p for _s, p, _o in parts["extension"]], ["contracts/imports.json"])
        self.assertEqual(candidate_reason(parts), "dependency_change")

    def test_candidate_reason_requires_runnable_tests_in_package_root(self) -> None:
        parts = partition([("M", "packages/pricing/src/score.ts", None),
                           ("M", "packages/pricing/src/score.test.ts", None)], "apps/web")
        self.assertEqual(candidate_reason(parts), "no_runnable_test_in_package_root")
        parts = partition([("M", "apps/web/src/a.ts", None),
                           ("D", "apps/web/__tests__/a.test.ts", None)], "apps/web")
        self.assertEqual(candidate_reason(parts), "no_runnable_test_in_package_root")
        parts = partition([("M", "apps/web/src/a.ts", None),
                           ("M", "apps/web/__tests__/a.test.ts", None)], "apps/web")
        self.assertIsNone(candidate_reason(parts))

    def test_summarize_jest_classifies_outcomes(self) -> None:
        passed = {"success": True, "numTotalTests": 4, "numFailedTests": 0,
                  "numRuntimeErrorTestSuites": 0, "numFailedTestSuites": 0, "testResults": []}
        self.assertEqual(summarize_jest(passed, 0)["status"], "pass")
        assertion = {"success": False, "numTotalTests": 4, "numFailedTests": 1,
                     "numRuntimeErrorTestSuites": 0, "numFailedTestSuites": 1,
                     "testResults": [{"status": "failed", "assertionResults": [
                         {"status": "failed", "fullName": "import rejects an empty batch"}]}]}
        result = summarize_jest(assertion, 1)
        self.assertEqual((result["status"], result["kind"]), ("fail", "assertion"))
        self.assertEqual(result["failing_tests"], ["import rejects an empty batch"])
        suite_error = {"success": False, "numTotalTests": 0, "numFailedTests": 0,
                       "numRuntimeErrorTestSuites": 1, "numFailedTestSuites": 1,
                       "testResults": [{"status": "failed", "message": "Cannot find module", "assertionResults": []}]}
        result = summarize_jest(suite_error, 1)
        self.assertEqual((result["status"], result["kind"]), ("fail", "suite_error"))
        self.assertEqual(result["suite_messages"], ["Cannot find module"])
        empty = {"success": False, "numTotalTests": 0, "numFailedTests": 0,
                 "numRuntimeErrorTestSuites": 0, "numFailedTestSuites": 0, "testResults": []}
        self.assertEqual(summarize_jest(empty, 1)["kind"], "no_tests")
        self.assertEqual(summarize_jest(None, 1)["status"], "error")
        self.assertEqual(summarize_jest(None, None, timed_out=True)["status"], "timeout")

    def test_decide_orders_reasons_and_labels_repair_scope(self) -> None:
        good = {"reference": [_attempt("pass")] * 3,
                "buggy": [_attempt("fail", "assertion")] * 3,
                "repaired": [_attempt("pass")] * 3}
        self.assertEqual(decide(good, 3), ("admitted", "assertion", "source_only"))
        extended = {**good, "repaired": [_attempt("fail", "suite_error")],
                    "repaired_extended": [_attempt("pass")] * 3}
        self.assertEqual(decide(extended, 3), ("admitted", "assertion", "with_non_source_files"))
        self.assertEqual(decide({**good, "repaired": [_attempt("fail", "suite_error")]}, 3)[0], "repair_not_green")
        self.assertEqual(decide({**extended, "repaired_extended": [_attempt("fail", "assertion")]}, 3)[0],
                         "repair_not_green")
        self.assertEqual(decide({"reference": [_attempt("fail", "assertion")]}, 3)[0], "reference_not_green")
        self.assertEqual(decide({**good, "buggy": [_attempt("fail", "assertion"), _attempt("pass")]}, 3)[0],
                         "buggy_not_repeatably_failing")
        unstable = {**good, "buggy": [_attempt("fail", "assertion"), _attempt("fail", "suite_error"),
                                      _attempt("fail", "assertion")]}
        self.assertEqual(decide(unstable, 3)[0], "buggy_failure_unstable")
        self.assertEqual(decide({**good, "buggy": [_attempt("error", "no_report")]}, 3)[0], "harness_error")
        self.assertEqual(decide({**good, "repaired": [_attempt("timeout")]}, 3)[0], "timeout_needs_triage")
        self.assertEqual(decide({**good, "buggy": [_attempt("fail", "assertion")] * 2}, 3)[0], "incomplete")

    def test_task_statement_strips_conventional_prefix_and_pr_numbers(self) -> None:
        self.assertEqual(task_statement("fix(web): ignore cached zero totals in invoice summaries (#321)"),
                         "Ignore cached zero totals in invoice summaries")
        self.assertEqual(task_statement("Add account export flow (#40) (#41)"), "Add account export flow")
        self.assertEqual(task_statement("chore: update error messages"), "Update error messages")
        self.assertEqual(task_statement("feat!: drop legacy importer"), "Drop legacy importer")

    def test_find_duplicates_prefers_focused_smaller_earlier_commits(self) -> None:
        records = [
            _admitted("promote1", "release: promote develop to main (#328)", ["a.ts:1"]),
            _admitted("fix1", "fix: persist price versions (#326)", ["a.ts:1", "b.ts:2"]),
            _admitted("big", "refactor: split services", ["c.ts:1", "d.ts:2", "e.ts:3"]),
            _admitted("small", "refactor: regroup services", ["c.ts:1", "d.ts:2"]),
            _admitted("later", "Add flow (#40) (#41)", ["f.ts:1"], "2026-04-27T12:00:00Z"),
            _admitted("earlier", "Add flow (#40)", ["f.ts:1"], "2026-04-27T10:00:00Z"),
            _admitted("alone", "fix: unrelated", ["g.ts:1"]),
            {"commit": "excluded", "subject": "x", "date": "d", "status": "excluded"},
        ]
        self.assertEqual(find_duplicates(records), {"promote1": "fix1", "big": "small", "later": "earlier"})

    def test_group_extension_orders_default_groups(self) -> None:
        extension = [
            ("M", "contracts/limits.v1.json", None),
            ("M", "services/api/tests/test_limits_contract.py", None),
            ("M", "services/api/uv.lock", None),
            ("M", ".gitignore", None),
            ("M", "apps/web/android/app/src/main/java/Device.kt", None),
            ("A", "fixtures/samples/sample.bin", None),
            ("M", "scripts/tool.sh", None),
        ]
        groups = [(name, [c[1] for c in changes]) for name, changes in group_extension(extension)]
        self.assertEqual(groups, [
            ("native", ["apps/web/android/app/src/main/java/Device.kt"]),
            ("fixtures", ["fixtures/samples/sample.bin"]),
            ("lock_and_config", ["services/api/uv.lock", ".gitignore"]),
            ("contracts", ["contracts/limits.v1.json"]),
            ("other", ["services/api/tests/test_limits_contract.py", "scripts/tool.sh"]),
        ])

    def test_extension_groups_load_from_a_file_in_order(self) -> None:
        self.assertIs(load_extension_groups(None), DEFAULT_EXTENSION_GROUPS)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "groups.json"
            path.write_text(json.dumps([["api", "^services/api/"], ["contracts", "^contracts/"]]))
            rules = load_extension_groups(str(path))
        extension = [("M", "contracts/limits.v1.json", None), ("M", "services/api/uv.lock", None),
                     ("M", "scripts/tool.sh", None)]
        self.assertEqual([(name, [c[1] for c in changes]) for name, changes in group_extension(extension, rules)], [
            ("api", ["services/api/uv.lock"]),
            ("contracts", ["contracts/limits.v1.json"]),
            ("other", ["scripts/tool.sh"]),
        ])

    def test_minimize_extension_keeps_only_files_the_tests_need(self) -> None:
        needed = "contracts/limits_contract.v1.json"
        extension = [("M", "services/api/app/types.py", None), ("M", "services/api/uv.lock", None),
                     ("M", ".gitignore", None), ("M", needed, None), ("M", "contracts/other.schema.json", None)]
        calls = []

        def passes(subset: list) -> bool:
            calls.append([c[1] for c in subset])
            return any(c[1] == needed for c in subset)

        kept, trials = minimize_extension(extension, passes)
        self.assertEqual([c[1] for c in kept], [needed])
        self.assertEqual([t["drop"] for t in trials if t["passed"]],
                         ["lock_and_config", "other", "contracts/other.schema.json"])
        self.assertNotIn([], calls)

    def test_minimize_extension_skips_a_trial_that_would_leave_nothing(self) -> None:
        kept, trials = minimize_extension([("M", "contracts/a.json", None)], lambda subset: True)
        self.assertEqual([c[1] for c in kept], ["contracts/a.json"])
        self.assertEqual(trials, [{"drop": "contracts", "paths": ["contracts/a.json"], "passed": None}])

    def test_repair_changes_respects_kept_extension(self) -> None:
        parts = partition([("M", "apps/web/src/a.ts", None), ("M", "apps/web/__tests__/a.test.ts", None),
                           ("M", "contracts/a.json", None), ("M", "services/api/b.py", None),
                           ("M", "docs/a.md", None)], "apps/web")
        self.assertEqual([c[1] for c in repair_changes(parts, "source_only")], ["apps/web/src/a.ts"])
        self.assertEqual([c[1] for c in repair_changes(parts, "with_non_source_files")],
                         ["apps/web/src/a.ts", "contracts/a.json", "services/api/b.py"])
        self.assertEqual([c[1] for c in repair_changes(parts, "with_non_source_files", ["contracts/a.json"])],
                         ["apps/web/src/a.ts", "contracts/a.json"])

    def test_verification_command_is_relative_to_package_root(self) -> None:
        command = verification_command("apps/web", ["apps/web/__tests__/import one.test.ts",
                                                    "apps/web/src/x/__tests__/y.test.ts"])
        self.assertEqual(command, "cd apps/web && CI=1 NODE_ENV=test ../../node_modules/.bin/jest --ci "
                                  "--watchman=false --runTestsByPath '__tests__/import one.test.ts' "
                                  "src/x/__tests__/y.test.ts")


if __name__ == "__main__":
    unittest.main()
