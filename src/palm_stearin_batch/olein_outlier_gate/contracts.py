"""Contracts for crystal-size drift detection, shard quarantine, and confidence gating."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class TowerReleaseStatus:
    """Canonical tower-run release adjudication statuses."""

    RELEASED = "released"
    CONDITIONAL = "conditional_release"
    QUARANTINED = "quarantined"

    #: Statuses that authorize the tower-run to start production.
    OPERATIONAL = (RELEASED, CONDITIONAL)
    #: Statuses whose readings may feed the official model weights and yield register.
    OFFICIAL_ELIGIBLE = (RELEASED, CONDITIONAL)


@dataclass(frozen=True)
class GatePolicy:
    """Revision-bound thresholds controlling contaminated-slurry shard quarantine."""

    rule_revision: int = 0
    drift_z_limit: str = "3.0"
    temperature: str = "1.0"
    min_crystal_um: str = "5.0"
    max_crystal_um: str = "600.0"
    min_spread_floor: str = "1.0"
    #: Minimum accepted sample count for an unqualified (full) tower-run release.
    min_tower_samples: str = "3"
    #: Robust z-limit for tower-run mean iodine drift (independent of crystal gating).
    iodine_drift_z_limit: str = "6.0"

    def to_dict(self) -> dict[str, Any]:
        """Serialize gate policy to JSON-safe dictionary."""
        return {
            "rule_revision": self.rule_revision,
            "drift_z_limit": self.drift_z_limit,
            "temperature": self.temperature,
            "min_crystal_um": self.min_crystal_um,
            "max_crystal_um": self.max_crystal_um,
            "min_spread_floor": self.min_spread_floor,
            "min_tower_samples": self.min_tower_samples,
            "iodine_drift_z_limit": self.iodine_drift_z_limit,
        }


@dataclass(frozen=True)
class ShardGateScore:
    """Per-shard crystal drift assessment and normalized confidence weight."""

    shard_id: str
    sample_count: int
    crystal_mean_um: str
    drift_score: str
    raw_logit: str
    confidence_weight: str
    quarantined: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize shard score for HTTP or audit output."""
        return {
            "shard_id": self.shard_id,
            "sample_count": self.sample_count,
            "crystal_mean_um": self.crystal_mean_um,
            "drift_score": self.drift_score,
            "raw_logit": self.raw_logit,
            "confidence_weight": self.confidence_weight,
            "quarantined": self.quarantined,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class GateDecision:
    """Complete shard acceptance and quarantine outcome for one rule revision."""

    rule_revision: int
    baseline_crystal_um: str
    baseline_crystal_std: str
    accepted_shards: tuple[str, ...]
    quarantined_shards: tuple[str, ...]
    shard_scores: tuple[ShardGateScore, ...]
    weight_sum: str
    decision_digest: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize gate decision into a JSON-compatible structure."""
        return {
            "rule_revision": self.rule_revision,
            "baseline_crystal_um": self.baseline_crystal_um,
            "baseline_crystal_std": self.baseline_crystal_std,
            "accepted_shards": list(self.accepted_shards),
            "quarantined_shards": list(self.quarantined_shards),
            "shard_scores": [s.to_dict() for s in self.shard_scores],
            "weight_sum": self.weight_sum,
            "decision_digest": self.decision_digest,
        }


@dataclass(frozen=True)
class TowerRunVerdict:
    """Per tower-run (``tower_code`` + ``batch_slot``) partial-release ruling and evidence."""

    tower_code: str
    batch_slot: str
    sample_count: int
    crystal_mean_um: str
    crystal_std_um: str
    iodine_mean: str
    yield_mean_pct: str
    drift_score: str
    confidence_weight: str
    confidence: str
    status: str
    reason: str
    basis: tuple[str, ...] = field(default_factory=tuple)

    @property
    def tower_run_key(self) -> str:
        """Canonical ``tower_code/batch_slot`` identifier for the adjudicated 塔次."""
        return f"{self.tower_code}/{self.batch_slot}"

    @property
    def tower_run_id(self) -> str:
        """Alias for :attr:`tower_run_key` used by release catalogs."""
        return self.tower_run_key

    @property
    def operational_release(self) -> bool:
        """True when the tower-run is authorized to start production."""
        return self.status in TowerReleaseStatus.OPERATIONAL

    @property
    def official_included(self) -> bool:
        """True when the tower-run readings feed official weights and yield registers."""
        return self.status in TowerReleaseStatus.OFFICIAL_ELIGIBLE

    def to_dict(self) -> dict[str, Any]:
        """Serialize one tower-run verdict with its decision basis."""
        return {
            "tower_code": self.tower_code,
            "batch_slot": self.batch_slot,
            "tower_run_key": self.tower_run_key,
            "tower_run_id": self.tower_run_id,
            "sample_count": self.sample_count,
            "crystal_mean_um": self.crystal_mean_um,
            "crystal_std_um": self.crystal_std_um,
            "iodine_mean": self.iodine_mean,
            "yield_mean_pct": self.yield_mean_pct,
            "drift_score": self.drift_score,
            "confidence_weight": self.confidence_weight,
            "confidence": self.confidence,
            "status": self.status,
            "released": self.operational_release,
            "official_included": self.official_included,
            "reason": self.reason,
            "basis": list(self.basis),
        }


@dataclass(frozen=True)
class PartialReleaseDecision:
    """Deterministic lot-level ruling on whether to partially release towers."""

    lot_key: str
    rule_revision: int
    baseline_crystal_um: str
    baseline_crystal_std: str
    baseline_source: str
    min_tower_samples: int
    verdicts: tuple[TowerRunVerdict, ...]
    released_tower_runs: tuple[str, ...]
    conditional_tower_runs: tuple[str, ...]
    quarantined_tower_runs: tuple[str, ...]
    released_towers: tuple[str, ...]
    conditional_towers: tuple[str, ...]
    quarantined_towers: tuple[str, ...]
    official_tower_runs: tuple[str, ...]
    official_count: int
    official_yield_pct: str
    release_outcome: str
    release_allowed: bool
    partial_release: bool
    rationale: str
    decision_digest: str

    @property
    def adjudication_digest(self) -> str:
        """Alias for :attr:`decision_digest`."""
        return self.decision_digest

    def verdict_for(self, tower_code: str, batch_slot: str) -> TowerRunVerdict | None:
        """Return the verdict for one tower-run, or ``None`` if absent from the lot."""
        for verdict in self.verdicts:
            if verdict.tower_code == tower_code and verdict.batch_slot == batch_slot:
                return verdict
        return None

    def to_dict(self) -> dict[str, Any]:
        """Serialize the partial-release ruling into a JSON-compatible structure."""
        return {
            "adjudication": "tower_run_partial_release",
            "lot_key": self.lot_key,
            "rule_revision": self.rule_revision,
            "baseline_crystal_um": self.baseline_crystal_um,
            "baseline_crystal_std": self.baseline_crystal_std,
            "baseline_source": self.baseline_source,
            "min_tower_samples": self.min_tower_samples,
            "verdicts": [v.to_dict() for v in self.verdicts],
            "tower_verdicts": [v.to_dict() for v in self.verdicts],
            "released_tower_runs": list(self.released_tower_runs),
            "conditional_tower_runs": list(self.conditional_tower_runs),
            "quarantined_tower_runs": list(self.quarantined_tower_runs),
            "released_towers": list(self.released_towers),
            "conditional_towers": list(self.conditional_towers),
            "quarantined_towers": list(self.quarantined_towers),
            "official_tower_runs": list(self.official_tower_runs),
            "official_count": self.official_count,
            "official_yield_pct": self.official_yield_pct,
            "release_outcome": self.release_outcome,
            "release_allowed": self.release_allowed,
            "partial_release": self.partial_release,
            "rationale": self.rationale,
            "decision_digest": self.decision_digest,
            "adjudication_digest": self.adjudication_digest,
        }


#: Descriptive alias for callers that name the aggregate ruling a tower release decision.
TowerReleaseDecision = PartialReleaseDecision
#: Short alias for a single tower-run verdict/score.
TowerVerdict = TowerRunVerdict
TowerReleaseScore = TowerRunVerdict
#: Aliases matching alternate naming used by release-gate callers.
TowerGateDecision = PartialReleaseDecision
PartialReleaseGateDecision = PartialReleaseDecision
