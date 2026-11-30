#!/usr/bin/env python3
"""Compare published JSON Schema field sets with the executable validator."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wteval import constants  # noqa: E402


def load(name: str) -> dict:
    with (ROOT / "schemas" / name).open("r", encoding="utf-8") as handle:
        return json.load(handle)


class SchemaAgreementTests(unittest.TestCase):
    def test_example_fields(self) -> None:
        schema = load("example-v1.schema.json")
        self.assertEqual(tuple(schema["required"]), constants.EXAMPLE_REQUIRED)
        self.assertEqual(
            set(schema["properties"]),
            set(constants.EXAMPLE_REQUIRED) | set(constants.EXAMPLE_OPTIONAL),
        )
        features = schema["$defs"]["features"]
        self.assertEqual(tuple(features["required"]), constants.FEATURES_REQUIRED)
        self.assertEqual(
            set(features["properties"]),
            set(constants.FEATURES_REQUIRED) | set(constants.FEATURES_OPTIONAL),
        )
        labels = schema["$defs"]["labels"]
        self.assertEqual(tuple(labels["required"]), constants.LABELS_REQUIRED)
        self.assertEqual(
            set(labels["properties"]),
            set(constants.LABELS_REQUIRED) | set(constants.LABELS_OPTIONAL),
        )

    def test_decision_fields(self) -> None:
        schema = load("decision-v1.schema.json")
        self.assertEqual(tuple(schema["required"]), constants.DECISION_REQUIRED)
        self.assertEqual(
            set(schema["properties"]),
            set(constants.DECISION_REQUIRED) | set(constants.DECISION_OPTIONAL),
        )
        classification = schema["$defs"]["classification"]
        self.assertEqual(tuple(classification["required"]), constants.CLASSIFICATION_REQUIRED)
        self.assertEqual(
            set(classification["properties"]),
            set(constants.CLASSIFICATION_REQUIRED) | set(constants.CLASSIFICATION_OPTIONAL),
        )
        route = schema["$defs"]["route"]
        self.assertEqual(tuple(route["required"]), constants.ROUTE_REQUIRED)
        self.assertEqual(
            set(route["properties"]),
            set(constants.ROUTE_REQUIRED) | set(constants.ROUTE_OPTIONAL),
        )
        forecast = schema["$defs"]["forecast"]
        self.assertEqual(tuple(forecast["required"]), constants.FORECAST_REQUIRED)
        self.assertEqual(
            set(forecast["properties"]),
            set(constants.FORECAST_REQUIRED) | set(constants.FORECAST_OPTIONAL),
        )

    def test_outcome_fields(self) -> None:
        schema = load("outcome-v1.schema.json")
        self.assertEqual(tuple(schema["required"]), constants.OUTCOME_REQUIRED)
        usage = schema["properties"]["usage"]
        self.assertEqual(tuple(usage["required"]), constants.USAGE_REQUIRED)
        self.assertEqual(
            set(usage["properties"]),
            set(constants.USAGE_REQUIRED) | set(constants.USAGE_OPTIONAL),
        )
        result = schema["properties"]["result"]
        self.assertEqual(tuple(result["required"]), constants.RESULT_REQUIRED)

    def test_experiment_fields(self) -> None:
        schema = load("experiment-v1.schema.json")
        self.assertEqual(tuple(schema["required"]), constants.EXPERIMENT_REQUIRED)
        self.assertEqual(
            set(schema["properties"]),
            set(constants.EXPERIMENT_REQUIRED) | set(constants.EXPERIMENT_OPTIONAL),
        )

    def test_capability_run_fields(self) -> None:
        schema = load("capability-run-v1.schema.json")
        self.assertEqual(tuple(schema["required"]), constants.CAPABILITY_RUN_REQUIRED)
        self.assertEqual(
            set(schema["properties"]),
            set(constants.CAPABILITY_RUN_REQUIRED) | set(constants.CAPABILITY_RUN_OPTIONAL),
        )
        agent = schema["$defs"]["agent"]
        self.assertEqual(tuple(agent["required"]), constants.AGENT_REQUIRED)
        task = schema["$defs"]["task"]
        self.assertEqual(tuple(task["required"]), constants.CAPABILITY_TASK_REQUIRED)
        self.assertEqual(
            set(task["properties"]),
            set(constants.CAPABILITY_TASK_REQUIRED) | set(constants.CAPABILITY_TASK_OPTIONAL),
        )
        self.assertEqual(tuple(task["properties"]["origin"]["enum"]), constants.TASK_ORIGINS)
        result = schema["$defs"]["result"]
        self.assertEqual(tuple(result["required"]), constants.CAPABILITY_RESULT_REQUIRED)
        self.assertEqual(
            set(result["properties"]),
            set(constants.CAPABILITY_RESULT_REQUIRED) | set(constants.CAPABILITY_RESULT_OPTIONAL),
        )
        usage = schema["$defs"]["usage"]
        self.assertEqual(tuple(usage["required"]), constants.CAPABILITY_USAGE_REQUIRED)
        self.assertEqual(
            set(usage["properties"]),
            set(constants.CAPABILITY_USAGE_REQUIRED) | set(constants.CAPABILITY_USAGE_OPTIONAL),
        )
        self.assertEqual(tuple(schema["properties"]["arm"]["enum"]), constants.ARMS)
        context = schema["$defs"]["quota_context"]
        self.assertEqual(tuple(context["required"]), constants.QUOTA_CONTEXT_REQUIRED)
        self.assertEqual(set(context["properties"]), set(constants.QUOTA_CONTEXT_REQUIRED))
        self.assertEqual(usage["properties"]["quota_context"]["$ref"], "#/$defs/quota_context")

    def test_enums(self) -> None:
        labels = load("example-v1.schema.json")["$defs"]["labels"]["properties"]
        self.assertEqual(tuple(labels["work_kind"]["enum"]), constants.WORK_KINDS)
        self.assertEqual(tuple(labels["size"]["enum"]), constants.SIZES)
        self.assertEqual(tuple(labels["risk"]["enum"]), constants.RISKS)
        self.assertEqual(
            tuple(labels["intended_sequence"]["items"]["enum"]),
            constants.ROLES,
        )


if __name__ == "__main__":
    unittest.main()
