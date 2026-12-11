"""Acceptance tests for tower-run partial release, rollback reproducibility, and
batch-split yield invariance described in the palm_stearin_batch operation ticket.

These tests exercise the public pipeline / gate / HTTP / CLI surfaces and keep the
existing numerical contracts intact.
"""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from palm_stearin_batch.cli import main as cli_main
from palm_stearin_batch.crystallizer_intake import SlurryReading
from palm_stearin_batch.http_api import StearinAPIDispatcher
from palm_stearin_batch.olein_outlier_gate import (
    OleinOutlierGate,
    TowerReleaseAdjudicator,
)
from palm_stearin_batch.pipeline import PalmStearinPipeline, PipelineConfig


def _make_batch(
    *,
    healthy_per_run: int = 4,
    outlier_iodine: float = 42.0,
    outlier_crystal: float = 340.0,
    outlier_samples: int = 3,
    report_outlier: bool = False,
    jacket_step: float = 7.0,
) -> list[SlurryReading]:
    """Build a deterministic multi-tower batch with one optional outlier tower."""
    rows: list[SlurryReading] = []
    idx = 0
    tower_offset = {"TWR-A": 0.2, "TWR-B": -0.1, "TWR-C": 0.0}
    jacket_offset = {"TWR-A": 0.0, "TWR-B": 5.0, "TWR-C": -4.0}
    for tower in ("TWR-A", "TWR-B", "TWR-C"):
        for slot in ("SLOT-01", "SLOT-02"):
            for k in range(healthy_per_run):
                iv = 15.0 + (k - (healthy_per_run - 1) / 2) * 0.7 + tower_offset[tower]
                jacket = 12.0 + k * jacket_step + jacket_offset[tower]
                rpm = 28.0  # constant agitation regime
                visc = 145.0 + k * 3.0
                y_val = 34.0 + 0.45 * (iv - 15.5) - 0.3 * (jacket - 10.0)
                crystal = 90.0 + (k - 1.5) * 1.5
                rows.append(
                    SlurryReading(
                        f"R{idx:04d}", tower, slot, 1710000000 + idx * 15,
                        round(iv, 4), round(jacket, 4), rpm, round(visc, 4),
                        round(y_val, 4), round(crystal, 4), False, "ACCEPT-BATCH",
                    )
                )
                idx += 1
    for k in range(outlier_samples):
        rows.append(
            SlurryReading(
                f"O{idx:04d}", "TWR-O", "SLOT-09", 1710000000 + idx * 15,
                outlier_iodine + k, 60.0 + k * 2.0, 28.0, 200.0, 18.0,
                outlier_crystal + k, False, "ACCEPT-BATCH", report_outlier,
            )
        )
        idx += 1
    return rows


def _fresh_pipeline() -> PalmStearinPipeline:
    return PalmStearinPipeline(PipelineConfig(db_path=":memory:"))


class TestTowerRunAdjudicator(unittest.TestCase):
    """Direct rulings: tower-level isolation, conditional release, determinism."""

    def test_crystal_outlier_tower_is_quarantined_with_basis(self) -> None:
        decision = TowerReleaseAdjudicator().adjudicate(_make_batch(), lot_key="LOT")
        outlier = decision.verdict_for("TWR-O", "SLOT-09")
        self.assertIsNotNone(outlier)
        assert outlier is not None
        self.assertEqual(outlier.status, "quarantined")
        self.assertEqual(outlier.reason, "crystal_drift_quarantine")
        self.assertEqual(outlier.confidence_weight, "0.000000000000")
        self.assertFalse(outlier.official_included)
        self.assertTrue(any(code.startswith("crystal_drift_z=") for code in outlier.basis))
        self.assertIn("TWR-O/SLOT-09", decision.quarantined_tower_runs)
        self.assertTrue(decision.partial_release)
        self.assertTrue(decision.release_allowed)
        self.assertEqual(decision.release_outcome, "partial_release")
        # Every healthy tower-run has enough samples and is fully released.
        healthy = [v for v in decision.verdicts if v.tower_code != "TWR-O"]
        self.assertEqual(len(healthy), 6)
        self.assertTrue(all(v.status == "released" for v in healthy))
        self.assertTrue(all(v.operational_release for v in healthy))

    def test_explicitly_reported_outlier_is_quarantined_even_with_normal_crystal(self) -> None:
        rows = _make_batch(outlier_crystal=91.0, report_outlier=True)
        decision = OleinOutlierGate().adjudicate_tower_runs(
            rows, lot_key="LOT", reported_outlier_towers=["TWR-O"], rule_revision=0
        )
        outlier = decision.verdict_for("TWR-O", "SLOT-09")
        assert outlier is not None
        self.assertEqual(outlier.status, "quarantined")
        self.assertEqual(outlier.reason, "reported_outlier_tower")
        self.assertIn("reported_outlier_tower:TWR-O", outlier.basis)

    def test_low_sample_healthy_tower_gets_conditional_release_with_explanation(self) -> None:
        decision = TowerReleaseAdjudicator().adjudicate(
            _make_batch(healthy_per_run=2), lot_key="LOW-SAMPLE"
        )
        conditional = decision.conditional_tower_runs
        self.assertEqual(len(conditional), 6)
        verdict = decision.verdict_for("TWR-A", "SLOT-01")
        assert verdict is not None
        self.assertEqual(verdict.status, "conditional_release")
        self.assertEqual(verdict.reason, "insufficient_samples_provisional_release")
        self.assertTrue(verdict.operational_release)
        self.assertTrue(verdict.official_included)
        self.assertGreater(float(verdict.confidence), 0.0)
        self.assertTrue(any("sample_count=2" in code for code in verdict.basis))
        self.assertIn("provisional", decision.rationale)
        self.assertIn("TWR-A/SLOT-01", decision.rationale)

    def test_digest_is_reproducible_and_order_independent(self) -> None:
        rows = _make_batch()
        d1 = TowerReleaseAdjudicator().adjudicate(rows, lot_key="SAME")
        d2 = TowerReleaseAdjudicator().adjudicate(list(reversed(rows)), lot_key="SAME")
        d3 = TowerReleaseAdjudicator().adjudicate(rows, lot_key="SAME")
        self.assertEqual(d1.decision_digest, d2.decision_digest)
        self.assertEqual(d1.decision_digest, d3.decision_digest)
        # Serialization carries both naming conventions.
        payload = d1.to_dict()
        self.assertEqual(payload["decision_digest"], payload["adjudication_digest"])
        self.assertEqual(len(payload["verdicts"]), len(d1.verdicts))

    def test_empty_frame_rules_no_release(self) -> None:
        decision = TowerReleaseAdjudicator().adjudicate((), lot_key="EMPTY")
        self.assertEqual(decision.release_outcome, "no_release")
        self.assertFalse(decision.release_allowed)
        self.assertFalse(decision.partial_release)
        self.assertEqual(decision.official_yield_pct, "0.000000000000")


class TestPipelinePartialReleaseInvariants(unittest.TestCase):
    """End-to-end pipeline guarantees from the operation ticket."""

    def test_outlier_iodine_mutation_leaves_official_weights_unchanged(self) -> None:
        rows_a = _make_batch(outlier_iodine=42.0)
        rows_b = _make_batch(outlier_iodine=999.0)
        pipe_a = _fresh_pipeline()
        pipe_b = _fresh_pipeline()
        try:
            commit_a = pipe_a.commit_slurry_lot(rows_a, lot_key="MUT-A", expected_revision=0)
            commit_b = pipe_b.commit_slurry_lot(rows_b, lot_key="MUT-B", expected_revision=0)
        finally:
            pipe_a.close()
            pipe_b.close()
        self.assertEqual(
            commit_a["weights"]["state_digest"], commit_b["weights"]["state_digest"]
        )
        self.assertEqual(commit_a["weights"]["weights"], commit_b["weights"]["weights"])
        self.assertEqual(commit_a["weights"]["bias"], commit_b["weights"]["bias"])
        self.assertEqual(
            commit_a["official_yield"]["yield_pct"],
            commit_b["official_yield"]["yield_pct"],
        )
        # The mutated tower is quarantined in both runs.
        for commit in (commit_a, commit_b):
            self.assertIn(
                "TWR-O/SLOT-09", commit["release_decision"]["quarantined_tower_runs"]
            )

    def test_reported_outlier_iodine_mutation_leaves_weights_unchanged(self) -> None:
        rows_a = _make_batch(outlier_crystal=91.0, outlier_iodine=42.0)
        rows_b = _make_batch(outlier_crystal=91.0, outlier_iodine=888.0)
        pipe_a = _fresh_pipeline()
        pipe_b = _fresh_pipeline()
        try:
            commit_a = pipe_a.commit_slurry_lot(
                rows_a, lot_key="REP-A", expected_revision=0, reported_outlier_towers=["TWR-O"]
            )
            commit_b = pipe_b.commit_slurry_lot(
                rows_b, lot_key="REP-B", expected_revision=0, reported_outlier_towers=["TWR-O"]
            )
        finally:
            pipe_a.close()
            pipe_b.close()
        self.assertEqual(
            commit_a["weights"]["state_digest"], commit_b["weights"]["state_digest"]
        )
        self.assertEqual(
            commit_a["release_decision"]["decision_digest"] != commit_b["release_decision"]["decision_digest"],
            True,
        )
        self.assertEqual(
            commit_a["release_decision"]["verdicts"][-1]["status"], "quarantined"
        )
        self.assertEqual(
            commit_b["release_decision"]["verdicts"][-1]["status"], "quarantined"
        )

    def test_commit_response_exposes_partial_release_ruling(self) -> None:
        pipe = _fresh_pipeline()
        try:
            commit = pipe.commit_slurry_lot(
                _make_batch(healthy_per_run=2), lot_key="RESP", expected_revision=0
            )
        finally:
            pipe.close()
        for key in ("release_decision", "partial_release", "tower_release",
                    "tower_adjudication", "adjudication", "release"):
            self.assertIn(key, commit)
        ruling = commit["release_decision"]
        self.assertTrue(ruling["partial_release"])
        self.assertEqual(ruling["release_outcome"], "partial_release")
        self.assertTrue(ruling["rationale"])
        self.assertEqual(commit["official_yield"]["sample_count"], 12)
        self.assertEqual(commit["official_yield"]["excluded_tower_runs"], ["TWR-O/SLOT-09"])

    def test_rollback_resubmit_ruling_is_reproducible(self) -> None:
        rows = _make_batch(healthy_per_run=2)
        pipe = _fresh_pipeline()
        try:
            first = pipe.commit_slurry_lot(rows, lot_key="RB-SAME", expected_revision=0)
            first_digest = first["release_decision"]["decision_digest"]
            first_weights = first["weights"]["state_digest"]

            pipe.rollback_rule_revision(0)
            again_1 = pipe.commit_slurry_lot(rows, lot_key="RB-SAME")
            digest_1 = again_1["release_decision"]["decision_digest"]
            weights_1 = again_1["weights"]["state_digest"]

            pipe.rollback_rule_revision(0)
            again_2 = pipe.commit_slurry_lot(rows, lot_key="RB-SAME")
            digest_2 = again_2["release_decision"]["decision_digest"]
            weights_2 = again_2["weights"]["state_digest"]
        finally:
            pipe.close()
        self.assertEqual(digest_1, first_digest)
        self.assertEqual(digest_2, digest_1)
        self.assertEqual(weights_1, first_weights)
        self.assertEqual(weights_2, weights_1)
        statuses_1 = [
            (v["tower_run_key"], v["status"]) for v in again_1["release_decision"]["verdicts"]
        ]
        statuses_2 = [
            (v["tower_run_key"], v["status"]) for v in again_2["release_decision"]["verdicts"]
        ]
        self.assertEqual(statuses_1, statuses_2)

    def test_split_tower_runs_and_whole_batch_yield_agree(self) -> None:
        # Large jacket delta spread with perfectly constant agitation rpm.
        rows = _make_batch(healthy_per_run=5, outlier_samples=0, jacket_step=25.0)
        self.assertTrue(all(r.agitation_rpm == 28.0 for r in rows))
        jacket_spread = max(r.jacket_delta_c for r in rows) - min(r.jacket_delta_c for r in rows)
        self.assertGreater(jacket_spread, 80.0)

        whole_pipe = _fresh_pipeline()
        split_pipe = _fresh_pipeline()
        try:
            whole = whole_pipe.commit_slurry_lot(rows, lot_key="WHOLE-YIELD", expected_revision=0)
            groups: dict[tuple[str, str], list[SlurryReading]] = {}
            for reading in rows:
                groups.setdefault((reading.tower_code, reading.batch_slot), []).append(reading)
            for index, (key, items) in enumerate(sorted(groups.items())):
                chunk = [
                    SlurryReading(
                        reading_id=r.reading_id, tower_code=r.tower_code,
                        batch_slot=r.batch_slot, event_ts=r.event_ts,
                        iodine_value=r.iodine_value, jacket_delta_c=r.jacket_delta_c,
                        agitation_rpm=r.agitation_rpm, slurry_viscosity_cp=r.slurry_viscosity_cp,
                        stearin_yield_pct=r.stearin_yield_pct,
                        crystal_size_um=r.crystal_size_um, is_padding=r.is_padding,
                        lot_key=f"SPLIT-YIELD-{index}", reported_outlier=r.reported_outlier,
                    )
                    for r in items
                ]
                split_pipe.commit_slurry_lot(chunk, lot_key=f"SPLIT-YIELD-{index}")
            split_snapshot = split_pipe.snapshot()
        finally:
            whole_pipe.close()
            split_pipe.close()

        whole_yield = whole["official_yield"]["yield_pct"]
        split_yield = split_snapshot["official_yield"]["yield_pct"]
        self.assertEqual(whole_yield, split_yield)
        self.assertEqual(whole["official_yield"]["sample_count"], len(rows))
        self.assertEqual(split_snapshot["official_yield"]["sample_count"], len(rows))

    def test_micro_batch_framing_does_not_change_weights(self) -> None:
        rows = _make_batch(healthy_per_run=5, outlier_samples=0)
        pipe_1 = _fresh_pipeline()
        pipe_8 = _fresh_pipeline()
        try:
            commit_1 = pipe_1.commit_slurry_lot(
                rows, lot_key="MB-1", expected_revision=0, micro_batch_size=1
            )
            commit_8 = pipe_8.commit_slurry_lot(
                rows, lot_key="MB-8", expected_revision=0, micro_batch_size=8
            )
        finally:
            pipe_1.close()
            pipe_8.close()
        self.assertEqual(commit_1["weights"]["state_digest"], commit_8["weights"]["state_digest"])
        self.assertEqual(commit_1["weights"]["weights"], commit_8["weights"]["weights"])


class TestReleaseSurfaceHttpAndCli(unittest.TestCase):
    """Transport surfaces for the new ruling."""

    def setUp(self) -> None:
        self.pipeline = _fresh_pipeline()
        self.dispatcher = StearinAPIDispatcher(self.pipeline)
        self.rows = _make_batch(healthy_per_run=4)
        self.payload = json.dumps(
            {"lot_key": "HTTP-RULING", "reported_outlier_towers": ["TWR-O"],
             "readings": [r.to_dict() for r in self.rows]}
        ).encode("utf-8")

    def tearDown(self) -> None:
        self.pipeline.close()

    def test_http_adjudicate_endpoint(self) -> None:
        code, body = self.dispatcher.dispatch(
            "POST", "/api/v1/release/adjudicate", self.payload
        )
        self.assertEqual(int(code), 200)
        self.assertEqual(body["release_outcome"], "partial_release")
        self.assertIn("/api/v1/release/adjudicate",
                      {route["path"] for route in self.dispatcher.dispatch("GET", "/routes")[1]["routes"]})

    def test_http_commit_carries_ruling_and_replay_is_stable(self) -> None:
        code, body = self.dispatcher.dispatch("POST", "/api/v1/slurry/commit", self.payload)
        self.assertEqual(int(code), 200)
        self.assertTrue(body["release_decision"]["partial_release"])
        code_replay, replay = self.dispatcher.dispatch("POST", "/api/v1/slurry/commit", self.payload)
        self.assertEqual(int(code_replay), 200)
        self.assertTrue(replay["idempotent_replay"])

    def test_cli_adjudicate_reads_json_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            input_path = Path(tmpdir) / "batch.json"
            input_path.write_text(self.payload.decode("utf-8"), encoding="utf-8")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(["adjudicate", "--input", str(input_path)])
            self.assertEqual(rc, 0)
            report = json.loads(buf.getvalue())
            self.assertEqual(report["command"], "adjudicate")
            self.assertEqual(report["release_outcome"], "partial_release")
            self.assertTrue(report["decision_digest"])


if __name__ == "__main__":
    unittest.main()
