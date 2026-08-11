#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────
# install.sh — via54 algo one-shot installer (Linux)
#
# 用法:  ./install.sh [--with-openclaw] [--with-hermes]
#        ./install.sh --local                       # 仅 venv + .env + self-test
#        ./install.sh --single-channel              # dispatcher 单通道 (Telegram only)
#        ./install.sh --user=via54lab               # 以普通用户身份运行
#
# 行为:
#   1. 创建 Python venv (hermes-agent/venv)
#   2. 写入 .env  (从 .env.example 复制, 提示缺失变量)
#   3. pip install
#   4. 写 algorithm_link 软链 (扁平 import 兼容)
#   5. 安装 systemd unit — **占位符替换 + 安全校验 + 旧版备份**
#   6. (可选) 启动 openclaw-gateway
#   7. via54algo CLI + LLM registry probe
#   8. master_acceptance 自检
#
# 注意:
#   - 需要 sudo (systemctl, /usr/local/lib 写入)
#   - 全新安装会自动 restart; 升级场景检测到旧 unit → **不自动 restart**, 提示人工验证
#   - 绝对不动宿主服务 (algorithm-telegram-bot.service) 除非用户明确同意
# ─────────────────────────────────────────────────────────────────────────
set -euo pipefail

WITH_OPENCLAW=0
WITH_HERMES=0
LOCAL_ONLY=0
SINGLE_CHANNEL=0
RUN_USER="${SUDO_USER:-${USER:-root}}"
RUN_GROUP="$(id -gn "$RUN_USER" 2>/dev/null || echo root)"
HERMES_VENV_HOST="/usr/local/lib/hermes-agent/venv"

for arg in "$@"; do
  case "$arg" in
    --with-openclaw)   WITH_OPENCLAW=1 ;;
    --with-hermes)     WITH_HERMES=1   ;;
    --local)           LOCAL_ONLY=1    ;;
    --single-channel)  SINGLE_CHANNEL=1 ;;
    --user=*)          RUN_USER="${arg#*=}" ; RUN_GROUP="$(id -gn "$RUN_USER" 2>/dev/null || echo "$RUN_USER")" ;;
    -h|--help)
      cat <<EOF
via54 algo installer (Linux)

  --with-openclaw    also install openclaw-gateway launcher
  --with-hermes      also install hermes-fallback wrapper
  --local            skip systemctl install (just venv + .env + self-test)
  --single-channel   force dispatcher to single-channel (Telegram only)
                     (sets VIA54_SINGLE_CHANNEL=telegram in .env if missing)
  --user=<name>      run service as <name> (default: \$SUDO_USER or current user)
  -h / --help        show this help

EOF
      exit 0 ;;
    *) echo "Unknown flag: $arg" >&2; exit 1 ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HERMES_VENV="$HERMES_VENV_HOST"

echo "▶ via54 algo installer"
echo "  repo:     $SCRIPT_DIR"
echo "  local:    $LOCAL_ONLY"
echo "  openclaw: $WITH_OPENCLAW"
echo "  hermes:   $WITH_HERMES"
echo "  user:     $RUN_USER:$RUN_GROUP"
echo "  venv:     $HERMES_VENV"
echo "  single:   $SINGLE_CHANNEL"
echo

# ── 1. venv ────────────────────────────────────────────────────────────
if [ ! -d "$HERMES_VENV" ]; then
  echo "[1/8] Creating Python venv at $HERMES_VENV (requires sudo)"
  sudo mkdir -p "$(dirname "$HERMES_VENV")"
  sudo python3 -m venv "$HERMES_VENV"
  sudo chown -R "$RUN_USER" "$HERMES_VENV"
else
  echo "[1/8] venv already present: $HERMES_VENV"
fi

# ── 2. .env ────────────────────────────────────────────────────────────
ENV_FILE="$SCRIPT_DIR/.env"
if [ ! -f "$ENV_FILE" ]; then
  echo "[2/8] Creating .env from .env.example"
  cp "$SCRIPT_DIR/.env.example" "$ENV_FILE"
  chmod 600 "$ENV_FILE"
  echo "      ⚠ Please edit $ENV_FILE and fill TELEGRAM_BOT_TOKEN etc."
else
  echo "[2/8] .env already present"
fi

# 2.5 单通道模式 → 写入 .env (若无)
if [ "$SINGLE_CHANNEL" -eq 1 ]; then
  if ! grep -q '^VIA54_SINGLE_CHANNEL=' "$ENV_FILE" 2>/dev/null; then
    echo "VIA54_SINGLE_CHANNEL=telegram" >> "$ENV_FILE"
    echo "      ✓ VIA54_SINGLE_CHANNEL=telegram 写入 .env"
  fi
fi

# ── 3. pip install ────────────────────────────────────────────────────
echo "[3/8] pip install (idempotent; respects existing)"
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

# ── 4. syspath symlink (兼容扁平 /root/*.py 老部署) ─────────────────
# 算法源码在 $SCRIPT_DIR/algorithm; dispatcher.py 通过 sys.path 找得到.
# 老 host 部署: 在 /root/ 下手工 ln -s 一堆 *.py → via54algo/algorithm/...
# 新部署不再依赖此 hack — install.sh 不再自动建 /root 软链.
ln -snf "$SCRIPT_DIR/algorithm" "$SCRIPT_DIR/algorithm_link" 2>/dev/null || true

# ── 5. systemd unit (占位符替换 + 安全保护) ─────────────────────────
SYSTEMD_DST=/etc/systemd/system/algorithm-telegram-bot.service
if [ "$LOCAL_ONLY" -eq 0 ]; then
  echo "[4/8] Installing systemd unit (sudo) with placeholder substitution"
  # 5.1 sed 替换占位符 → 真实路径/用户/venv
  TMP_UNIT="$(mktemp /tmp/algorithm-bot.service.XXXXXX)"
  sed -e "s|__REPO_PATH__|$SCRIPT_DIR|g" \
      -e "s|__VENV_PATH__|$HERMES_VENV|g" \
      -e "s|__USER__|$RUN_USER|g" \
      -e "s|__GROUP__|$RUN_GROUP|g" \
      -e "s|__ENV_FILE__|$ENV_FILE|g" \
      "$SCRIPT_DIR/deploy/systemd/algorithm-bot.service" > "$TMP_UNIT"

  # 5.2 安全检查: 替换后的 unit 不能含任何 __PLACEHOLDER__ 残留
  if grep -qE '__[A-Z_]+__' "$TMP_UNIT"; then
    echo "      ❌ 占位符替换后仍有残留:"
    grep -nE '__[A-Z_]+__' "$TMP_UNIT" | sed 's/^/        /'
    rm -f "$TMP_UNIT"
    exit 1
  fi

  # 5.3 systemd-analyze verify (语法静态校验, 仅警告不阻塞)
  if command -v systemd-analyze >/dev/null 2>&1; then
    if systemd-analyze verify "$TMP_UNIT" 2>&1 | grep -vE '^$|^/etc/systemd' | head -10 | sed 's/^/      /'; then
      :
    fi
  fi

  # 5.4 备份旧 unit (如有) 后写入 + daemon-reload
  if [ -f "$SYSTEMD_DST" ]; then
    BAK="${SYSTEMD_DST}.bak.$(date +%Y%m%d_%H%M%S)"
    sudo cp "$SYSTEMD_DST" "$BAK"
    echo "      (old unit backed up to $BAK)"
  fi
  sudo install -m644 "$TMP_UNIT" "$SYSTEMD_DST"
  rm -f "$TMP_UNIT"

  sudo install -m644 "$SCRIPT_DIR/deploy/systemd/openclaw-gateway.service" /etc/systemd/system/ 2>/dev/null || true
  sudo install -m755 "$SCRIPT_DIR/deploy/systemd/openclaw-gateway.sh"     /usr/local/bin/ 2>/dev/null || true
  sudo systemctl daemon-reload
  sudo systemctl enable algorithm-telegram-bot.service

  # 5.5 重启策略: 全新部署 (无旧 unit 备份) → restart; 升级 (检测到 .bak.*) → 不动宿主
  if compgen -G "${SYSTEMD_DST}.bak.*" > /dev/null; then
    echo "      ⚠ Upgrade detected — NOT restarting existing service."
    echo "        人工验证: sudo systemd-analyze verify $SYSTEMD_DST"
    echo "        确认后:    sudo systemctl restart algorithm-telegram-bot.service"
  else
    sudo systemctl restart algorithm-telegram-bot.service
    sleep 2
    sudo systemctl --no-pager --full status algorithm-telegram-bot.service | head -20 || true
  fi
else
  echo "[4/8] skipped (--local)"
fi

# ── 6. (optional) openclaw launcher ───────────────────────────────────
if [ "$WITH_OPENCLAW" -eq 1 ] && [ "$LOCAL_ONLY" -eq 0 ]; then
  echo "[5/8] Installing openclaw-gateway launcher"
  sudo install -m755 "$SCRIPT_DIR/deploy/systemd/openclaw-gateway.sh" /usr/local/bin/
  sudo install -m644 "$SCRIPT_DIR/deploy/env/openclaw.example.json" /etc/openclaw.json.example
fi

# ── 7. via54algo CLI + LLM registry ──────────────────────────────────
# 装 bash wrapper 到 /usr/local/bin/via54algo (跨平台唯一入口)
echo "[6/8] Installing via54algo CLI to /usr/local/bin/"
sudo install -m755 "$SCRIPT_DIR/ops/scripts/via54algo" /usr/local/bin/via54algo

# 校验 LLM registry yaml 能加载 + 当前 chain 的 provider env 是否就绪
if [ -x "$HERMES_VENV/bin/python" ]; then
  echo "[7/8] Probing LLM provider registry"
  "$HERMES_VENV/bin/python" -m algorithm.cli llm registry 2>&1 | sed 's/^/      /' || \
    echo "      ⚠ registry check failed (non-fatal)"
  "$HERMES_VENV/bin/python" -m algorithm.cli llm health 2>&1 | head -25 | sed 's/^/      /' || \
    echo "      ⚠ llm health probe failed (non-fatal)"
else
  echo "[7/8] (python not available, skipped)"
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
