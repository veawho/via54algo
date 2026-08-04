#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────
# install.sh — via54 algo one-shot installer
#
# 用法:  ./install.sh [--with-openclaw] [--with-hermes]
#
# 行为:
#   1. 创建 Python venv (hermes-agent/venv)
#   2. 写入 .env  (从 .env.example 复制, 提示缺失变量)
#   3. 安装 systemd unit (algorithm-telegram-bot.service)
#   4. 启用 watchdog (bot_watchdog.sh)
#   5. (可选) 启动 openclaw-gateway
#   6. (可选) 部署 hermes-fallback wrapper
#   7. 跑一遍 master_acceptance 自检
#
# 注意:
#   - 需要 sudo (systemctl, /usr/local/lib 写入)
#   - 不需要 sudo 也可只跑: ./install.sh --local (仅 venv + .env + self-test)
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
via54 algo installer

  --with-openclaw   also install openclaw-gateway launcher
  --with-hermes     also install hermes-fallback wrapper
  --local           skip systemctl install (just venv + .env + self-test)
  -h / --help       show this help

EOF
      exit 0 ;;
    *) echo "Unknown flag: $arg" >&2; exit 1 ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HERMES_VENV="/usr/local/lib/hermes-agent/venv"

echo "▶ via54 algo installer"
echo "  repo:   $SCRIPT_DIR"
echo "  local:  $LOCAL_ONLY"
echo "  openclaw: $WITH_OPENCLAW"
echo "  hermes:   $WITH_HERMES"
echo

# ── 1. venv ────────────────────────────────────────────────────────────
if [ ! -d "$HERMES_VENV" ]; then
  echo "[1/6] Creating Python venv at $HERMES_VENV (requires sudo)"
  sudo mkdir -p "$(dirname "$HERMES_VENV")"
  sudo python3 -m venv "$HERMES_VENV"
  sudo chown -R "${USER:-root}" "$HERMES_VENV"
else
  echo "[1/6] venv already present: $HERMES_VENV"
fi

# ── 2. .env ────────────────────────────────────────────────────────────
ENV_FILE="$SCRIPT_DIR/.env"
if [ ! -f "$ENV_FILE" ]; then
  echo "[2/6] Creating .env from .env.example"
  cp "$SCRIPT_DIR/.env.example" "$ENV_FILE"
  chmod 600 "$ENV_FILE"
  echo "      ⚠ Please edit $ENV_FILE and fill TELEGRAM_BOT_TOKEN etc."
else
  echo "[2/6] .env already present"
fi

# ── 3. pip install ────────────────────────────────────────────────────
echo "[3/7] pip install (idempotent; respects existing)"
"$HERMES_VENV/bin/pip" install --quiet --upgrade pip wheel || true
"$HERMES_VENV/bin/pip" install --quiet \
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

# ── 4. syspath symlink ────────────────────────────────────────────────
# 算法源码在 $SCRIPT_DIR/algorithm; dispatcher.py 通过 sys.path 找得到
ln -snf "$SCRIPT_DIR/algorithm" "$SCRIPT_DIR/algorithm_link" 2>/dev/null || true

# ── 5. systemd unit ───────────────────────────────────────────────────
SYSTEMD_DST=/etc/systemd/system/algorithm-telegram-bot.service
if [ "$LOCAL_ONLY" -eq 0 ]; then
  echo "[4/6] Installing systemd unit (sudo)"
  sudo cp "$SCRIPT_DIR/deploy/systemd/algorithm-bot.service" "$SYSTEMD_DST"
  sudo cp "$SCRIPT_DIR/deploy/systemd/openclaw-gateway.service" /etc/systemd/system/ 2>/dev/null || true
  sudo systemctl daemon-reload
  sudo systemctl enable algorithm-telegram-bot.service
  sudo systemctl restart  algorithm-telegram-bot.service
  sleep 2
  sudo systemctl --no-pager --full status algorithm-telegram-bot.service | head -20 || true
else
  echo "[4/6] skipped (--local)"
fi

# ── 6. (optional) openclaw launcher ───────────────────────────────────
if [ "$WITH_OPENCLAW" -eq 1 ] && [ "$LOCAL_ONLY" -eq 0 ]; then
  echo "[5/7] Installing openclaw-gateway launcher"
  sudo install -m755 "$SCRIPT_DIR/deploy/systemd/openclaw-gateway.sh" /usr/local/bin/
  sudo install -m644 "$SCRIPT_DIR/deploy/env/openclaw.example.json" /etc/openclaw.json.example
fi

# ── 7. via54algo CLI + LLM registry ──────────────────────────────────
# 装 bash wrapper 到 /usr/local/bin/via54algo (跨平台唯一入口)
echo "[6/7] Installing via54algo CLI to /usr/local/bin/"
sudo install -m755 "$SCRIPT_DIR/ops/scripts/via54algo" /usr/local/bin/via54algo

# 校验 LLM registry yaml 能加载 + 当前 chain 的 provider env 是否就绪
if [ -x "$HERMES_VENV/bin/python" ]; then
  echo "[7/7] Probing LLM provider registry"
  "$HERMES_VENV/bin/python" -m algorithm.cli llm registry 2>&1 | sed 's/^/      /' || \
    echo "      ⚠ registry check failed (non-fatal)"
  "$HERMES_VENV/bin/python" -m algorithm.cli llm health 2>&1 | head -25 | sed 's/^/      /' || \
    echo "      ⚠ llm health probe failed (non-fatal)"
else
  echo "[7/7] (python not available, skipped)"
fi

# ── 8. self-test ──────────────────────────────────────────────────────
echo "[8/8] Running master_acceptance self-test"
if [ -x "$HERMES_VENV/bin/python" ]; then
  "$HERMES_VENV/bin/python" "$SCRIPT_DIR/ops/acceptance/master_acceptance.py" --quick 2>&1 | tail -20 || \
    echo "      ⚠ self-test failed; check logs and .env"
else
  echo "      (python not available, skipped)"
fi

echo
echo "✅ Install complete."
echo
echo "Next steps:"
echo "  • Edit $ENV_FILE (TELEGRAM_BOT_TOKEN etc.)"
echo "  • 配置 LLM: via54algo llm list            # 查看已注册的 provider"
echo "  • 添加 key: via54algo llm add openai --key=sk-xxx"
echo "  • 切换 default: via54algo llm use openai gpt-5"
echo "  • 探活: via54algo llm test sensenova"
echo "  • 配置界面 (3 选 1):"
echo "      via54algo configure           # [A] CLI 向导 (类似 openclaw)"
echo "      via54algo config-tui          # [B] 全屏 TUI 表单"
echo "      via54algo webui               # [C] Web UI (默认 127.0.0.1:8765)"
echo "  • sudo systemctl restart algorithm-telegram-bot"
echo "  • tail -f /var/log/algorithm-bot/bot.log"
echo "  • 详细文档: docs/llm/llm-configuration.md (中英)"
echo
