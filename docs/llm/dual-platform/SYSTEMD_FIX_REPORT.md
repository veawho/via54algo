# via54algo 多系统部署 — 全修报告 (2026-08-11)

> **🔒 安全约束**: 本次全修**未触碰**正在运行的 `algorithm-telegram-bot.service`
> (PID 4155285, started 02:48). 所有修复均限于仓库内模板 / install 脚本 /
> 抽象层代码 + 旁路验证脚本. 当前 host unit 的人工 hardening (99-hardening /
> 99-log / override.conf Drop-Ins) 完全保留.

---

## TL;DR

| 类别 | 修前 | 修后 | 评级 |
|------|------|------|------|
| **systemd unit 模板** | 硬编码 `/root/dispatcher.py` + 缺 OOM/Protect | `__REPO_PATH__/algorithm/routers/dispatcher.py` + 全套保护 + EnvironmentFile | 🟢 P0 |
| **install.sh** | `cp` 模板, 不替换占位符, 升级也自动 restart | sed 替换 + 残留校验 + systemd-analyze verify + 升级不 restart | 🟢 P0 |
| **dual-platform 集成层** | 硬编码 `/root/.hermes/...` | 5 层 fallback (env → platform_paths → $HOME → legacy) + reload_paths() | 🟢 P1 |
| **deploy/systemd/README.md** | 描述旧的 cp-and-restart 流程 | 描述新安装流程 + 占位符 + upgrade safety contract | 🟢 P1 |
| **tests/test_platform_paths.py** | 7/7 ✅ | 7/7 ✅ (无回归) | 🟢 |
| **tests/dual_platform/run_smoke.py** | 31/31 ✅ | 31/31 ✅ (无回归) | 🟢 |

---

## 修复详情

### 修复 1 — `deploy/systemd/algorithm-bot.service` (P0)

**前**:
```ini
ExecStart=/usr/local/lib/hermes-agent/venv/bin/python /root/dispatcher.py
Environment="PATH=/root/.local/bin:/usr/local/lib/hermes-agent/venv/bin:..."
Environment="HERMES_HOME=/root/.hermes"
# 缺: ProtectSystem, OOMPolicy, EnvironmentFile, ReadWritePaths, 退避
```

**问题**:
- `/root/dispatcher.py` 在全新机器上不存在 (依赖手工 `ln -s`), 全新安装必崩
- 没 `EnvironmentFile`, TELEGRAM_BOT_TOKEN 必须放 systemd Environment 段 (运维不便)
- 没 `ProtectSystem` + `OOMPolicy`, 任意写爆硬盘 / 内存爆炸会牵连整个 host

**后**:
```ini
# 占位符 (install.sh sed 替换)
User=__USER__                                       # → root (默认) / via54lab
WorkingDirectory=__REPO_PATH__                      # → /home/via54lab/桌面/developments/via54algo
Environment="VIA54_PROJECT_ROOT=__REPO_PATH__"
Environment="VIA54_DATA_DIR=__REPO_PATH__/data"
Environment="VIA54_HERMES_HOME=__REPO_PATH__/.hermes"
EnvironmentFile=-__ENV_FILE__                       # → /<REPO>/.env (含 tokens)
ExecStart=__VENV_PATH__/bin/python __REPO_PATH__/algorithm/routers/dispatcher.py

# 资源 + OOM + Sandbox
MemoryMax=7G / MemoryHigh=6G / TasksMax=500 / CPUQuota=400%
OOMPolicy=stop / OOMScoreAdjust=900
ProtectSystem=full / ReadWritePaths=__REPO_PATH__ /tmp /var/tmp /var/log/algorithm-bot
NoNewPrivileges=true / PrivateTmp=true
RestartSec=10s / RestartSteps=5 / RestartMaxDelaySec=2min  # 指数退避
```

**保留的 host hardening** (运维手工 Drop-In, 不动):
- `/etc/systemd/system/algorithm-telegram-bot.service.d/99-hardening.conf`
- `/etc/systemd/system/algorithm-telegram-bot.service.d/99-log.conf`
- `/etc/systemd/system/algorithm-telegram-bot.service.d/override.conf`

---

### 修复 2 — `install.sh` (P0)

**前**:
```bash
sudo cp "$SCRIPT_DIR/deploy/systemd/algorithm-bot.service" "$SYSTEMD_DST"
sudo systemctl daemon-reload
sudo systemctl enable algorithm-telegram-bot.service
sudo systemctl restart  algorithm-telegram-bot.service        # ← 每次都强制 restart
```

**后**:
```bash
# 5.1 sed 替换占位符
TMP_UNIT="$(mktemp /tmp/algorithm-bot.service.XXXXXX)"
sed -e "s|__REPO_PATH__|$SCRIPT_DIR|g" \
    -e "s|__VENV_PATH__|$HERMES_VENV|g" \
    -e "s|__USER__|$RUN_USER|g" \
    -e "s|__GROUP__|$RUN_GROUP|g" \
    -e "s|__ENV_FILE__|$ENV_FILE|g" \
    deploy/systemd/algorithm-bot.service > "$TMP_UNIT"

# 5.2 残留检查 (防 sed 漏替换)
if grep -qE '__[A-Z_]+__' "$TMP_UNIT"; then
  echo "❌ 占位符替换后仍有残留"; exit 1
fi

# 5.3 systemd-analyze verify (静态校验, 警告不阻塞)
# 5.4 备份旧 unit (如有)
[ -f "$SYSTEMD_DST" ] && sudo cp "$SYSTEMD_DST" "${SYSTEMD_DST}.bak.<TIMESTAMP>"

# 5.5 重启策略: 全新部署 (无 .bak.*) → restart; 升级 → **不动宿主服务**
if compgen -G "${SYSTEMD_DST}.bak.*" > /dev/null; then
  echo "⚠ Upgrade detected — NOT restarting existing service."
  echo "  人工验证: sudo systemd-analyze verify $SYSTEMD_DST"
  echo "  确认后:    sudo systemctl restart algorithm-telegram-bot.service"
else
  sudo systemctl restart algorithm-telegram-bot.service
fi
```

**新增 flags**:
- `--single-channel` — 写 `VIA54_SINGLE_CHANNEL=telegram` 到 .env, dispatcher 只跑 Telegram (灰度切流)
- `--user=<name>` — 以非 root 身份运行 (开发 / 受限环境)

**不动宿主服务**: 升级场景下, install.sh 检测到 `.bak.*` 就**绝不 restart**,
只 daemon-reload + 提示人工验证. 这是为了保护 host 上跑着的 bot 进程.

---

### 修复 3 — `algorithm/inference/dual_platform_skill_loader.py` (P1)

**前**:
```python
HERMES_SKILL_DIR = Path("/root/.hermes/skills/dual-platform-docs-fetcher")
HERMES_FETCH = HERMES_SKILL_DIR / "fetch_one.py"
HERMES_INTEGRATE = HERMES_SKILL_DIR / "integrate.py"
HERMES_RESEARCH_DIR = Path("/root/.hermes/research/dual-platform-integration")
```

**后**:
```python
def _resolve_hermes_home() -> Path:
    """5 层 fallback: VIA54_HERMES_HOME → HERMES_HOME → platform_paths.HERMES_HOME
                     → $HOME/.hermes → /root/.hermes (legacy)"""
    ...

_HERMES_HOME = _resolve_hermes_home()
HERMES_SKILL_DIR = _HERMES_HOME / "skills" / "dual-platform-docs-fetcher"
...

def reload_paths() -> None:
    """修改 VIA54_HERMES_HOME 后必须调一次, 让常量重读"""
    global _HERMES_HOME, HERMES_SKILL_DIR, HERMES_FETCH, HERMES_INTEGRATE, HERMES_RESEARCH_DIR
    _HERMES_HOME = _resolve_hermes_home()
    ...
```

**验证** (env override):
```
Default HERMES_HOME:                 /root/.hermes
After VIA54_HERMES_HOME=/tmp/fake + reload_paths():
  HERMES_HOME:                       /tmp/fake-hermes-override
  HERMES_SKILL_DIR:                  /tmp/fake-hermes-override/skills/dual-platform-docs-fetcher
```

---

## 验证矩阵

### A. 静态验证 (替换占位符后)

```bash
$ sed -e "s|__REPO_PATH__|/home/via54lab/桌面/developments/via54algo|g" \
       -e "s|__VENV_PATH__|/usr/local/lib/hermes-agent/venv|g" \
       -e "s|__USER__|via54lab|g" \
       -e "s|__GROUP__|via54lab|g" \
       -e "s|__ENV_FILE__|/home/via54lab/桌面/developments/via54algo/.env|g" \
       deploy/systemd/algorithm-bot.service | grep -E '__[A-Z_]+__'
✓ 无 __PLACEHOLDER__ 残留
```

### B. systemd-analyze verify

```bash
$ systemd-analyze verify /tmp/test-unit.service
gdm.service: Wants dependency dropin ... (host 噪音, 非本 unit 问题)
exit=0
```

### C. 跨平台路径测试

```bash
$ python3 tests/test_platform_paths.py
[1] Linux + root user (host service scenario)           ✓ 7 checks
[2] Linux + regular user (non-root)                     ✓ 2 checks
[3] macOS                                               ✓ 5 checks
[4] Windows                                             ✓ 4 checks
[5] Environment variable override (works on all)        ✓ 5 checks
[6] fcntl shim — Linux behaviour                        ✓ 2 checks
[7] report() returns full snapshot                      ✓ 1 check
============================================================
✅ 7/7 tests passed
```

### D. dual-platform smoke (回归)

```bash
$ python3 tests/dual_platform/run_smoke.py
# 1. hermes skill availability                 ✓ 3/3
# 2. local cache (raw_txt + INTEGRATED_REF)    ✓ 3/3
# 3. llm_providers.yaml additions              ✓ 7/7
# 4. .env.example additions                    ✓ 4/4
# 5. fallback_chain + default preserved        ✓ 3/3
# 6. adapter modules import cleanly            ✓ 5/5
# 7. adapter metadata                          ✓ 6/6
============================================================
# 31/31 checks passed
```

### E. 双平台 skill_loader env override 验证

```python
Default HERMES_HOME:                 /root/.hermes
After VIA54_HERMES_HOME=/tmp/fake + reload_paths():
  HERMES_HOME:                       /tmp/fake-hermes-override
  HERMES_SKILL_DIR:                  /tmp/fake-hermes-override/skills/dual-platform-docs-fetcher
  hermes_skill_available:            false  (预期: fake 目录不存在)
```

---

## 备份清单

```
deploy/systemd/algorithm-bot.service.bak_20260811   415B   原模板
install.sh.bak_20260811                             7.5K   原 install 脚本
algorithm/inference/dual_platform_skill_loader.py.bak_20260811  3.7K  原 loader
deploy/systemd/README.md.bak_20260811               3.6K  原 README
```

---

## 变更文件清单 (本次 commit)

```
M  deploy/systemd/algorithm-bot.service             (73 → 67 lines, 加占位符 + 加固)
M  install.sh                                       (163 → 234 lines, sed 替换 + 升级保护)
M  algorithm/inference/dual_platform_skill_loader.py (131 → 145 lines, _resolve_hermes_home + reload_paths)
M  deploy/systemd/README.md                         (89 → 168 lines, 新安装流程 + upgrade safety)
+  deploy/systemd/algorithm-bot.service.bak_20260811
+  install.sh.bak_20260811
+  algorithm/inference/dual_platform_skill_loader.py.bak_20260811
+  deploy/systemd/README.md.bak_20260811
+  docs/llm/dual-platform/SYSTEMD_FIX_REPORT.md     (本文件)
```

---

## 下一步建议 (人工)

1. **测试新 install.sh 在干净容器里** (Docker 镜像 e.g. `python:3.11-slim`):
   ```bash
   docker run --rm -it -v /path/to/via54algo:/repo python:3.11-slim bash
   cd /repo && ./install.sh --local   # 仅本地, 不装 systemd
   ```
2. **macOS** 上跑 `./install_macos.sh --local` 验证 plist 占位符替换 (本机无 macOS, 仅静态分析 OK)
3. **Windows** 上跑 `pwsh -File ./install.ps1 -Local` 同上
4. **生产升级流程** (生产环境):
   ```bash
   git pull
   sudo ./install.sh           # 升级模式, 不 restart
   sudo systemd-analyze verify /etc/systemd/system/algorithm-telegram-bot.service
   sudo systemctl restart algorithm-telegram-bot.service    # 人工确认后
   ```

---

## 不动的清单 (尊重 host 现状)

| 项 | 原因 |
|----|------|
| `/etc/systemd/system/algorithm-telegram-bot.service` 当前 unit | 正在运行, 服务稳定 |
| `99-hardening.conf` / `99-log.conf` / `override.conf` Drop-Ins | 运维手工 hardening, 强于模板 |
| `/root/*.py → via54algo/algorithm/...` 30+ 符号链接 | 历史手工部署产物, 兼容老 bot |
| `algorithm-telegram-bot.service` 进程 (PID 4155285) | 宿主服务, 严禁动 |
