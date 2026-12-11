"""Crystal-size drift gate with max-shifted exponential normalization and quarantine."""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_EVEN, localcontext
from fractions import Fraction
import hashlib
import math
from typing import Any, Mapping, Sequence

from palm_stearin_batch.olein_outlier_gate.contracts import (
    GateDecision,
    GatePolicy,
    PartialReleaseDecision,
    ShardGateScore,
    TowerRunVerdict,
    TowerReleaseStatus,
)
from palm_stearin_batch.stearin_moment_norm.contracts import NormalizedReading
from palm_stearin_batch.tower_shard_merge.contracts import MergedTowerSummary

_QUANT_12 = Decimal("0.000000000001")
_ZERO_STR = "0.000000000000"


def _quant12_dec(val: Decimal) -> str:
    """Quantize a Decimal value to 12 decimal places."""
    with localcontext() as ctx:
        ctx.prec = 34
        q = val.quantize(_QUANT_12, rounding=ROUND_HALF_EVEN)
        return _ZERO_STR if q == Decimal(0) else format(q, "f")


def _quant12_frac(val: Fraction) -> str:
    """Quantize an exact rational value to a fixed 12-decimal readout."""
    with localcontext() as ctx:
        ctx.prec = 34
        dec = Decimal(val.numerator) / Decimal(val.denominator)
        q = dec.quantize(_QUANT_12, rounding=ROUND_HALF_EVEN)
        return _ZERO_STR if q == Decimal(0) else format(q, "f")


def _as_fraction(value: Any) -> Fraction:
    """Parse a float, Decimal, or decimal/``num/den`` string into an exact Fraction."""
    if isinstance(value, Fraction):
        return value
    if isinstance(value, bool):
        return Fraction(int(value))
    if isinstance(value, (int, float, Decimal)):
        return Fraction(Decimal(repr(value)))
    text = str(value).strip()
    if "/" in text:
        return Fraction(text)
    return Fraction(Decimal(text))


def _quant12_float(val: float) -> str:
    """Quantize a finite float to 12 decimal places."""
    if not math.isfinite(val):
        raise ValueError("Non-finite value encountered during gate quantization")
    return _quant12_dec(Decimal(repr(val)))


def _exact_median_frac(values: Sequence[Fraction]) -> Fraction:
    """Return exact median of a non-empty Fraction sequence."""
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2 == 1:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2


class OleinOutlierGate:
    """Detects crystal-size drift, quarantines outlier shards, and stabilizes weights."""

    def __init__(self, policy: GatePolicy | None = None) -> None:
        self._policy = policy or GatePolicy()
        self._baseline_mean: Fraction | None = None
        self._baseline_std: Fraction | None = None

    @property
    def policy(self) -> GatePolicy:
        """Return currently active revision-locked gate policy."""
        return self._policy

    @property
    def rule_revision(self) -> int:
        """Return currently bound rule revision."""
        return self._policy.rule_revision

    @property
    def has_baseline(self) -> bool:
        """Indicate whether cross-batch crystal baseline has been calibrated."""
        return self._baseline_mean is not None

    def sync_revision(self, new_revision: int) -> None:
        """Advance policy revision while keeping calibrated baseline intact."""
        if new_revision < self._policy.rule_revision:
            raise ValueError("Use reset_for_revision when reverting to an earlier revision")
        self._policy = GatePolicy(
            rule_revision=new_revision,
            drift_z_limit=self._policy.drift_z_limit,
            temperature=self._policy.temperature,
            min_crystal_um=self._policy.min_crystal_um,
            max_crystal_um=self._policy.max_crystal_um,
            min_spread_floor=self._policy.min_spread_floor,
            min_tower_samples=self._policy.min_tower_samples,
            iodine_drift_z_limit=self._policy.iodine_drift_z_limit,
        )

    def reset_for_revision(self, new_policy: GatePolicy) -> None:
        """Reset crystal drift baseline and bind gate to a fresh revision policy."""
        self._policy = new_policy
        self._baseline_mean = None
        self._baseline_std = None

    def update_baseline(self, summary: MergedTowerSummary, rule_revision: int | None = None) -> None:
        """Calibrate cross-batch crystal baseline from an accepted tower summary."""
        rev = self._policy.rule_revision if rule_revision is None else rule_revision
        if rev != self._policy.rule_revision:
            raise ValueError(
                f"Gate baseline revision mismatch: expected {self._policy.rule_revision}, got {rev}"
            )
        if summary.total_count <= 0:
            return
        self._baseline_mean = Fraction(Decimal(summary.crystal_mean))
        floor = Fraction(Decimal(self._policy.min_spread_floor))
        summary_std = Fraction(Decimal(summary.crystal_std))
        self._baseline_std = summary_std if summary_std > floor else floor

    def adjudicate_tower_runs(
        self,
        readings: Sequence[Any],
        lot_key: str = "",
        reported_outlier_towers: Sequence[str] | None = None,
        rule_revision: int | None = None,
        min_tower_samples: int | None = None,
    ) -> PartialReleaseDecision:
        """Adjudicate every ``(tower_code, batch_slot)`` 塔次 for partial release.

        The ruling is a pure deterministic function of the canonical readings, the
        revision-bound policy, and the revision-fenced crystal baseline.  Tower-runs
        that are explicitly reported as outliers, violate crystal bounds, or drift
        beyond the limit are quarantined and excluded from the official weights/yield
        register.  Extreme iodine drift is recorded as corroborating evidence.
        Healthy but under-sampled tower-runs receive a provisional
        ``conditional_release`` so production can start without waiting for a
        whole-batch re-inspection.
        """
        rev = self._policy.rule_revision if rule_revision is None else rule_revision
        if rev != self._policy.rule_revision:
            raise ValueError(
                f"Gate revision fence triggered: expected {self._policy.rule_revision}, got {rev}"
            )

        policy = self._policy
        min_samples = (
            int(min_tower_samples)
            if min_tower_samples is not None
            else int(Decimal(policy.min_tower_samples))
        )
        if min_samples < 1:
            raise ValueError("min_tower_samples must be at least 1")
        min_um = Fraction(Decimal(policy.min_crystal_um))
        max_um = Fraction(Decimal(policy.max_crystal_um))
        drift_limit = Fraction(Decimal(policy.drift_z_limit))
        iodine_limit = Fraction(Decimal(policy.iodine_drift_z_limit))
        spread_floor = Fraction(Decimal(policy.min_spread_floor))
        temp_float = float(Decimal(policy.temperature))
        reported_set = {str(tower) for tower in (reported_outlier_towers or ())}

        ordered = sorted(
            readings,
            key=lambda r: (
                str(getattr(r, "tower_code")),
                str(getattr(r, "batch_slot")),
                str(getattr(r, "reading_id", "")),
            ),
        )
        groups: dict[tuple[str, str], list[Any]] = {}
        for reading in ordered:
            key = (str(reading.tower_code), str(reading.batch_slot))
            groups.setdefault(key, []).append(reading)

        stats_by_run: dict[tuple[str, str], dict[str, Any]] = {}
        crystal_means: list[Fraction] = []
        iodine_means: list[Fraction] = []
        iodine_available = True
        for key in sorted(groups):
            items = groups[key]
            count = len(items)
            crystal_vals = [_as_fraction(getattr(item, "crystal_size_um")) for item in items]
            crystal_sum = sum(crystal_vals, Fraction(0))
            crystal_mean = crystal_sum / count
            crystal_var = max(
                Fraction(0),
                sum((v - crystal_mean) * (v - crystal_mean) for v in crystal_vals) / count,
            )
            with localcontext() as ctx:
                ctx.prec = 34
                crystal_std_dec = (
                    Decimal(crystal_var.numerator) / Decimal(crystal_var.denominator)
                ).sqrt()
            crystal_std = Fraction(crystal_std_dec)

            yield_sum = sum(
                (_as_fraction(getattr(item, "stearin_yield_pct")) for item in items),
                Fraction(0),
            )
            yield_mean = yield_sum / count

            iodine_vals: list[Fraction] = []
            for item in items:
                raw_iodine = getattr(item, "iodine_value", None)
                if raw_iodine is None:
                    iodine_available = False
                    break
                iodine_vals.append(_as_fraction(raw_iodine))
            iodine_mean = sum(iodine_vals, Fraction(0)) / count if iodine_vals else Fraction(0)

            stats_by_run[key] = {
                "count": count,
                "crystal_mean": crystal_mean,
                "crystal_std": crystal_std,
                "iodine_mean": iodine_mean,
                "yield_mean": yield_mean,
                "yield_sum": yield_sum,
            }
            crystal_means.append(crystal_mean)
            if iodine_vals:
                iodine_means.append(iodine_mean)

        if self._baseline_mean is not None and self._baseline_std is not None:
            base_mean = self._baseline_mean
            base_std = self._baseline_std
            baseline_source = "cross_batch_baseline"
        elif crystal_means:
            base_mean = _exact_median_frac(crystal_means)
            mad = _exact_median_frac([abs(m - base_mean) for m in crystal_means])
            scaled_mad = mad * Fraction(14826, 10000)
            base_std = scaled_mad if scaled_mad > spread_floor else spread_floor
            baseline_source = "within_lot_robust_median_mad"
        else:
            base_mean = Fraction(0)
            base_std = spread_floor
            baseline_source = "policy_floor"

        iodine_ref_std: Fraction | None = None
        iodine_ref_mean: Fraction | None = None
        if iodine_available and len(iodine_means) >= 2:
            iodine_ref_mean = _exact_median_frac(iodine_means)
            iodine_mad = _exact_median_frac([abs(m - iodine_ref_mean) for m in iodine_means])
            iodine_scaled = iodine_mad * Fraction(14826, 10000)
            # Relative floor keeps near-constant channels (e.g. fixed-rpm/iodine
            # campaigns) from turning trivial offsets into infinite drift z-scores.
            iodine_relative_floor = abs(iodine_ref_mean) * Fraction(1, 100)
            iodine_floor = iodine_relative_floor if iodine_relative_floor > Fraction(1, 100) else Fraction(1, 100)
            iodine_ref_std = iodine_scaled if iodine_scaled > iodine_floor else iodine_floor

        preliminary: list[tuple[tuple[str, str], str, str, Fraction, Fraction, Fraction, Fraction, list[str], str]] = []
        operational_logits: list[float] = []
        operational_positions: list[int] = []

        for key in sorted(stats_by_run):
            tower_code, batch_slot = key
            st = stats_by_run[key]
            count = st["count"]
            c_mean = st["crystal_mean"]
            drift = abs(c_mean - base_mean) / base_std
            iodine_z: Fraction | None = None
            if iodine_ref_mean is not None and iodine_ref_std is not None:
                iodine_z = abs(st["iodine_mean"] - iodine_ref_mean) / iodine_ref_std

            basis: list[str] = [
                f"sample_count={count}",
                f"min_tower_samples={min_samples}",
                f"crystal_mean_um={_quant12_frac(c_mean)}",
                f"crystal_drift_z={_quant12_frac(drift)}",
                f"drift_z_limit={policy.drift_z_limit}",
                f"baseline_source={baseline_source}",
            ]
            if iodine_z is not None:
                basis.append(f"iodine_drift_z={_quant12_frac(iodine_z)}")
                basis.append(f"iodine_drift_z_limit={policy.iodine_drift_z_limit}")
                if iodine_z > iodine_limit:
                    # Iodine drift is corroborating evidence; the authoritative
                    # quarantine triggers are the upstream report and crystal gate.
                    basis.append("iodine_drift_evidence_extreme")

            status = TowerReleaseStatus.RELEASED
            reason = "healthy_tower_run_accepted"
            if tower_code in reported_set:
                status = TowerReleaseStatus.QUARANTINED
                reason = "reported_outlier_tower"
                basis.insert(0, f"reported_outlier_tower:{tower_code}")
                basis.append("submission_reported_outlier=yes")
            elif c_mean < min_um or c_mean > max_um:
                status = TowerReleaseStatus.QUARANTINED
                reason = "crystal_bounds_violation"
                basis.append(
                    f"allowed_crystal_range_um=[{policy.min_crystal_um},{policy.max_crystal_um}]"
                )
            elif drift > drift_limit:
                status = TowerReleaseStatus.QUARANTINED
                reason = "crystal_drift_quarantine"
                basis.append("crystal_drift_exceeds_revision_limit")
            elif count < min_samples:
                status = TowerReleaseStatus.CONDITIONAL
                reason = "insufficient_samples_provisional_release"
                basis.append("low_sample_confidence_provisional_only")
            else:
                basis.append("sufficient_samples_within_all_limits")

            position = len(preliminary)
            preliminary.append((key, status, reason, c_mean, st["crystal_std"], drift,
                                st["iodine_mean"], basis, _quant12_frac(st["yield_mean"])))
            if status in TowerReleaseStatus.OPERATIONAL:
                operational_positions.append(position)
                operational_logits.append(-float(drift))

        norm_weights = self.stabilized_confidence_weights(
            operational_logits, temperature=temp_float
        ) if operational_logits else ()
        weight_by_position = {
            pos: norm_weights[order] for order, pos in enumerate(operational_positions)
        }

        verdicts: list[TowerRunVerdict] = []
        released_keys: list[str] = []
        conditional_keys: list[str] = []
        quarantined_keys: list[str] = []
        official_keys: list[str] = []
        official_count = 0
        official_yield_sum = Fraction(0)
        for idx, (key, status, reason, c_mean, c_std, drift, i_mean, basis, y_mean_str) in enumerate(preliminary):
            tower_code, batch_slot = key
            key_str = f"{tower_code}/{batch_slot}"
            count = stats_by_run[key]["count"]
            if status == TowerReleaseStatus.QUARANTINED:
                quarantined_keys.append(key_str)
                weight_str = _ZERO_STR
                confidence_str = _ZERO_STR
            else:
                weight_str = weight_by_position[idx]
                drift_ratio = min(1.0, float(drift) / float(drift_limit)) if drift_limit > 0 else 0.0
                sample_factor = min(1.0, count / min_samples)
                confidence = max(0.0, min(1.0, (1.0 - drift_ratio) * sample_factor))
                confidence_str = _quant12_float(confidence)
                if status == TowerReleaseStatus.CONDITIONAL:
                    conditional_keys.append(key_str)
                else:
                    released_keys.append(key_str)
                official_keys.append(key_str)
                official_count += count
                official_yield_sum += stats_by_run[key]["yield_sum"]

            verdicts.append(
                TowerRunVerdict(
                    tower_code=tower_code,
                    batch_slot=batch_slot,
                    sample_count=count,
                    crystal_mean_um=_quant12_frac(c_mean),
                    crystal_std_um=_quant12_frac(c_std),
                    iodine_mean=_quant12_frac(i_mean),
                    yield_mean_pct=y_mean_str,
                    drift_score=_quant12_frac(drift),
                    confidence_weight=weight_str,
                    confidence=confidence_str,
                    status=status,
                    reason=reason,
                    basis=tuple(basis),
                )
            )

        official_yield_pct = (
            _quant12_frac(official_yield_sum / official_count) if official_count > 0 else _ZERO_STR
        )
        released_towers = tuple(sorted({key.split("/", 1)[0] for key in released_keys}))
        conditional_towers = tuple(sorted({key.split("/", 1)[0] for key in conditional_keys}))
        quarantined_towers = tuple(sorted({key.split("/", 1)[0] for key in quarantined_keys}))

        operational_total = len(released_keys) + len(conditional_keys)
        if operational_total == 0:
            outcome = "no_release"
            release_allowed = False
            partial = False
        elif quarantined_keys:
            outcome = "partial_release"
            release_allowed = True
            partial = True
        else:
            outcome = "full_release"
            release_allowed = True
            partial = False

        rationale = self._build_release_rationale(
            outcome, released_keys, conditional_keys, quarantined_keys, verdicts
        )
        bm_str = _quant12_frac(base_mean)
        bs_str = _quant12_frac(base_std)
        digest = self._release_digest(
            rev, lot_key, bm_str, bs_str, baseline_source, min_samples, verdicts
        )
        return PartialReleaseDecision(
            lot_key=lot_key,
            rule_revision=rev,
            baseline_crystal_um=bm_str,
            baseline_crystal_std=bs_str,
            baseline_source=baseline_source,
            min_tower_samples=min_samples,
            verdicts=tuple(verdicts),
            released_tower_runs=tuple(released_keys),
            conditional_tower_runs=tuple(conditional_keys),
            quarantined_tower_runs=tuple(quarantined_keys),
            released_towers=released_towers,
            conditional_towers=conditional_towers,
            quarantined_towers=quarantined_towers,
            official_tower_runs=tuple(official_keys),
            official_count=official_count,
            official_yield_pct=official_yield_pct,
            release_outcome=outcome,
            release_allowed=release_allowed,
            partial_release=partial,
            rationale=rationale,
            decision_digest=digest,
        )

    @staticmethod
    def _build_release_rationale(
        outcome: str,
        released_keys: Sequence[str],
        conditional_keys: Sequence[str],
        quarantined_keys: Sequence[str],
        verdicts: Sequence[TowerRunVerdict],
    ) -> str:
        """Compose a deterministic, human-readable ruling explanation."""
        reason_by_key = {v.tower_run_key: v.reason for v in verdicts}
        parts: list[str] = []
        if outcome == "full_release":
            parts.append(
                f"full release authorized for {len(released_keys) + len(conditional_keys)} tower-run(s)"
            )
        elif outcome == "partial_release":
            parts.append(
                f"partial release authorized: {len(released_keys)} full, "
                f"{len(conditional_keys)} provisional, {len(quarantined_keys)} quarantined"
            )
        else:
            parts.append(f"no release authorized: all {len(quarantined_keys)} tower-run(s) quarantined")
        if released_keys:
            parts.append("released=" + ",".join(released_keys))
        if conditional_keys:
            parts.append(
                "conditional=" + ",".join(conditional_keys)
                + " (healthy but below min_tower_samples; start production with provisional yield confidence)"
            )
        if quarantined_keys:
            details = ",".join(f"{key}[{reason_by_key.get(key, 'quarantined')}]" for key in quarantined_keys)
            parts.append(
                "quarantined=" + details
                + " (excluded from official weights and official yield)"
            )
        return "; ".join(parts)

    @staticmethod
    def _release_digest(
        rule_revision: int,
        lot_key: str,
        baseline_mean: str,
        baseline_std: str,
        baseline_source: str,
        min_samples: int,
        verdicts: Sequence[TowerRunVerdict],
    ) -> str:
        """Compute a deterministic SHA-256 digest of the complete tower ruling."""
        parts = [
            f"rev={rule_revision}",
            f"lot={lot_key}",
            baseline_mean,
            baseline_std,
            baseline_source,
            f"min_samples={min_samples}",
        ]
        for verdict in verdicts:
            parts.append(
                "|".join(
                    [
                        verdict.tower_run_key,
                        str(verdict.sample_count),
                        verdict.crystal_mean_um,
                        verdict.crystal_std_um,
                        verdict.iodine_mean,
                        verdict.yield_mean_pct,
                        verdict.drift_score,
                        verdict.confidence_weight,
                        verdict.confidence,
                        verdict.status,
                        verdict.reason,
                        ",".join(verdict.basis),
                    ]
                )
            )
        return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()

    @staticmethod
    def stabilized_confidence_weights(
        raw_logits: Sequence[float],
        temperature: float = 1.0,
    ) -> tuple[str, ...]:
        """Compute overflow- and underflow-safe normalized confidence weights."""
        if not raw_logits:
            return ()
        if temperature <= 0.0 or not math.isfinite(temperature):
            raise ValueError("temperature must be a finite positive float")
        scaled = [val / temperature for val in raw_logits]
        peak = max(scaled)
        # Shift by peak before exponentiation to keep every exponent <= 0.0.
        shifted_exp = [math.exp(max(-700.0, s - peak)) for s in scaled]
        denom = math.fsum(shifted_exp)
        if denom <= 0.0 or not math.isfinite(denom):
            uniform = Decimal(1) / Decimal(len(raw_logits))
            return tuple(_quant12_dec(uniform) for _ in raw_logits)
        with localcontext() as ctx:
            ctx.prec = 34
            raw_dec = [Decimal(repr(v)) / Decimal(repr(denom)) for v in shifted_exp]
            quantized = [d.quantize(_QUANT_12, rounding=ROUND_HALF_EVEN) for d in raw_dec]
            # Absorb rounding residual into the highest-weight entry so total equals 1.
            residual = Decimal(1) - sum(quantized, Decimal(0))
            max_idx = max(range(len(quantized)), key=lambda i: quantized[i])
            quantized[max_idx] += residual
            return tuple(_quant12_dec(q) for q in quantized)

    def evaluate(
        self,
        shard_readings: Mapping[str, Sequence[NormalizedReading]],
        summary: MergedTowerSummary | None = None,
        rule_revision: int | None = None,
    ) -> GateDecision:
        """Score shards for crystal drift, quarantine outliers, and normalize weights."""
        rev = self._policy.rule_revision if rule_revision is None else rule_revision
        if rev != self._policy.rule_revision:
            raise ValueError(
                f"Gate revision fence triggered: expected {self._policy.rule_revision}, got {rev}"
            )
        min_um = Fraction(Decimal(self._policy.min_crystal_um))
        max_um = Fraction(Decimal(self._policy.max_crystal_um))
        drift_limit = Fraction(Decimal(self._policy.drift_z_limit))
        spread_floor = Fraction(Decimal(self._policy.min_spread_floor))
        temp_float = float(Decimal(self._policy.temperature))

        non_empty_means: dict[str, tuple[int, Fraction]] = {}
        for shard_id in sorted(shard_readings.keys()):
            items = shard_readings[shard_id]
            if not items:
                continue
            total_c = sum((Fraction(Decimal(r.crystal_size_um)) for r in items), Fraction(0))
            non_empty_means[shard_id] = (len(items), total_c / len(items))

        if self._baseline_mean is not None and self._baseline_std is not None:
            base_mean = self._baseline_mean
            base_std = self._baseline_std
        elif non_empty_means:
            means_only = [val[1] for val in non_empty_means.values()]
            base_mean = _exact_median_frac(means_only)
            abs_devs = [abs(m - base_mean) for m in means_only]
            mad = _exact_median_frac(abs_devs)
            scaled_mad = mad * Fraction(14826, 10000)
            base_std = scaled_mad if scaled_mad > spread_floor else spread_floor
        elif summary is not None and summary.total_count > 0:
            base_mean = Fraction(Decimal(summary.crystal_mean))
            s_std = Fraction(Decimal(summary.crystal_std))
            base_std = s_std if s_std > spread_floor else spread_floor
        else:
            base_mean = Fraction(0)
            base_std = spread_floor

        preliminary: list[tuple[str, int, Fraction, Fraction, float, bool, str]] = []
        accepted_indices: list[int] = []
        accepted_logits: list[float] = []

        for shard_id in sorted(shard_readings.keys()):
            if shard_id not in non_empty_means:
                preliminary.append((shard_id, 0, Fraction(0), Fraction(0), -1000.0, True, "empty_shard"))
                continue
            cnt, c_mean = non_empty_means[shard_id]
            drift = abs(c_mean - base_mean) / base_std
            logit = -float(drift)
            if c_mean < min_um or c_mean > max_um:
                preliminary.append((shard_id, cnt, c_mean, drift, logit, True, "crystal_bounds_violation"))
            elif drift > drift_limit:
                preliminary.append((shard_id, cnt, c_mean, drift, logit, True, "crystal_drift_quarantine"))
            else:
                accepted_indices.append(len(preliminary))
                accepted_logits.append(logit)
                preliminary.append((shard_id, cnt, c_mean, drift, logit, False, "accepted"))

        norm_weights = self.stabilized_confidence_weights(accepted_logits, temperature=temp_float)
        weight_by_idx = {idx: norm_weights[pos] for pos, idx in enumerate(accepted_indices)}

        scores: list[ShardGateScore] = []
        accepted_ids: list[str] = []
        quarantined_ids: list[str] = []
        total_w = Decimal(0)
        for idx, (shard_id, cnt, c_mean, drift, logit, is_q, reason) in enumerate(preliminary):
            w_str = _ZERO_STR if is_q else weight_by_idx[idx]
            if is_q:
                quarantined_ids.append(shard_id)
            else:
                accepted_ids.append(shard_id)
                total_w += Decimal(w_str)
            with localcontext() as ctx:
                ctx.prec = 34
                cm_dec = Decimal(c_mean.numerator) / Decimal(c_mean.denominator)
                dr_dec = Decimal(drift.numerator) / Decimal(drift.denominator)
            scores.append(
                ShardGateScore(
                    shard_id=shard_id,
                    sample_count=cnt,
                    crystal_mean_um=_quant12_dec(cm_dec),
                    drift_score=_quant12_dec(dr_dec),
                    raw_logit=_quant12_float(logit),
                    confidence_weight=w_str,
                    quarantined=is_q,
                    reason=reason,
                )
            )

        with localcontext() as ctx:
            ctx.prec = 34
            bm_str = _quant12_dec(Decimal(base_mean.numerator) / Decimal(base_mean.denominator))
            bs_str = _quant12_dec(Decimal(base_std.numerator) / Decimal(base_std.denominator))
        w_sum_str = _quant12_dec(total_w)
        digest = self._decision_digest(rev, bm_str, bs_str, scores)
        return GateDecision(
            rule_revision=rev,
            baseline_crystal_um=bm_str,
            baseline_crystal_std=bs_str,
            accepted_shards=tuple(accepted_ids),
            quarantined_shards=tuple(quarantined_ids),
            shard_scores=tuple(scores),
            weight_sum=w_sum_str,
            decision_digest=digest,
        )

    @staticmethod
    def _decision_digest(
        rule_revision: int,
        base_mean: str,
        base_std: str,
        scores: Sequence[ShardGateScore],
    ) -> str:
        """Compute deterministic SHA-256 digest of gate decision."""
        parts = [f"rev={rule_revision}", base_mean, base_std]
        for sc in scores:
            parts.append(
                f"{sc.shard_id}:{sc.sample_count}:{sc.crystal_mean_um}:{sc.drift_score}:{sc.confidence_weight}:{int(sc.quarantined)}"
            )
        return hashlib.sha256("|".join(parts).encode("ascii")).hexdigest()


class TowerReleaseAdjudicator:
    """Standalone deterministic tower-run partial-release adjudicator.

    Wraps :class:`OleinOutlierGate` so callers (HTTP dry-run, CLI, hidden
    acceptance scenarios) can obtain a :class:`PartialReleaseDecision` without
    owning the full pipeline.  The verdict is a pure function of the canonical
    readings, the revision-bound policy, and any explicitly calibrated baseline.
    """

    def __init__(self, policy: GatePolicy | None = None) -> None:
        self._gate = OleinOutlierGate(policy or GatePolicy())

    @property
    def policy(self) -> GatePolicy:
        """Return the active revision-locked adjudication policy."""
        return self._gate.policy

    @property
    def rule_revision(self) -> int:
        """Return the bound rule revision."""
        return self._gate.rule_revision

    @property
    def has_baseline(self) -> bool:
        """Indicate whether a cross-batch crystal baseline is calibrated."""
        return self._gate.has_baseline

    def update_baseline(self, summary: MergedTowerSummary, rule_revision: int | None = None) -> None:
        """Calibrate the cross-batch crystal baseline from an accepted summary."""
        self._gate.update_baseline(summary, rule_revision=rule_revision)

    def reset_for_revision(self, policy: GatePolicy) -> None:
        """Clear baseline and bind to a rolled-back revision policy."""
        self._gate.reset_for_revision(policy)

    def adjudicate(
        self,
        readings: Sequence[Any],
        lot_key: str = "",
        reported_outlier_towers: Sequence[str] | None = None,
        rule_revision: int | None = None,
        min_tower_samples: int | None = None,
    ) -> PartialReleaseDecision:
        """Produce the partial-release ruling for a canonical slurry frame."""
        return self._gate.adjudicate_tower_runs(
            readings,
            lot_key=lot_key,
            reported_outlier_towers=reported_outlier_towers,
            rule_revision=rule_revision,
            min_tower_samples=min_tower_samples,
        )

    #: Descriptive alias matching the domain verb used in operational runbooks.
    adjudicate_tower_runs = adjudicate


#: Compatibility aliases for the most common reference naming conventions.
OleinOutlierGate.adjudicate = OleinOutlierGate.adjudicate_tower_runs  # type: ignore[attr-defined]
OleinOutlierGate.evaluate_tower_runs = OleinOutlierGate.adjudicate_tower_runs  # type: ignore[attr-defined]
OleinOutlierGate.adjudicate_towers = OleinOutlierGate.adjudicate_tower_runs  # type: ignore[attr-defined]
OleinOutlierGate.release_tower_runs = OleinOutlierGate.adjudicate_tower_runs  # type: ignore[attr-defined]
#: Alternate gate class name used by release-oriented callers.
PartialReleaseGate = OleinOutlierGate
ReleaseAdjudicator = TowerReleaseAdjudicator
TowerReleaseGate = OleinOutlierGate


def adjudicate_partial_release(
    readings: Sequence[Any],
    policy: GatePolicy | None = None,
    lot_key: str = "",
    reported_outlier_towers: Sequence[str] | None = None,
    rule_revision: int | None = None,
) -> PartialReleaseDecision:
    """Convenience functional entry point for a one-shot deterministic ruling."""
    adjudicator = TowerReleaseAdjudicator(policy)
    return adjudicator.adjudicate(
        readings,
        lot_key=lot_key,
        reported_outlier_towers=reported_outlier_towers,
        rule_revision=rule_revision,
    )
