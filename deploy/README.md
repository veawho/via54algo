# `deploy/` — One-Click Deployment

| EN | CN |
|---|---|
| One-click deployment surface for via54 algo. Everything you need to install the bot, register the watchdog, and (optionally) integrate with Hermes / OpenClaw lives here. | via54 algo 的一键部署入口。所有「一键装 bot / 注册 watchdog / 集成 Hermes & OpenClaw」所需内容都在这里。 |

---

## 🚀 One-Click

| EN | CN |
|---|---|
| ```bash\n# from repo root\nmake install          # full systemd install\nmake dev              # local only (no systemctl)\nmake up               # start\nmake status           # status + journal tail\nmake test             # master_acceptance self-test\n``` | ```bash\n# 在仓库根目录\nmake install          # 完整 systemd 安装\nmake dev              # 仅本地 (不写 systemctl)\nmake up               # 启动\nmake status           # 状态 + 日志尾部\nmake test             # master_acceptance 自检\n``` |

---

## 📂 Layout

```
deploy/
├── README.md                  ← you are here
├── systemd/                   ← systemd unit files (English only by convention)
│   ├── algorithm-bot.service        # main bot
│   ├── algorithm-watchdog.service   # bot sidecar watchdog
│   └── openclaw-gateway.service     # optional launcher
├── docker/                    ← (deprecated; top-level docker-compose.yml is canonical)
└── env/
    ├── .env.example           ← top-level delegation
    └── openclaw.example.json  ← OpenClaw service-account config skeleton
```

```
deploy/
├── README.md                  ← 你在这里
├── systemd/                   ← systemd unit 文件 (按惯例仅英文)
│   ├── algorithm-bot.service        # 主 bot
│   ├── algorithm-watchdog.service   # bot 侧车 watchdog
│   └── openclaw-gateway.service     # 可选启动器
├── docker/                    ← (已弃用; 一律用顶层 docker-compose.yml)
└── env/
    ├── .env.example           ← 顶层委托
    └── openclaw.example.json  ← OpenClaw 服务账号配置骨架
```

---

## 🔧 Why systemd here is in English only

| EN | CN |
|---|---|
| systemd unit files are parsed by `systemd-analyze verify` and many ops dashboards expect ASCII for `systemctl status` colour coding. Comments are kept English-only as an industry convention; everything that *humans* read lives in this bilingual `README.md`. | systemd unit 文件被 `systemd-analyze verify` 和运维仪表盘解析，惯例保留 ASCII（避免编码歧义）。所有给人读的内容都在这份中英对照 README 里。 |

---

## 🧩 One-Click OpenClaw (optional)

| EN | CN |
|---|---|
| OpenClaw is a vendor component. We do **not** vendor its source tree; we only ship the launcher and config skeleton. To enable: | OpenClaw 是 vendor 组件。本仓库**不**把它的源码打包进来；只带启动器和配置骨架。要启用： |
| ```bash\nmake openclaw          # installs /usr/local/bin/openclaw-gateway.sh + systemd unit\nsudo systemctl enable --now openclaw-gateway.service\n``` | ```bash\nmake openclaw          # 安装 /usr/local/bin/openclaw-gateway.sh + systemd unit\nsudo systemctl enable --now openclaw-gateway.service\n``` |
