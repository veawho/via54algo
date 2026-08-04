# `tests/` — Test Suite

| EN | CN |
|---|---|
| All unit, integration, and acceptance tests live here. Tests are organised by phase rather than by module; this preserves historical numbering (P0a .. P25). | 所有单元、集成、验收测试都在这里。测试按 phase 编号而非按模块组织，保留历史编号 P0a .. P25。 |

---

## Run / 运行

```bash
# most-recent canonical self-test
make test

# everything (slow; CI only)
pytest tests/ -v --tb=short

# just the algorithm router (no LLM, no redis)
pytest tests/test_phase1_abstractions.py -v

# hermes fallback path
pytest tests/test_p2_semantic_bridge.py tests/test_fallback_chain.py -v
```

---

## Conventions / 约定

| EN | CN |
|---|---|
| Files are named `test_*.py` so `pytest -p no:cacheprovider` picks them up automatically. | 文件命名 `test_*.py`，`pytest` 自动发现。 |
| Phase numbers in filenames refer to the rollout phase they were introduced in (historical artefact). | 文件名里的 phase 数字 = 落地阶段（历史归档）。 |
| Anything that crosses a process boundary (db, redis, network) is in `test_phase*_acceptance.py`. | 跨进程边界的（db / redis / 网络）放在 `test_phase*_acceptance.py`。 |
| Pure unit tests (no IO) live in `test_phase1_abstractions.py`, `test_phase2_t6_time_decay.py`, etc. | 纯单测（无 IO）在 `test_phase1_abstractions.py`、`test_phase2_t6_*.py` 等。 |

---

## Quick smoke / 快速烟测

```bash
pytest tests/test_p0a_trace_writer.py \
       tests/test_phase1_abstractions.py \
       tests/test_p10_consolidation.py -v
```
