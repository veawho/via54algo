# Contributing · 贡献指南

> Bilingual. / 中英对照。

---

## EN — How to Contribute

1. Fork & branch from `main`.
2. Use **conventional commits** (`feat:`, `fix:`, `docs:`, `test:`, `chore:`).
3. Keep the **4-layer routing invariants** in `algorithm/README.md` intact. If you must break one, raise an issue first.
4. Add a test under `tests/` (use the next free `test_phase*_<topic>.py` slot) for any new pipeline.
5. Update the matching bilingual `README.md` in any directory you touch.
6. Run `make test-quick` before pushing.

### Code style

- `black` line-length 100, `isort` known_third_party for telegram, lancedb, openai, etc.
- One **purposes** per file: routers don't import channels; workers don't import routers, etc.
- All new Python modules are encouraged to ship with bilingual inline comments where helpful.

---

## CN — 如何贡献

1. 从 `main` fork & 开新分支。
2. 用 **conventional commits**（`feat:`、`fix:`、`docs:`、`test:`、`chore:`）。
3. 保留 `algorithm/README.md` 里的 **4 层路由不变量**。如必须破坏其中一条，先开 issue 讨论。
4. 给每条新 pipeline 加测试（在 `tests/` 下用下一个空闲的 `test_phase*_<topic>.py` 槽位）。
5. 改哪个目录就更新对应的中英对照 `README.md`。
6. 推之前跑一遍 `make test-quick`。

### 代码风格

- `black` 行长 100，`isort` 已知第三方包：telegram、lancedb、openai 等。
- 一个文件**只做一件事**：routers 不 import channels；workers 不 import routers 等。
- 鼓励所有新 Python 模块携带中英对照内联注释。
