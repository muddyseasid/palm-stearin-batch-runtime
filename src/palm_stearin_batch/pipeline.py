"""End-to-end crystallizer pipeline coordinating revision fencing and rollback."""

from __future__ import annotations

from dataclasses import dataclass, replace
import json
from pathlib import Path
from typing import Any, Iterable

from palm_stearin_batch.crystallizer_intake import (
    CrystallizerIntakeService,
    IntakePolicy,
    SlurryReading,
)
from palm_stearin_batch.fraction_grad_sched import (
    FractionGradScheduler,
    ScheduleConfig,
    WeightSnapshot,
)
from palm_stearin_batch.olein_outlier_gate import (
    GatePolicy,
    OleinOutlierGate,
    PartialReleaseDecision,
)
from palm_stearin_batch.palm_version_store import (
    IdempotencyMismatchError,
    PalmVersionStore,
    RevisionConflictError,
)
from palm_stearin_batch.stearin_moment_norm import StearinMomentNormalizer
from palm_stearin_batch.tower_shard_merge import TowerShardMerger


@dataclass(frozen=True)
class PipelineConfig:
    """Runtime configuration loaded from defaults.json or caller overrides."""

    db_path: str = ":memory:"
    shard_count: int = 3
    micro_batch_size: int = 4
    drift_z_limit: str = "3.0"
    temperature: str = "1.0"
    base_lr: str = "0.05"
    momentum: str = "0.80"
    decay_factor: str = "0.90"
    decay_every_steps: int = 2
    coord_clip: str = "2.5"
    norm_clip: str = "4.0"
    l2_penalty: str = "0.01"
    min_tower_samples: str = "3"
    iodine_drift_z_limit: str = "6.0"

    @classmethod
    def from_json_file(cls, path: str | Path) -> "PipelineConfig":
        """Load pipeline defaults from a JSON configuration file."""
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(
            db_path=str(raw.get("db_path", ":memory:")),
            shard_count=int(raw.get("shard_count", 3)),
            micro_batch_size=int(raw.get("micro_batch_size", 4)),
            drift_z_limit=str(raw.get("drift_z_limit", "3.0")),
            temperature=str(raw.get("temperature", "1.0")),
            base_lr=str(raw.get("base_lr", "0.05")),
            momentum=str(raw.get("momentum", "0.80")),
            decay_factor=str(raw.get("decay_factor", "0.90")),
            decay_every_steps=int(raw.get("decay_every_steps", 2)),
            coord_clip=str(raw.get("coord_clip", "2.5")),
            norm_clip=str(raw.get("norm_clip", "4.0")),
            l2_penalty=str(raw.get("l2_penalty", "0.01")),
            min_tower_samples=str(raw.get("min_tower_samples", "3")),
            iodine_drift_z_limit=str(raw.get("iodine_drift_z_limit", "6.0")),
        )


class PalmStearinPipeline:
    """Orchestrates intake, normalization, rational merging, gating, gradients, and WAL store."""

    def __init__(self, config: PipelineConfig | None = None) -> None:
        self._config = config or PipelineConfig()
        self._store = PalmVersionStore(db_path=self._config.db_path)
        active_rev = self._store.active_revision()
        self._intake = CrystallizerIntakeService(
            IntakePolicy(shard_count=self._config.shard_count)
        )
        self._normalizer = StearinMomentNormalizer(initial_revision=active_rev)
        self._merger = TowerShardMerger(initial_revision=active_rev)
        self._scheduler = FractionGradScheduler(
            config=ScheduleConfig(
                base_lr=self._config.base_lr,
                momentum=self._config.momentum,
                decay_factor=self._config.decay_factor,
                decay_every_steps=self._config.decay_every_steps,
                coord_clip=self._config.coord_clip,
                norm_clip=self._config.norm_clip,
                l2_penalty=self._config.l2_penalty,
            ),
            initial_revision=active_rev,
        )
        self._gate = OleinOutlierGate(
            GatePolicy(
                rule_revision=active_rev,
                drift_z_limit=self._config.drift_z_limit,
                temperature=self._config.temperature,
                min_tower_samples=self._config.min_tower_samples,
                iodine_drift_z_limit=self._config.iodine_drift_z_limit,
            )
        )
        self._last_gate_digest = "genesis"
        self._last_release_decision: PartialReleaseDecision | None = None

    @property
    def active_revision(self) -> int:
        """Return currently active rule revision from the version store."""
        return self._store.active_revision()

    def close(self) -> None:
        """Close the backing SQLite WAL ledger."""
        self._store.close()

    def commit_slurry_lot(
        self,
        raw_readings: Iterable[SlurryReading | dict[str, Any]],
        lot_key: str,
        expected_revision: int | None = None,
        cutoff_ts: int | None = None,
        micro_batch_size: int | None = None,
        reported_outlier_towers: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        """Process and atomically commit one crystallizer slurry lot.

        Tower-run partial-release adjudication runs before feature fitting and
        training: quarantined (reported/drift/bounds) tower-runs never touch the
        normalization anchors, exact yield register, or official model weights.
        """
        parsed = [
            r if isinstance(r, SlurryReading) else SlurryReading.from_dict(r, default_lot=lot_key)
            for r in raw_readings
        ]
        policy = IntakePolicy(
            causal_cutoff_ts=cutoff_ts,
            shard_count=self._config.shard_count,
        )
        frame = self._intake.ingest(parsed, lot_key=lot_key, policy=policy)

        existing = self._store.get_receipt(lot_key)
        if existing is not None and existing.status == "committed":
            if existing.payload_digest != frame.frame_digest:
                raise IdempotencyMismatchError(
                    f"Lot '{lot_key}' replay digest mismatch against committed ledger receipt"
                )
            return {
                "lot_key": lot_key,
                "status": "idempotent_replay",
                "idempotent_replay": True,
                "rule_revision": existing.rule_revision,
                "epoch_id": existing.epoch_id,
                "accepted_count": len(frame.accepted),
                "rejected_count": len(frame.rejected),
                "summary": self._merger.snapshot_summary().to_dict(),
                "weights": self._scheduler.snapshot().to_dict(),
                "release_decision": (
                    self._last_release_decision.to_dict()
                    if self._last_release_decision is not None
                    else None
                ),
                "partial_release": (
                    self._last_release_decision.to_dict()
                    if self._last_release_decision is not None
                    else None
                ),
            }

        active_rev = self._store.active_revision()
        exp_rev = active_rev if expected_revision is None else expected_revision
        if exp_rev != active_rev:
            raise RevisionConflictError(
                f"Expected revision {exp_rev} conflicts with active revision {active_rev}"
            )

        reported_towers = {
            str(tower).strip()
            for tower in (reported_outlier_towers or ())
            if str(tower).strip()
        }
        reported_towers.update(
            reading.tower_code for reading in parsed if getattr(reading, "reported_outlier", False)
        )

        # Adjudicate tower-runs from canonical raw evidence first (crystal size and
        # explicit upstream reports only).  This is the release authority for the
        # official yield/weight path and keeps outlier iodine values out of the
        # normalization anchors fitted below.
        release_decision = self._gate.adjudicate_tower_runs(
            frame.accepted,
            lot_key=lot_key,
            reported_outlier_towers=reported_towers,
            rule_revision=active_rev,
        )
        self._last_release_decision = release_decision

        official_run_keys = set(release_decision.official_tower_runs)

        def _run_key(reading: SlurryReading) -> str:
            return f"{reading.tower_code}/{reading.batch_slot}"

        official_raw = tuple(
            reading for reading in frame.accepted if _run_key(reading) in official_run_keys
        )
        official_frame = replace(frame, accepted=official_raw)

        norm_result = self._normalizer.fit_and_transform(official_raw, rule_revision=active_rev)
        raw_shards = self._intake.partition_shards(
            official_frame, shard_count=self._config.shard_count
        )
        norm_by_key = {item.canonical_key(): item for item in norm_result.normalized}
        norm_shards = {
            sid: tuple(norm_by_key[r.canonical_key()] for r in items)
            for sid, items in raw_shards.items()
        }
        # The shard gate remains an independent drift scorecard and ledger digest;
        # tower-run rulings own admission to the official registers.
        gate_decision = self._gate.evaluate(norm_shards, summary=None, rule_revision=active_rev)

        contribs = [
            self._merger.build_shard_contribution(sid, lot_key, items, rule_revision=active_rev)
            for sid, items in sorted(norm_shards.items())
            if items
        ]
        summary = self._merger.accumulate_lot(lot_key, contribs, rule_revision=active_rev)

        accepted_norm = tuple(
            item
            for sid in sorted(norm_shards)
            for item in norm_shards.get(sid, ())
        )
        mb_size = micro_batch_size or self._config.micro_batch_size
        for offset in range(0, len(accepted_norm), max(1, mb_size)):
            self._scheduler.stage_micro_batch(
                accepted_norm[offset : offset + max(1, mb_size)],
                lot_key=lot_key,
                rule_revision=active_rev,
            )
        weight_snap = self._scheduler.apply_staged_step(rule_revision=active_rev)
        self._gate.update_baseline(summary, rule_revision=active_rev)

        commit_res = self._store.commit_lot(
            lot_key=lot_key,
            payload_digest=frame.frame_digest,
            item_count=len(frame.accepted),
            expected_revision=exp_rev,
            summary_digest=summary.summary_digest,
            weights_json=json.dumps(weight_snap.to_dict()),
            gate_digest=gate_decision.decision_digest,
        )
        new_rev = commit_res.rule_revision
        self._normalizer.reset_for_revision(new_rev)
        self._merger.sync_revision(new_rev)
        self._scheduler.sync_revision(new_rev)
        self._gate.sync_revision(new_rev)
        self._last_gate_digest = gate_decision.decision_digest

        release_dict = release_decision.to_dict()
        return {
            "lot_key": lot_key,
            "status": commit_res.status,
            "idempotent_replay": commit_res.idempotent_replay,
            "rule_revision": new_rev,
            "epoch_id": commit_res.epoch_id,
            "accepted_count": len(frame.accepted),
            "rejected_count": len(frame.rejected),
            "padded_count": frame.padded_count,
            "future_leak_count": frame.future_leak_count,
            "gate": gate_decision.to_dict(),
            "release_decision": release_dict,
            "partial_release": release_dict,
            "tower_release": release_dict,
            "tower_adjudication": release_dict,
            "adjudication": release_dict,
            "release": release_dict,
            "release_outcome": release_decision.release_outcome,
            "release_allowed": release_decision.release_allowed,
            "partial_release_flag": release_decision.partial_release,
            "official_yield": self._official_yield_view(release_decision, summary),
            "summary": self._merger.snapshot_summary().to_dict(),
            "weights": self._scheduler.snapshot().to_dict(),
        }

    def adjudicate_release(
        self,
        raw_readings: Iterable[SlurryReading | dict[str, Any]],
        lot_key: str = "dry-run",
        cutoff_ts: int | None = None,
        reported_outlier_towers: Iterable[str] | None = None,
        rule_revision: int | None = None,
    ) -> PartialReleaseDecision:
        """Run the tower-run partial-release ruling without committing a lot."""
        parsed = [
            r if isinstance(r, SlurryReading) else SlurryReading.from_dict(r, default_lot=lot_key)
            for r in raw_readings
        ]
        policy = IntakePolicy(causal_cutoff_ts=cutoff_ts, shard_count=self._config.shard_count)
        frame = self._intake.ingest(parsed, lot_key=lot_key, policy=policy)
        active_rev = self._store.active_revision() if rule_revision is None else rule_revision
        reported_towers = {
            str(tower).strip()
            for tower in (reported_outlier_towers or ())
            if str(tower).strip()
        }
        reported_towers.update(
            reading.tower_code for reading in parsed if getattr(reading, "reported_outlier", False)
        )
        return self._gate.adjudicate_tower_runs(
            frame.accepted,
            lot_key=lot_key,
            reported_outlier_towers=reported_towers,
            rule_revision=active_rev,
        )

    @staticmethod
    def _official_yield_view(
        release_decision: PartialReleaseDecision,
        summary: Any,
    ) -> dict[str, Any]:
        """Build the JSON-safe official yield readout from ruling and exact register."""
        return {
            "yield_pct": release_decision.official_yield_pct,
            "register_yield_pct": summary.target_mean,
            "sample_count": release_decision.official_count,
            "register_count": summary.total_count,
            "tower_run_count": len(release_decision.official_tower_runs),
            "release_outcome": release_decision.release_outcome,
            "partial_release": release_decision.partial_release,
            "excluded_tower_runs": list(release_decision.quarantined_tower_runs),
            "basis": "exact_rational_mean_over_release_eligible_tower_runs",
            "digest": release_decision.decision_digest,
        }

    def retract_slurry_lot(self, lot_key: str, reason: str = "late_lab_reassay") -> dict[str, Any]:
        """Subtract a previously committed lot from exact rational totals and record in WAL."""
        active_rev = self._store.active_revision()
        receipt = self._merger.retract_lot(lot_key)
        summary = self._merger.snapshot_summary()
        weights = self._scheduler.snapshot()
        epoch = self._store.retract_lot(
            lot_key=lot_key,
            expected_revision=active_rev,
            reason=reason,
            updated_summary_digest=summary.summary_digest,
            updated_weights_json=json.dumps(weights.to_dict()),
            gate_digest=self._last_gate_digest,
        )
        new_rev = epoch.rule_revision
        self._normalizer.reset_for_revision(new_rev)
        self._merger.sync_revision(new_rev)
        self._scheduler.sync_revision(new_rev)
        self._gate.sync_revision(new_rev)
        return {
            "lot_key": lot_key,
            "removed_count": receipt.removed_count,
            "new_rule_revision": new_rev,
            "remaining_count": receipt.new_total_count,
            "summary": self._merger.snapshot_summary().to_dict(),
        }

    def rollback_rule_revision(self, target_revision: int) -> dict[str, Any]:
        """Roll back ledger to target_revision and atomically fence all downstream modules."""
        rb = self._store.rollback_to_revision(target_revision)
        self._normalizer.reset_for_revision(rb.target_revision)
        self._merger.reset_revision(rb.target_revision)
        restored_weights: WeightSnapshot | None = None
        parsed = json.loads(rb.restored_weights_json)
        if parsed:
            restored_weights = WeightSnapshot.from_dict(parsed)
        restored_snap = self._scheduler.rollback_to_revision(
            rb.target_revision,
            restored_snapshot=restored_weights,
        )
        self._gate.reset_for_revision(
            GatePolicy(
                rule_revision=rb.target_revision,
                drift_z_limit=self._config.drift_z_limit,
                temperature=self._config.temperature,
                min_tower_samples=self._config.min_tower_samples,
                iodine_drift_z_limit=self._config.iodine_drift_z_limit,
            )
        )
        self._last_gate_digest = "rolled_back"
        self._last_release_decision = None
        return {
            "previous_revision": rb.previous_revision,
            "target_revision": rb.target_revision,
            "restored_epoch_id": rb.restored_epoch_id,
            "invalidated_lots": list(rb.invalidated_lots),
            "staged_buffer_flushed": self._scheduler.staged_count == 0,
            "weights": restored_snap.to_dict(),
        }

    def snapshot(self) -> dict[str, Any]:
        """Return unified observability snapshot across store, merger, scheduler, and gate."""
        summary = self._merger.snapshot_summary()
        return {
            "active_revision": self.active_revision,
            "store": self._store.snapshot(),
            "merger": summary.to_dict(),
            "scheduler": self._scheduler.snapshot().to_dict(),
            "gate_policy": self._gate.policy.to_dict(),
            "release_decision": (
                self._last_release_decision.to_dict()
                if self._last_release_decision is not None
                else None
            ),
            "official_yield": {
                "yield_pct": summary.target_mean,
                "sample_count": summary.total_count,
                "summary_digest": summary.summary_digest,
                "basis": "exact_rational_register_over_committed_official_lots",
            },
        }


#: Verb alias for callers that treat the pipeline as the adjudication entry point.
PalmStearinPipeline.adjudicate = PalmStearinPipeline.adjudicate_release  # type: ignore[attr-defined]
