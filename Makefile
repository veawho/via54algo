# ─────────────────────────────────────────────────────────────────────────────
# via54algo — Makefile (cross-platform one-click surface)
#
# Detects host OS and delegates to the right installer / service manager.
# Targets work on Linux / macOS / Windows (Git Bash / WSL).
#
# Targets:
#   install     — full install (venv + .env + service manager)
#   dev         — local install (no service install)
#   up          — start the bot service
#   down        — stop the bot service
#   restart     — restart the bot service
#   status      — service status + recent logs
#   logs        — tail service logs
#   test        — run master_acceptance self-test
#   test-quick  — fast subset of self-test
#   watchdog    — enable bot sidecar watchdog
#   openclaw    — (optional) launch openclaw gateway
#   clean       — remove caches & generated state
#   distclean   — also remove venv
#   platform    — print detected OS + paths (debug)
# ─────────────────────────────────────────────────────────────────────────────

REPO        := $(shell pwd)

# ── OS 检测 ───────────────────────────────────────────────────────────────
ifeq ($(OS),Windows_NT)
    HOST_OS := windows
    SHELL   := pwsh.exe
    PY      := $(shell py -3.11 -c "import sys; print(sys.executable)" 2>nul || py -3 -c "import sys; print(sys.executable)" 2>nul || python -c "import sys; print(sys.executable)")
    VENV    ?= $(LOCALAPPDATA)/via54algo/venv
    SERVICE ?= via54algo
    INSTALL_SCRIPT := install.ps1
else
    UNAME_S := $(shell uname -s)
    ifeq ($(UNAME_S),Darwin)
        HOST_OS := macos
        SHELL   := bash
        PY      ?= $(HOME)/.via54algo/venv/bin/python
        VENV    ?= $(HOME)/.via54algo/venv
        SERVICE ?= com.via54algo.algo
        INSTALL_SCRIPT := install_macos.sh
    else
        HOST_OS := linux
        SHELL   := bash
        PY      ?= /usr/local/lib/hermes-agent/venv/bin/python
        VENV    ?= /usr/local/lib/hermes-agent/venv
        SERVICE ?= algorithm-telegram-bot
        INSTALL_SCRIPT := install.sh
    endif
endif

.PHONY: help install dev up down restart status logs test test-quick watchdog openclaw clean distclean platform llm-list llm-chain llm-use llm-test llm-health llm-add llm-registry llm-doctor cfg-show cfg-wizard cfg-tui webui dual-platform-list dual-platform-health dual-platform-fetch dual-platform-integrate dual-platform-test

help:
	@echo "via54algo — make targets (detected OS: $(HOST_OS))"
	@echo "  make install      one-shot install (venv + .env + service manager)"
	@echo "  make dev          local install (no service install)"
	@echo "  make up|down|restart  start/stop/restart the $(SERVICE) service"
	@echo "  make status       service status + recent logs"
	@echo "  make logs         tail service logs"
	@echo "  make test         run master_acceptance self-test"
	@echo "  make test-quick   fast subset of self-test"
	@echo "  make watchdog     enable bot sidecar watchdog"
	@echo "  make openclaw     launch openclaw gateway (optional)"
	@echo "  make clean        remove caches & generated state"
	@echo "  make distclean    also remove venv"
	@echo "  make platform     print detected OS + paths"
	@echo ""
	@echo "LLM 配置 (via54algo llm <subcmd>):"
	@echo "  make llm-list         list registered providers"
	@echo "  make llm-chain        show deterministic fallback chain"
	@echo "  make llm-health       check each provider's env (no network)"
	@echo "  make llm-registry     registry metadata + yaml validation"
	@echo "  make llm-use P=sensenova M=deepseek-v4-flash"
	@echo "  make llm-test P=sensenova"
	@echo "  make llm-add P=openai KEY=sk-xxx"
	@echo "  make llm-doctor       system health probe (llm + redis + pi + telegram)"
	@echo ""
	@echo "配置界面 (三选一, 共享同一份 schema):"
	@echo "  make cfg-show SEC=llm,telegram   只读显示当前配置"
	@echo "  make cfg-wizard SEC=llm          [A] 引导式 CLI 向导 (类似 openclaw configure)"
	@echo "  make cfg-tui                     [B] 全屏 TUI 表单 (类似 hermes schema-driven)"
	@echo "  make webui [PORT=8765] [HOST=127.0.0.1]  [C] Web UI (默认 127.0.0.1:8765)"
	@echo ""
	@echo "双平台 AI 工具链 (MiniMax + Zhipu BigModel):"
	@echo "  make dual-platform-list          列出 18 篇抓取文档"
	@echo "  make dual-platform-health        hermes skill + 本地缓存 + 适配器健康"
	@echo "  make dual-platform-fetch [URL=…] 单 URL 增量抓取 (无 URL=全量重集成)"
	@echo "  make dual-platform-integrate     从 raw_txt/ 重生成 INTEGRATED_REFERENCE.md"
	@echo "  make dual-platform-test          pytest 烟测"

# ── OS-specific install / service control ────────────────────────────────

ifeq ($(HOST_OS),linux)
install:
	bash ./install.sh

dev:
	bash ./install.sh --local

up:
	sudo systemctl start $(SERVICE).service

down:
	sudo systemctl stop $(SERVICE).service

restart:
	sudo systemctl restart $(SERVICE).service

status:
	sudo systemctl --no-pager --full status $(SERVICE).service || true
	sudo journalctl -u $(SERVICE).service -n 30 --no-pager || true

logs:
	sudo journalctl -u $(SERVICE).service -f

watchdog:
	sudo install -m755 ./ops/watchdog/bot_watchdog.sh /usr/local/bin/
	sudo install -m644 ./deploy/systemd/algorithm-watchdog.service /etc/systemd/system/ 2>/dev/null || true
	sudo systemctl daemon-reload
	sudo systemctl enable --now algorithm-watchdog.service || true

openclaw:
	@if [ -x ./deploy/systemd/openclaw-gateway.sh ]; then \
	  sudo install -m755 ./deploy/systemd/openclaw-gateway.sh /usr/local/bin/; \
	  bash /usr/local/bin/openclaw-gateway.sh start; \
	else \
	  echo "openclaw launcher missing — install OpenClaw separately"; \
	fi
endif

ifeq ($(HOST_OS),macos)
install:
	bash ./install_macos.sh

dev:
	bash ./install_macos.sh --local

up:
	launchctl kickstart -k gui/$$(id -u)/$(SERVICE)

down:
	launchctl kill SIGTERM gui/$$(id -u)/$(SERVICE)

restart:
	launchctl kickstart -k gui/$$(id -u)/$(SERVICE)

status:
	@launchctl list | grep via54algo || echo "service not loaded"

logs:
	tail -f $(HOME)/Library/Logs/via54algo/algo.log

watchdog:
	@sed -e "s|__REPO_PATH__|$(REPO)|g" \
	     -e "s|__VENV_PATH__|$(VENV)|g" \
	     -e "s|__HOME__|$(HOME)|g" \
	     ./deploy/launchd/com.via54algo.watchdog.plist \
	     > $(HOME)/Library/LaunchAgents/com.via54algo.watchdog.plist
	launchctl load -w $(HOME)/Library/LaunchAgents/com.via54algo.watchdog.plist

openclaw:
	@if [ -x /usr/local/bin/openclaw-gateway.sh ]; then \
	  bash /usr/local/bin/openclaw-gateway.sh start; \
	else \
	  echo "openclaw launcher missing — install OpenClaw separately"; \
	fi
endif

ifeq ($(HOST_OS),windows)
install:
	pwsh -ExecutionPolicy Bypass -File ./install.ps1

dev:
	pwsh -ExecutionPolicy Bypass -File ./install.ps1 -Local

up:
	pwsh -Command "Start-Service $(SERVICE)"

down:
	pwsh -Command "Stop-Service $(SERVICE)"

restart:
	pwsh -Command "Restart-Service $(SERVICE)"

status:
	pwsh -Command "Get-Service $(SERVICE) | Format-Table Name,Status,StartType"

logs:
	pwsh -Command "Get-Content '$(LOCALAPPDATA)\via54algo\logs\algo.log' -Tail 50 -Wait"

watchdog:
	@echo "Watchdog currently runs inline on Windows; see deploy/windows/README.md"

openclaw:
	@echo "OpenClaw on Windows: use Docker Desktop. See deploy/windows/README.md"
endif

# ── OS-agnostic ────────────────────────────────────────────────────────────

test:
	@if [ ! -x "$(PY)" ] && [ ! -f "$(PY)" ]; then \
	  echo "venv missing; run: make install"; exit 1; \
	fi
	$(PY) ./ops/acceptance/master_acceptance.py

test-quick:
	@if [ ! -x "$(PY)" ] && [ ! -f "$(PY)" ]; then \
	  echo "venv missing; run: make install"; exit 1; \
	fi
	$(PY) ./ops/acceptance/master_acceptance.py --quick

clean:
ifeq ($(HOST_OS),windows)
	-pwsh -Command "Get-ChildItem -Path . -Recurse -Directory -Filter __pycache__ | Remove-Item -Recurse -Force"
	-pwsh -Command "Get-ChildItem -Path . -Recurse -Filter *.pyc | Remove-Item -Force"
	-rm -rf .cache/ .pytest_cache/ .mypy_cache/ 2>/dev/null || true
else
	find . -type d -name '__pycache__' -exec rm -rf {} + 2>/dev/null || true
	find . -type f -name '*.pyc' -delete 2>/dev/null || true
	rm -rf .cache/ .pytest_cache/ .mypy_cache/ 2>/dev/null || true
endif

distclean: clean
	@echo "To remove venv:"
ifeq ($(HOST_OS),windows)
	@echo "  Remove-Item -Recurse -Force '$(VENV)'"
else ifeq ($(HOST_OS),macos)
	@echo "  rm -rf $(VENV)"
else
	@echo "  sudo rm -rf $(VENV)"
endif

platform:
	@echo "HOST_OS = $(HOST_OS)"
	@echo "PY      = $(PY)"
	@echo "VENV    = $(VENV)"
	@echo "SERVICE = $(SERVICE)"
	@echo "INSTALL = $(INSTALL_SCRIPT)"
	@echo "REPO    = $(REPO)"

# ── LLM admin (跨平台入口) ────────────────────────────────────────────

llm-list:
	@if [ ! -x "$(PY)" ] && [ ! -f "$(PY)" ]; then echo "venv missing; run: make install"; exit 1; fi
	$(PY) -m algorithm.cli llm list

llm-chain:
	@if [ ! -x "$(PY)" ] && [ ! -f "$(PY)" ]; then echo "venv missing; run: make install"; exit 1; fi
	$(PY) -m algorithm.cli llm chain

llm-health:
	@if [ ! -x "$(PY)" ] && [ ! -f "$(PY)" ]; then echo "venv missing; run: make install"; exit 1; fi
	$(PY) -m algorithm.cli llm health

llm-registry:
	@if [ ! -x "$(PY)" ] && [ ! -f "$(PY)" ]; then echo "venv missing; run: make install"; exit 1; fi
	$(PY) -m algorithm.cli llm registry

llm-use:
	@if [ -z "$(P)" ]; then echo "Usage: make llm-use P=<provider> [M=<model>] [-- FORCE=1]"; exit 1; fi
	@EXTRA=""; if [ "$(FORCE)" = "1" ]; then EXTRA="--force"; fi; \
	if [ -n "$(M)" ]; then \
		$(PY) -m algorithm.cli llm use "$(P)" "$(M)" $$EXTRA; \
	else \
		$(PY) -m algorithm.cli llm use "$(P)" $$EXTRA; \
	fi

llm-test:
	@if [ -z "$(P)" ]; then echo "Usage: make llm-test P=<provider> [M=<model>]"; exit 1; fi
	@if [ -n "$(M)" ]; then \
		$(PY) -m algorithm.cli llm test "$(P)" "$(M)"; \
	else \
		$(PY) -m algorithm.cli llm test "$(P)"; \
	fi

llm-add:
	@if [ -z "$(P)" ]; then echo "Usage: make llm-add P=<provider> [KEY=<key>] [-- FORCE=1]"; exit 1; fi
	@EXTRA=""; if [ "$(FORCE)" = "1" ]; then EXTRA="--force"; fi; \
	if [ -n "$(KEY)" ]; then \
		$(PY) -m algorithm.cli llm add "$(P)" --key="$(KEY)" $$EXTRA; \
	else \
		$(PY) -m algorithm.cli llm add "$(P)" $$EXTRA; \
	fi

llm-doctor:
	@if [ ! -x "$(PY)" ] && [ ! -f "$(PY)" ]; then echo "venv missing; run: make install"; exit 1; fi
	$(PY) -m algorithm.cli doctor

# ── 配置 UI (三选一) ──────────────────────────────────────────────

cfg-show:
	@if [ ! -x "$(PY)" ] && [ ! -f "$(PY)" ]; then echo "venv missing; run: make install"; exit 1; fi
	@if [ -n "$(SEC)" ]; then $(PY) -m algorithm.cli configure --show $(SEC); else $(PY) -m algorithm.cli configure --show; fi

cfg-wizard:
	@if [ ! -x "$(PY)" ] && [ ! -f "$(PY)" ]; then echo "venv missing; run: make install"; exit 1; fi
	@if [ -n "$(SEC)" ]; then $(PY) -m algorithm.cli configure $(SEC); else $(PY) -m algorithm.cli configure; fi

cfg-tui:
	@if [ ! -x "$(PY)" ] && [ ! -f "$(PY)" ]; then echo "venv missing; run: make install"; exit 1; fi
	@if [ -n "$(SEC)" ]; then $(PY) -m algorithm.cli config-tui --section $(SEC); else $(PY) -m algorithm.cli config-tui; fi

webui:
	@if [ ! -x "$(PY)" ] && [ ! -f "$(PY)" ]; then echo "venv missing; run: make install"; exit 1; fi
	@HP_ARGS=""; if [ -n "$(PORT)" ]; then HP_ARGS="$$HP_ARGS --port $(PORT)"; fi; if [ -n "$(HOST)" ]; then HP_ARGS="$$HP_ARGS --host $(HOST)"; fi; \
	$(PY) -m algorithm.cli webui $$HP_ARGS

# ── 双平台 AI 工具链 (MiniMax + Zhipu BigModel, 2026-08-11 集成) ────────

dual-platform-list:
	@if [ ! -x "$(PY)" ] && [ ! -f "$(PY)" ]; then echo "venv missing; run: make install"; exit 1; fi
	$(PY) -m algorithm.cli dual-platform list

dual-platform-health:
	@if [ ! -x "$(PY)" ] && [ ! -f "$(PY)" ]; then echo "venv missing; run: make install"; exit 1; fi
	$(PY) -m algorithm.cli dual-platform health

dual-platform-fetch:
	@if [ ! -x "$(PY)" ] && [ ! -f "$(PY)" ]; then echo "venv missing; run: make install"; exit 1; fi
	@if [ -n "$(URL)" ]; then $(PY) -m algorithm.cli dual-platform fetch $(URL); else $(PY) -m algorithm.cli dual-platform integrate; fi

dual-platform-integrate:
	@if [ ! -x "$(PY)" ] && [ ! -f "$(PY)" ]; then echo "venv missing; run: make install"; exit 1; fi
	$(PY) -m algorithm.cli dual-platform integrate

dual-platform-test:
	@if [ ! -x "$(PY)" ] && [ ! -f "$(PY)" ]; then echo "venv missing; run: make install"; exit 1; fi
	@if [ -f .venv-test/bin/python ]; then VENV=.venv-test/bin/python; else VENV=python3; fi; \
	echo "# using $$VENV"; \
	$$VENV tests/dual_platform/run_smoke.py
