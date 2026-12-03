import copy
import tempfile
import unittest

from optimize.candidates import INTERVENTION_CLASSES, build_candidate
from optimize.manifests import freeze_manifest
from optimize.schemas import SchemaError
from optimize.tests.test_manifests import synthetic_manifest


MECHANISMS = {
    "routing_conditions": "AVOID_UNNECESSARY_ROUTED_WORK",
    "conditional_invocation": "AVOID_UNNECESSARY_INVOCATIONS",
    "model_selection": "USE_DECLARED_LOWER_COST_MODEL",
    "reasoning_effort": "REDUCE_UNNECESSARY_REASONING_TOKENS",
    "skill_loading": "AVOID_UNNECESSARY_SKILL_CONTEXT",
    "delegation_handoff": "REDUCE_REDUNDANT_DELEGATION",
    "context_inclusion": "REDUCE_UNNECESSARY_CONTEXT_TOKENS",
    "verbosity": "REDUCE_UNNECESSARY_OUTPUT_TOKENS",
    "retrieval_scope": "REDUCE_UNNECESSARY_RETRIEVAL_CONTEXT",
    "retry_escalation": "REDUCE_RETRY_REWORK_TOKENS",
    "stable_prompt_prefix_caching": "INCREASE_CACHE_READ_REUSE",
}


def synthetic_candidate_manifest():
    skill = {"skill_id": "skill-a", "version": "1", "sha256": "a" * 64, "required": False}
    return {
        "agents": {
            "worker": {
                "model_id": "model-a", "allowed_models": ["model-a", "model-b"],
                "model_floor": "model-b", "model_strength_order": ["model-b", "model-a"],
                "effort": "high", "allowed_efforts": ["low", "medium", "high"], "effort_floor": "low",
                "max_turns": 8, "min_turns": 2, "skills": [skill], "tools": [],
                "required_skills": [], "required_tools": [], "verbosity_floor": "concise",
            },
            "auth-payments": {
                "model_id": "model-a", "allowed_models": ["model-a", "model-b"],
                "model_floor": "model-a", "model_strength_order": ["model-b", "model-a"],
                "effort": "high", "allowed_efforts": ["medium", "high"], "effort_floor": "high",
                "max_turns": 8, "min_turns": 4, "skills": [dict(skill, required=True)], "tools": [],
                "required_skills": ["skill-a"], "required_tools": [], "verbosity_floor": "standard",
            },
            "security-reviewer": {
                "model_id": "model-a", "allowed_models": ["model-a"],
                "model_floor": "model-a", "model_strength_order": ["model-a"],
                "effort": "high", "allowed_efforts": ["high"], "effort_floor": "high",
                "max_turns": 8, "min_turns": 4, "skills": [dict(skill, required=True)], "tools": [],
                "required_skills": ["skill-a"], "required_tools": [], "verbosity_floor": "standard",
            },
        },
        "routing_policies": {"routing-a": {"version": "1", "sha256": "b" * 64, "protected": False}},
        "conditions": {"condition-a": {"enabled": True, "protected": False, "category": "general"}},
        "handoff_policies": {"handoff-a": {"min_delegations": 0, "max_delegations": 4, "current": 3, "protected": False}},
        "context_sections": {"context-a": {"enabled": True, "required": False, "category": "general"}},
        "retrieval_policies": {"retrieval-a": {"min_results": 1, "max_results": 10, "current": 8, "protected": False}},
        "retry_policies": {"retry-a": {
            "min_retries": 1, "max_retries": 4, "current": 3,
            "allowed_escalation_models": ["model-a", "model-b"], "protected": False,
        }},
        "cache_policies": {"cache-a": {"enabled": False, "required": False}},
        "dataset": {"splits": {
            "analysis": {"run_ids": ["run-a"], "task_ids": ["task-a"]},
            "development": {"run_ids": [], "task_ids": []},
            "holdout": {"run_ids": ["run-holdout"], "task_ids": ["task-holdout"]},
        }},
    }


def synthetic_hypothesis(intervention_class="conditional_invocation", parameters=None):
    if parameters is None:
        parameters = {"condition_id": "condition-a", "enabled": False}
    return {
        "observation": {"label": "OBSERVED", "code": "REPEATED_INVOCATION_OBSERVED"},
        "analysis_run_ids": ["run-a"],
        "evidence_refs": ["synthetic-evidence-ref"],
        "evidence_metrics": [{"metric": "total_tokens", "value": "1900", "label": "DERIVED"}],
        "measured_magnitude": {"label": "DERIVED", "value": "1900", "unit": "tokens"},
        "proposed_cause": {"label": "HYPOTHESIZED", "code": "REDUNDANT_WORK"},
        "intervention": {"class": intervention_class, "parameters": parameters},
        "token_saving_mechanism": MECHANISMS[intervention_class],
        "quality_risks": ["QUALITY_REGRESSION"],
        "risk_exposing_tasks": ["task-a"],
        "required_metrics": ["total_tokens", "quality_score", "verification_pass_rate"],
        "rollback": "DISCARD_UNINSTALLED_CANDIDATE",
    }


class CandidateTests(unittest.TestCase):
    def test_exactly_eleven_classes_and_each_atomic_candidate(self):
        cases = {
            "routing_conditions": {"routing_policy_id": "routing-a"},
            "conditional_invocation": {"condition_id": "condition-a", "enabled": False},
            "model_selection": {"role": "worker", "model_id": "model-b"},
            "reasoning_effort": {"role": "worker", "effort": "medium"},
            "skill_loading": {"role": "worker", "skill_id": "skill-a", "enabled": False},
            "delegation_handoff": {"handoff_policy_id": "handoff-a", "max_delegations": 2},
            "context_inclusion": {"context_section_id": "context-a", "enabled": False},
            "verbosity": {"role": "worker", "level": "concise"},
            "retrieval_scope": {"retrieval_policy_id": "retrieval-a", "max_results": 4},
            "retry_escalation": {"retry_policy_id": "retry-a", "max_retries": 2, "escalation_model_id": "model-b"},
            "stable_prompt_prefix_caching": {"cache_policy_id": "cache-a", "enabled": True},
        }
        self.assertEqual(set(INTERVENTION_CLASSES), set(cases))
        self.assertEqual(len(INTERVENTION_CLASSES), 11)
        for name, parameters in cases.items():
            with self.subTest(name=name):
                candidate = build_candidate(synthetic_hypothesis(name, parameters), synthetic_candidate_manifest())
                self.assertEqual(candidate["status"], "UNVALIDATED")
                self.assertEqual(candidate["validation_status"], "UNVALIDATED")
                self.assertEqual(candidate["intervention"], {"class": name, "parameters": parameters})
                self.assertEqual(len(candidate["intervention"]), 2)
                self.assertEqual(candidate["token_saving_mechanism"], MECHANISMS[name])
                self.assertEqual(candidate["proposed_cause"]["label"], "HYPOTHESIZED")
                self.assertEqual(len(candidate["sha256"]), 64)
                self.assertNotIn("eligibility", candidate)

    def test_missing_genuine_support_returns_unknown_not_a_candidate(self):
        hypothesis = synthetic_hypothesis()
        hypothesis["analysis_run_ids"] = []
        result = build_candidate(hypothesis, synthetic_candidate_manifest())
        self.assertEqual(result["status"], "UNKNOWN")
        self.assertEqual(result["label"], "UNKNOWN")
        self.assertIsNone(result["candidate"])
        hypothesis = synthetic_hypothesis()
        hypothesis["evidence_metrics"] = []
        self.assertEqual(build_candidate(hypothesis, synthetic_candidate_manifest())["status"], "UNKNOWN")

    def test_closed_fields_reject_prompt_code_paths_permissions_and_multiple_deltas(self):
        for key, value in (("prompt", "shorten"), ("code", "pass"), ("path", "/tmp/x"), ("permissions", ["admin"]), ("second_intervention", {})):
            hypothesis = synthetic_hypothesis()
            hypothesis["intervention"]["parameters"][key] = value
            with self.subTest(key=key), self.assertRaises(SchemaError):
                build_candidate(hypothesis, synthetic_candidate_manifest())
        hypothesis = synthetic_hypothesis()
        hypothesis["free_form_prompt"] = "synthetic"
        with self.assertRaises(SchemaError):
            build_candidate(hypothesis, synthetic_candidate_manifest())

    def test_undeclared_ids_values_and_holdout_support_are_rejected(self):
        hypothesis = synthetic_hypothesis("model_selection", {"role": "worker", "model_id": "new-model"})
        with self.assertRaises(SchemaError):
            build_candidate(hypothesis, synthetic_candidate_manifest())
        hypothesis = synthetic_hypothesis()
        hypothesis["analysis_run_ids"] = ["run-holdout"]
        with self.assertRaises(SchemaError):
            build_candidate(hypothesis, synthetic_candidate_manifest())
        hypothesis = synthetic_hypothesis("retrieval_scope", {"retrieval_policy_id": "retrieval-a", "max_results": 0})
        with self.assertRaises(SchemaError):
            build_candidate(hypothesis, synthetic_candidate_manifest())

    def test_sensitive_role_and_required_content_floors(self):
        cases = [
            ("model_selection", {"role": "auth-payments", "model_id": "model-b"}),
            ("reasoning_effort", {"role": "auth-payments", "effort": "medium"}),
            ("verbosity", {"role": "security-reviewer", "level": "concise"}),
            ("skill_loading", {"role": "auth-payments", "skill_id": "skill-a", "enabled": False}),
        ]
        for name, parameters in cases:
            with self.subTest(name=name), self.assertRaises(SchemaError):
                build_candidate(synthetic_hypothesis(name, parameters), synthetic_candidate_manifest())
        manifest = synthetic_candidate_manifest()
        manifest["context_sections"]["context-a"]["required"] = True
        with self.assertRaises(SchemaError):
            build_candidate(synthetic_hypothesis("context_inclusion", {"context_section_id": "context-a", "enabled": False}), manifest)

    def test_model_floor_uses_declared_strength_order_even_at_current_floor(self):
        manifest = synthetic_candidate_manifest()
        worker = manifest["agents"]["worker"]
        worker.update({
            "model_id": "model-a", "model_floor": "model-a",
            "allowed_models": ["model-a", "model-b"],
            "model_strength_order": ["model-b", "model-a"],
        })
        hypothesis = synthetic_hypothesis("model_selection", {"role": "worker", "model_id": "model-b"})
        with self.assertRaises(SchemaError) as caught:
            build_candidate(hypothesis, manifest)
        self.assertEqual(str(caught.exception), "MODEL_FLOOR_VIOLATION")

        del worker["model_strength_order"]
        with self.assertRaises(SchemaError):
            build_candidate(hypothesis, manifest)

    def test_no_security_verification_ci_test_or_permission_weakening(self):
        manifest = synthetic_candidate_manifest()
        manifest["conditions"]["condition-a"]["category"] = "security_review"
        with self.assertRaises(SchemaError):
            build_candidate(synthetic_hypothesis(), manifest)
        manifest = synthetic_candidate_manifest()
        manifest["routing_policies"]["routing-a"]["allows_verification_bypass"] = True
        with self.assertRaises(SchemaError):
            build_candidate(synthetic_hypothesis("routing_conditions", {"routing_policy_id": "routing-a"}), manifest)
        manifest = synthetic_candidate_manifest()
        manifest["retry_policies"]["retry-a"]["min_retries"] = 3
        with self.assertRaises(SchemaError):
            build_candidate(synthetic_hypothesis("retry_escalation", {
                "retry_policy_id": "retry-a", "max_retries": 2, "escalation_model_id": "model-b"
            }), manifest)

    def test_frozen_manifest_integrity_routing_fallback_and_candidate_refreeze(self):
        with tempfile.TemporaryDirectory() as directory:
            frozen = freeze_manifest(synthetic_manifest(), directory + "/manifest.json")
            hypothesis = synthetic_hypothesis("routing_conditions", {"routing_policy_id": "routing-a"})
            candidate = build_candidate(hypothesis, frozen)
            self.assertEqual(candidate["intervention"]["class"], "routing_conditions")
            tampered = copy.deepcopy(frozen)
            tampered["dataset"]["version"] = "tampered-dataset"
            with self.assertRaises(SchemaError):
                build_candidate(hypothesis, tampered)
            source = synthetic_manifest()
            source["candidate"] = candidate
            refrozen = freeze_manifest(source, directory + "/candidate-manifest.json")
            self.assertEqual(refrozen["candidate"]["sha256"], candidate["sha256"])

    def test_no_implicit_prompt_shortening_and_fixed_templates(self):
        hypothesis = synthetic_hypothesis()
        hypothesis["observation"]["raw_text"] = "sensitive synthetic observation"
        with self.assertRaises(SchemaError):
            build_candidate(hypothesis, synthetic_candidate_manifest())
        candidate = build_candidate(hypothesis := synthetic_hypothesis(), synthetic_candidate_manifest())
        self.assertEqual(candidate["observation"], "OBSERVED_TRACE_PATTERN")
        self.assertEqual(candidate["proposed_cause"]["code"], "HYPOTHESIZED_CONTRIBUTOR")
        self.assertEqual(candidate["rollback"], "DISCARD_UNINSTALLED_CANDIDATE")
        self.assertNotEqual(candidate["intervention"]["class"], "prompt_shortening")


if __name__ == "__main__":
    unittest.main()
