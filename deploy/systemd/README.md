# `deploy/systemd/` — systemd Unit Files

> **🈶 Note / 中文标注**: Files in this directory are `.service` unit descriptors
> consumed by `systemd-analyze verify`, `systemctl status`, and ops dashboards.
> Industry convention is to keep them ASCII/English-only to avoid encoding
> ambiguity. This bilingual `README.md` is the canonical human-readable
> companion.

> 本目录下全是 `.service` unit 文件，被 `systemd-analyze verify`、
> `systemctl status` 与运维仪表盘解析。按行业惯例保留 ASCII / 仅英文以避免编码歧义。
> 这份中英对照 `README.md` 才是给运维读的"人话版"。

---

## Units / 单元

### `algorithm-bot.service`  (2026-08-11 模板加固)
- **Type / 类型**: `simple`
- **What / 干什么**: launches `python <REPO>/algorithm/routers/dispatcher.py`
  from the hermes python venv (multi-channel: Telegram / Feishu / Discord).
- **占位符 / Placeholders** (由 `install.sh` 自动 sed 替换):
  - `__REPO_PATH__` → via54algo 仓库根 (e.g. `/home/via54lab/桌面/developments/via54algo`)
  - `__VENV_PATH__` → Python venv (e.g. `/usr/local/lib/hermes-agent/venv`)
  - `__USER__` / `__GROUP__` → 运行用户 / 组 (默认 `root`)
  - `__ENV_FILE__` → 环境变量文件路径 (默认 `<REPO>/.env`)
- **单通道降级 / Single-channel fallback**:
  - 在 `.env` 中设置 `VIA54_SINGLE_CHANNEL=telegram` → dispatcher 只跑 Telegram, 不拉起 Feishu/Discord 子进程
  - 用于灰度切流 / 临时单通道调试
- **Depends on / 依赖**: `redis-server.service`
- **Restart / 重启**: `on-failure`, `RestartSec=10s`, `RestartSteps=5`, `RestartMaxDelaySec=2min` (指数退避)
- **资源 / Resources**: `MemoryMax=7G`, `MemoryHigh=6G`, `TasksMax=500`, `CPUQuota=400%`
- **OOM 防护**: `OOMPolicy=stop`, `OOMScoreAdjust=900` (内存爆炸时优先被 OOM-kill 选中)
- **Sandbox**: `ProtectSystem=full`, `ReadWritePaths=<REPO> /tmp /var/tmp /var/log/algorithm-bot`, `NoNewPrivileges=true`, `PrivateTmp=true`
- **Env / 环境**: `EnvironmentFile=-<ENV_FILE>` (含 TELEGRAM_BOT_TOKEN / *_API_KEY 等, `-` 前缀表示文件可缺失)
- **Install / 安装**: `WantedBy=default.target` (multi-user boot)
- **EN**: after install, run `sudo systemctl daemon-reload && sudo systemctl enable --now algorithm-telegram-bot.service`.
- **CN**: 装好后, `sudo systemctl daemon-reload && sudo systemctl enable --now algorithm-telegram-bot.service`。

### `algorithm-watchdog.service`
- **Type / 类型**: `simple`
- **What / 干什么**: bot sidecar watchdog — posts Telegram alert via Bot API if the main bot is unresponsive for two consecutive 30s polls.
- **Env / 环境**: `/etc/algorithm-bot-watchdog.env` (BOT_TOKEN, ADMIN_CHAT_ID)
- **Restart / 重启**: `on-failure`, `RestartSec=30s`
- **EN**: works even when the main bot is down (uses Bot API directly).
- **CN**: 即使主 bot 挂了也能用 (直接走 Bot API)。

### `openclaw-gateway.service` (optional)
- **Type / 类型**: `forking`
- **What / 干什么**: optional launcher for the OpenClaw personal-AI gateway, listening on `127.0.0.1:18789`. We do **not** vendor OpenClaw source — only this unit + the launcher script.
- **Install / 安装**: `WantedBy=multi-user.target`

---

## Install (all three at once / 三件套一次性装)

```bash
# 推荐: 走 install.sh 一键安装, 自动 sed 替换占位符 + 自动备份旧 unit
sudo ./install.sh

# 选项:  单独 install systemd 三件套 (不走 venv / .env / pip)
sudo install -m644 deploy/systemd/algorithm-bot.service          /etc/systemd/system/algorithm-telegram-bot.service
sudo install -m644 deploy/systemd/algorithm-watchdog.service     /etc/systemd/system/algorithm-watchdog.service
sudo install -m644 deploy/systemd/openclaw-gateway.service       /etc/systemd/system/openclaw-gateway.service
sudo install -m755 deploy/systemd/openclaw-gateway.sh            /usr/local/bin/openclaw-gateway
sudo systemctl daemon-reload
sudo systemctl enable --now algorithm-telegram-bot.service
sudo systemctl enable --now algorithm-watchdog.service
# sudo systemctl enable --now openclaw-gateway.service     # optional
```

> **⚠ 注意 / NOTE**:
> 模板文件叫 `algorithm-bot.service`, 但装到 `/etc/systemd/system/` 时必须
> 改名为 `algorithm-telegram-bot.service` (Match 实际 systemd unit 名).
> `install.sh` 自动处理此 rename; 手动 cp 时务必注意.
>
> Template file is `algorithm-bot.service`; when installing to
> `/etc/systemd/system/`, **must rename** to `algorithm-telegram-bot.service`
> (matches actual unit name). `install.sh` does this automatically.

---

## Verify / 验证

```bash
# 静态校验 (模板是否合法)
systemd-analyze verify deploy/systemd/algorithm-bot.service

# 替换占位符后预览 (实际 install 时干的事)
sed -e "s|__REPO_PATH__|/path/to/via54algo|g" \
    -e "s|__VENV_PATH__|/usr/local/lib/hermes-agent/venv|g" \
    deploy/systemd/algorithm-bot.service | less

# 运行状态
systemctl status algorithm-telegram-bot --no-pager
journalctl -u algorithm-telegram-bot -n 50 --no-pager

# 检查 Drop-Ins (host service 通常有 99-hardening/99-log/override 三件套)
ls /etc/systemd/system/algorithm-telegram-bot.service.d/
```

---

## Upgrade workflow / 升级流程 (2026-08-11)

```bash
# 1. 拉新代码
git pull

# 2. 跑 install.sh — 自动检测到旧 unit 备份, **不自动 restart**
sudo ./install.sh
# 输出会包含:
#   ⚠ Upgrade detected — NOT restarting existing service.
#   人工验证: sudo systemd-analyze verify /etc/systemd/system/algorithm-telegram-bot.service
#   确认后:    sudo systemctl restart algorithm-telegram-bot.service

# 3. 静态校验
sudo systemd-analyze verify /etc/systemd/system/algorithm-telegram-bot.service

# 4. 人工确认后手动重启
sudo systemctl restart algorithm-telegram-bot.service
sleep 2
sudo systemctl --no-pager --full status algorithm-telegram-bot.service
```

> **🔒 安全约束 / Safety contract**:
> `install.sh` **绝不**在升级场景自动 restart `algorithm-telegram-bot.service`.
> 全新部署 (无 `.bak.*` 备份) 才会自动 restart + 显示 status.
> 这是为了保护 host 上的 bot 服务不被安装流程误杀 — 重启须人工确认.
>
> `install.sh` will **never** auto-restart `algorithm-telegram-bot.service`
> during upgrade scenarios. Only fresh installs (no `.bak.*` backup) trigger
> auto-restart. This protects the host bot from being killed by installer
> — restart must be human-confirmed.
