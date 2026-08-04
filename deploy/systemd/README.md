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

### `algorithm-bot.service`
- **Type / 类型**: `simple`
- **What / 干什么**: launches `python /root/dispatcher.py` from the hermes python venv
- **Depends on / 依赖**: `redis-server.service`
- **Restart / 重启**: `on-failure`, `RestartSec=10s`
- **MemoryMax / 内存上限**: `4G`
- **TasksMax / 任务上限**: `500`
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
sudo install -m644 deploy/systemd/algorithm-bot.service          /etc/systemd/system/algorithm-telegram-bot.service
sudo install -m644 deploy/systemd/algorithm-watchdog.service     /etc/systemd/system/algorithm-watchdog.service
sudo install -m644 deploy/systemd/openclaw-gateway.service       /etc/systemd/system/openclaw-gateway.service
sudo install -m755 deploy/systemd/openclaw-gateway.sh            /usr/local/bin/openclaw-gateway
sudo systemctl daemon-reload
sudo systemctl enable --now algorithm-telegram-bot.service
sudo systemctl enable --now algorithm-watchdog.service
# sudo systemctl enable --now openclaw-gateway.service     # optional
```

---

## Verify / 验证

```bash
systemd-analyze verify /etc/systemd/system/algorithm-telegram-bot.service
systemctl status algorithm-telegram-bot --no-pager
journalctl -u algorithm-telegram-bot -n 50 --no-pager
```
