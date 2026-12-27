# Starter Workspace (`db-interval-join-opt-22658`)

This workspace contains the baseline database kernel grouped half-open interval join engine (`engine.py`), sample workload (`sample.json`), deterministic seed (`SEED.txt`), and baseline correctness tests (`test_base.py`).

## Quick Check

```bash
python3 -m unittest -v test_base.py
python3 engine.py sample.json
```

All baseline correctness tests pass on `starter/engine.py`, but the baseline executes a quadratic $O(N \times M)$ nested-loop join that fails the performance and complexity targets on multi-group, skewed hot-group, umbrella-interval, and dense `SEMI`/`ANTI` workloads.

See `../task.md` for the complete specification and performance targets.
