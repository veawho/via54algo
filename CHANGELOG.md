# Changelog · 变更日志

All notable changes to **via54algo** are documented here.
The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
所有 **via54algo** 的重要变更都在这里记录。
格式基于 [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)，
本项目遵循 [Semantic Versioning](https://semver.org/lang/zh-CN/spec/v2.0.0.html)。

---

## [Unreleased] · 未发布

### Added / 新增
- **Initial GitHub-style archive** of the algorithm runtime + Hermes/OpenClaw one-click surfaces.
- Bilingual directory READMEs in `algorithm/`, `ops/`, `tests/`, `deploy/`, `deploy/systemd/`.
- One-click installers: `install.sh`, `Makefile`, `docker-compose.yml`, `Dockerfile.algo`.
- Top-level `docs/`: `ARCHITECTURE.md`, `ALGORITHM_ROUTER.md`, `HERMES_INTEGRATION.md`, `OPENCLAW_INTEGRATION.md`, `DEPLOYMENT.md`.
- systemd units under `deploy/systemd/`: `algorithm-bot.service`, `algorithm-watchdog.service`, `openclaw-gateway.service`.
- `.env.example` (one canonical env skeleton).
- `LICENSE` (MIT) and `.gitignore` (excludes runtime DBs / cache JSONL / model weights).

## [0.5.0] · 2026-08-04 · LLM Provider Registry 集成

### Added / 新增 (EN + CN)
- **`config/llm_providers.yaml`** — single source of truth for 20+ LLM providers
  (minimax-cn / sensenova / deepseek / openai / anthropic / openrouter / fireworks /
  novita / google / glm / kimi / moonshot-cn / ollama / ollama-cloud / arcee / ...).
  Schema docs inline; family / region / models / env vars all declared.
- **`via54algo llm` CLI** — unified LLM config entry point:
  - `list`     — list all registered providers (priority-sorted)
  - `chain`    — show the 3-slot deterministic fallback chain
  - `health`   — check each provider's env config (no network)
  - `use <p> [model]`  — switch default (writes yaml); `--force` to override
  - `test <p> [model]` — probe via full pi_pool RPC path
  - `add <p>`   — add API key to .env (interactive, no echo); `--key=` to pass directly
  - `registry`  — yaml validation + metadata
  - `docs`      — print doc paths
- **`algorithm/cli/`** — Python package (`python -m algorithm.cli <subcmd>`).
  Sub-commands: `llm`, `doctor`, `version`.
- **`ops/scripts/via54algo` (bash)** + **`ops/scripts/via54algo.ps1`** — cross-platform CLI wrappers.
  Both call `python -m algorithm.cli ...` internally.
- **`algorithm/workers/provider_adapter.py`** — refactored to load from yaml registry while
  keeping `DEFAULT_FALLBACK_CHAIN` (minimax-cn → sensenova → deepseek) hardcoded as a
  production safety contract. Exposes `list_providers()`, `get_default()`,
  `get_provider()`, `is_provider_configured()`, `describe_chain()`.
- **`.env.example`** — expanded to declare every provider's `*_API_KEY` and `*_BASE_URL`
  with comments mapping to `config/llm_providers.yaml` entries.
- **`docs/llm/llm-configuration.md`** (中文) + **`docs/llm/llm-configuration.en.md`** (English)
  — comprehensive bilingual guide covering design philosophy, deployed LLMs, add/switch/probe/health,
  fallback chain rationale, platform differences, troubleshooting.
- **Makefile** — `make llm-list / llm-chain / llm-health / llm-use / llm-test / llm-add / llm-registry / llm-doctor`.
- **`install.sh` / `install_macos.sh` / `install.ps1`** — all three platforms now install
  the `via54algo` CLI wrapper and run `llm registry` + `llm health` as part of post-install.
- **`Makefile` help** — new `LLM 配置` section listing all `llm-*` targets.
- **`README.md`** — new "LLM Configuration" / "LLM 配置入口" sections in both EN and CN.
- **`algorithm/cli/version.py`** — `__version__ = "0.5.0"`.

### Notes / 备注
- The 3-slot fallback chain `(minimax-cn, MiniMax-M3) → (sensenova, deepseek-v4-flash) → (deepseek, deepseek-v4-flash)`
  is **still hardcoded** in `algorithm/workers/pi_pool.py:DEFAULT_FALLBACK_CHAIN`.
  The yaml `fallback_chain` section is display-only.
- The `via54algo llm` CLI **never** self-restarts `algorithm-telegram-bot` —
  it prompts the user to restart manually, per the host-systemd safety contract.
- Provider metadata mirrors `~/.hermes/.env` schema (30+ providers), but only
  the 3 already-deployed providers (minimax-cn / sensenova / deepseek) have
  keys set in the current environment. The other 17+ are pre-wired and activate
  the moment their `*_API_KEY` is set in `.env`.

---

## [0.6.0] · 2026-08-04 · Configuration UI (A/B/C 三选一)

### Added / 新增 (EN + CN)
- **`algorithm/cli/_config_schema.py`** — shared schema for all 3 UIs.
  Single source of truth: sections (`llm` / `telegram` / `service`), fields
  (label / help / kind / choices / target), loaders (`.env` /
  `config/llm_providers.yaml` / `~/.pi/agent/settings.json`), savers
  (auto-routes to the right file; never touches `fallback_chain`).
- **`via54algo configure`** — **[A] CLI wizard** (借鉴 openclaw `configure`).
  Section-based, prompt per field, enter-to-keep-current, masked secret input
  with `show` / `skip` shortcuts. `via54algo configure --show` for read-only
  dump; `via54algo configure llm,telegram` for subset.
- **`via54algo config-tui`** — **[B] Full-screen TUI form** (借鉴 hermes
  schema-driven AutoField). Built on `prompt_toolkit` (no rich/textual
  dependency). Sidebar lists sections; main pane lists fields grouped by
  `group`; `↑↓/←→` navigate, `Enter` edit (input/choice/secret/bool dialogs),
  `Ctrl-S` save, `Ctrl-Q` quit (with unsaved-changes confirm).
- **`via54algo webui`** — **[C] Lightweight Web UI** (借鉴 openclaw Control UI).
  FastAPI + uvicorn (already in optional deps). Single-page vanilla JS, no CDN,
  no build chain. Default `127.0.0.1:8765`; `--host 0.0.0.0` to expose on LAN.
  REST API:
  - `GET /api/sections` — full schema
  - `GET /api/current` — current values (secrets masked)
  - `POST /api/apply {section,key,value}` — persist one field
  - `GET /api/health` — liveness
- **Makefile** — `make cfg-show / cfg-wizard / cfg-tui / webui` with
  `SEC=llm,telegram` / `PORT=8765` / `HOST=127.0.0.1` knobs.
- **`algorithm/cli/__main__.py`** — three new top-level subcommands:
  `configure`, `config-tui`, `webui`. Help text updated.
- **`README.md`** — new "Configuration UI / 配置界面" section in both EN and CN
  with comparison table and 3 quick-start blocks.

### Safety / 安全约束 (保持)
- 所有三个 UI 都继承 v0.5.0 的铁律：**永不**自行重启 `algorithm-telegram-bot`。
- 所有三个 UI 都**不**改写 `config/llm_providers.yaml.fallback_chain`
  (display-only in yaml; actual chain hardcoded in `pi_pool.py`)。
- Web UI 默认绑定 `127.0.0.1` (不暴露外网); 用户主动 `--host 0.0.0.0` 才放开。
- TUI / Web UI 都先缓存 edits in-memory, `Ctrl-S` / `💾 保存` 才落盘; 退出未保存
  会弹确认对话框。

---

## Legend / 图例
- **EN** section — English-only changes / 仅英文的变更
- **CN** section — Chinese-only changes / 仅中文的变更
- Both languages appear when relevant / 两种语言都出现以确保可读性
