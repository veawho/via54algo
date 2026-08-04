# `ops/` — Operations & Reliability

| EN | CN |
|---|---|
| All day-2 surfaces: watchdog, health diagnostics, acceptance harnesses. Everything an SRE-on-call needs to keep the bot green lives here. | 所有 day-2 表面：watchdog、健康诊断、验收 harness。值班的 SRE 让 bot 绿着所需的一切都在这里。 |

---

## 📂 Layout / 目录布局

```
ops/
├── README.md                       ← you are here
├── watchdog/                       ← sidecar monitors (sh)
│   ├── bot_watchdog.sh                 ← ★ main bot liveness (Telegram Bot API)
│   ├── cron_health_watchdog.sh         ← cron driff & overlap detector
│   ├── alert_dedup.sh                  ← dedup alert storms
│   ├── data_lifecycle.sh               ← JSONL / DB retention
│   ├── disk_watchdog.sh                ← disk-usage early warning
│   ├── db_backup.sh
│   ├── bot_process_resource_monitor.sh
│   ├── fd_monitor.sh
│   ├── daily_regression.sh
│   ├── cleanup_systemd_config.sh
│   └── pii_scanner.py
├── health/                         ← diagnostic python (all read-only)
│   ├── db_health.py
│   ├── daily_health_report.py
│   ├── system_health_synthesizer.py
│   ├── feedback_loop_health.py
│   ├── feedback_loop_recovery.py
│   ├── fallback_attribution.py
│   ├── alerts_unified_aggregator.py
│   ├── code_quality_analyzer.py
│   ├── cache_growth_analyzer.py
│   ├── lance_cache_health.py
│   ├── pipeline_metrics_scraper.py
│   ├── pipeline_sla_tracker.py
│   ├── pipeline_csv_export.py
│   ├── pipeline_regression_detector.py
│   ├── pipeline_slow_query_log.py
│   ├── trace_anomaly_detector.py
│   └── trace_quality_summary.py
└── acceptance/                     ← gate-keeping harnesses
    ├── master_acceptance.py        ← ★ the canonical 20-suite self-test
    ├── phase6_acceptance.py
    └── phase9_acceptance.py
```

---

## 🚦 One-Command Self-Test / 一键自检

```bash
# fast subset (~30s)
make test-quick

# full master_acceptance (~2-5min, 388+ assertions)
/usr/local/lib/hermes-agent/venv/bin/python ops/acceptance/master_acceptance.py
```

| EN | CN |
|---|---|
| Exit 0 + `verdict=ok` + `alerts=[]` ⇒ all green. Anything else ⇒ this turn is not deployable. | 退出码 0 + `verdict=ok` + `alerts=[]` ⇒ 全绿。其余任何情况 ⇒ 本轮不可上线。 |

---

## 🩺 Liveness Tiers / 活性等级

| Tier / 等级 | Surface / 表面 | Cadence / 周期 | Output / 输出 |
|---|---|---|---|
| L0 | systemd `Restart=on-failure` (10s) | per crash | journald |
| L1 | `bot_watchdog.sh` (Telegram Bot API direct) | 30s | TG message to ADMIN_CHAT_ID |
| L2 | `cron_health_watchdog.sh` | `*/5` cron | alert_dedup → TG |
| L3 | `daily_health_report.py` | 24h | `data/daily_health.last.json` |
| L4 | `master_acceptance.py` | manual / cron | `data/master_acceptance.last.json` |

---

## ⚠️ Operational Discipline / 运维红线

| EN | CN |
|---|---|
| **`algorithm-telegram-bot` is a host systemd-managed service.** From inside it (this agent), you MAY read state (journalctl, ps, JSONL) but MUST NOT stop / restart / disable / kill the service. If a change requires it, surface to the operator — never auto-restart. | **`algorithm-telegram-bot` 是宿主机 systemd 托管服务。** 在它内部（本 agent）允许只读查看（journalctl / ps / JSONL），但**绝对不允许** stop / restart / disable / kill 服务。如果任务真的需要重启，告诉运维，别自己动手。 |
