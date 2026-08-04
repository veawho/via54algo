# OpenClaw Integration · OpenClaw 集成

> **OpenClaw is a vendor component.** We do **NOT** vendor its source tree in this repo. Only the launcher script and config skeleton are included under `deploy/`.
> **OpenClaw 是 vendor 组件。** 本仓库**不**打包其源码到仓库里。仅在 `deploy/` 下包含启动器脚本和配置骨架。

---

## EN

### Why we don't vendor the OpenClaw source
- OpenClaw has its own monorepo (~30 sub-packages, UI/Node/native code). Importing it into this repo would double the install footprint and pull in NodeJS / native deps that clash with our pure-Python algorithm runtime.
- The handoff surface between algorithm and OpenClaw is exactly one TCP port (`127.0.0.1:18789`) and one config JSON. That's all we need.

### What we ship
- `deploy/systemd/openclaw-gateway.sh` — the launcher (start/stop/restart/status/logs).
- `deploy/systemd/openclaw-gateway.service` — optional systemd unit.
- `deploy/env/openclaw.example.json` — config skeleton.

### One-Click install

```bash
# install everything in one go
make openclaw

# or step-by-step
sudo install -m755 deploy/systemd/openclaw-gateway.sh /usr/local/bin/
sudo install -m644 deploy/env/openclaw.example.json   /etc/openclaw.json
sudo install -m644 deploy/systemd/openclaw-gateway.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now openclaw-gateway.service
```

### Hand-off protocol
- Algorithm bot → OpenClaw: HTTP/WebSocket on `127.0.0.1:18789`. No inbound connection is opened by OpenClaw; we always initiate.
- OpenClaw is **optional**. The algorithm bot works fully without it.

---

## CN

### 为什么不打包 OpenClaw 源码
- OpenClaw 自身是一个 monorepo（~30 个子包，含 UI/Node/原生代码）。把它导入本仓库会让安装体积翻倍，并拖入与纯 Python 算法运行时冲突的 NodeJS / 原生依赖。
- 算法与 OpenClaw 之间的握手面**只有一个** TCP 端口（`127.0.0.1:18789`）**和一个** JSON 配置。我们要的就这些。

### 我们打出来的产物
- `deploy/systemd/openclaw-gateway.sh` — 启动器（start/stop/restart/status/logs）。
- `deploy/systemd/openclaw-gateway.service` — 可选 systemd unit。
- `deploy/env/openclaw.example.json` — 配置骨架。

### 一键装

```bash
# 一把全装
make openclaw

# 或分步
sudo install -m755 deploy/systemd/openclaw-gateway.sh /usr/local/bin/
sudo install -m644 deploy/env/openclaw.example.json   /etc/openclaw.json
sudo install -m644 deploy/systemd/openclaw-gateway.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now openclaw-gateway.service
```

### 握手协议
- 算法 bot → OpenClaw：`127.0.0.1:18789` 上的 HTTP/WebSocket。OpenClaw 不主动连入；**总是由我们发起**。
- OpenClaw **可选**。算法 bot 不开它也能跑全套。
