> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# palm_stearin_batch

Batch-invariant micro-batch gradient accumulation, exact rational crystallizer shard reduction, and revision-fenced SQLite WAL persistence for multi-tower palm kernel oil fractionation stearin yield prediction. Built strictly with the Python 3.11 standard library and zero third-party runtime dependencies.

## Local Python Quickstart & Verification

Run the full unit test suite directly with Python 3.11+ (completes in under one second):

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

If `pytest` is installed in your local environment, you can also run:

```bash
PYTHONPATH=src pytest -q
```

Execute the built-in CLI workflows locally:

```bash
PYTHONPATH=src python3 -m palm_stearin_batch demo
PYTHONPATH=src python3 -m palm_stearin_batch bench --items 400 --batches 10
PYTHONPATH=src python3 -m palm_stearin_batch fault-replay
PYTHONPATH=src python3 -m palm_stearin_batch adjudicate --input batch.json
PYTHONPATH=src python3 -m palm_stearin_batch serve --host 127.0.0.1 --port 8000
```

## Architecture & Domain Modules

The engine isolates seven domain subpackages under `src/palm_stearin_batch/` in a strict acyclic graph:

- `crystallizer_intake`: Multi-tower slurry ingestion, causal timestamp cutoff, drain/flush padding mask removal, non-finite sentinel filtering, canonical `(tower_code, batch_slot, reading_id)` sorting, and hash-based shard partitioning.
- `stearin_moment_norm`: Median-anchored offset-invariant standardization for `iodine_value`, `jacket_delta_c`, `agitation_rpm`, and `slurry_viscosity_cp`, with zero-spread and empty-stratum safe defaults.
- `tower_shard_merge`: Exact `fractions.Fraction` rational accumulator producing fixed 12-decimal summaries independent of item arrival order, micro-batch framing, or shard split, plus lossless late-lot retraction subtraction.
- `fraction_grad_sched`: Momentum-damped micro-batch gradient accumulation with coordinate and norm clipping, step-decay learning rate schedule, revision fencing, and staged-buffer flush on rollback.
- `olein_outlier_gate`: Cross-batch crystal-size drift detector, peak-shifted exponential confidence weighting safe against overflow and underflow, contaminated-slurry shard quarantine, revision-locked thresholds, and deterministic tower-run (`tower_code` + `batch_slot`) partial-release adjudication with per-tower status (`released` / `conditional_release` / `quarantined`), evidence basis, official-yield readout, and reproducible decision digest.
- `palm_version_store`: Thread-safe SQLite WAL persistence (`tower_epochs`, `crystallizer_receipts`, `retracted_lots`) with `BEGIN IMMEDIATE` optimistic revision locks, idempotent lot deduplication, late retraction, and atomic rollback.
- `stearin_parity_audit`: Six-mode execution parity verifier (`single`, `micro`, `full`, `shuffled`, `sharded`, `padded`), rollback and retraction fault-replay suite, and `tracemalloc` bounded-memory benchmarker.

Detailed architecture and data contracts are documented in `docs/DESIGN.md` and `docs/SPEC.md`.

## Operational Partial-Release Ruling

At `POST /api/v1/slurry/commit` the pipeline adjudicates every tower-run before fitting normalization or updating official weights. A tower is quarantined (and its readings excluded from normalization anchors, the exact yield register, and the gradient update) when it is explicitly reported as an outlier (`reported_outlier_towers` or per-reading `reported_outlier`), violates crystal bounds, or exceeds the revision-locked crystal drift limit. Healthy tower-runs with fewer than `min_tower_samples` readings are ruled `conditional_release`: production may start immediately with a recorded low-confidence basis instead of waiting for a whole-batch re-inspection. The commit response carries `release_decision` (plus `partial_release` / `tower_release` aliases) with the full verdict list, human-readable `rationale`, `official_yield_pct`, and a SHA-256 `decision_digest`.

Rolling back to a revision and re-reporting the same lot re-runs the same deterministic ruling under the fenced policy state; repeated rollback/resubmit cycles produce byte-identical digests and weights. The socket-free dry-run endpoint `POST /api/v1/release/adjudicate` and the CLI `python3 -m palm_stearin_batch adjudicate --input batch.json` return the ruling without committing.

## HTTP API & Configuration

Runtime defaults live in `config/defaults.json` and can be overridden via `--config` or `--db`. The built-in `ThreadingHTTPServer` exposes prefix-dispatched JSON endpoints:

- `GET /healthz` — liveness check and active rule revision
- `GET /routes` — registered endpoint catalog
- `POST /api/v1/slurry/commit` — ingest, gate, train, and atomically commit a slurry lot (response includes the tower-run `release_decision` and `official_yield`)
- `GET /api/v1/store/snapshot` — inspect SQLite WAL ledger, rational tower summary, weights, and gate policy
- `POST /api/v1/store/rollback` — roll back to an earlier rule revision and fence downstream modules
- `POST /api/v1/audit/parity` — execute six-mode numerical parity verification
- `POST /api/v1/release/adjudicate` — dry-run deterministic tower-run partial-release ruling without committing

## Phase-2 Roadmap

- Distributed multi-worker shard reduction over serialized exact rational `ShardContribution` messages
- Non-linear cooling-curve feature basis expansions upstream of `fraction_grad_sched`
- Automated LIMS post-press assay webhook integration for late lot retractions

## Container Deployment (Optional)

To run the HTTP API inside a minimal Python 3.11 container mapping host port `18571` to container port `8000`:

```bash
docker compose up -d --build
curl -s http://127.0.0.1:18571/healthz
docker compose down
```
