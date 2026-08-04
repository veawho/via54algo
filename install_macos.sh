#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────
# install_macos.sh — via54 algo one-shot installer for macOS
#
# Differences from install.sh (Linux):
#   - No sudo (Homebrew lives in /usr/local or /opt/homebrew, user-owned)
#   - No systemd — uses launchd (~/Library/LaunchAgents)
#   - Redis: brew services start redis
#   - Python: prefers python3.11 from Homebrew (Apple-shipped 3.9 lacks deps)
#   - Logs: ~/Library/Logs/via54algo
#   - Data: ~/Library/Application Support/via54algo
#
# 用法:  ./install_macos.sh [--with-openclaw] [--with-hermes] [--local]
# ─────────────────────────────────────────────────────────────────────────
set -euo pipefail

WITH_OPENCLAW=0
WITH_HERMES=0
LOCAL_ONLY=0

for arg in "$@"; do
  case "$arg" in
    --with-openclaw)  WITH_OPENCLAW=1 ;;
    --with-hermes)    WITH_HERMES=1   ;;
    --local)          LOCAL_ONLY=1    ;;
    -h|--help)
      cat <<EOF
via54 algo installer (macOS)

  --with-openclaw   also install openclaw-gateway launcher
  --with-hermes     also install hermes-fallback wrapper
  --local           skip launchd install (just venv + .env + self-test)
  -h / --help       show this help

EOF
      exit 0 ;;
    *) echo "Unknown flag: $arg" >&2; exit 1 ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# ── 0. 前置检查 ───────────────────────────────────────────────────────
echo "▶ via54 algo installer (macOS)"
echo "  repo:   $SCRIPT_DIR"
echo

if ! command -v brew >/dev/null 2>&1; then
  echo "❌ Homebrew not found. Install from https://brew.sh first." >&2
  exit 1
fi

# Apple-shipped Python is 3.9 — too old (lancedb needs 3.10+).
# Prefer Homebrew's python@3.11 if available.
PYTHON_BIN="$(command -v python3.11 || command -v python3 || echo python3)"
PYTHON_VERSION="$($PYTHON_BIN -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
echo "  python: $PYTHON_BIN ($PYTHON_VERSION)"
if [ "$(echo "$PYTHON_VERSION" | cut -d. -f1)" -lt 3 ] || \
   [ "$(echo "$PYTHON_VERSION" | cut -d. -f2)" -lt 10 ]; then
  echo "❌ Python 3.10+ required (have $PYTHON_VERSION). Install via:" >&2
  echo "    brew install python@3.11" >&2
  exit 1
fi

# ── 1. Redis (Homebrew services) ─────────────────────────────────────
if ! command -v redis-cli >/dev/null 2>&1; then
  echo "[1/6] Installing Redis via Homebrew"
  brew install redis
fi
if [ "$LOCAL_ONLY" -eq 0 ]; then
  echo "[1/6] Starting redis (brew services)"
  brew services start redis || true
fi

# ── 2. venv ───────────────────────────────────────────────────────────
USER_VENV="$HOME/.via54algo/venv"
if [ ! -d "$USER_VENV" ]; then
  echo "[2/6] Creating Python venv at $USER_VENV"
  mkdir -p "$(dirname "$USER_VENV")"
  "$PYTHON_BIN" -m venv "$USER_VENV"
else
  echo "[2/6] venv already present: $USER_VENV"
fi

# ── 3. .env ────────────────────────────────────────────────────────────
ENV_FILE="$SCRIPT_DIR/.env"
if [ ! -f "$ENV_FILE" ]; then
  echo "[3/6] Creating .env from .env.example"
  cp "$SCRIPT_DIR/.env.example" "$ENV_FILE"
  chmod 600 "$ENV_FILE"
  echo "      ⚠ Please edit $ENV_FILE and fill TELEGRAM_BOT_TOKEN etc."
else
  echo "[3/6] .env already present"
fi

# ── 4. pip install ────────────────────────────────────────────────────
echo "[4/7] pip install (idempotent)"
"$USER_VENV/bin/pip" install --quiet --upgrade pip wheel || true
"$USER_VENV/bin/pip" install --quiet \
    'python-telegram-bot>=20,<22'  \
    'discord.py>=2,<3'             \
    'redis>=5,<6'                  \
    'aiohttp>=3.9'                 \
    'lancedb>=0.4'                 \
    'pyyaml>=6'                    \
    'prometheus-client>=0.20'      \
    'fastapi>=0.110'               \
    'uvicorn>=0.27'                 \
    'flagembedding>=1.4'           \
    'httpx>=0.27'                   \
    'python-dotenv>=1'             \
    'pydantic>=2'
echo "      done."

# ── 5. launchd plist ──────────────────────────────────────────────────
if [ "$LOCAL_ONLY" -eq 0 ]; then
  echo "[5/7] Installing launchd agent (~/Library/LaunchAgents)"
  PLIST_SRC="$SCRIPT_DIR/deploy/launchd/com.via54algo.algo.plist"
  PLIST_DST="$HOME/Library/LaunchAgents/com.via54algo.algo.plist"
  # 把 plist 里的 __REPO_PATH__ / __VENV__ 占位符替换成实际路径
  sed -e "s|__REPO_PATH__|$SCRIPT_DIR|g" \
      -e "s|__VENV_PATH__|$USER_VENV|g" \
      -e "s|__HOME__|$HOME|g" \
      "$PLIST_SRC" > "$PLIST_DST"
  launchctl unload "$PLIST_DST" 2>/dev/null || true
  launchctl load -w "$PLIST_DST"
  sleep 2
  launchctl list | grep via54algo || true
else
  echo "[5/7] skipped (--local)"
fi

# ── 6. via54algo CLI + LLM registry ──────────────────────────────────
echo "[6/7] Installing via54algo CLI to ~/bin (no sudo)"
mkdir -p "$HOME/bin"
install -m755 "$SCRIPT_DIR/ops/scripts/via54algo" "$HOME/bin/via54algo"
# 提示用户加 PATH
if ! echo "$PATH" | grep -q "$HOME/bin"; then
  echo "      ⚠ $HOME/bin 不在 PATH, 请加到 ~/.zshrc: export PATH=\"\$HOME/bin:\$PATH\""
fi

# ── 7. self-test + LLM registry probe ─────────────────────────────────
echo "[7/7] Running master_acceptance self-test + LLM probe"
if [ -x "$USER_VENV/bin/python" ]; then
  "$USER_VENV/bin/python" -m algorithm.cli llm registry 2>&1 | sed 's/^/      /' || true
  echo
  "$USER_VENV/bin/python" -m algorithm.cli llm health 2>&1 | head -25 | sed 's/^/      /' || true
  echo
  "$USER_VENV/bin/python" "$SCRIPT_DIR/ops/acceptance/master_acceptance.py" --quick 2>&1 | tail -20 || \
    echo "      ⚠ self-test failed; check logs"
else
  echo "      (python not available, skipped)"
fi

echo
echo "✅ Install complete (macOS)."
echo
echo "Next steps:"
echo "  • Edit $ENV_FILE (TELEGRAM_BOT_TOKEN etc.)"
echo "  • 配置 LLM: via54algo llm list            # 查看已注册的 provider"
echo "  • 添加 key: via54algo llm add openai --key=sk-xxx"
echo "  • 切换 default: via54algo llm use openai gpt-5"
echo "  • 探活: via54algo llm test sensenova"
echo "  • launchctl kickstart -k gui/\$(id -u)/com.via54algo.algo"
echo "  • tail -f ~/Library/Logs/via54algo/algo.log"
echo "  • 详细文档: docs/llm/llm-configuration.md (中英)"
echo
