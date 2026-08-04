#!/usr/bin/env python3
"""记忆引擎可视化 (P3) — 自包含单文件 HTML 仪表盘 (无外部依赖).

数据全部来自 SQLite source of truth + Redis 热缓存统计,
复用既有 viewer 的数据源 (hermes memories / context_memory.db / redis ctxmem:*).
生成文件零依赖, 双击即开; 供 hermes viewer / 浏览器直接预览.
"""
import json
import time
import html
import logging
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

# ── 跨平台路径引导 ──
try:
    from platform_paths import DATA_DIR as _PP_DATA_DIR
except ImportError:
    _PP_DATA_DIR = Path("/root/data")

log = logging.getLogger("ctxmem.dashboard")

KIND_COLORS = {
    "user_pref": "#22c55e", "env_fact": "#3b82f6", "decision": "#a855f7",
    "pitfall": "#f59e0b", "command": "#06b6d4", "error": "#ef4444",
    "knowledge": "#14b8a6",
}
KIND_ZH = {
    "user_pref": "用户偏好", "env_fact": "环境事实", "decision": "决策",
    "pitfall": "踩坑", "command": "命令", "error": "错误", "knowledge": "知识库",
}


def _fmt_ts(ts: float) -> str:
    try:
        return datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")
    except Exception:
        return "-"


def _timeline(store, days: int = 30) -> List[Dict]:
    """近 N 天观测数时间线 (按天)."""
    out = []
    now = int(time.time())
    for d in range(days - 1, -1, -1):
        lo, hi = now - (d + 1) * 86400, now - d * 86400
        cnt = store.count_between(lo, hi)
        if cnt or d < 7:  # 近 7 天保留空槽, 更早只画非零
            out.append({"day": datetime.fromtimestamp(lo).strftime("%m-%d"), "n": cnt})
    return out


def render(store, weights: Dict, redis_stats: Optional[Dict] = None,
           bridge_ready: bool = False, llm_rounds: int = 0) -> str:
    st = store.stats()
    by_kind = st.get("by_kind", {})
    total = st.get("total", 0)
    timeline = _timeline(store)
    max_day = max((t["n"] for t in timeline), default=1) or 1
    recent = store.recent(limit=40)

    # kind 分布条
    bars = []
    for kind in ("user_pref", "env_fact", "decision", "pitfall", "command", "error"):
        n = by_kind.get(kind, 0)
        pct = n / total * 100 if total else 0
        bars.append(f"""
        <div class="bar-row"><span class="bar-label">{KIND_ZH[kind]} ({n})</span>
          <div class="bar-track"><div class="bar-fill" style="width:{pct:.1f}%;background:{KIND_COLORS[kind]}"></div></div></div>""")

    tl_bars = ""
    mx = max_day
    for t in timeline:
        h = int(t["n"] / mx * 56) if mx else 0
        tl_bars += (f'<div class="tl-col" title="{t["day"]}: {t["n"]}">'
                    f'<div class="tl-bar" style="height:{max(h,1) if t["n"] else 2}px"></div>'
                    f'<span class="tl-day">{t["day"][3:]}</span></div>')

    rows = ""
    for r in recent:
        rows += (f'<tr><td class="mono">{_fmt_ts(r["ts"])}</td>'
                 f'<td><span class="kind" style="background:{KIND_COLORS.get(r["kind"],"#888")}22;'
                 f'color:{KIND_COLORS.get(r["kind"],"#888")}">{KIND_ZH.get(r["kind"], r["kind"])}</span></td>'
                 f'<td class="mono src">{html.escape(r["source"])}</td>'
                 f'<td>{html.escape(r["text"][:150])}</td></tr>')

    # 权重表
    w_rows = ""
    for intent, kv in sorted(weights.items()):
        cells = " ".join(f"{k}:<b>{v:.2f}</b>" for k, v in sorted(kv.items()))
        w_rows += f'<tr><td class="mono">{html.escape(intent)}</td><td>{cells}</td></tr>'

    # redis 统计
    rstats = ""
    if redis_stats:
        for k, v in redis_stats.items():
            rstats += f'<div class="chip">{html.escape(k)}: <b>{v}</b></div>'

    gen = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return f"""<!DOCTYPE html>
<html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>上下文记忆引擎 · 仪表盘</title>
<style>
:root {{ color-scheme: dark; }}
body {{ font-family: system-ui,-apple-system,'Segoe UI',sans-serif; background:#0b0f17;
       color:#e5e7eb; margin:0; padding:24px; }}
h1 {{ font-size:20px; margin:0 0 4px; }} h2 {{ font-size:15px; margin:28px 0 10px; color:#9ca3af;
     border-bottom:1px solid #1f2937; padding-bottom:6px; }}
.sub {{ color:#6b7280; font-size:12px; margin-bottom:18px; }}
.grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(170px,1fr)); gap:12px; }}
.card {{ background:#111827; border:1px solid #1f2937; border-radius:10px; padding:14px; }}
.card .num {{ font-size:26px; font-weight:700; }} .card .lbl {{ color:#6b7280; font-size:12px; }}
.bar-row {{ display:flex; align-items:center; gap:10px; margin:6px 0; font-size:13px; }}
.bar-label {{ width:110px; text-align:right; }} .bar-track {{ flex:1; background:#1f2937;
  border-radius:4px; height:14px; overflow:hidden; }}
.bar-fill {{ height:100%; border-radius:4px; }}
.timeline {{ display:flex; gap:3px; align-items:flex-end; height:70px; margin-top:8px; }}
.tl-col {{ flex:1; display:flex; flex-direction:column; align-items:center; gap:4px; }}
.tl-bar {{ width:100%; background:#3b82f6; border-radius:2px 2px 0 0; }}
.tl-day {{ font-size:9px; color:#6b7280; }}
table {{ width:100%; border-collapse:collapse; font-size:12.5px; }}
th,td {{ text-align:left; padding:6px 8px; border-bottom:1px solid #1f2937; }}
th {{ color:#9ca3af; font-weight:600; }} .mono {{ font-family:ui-monospace,monospace; font-size:11.5px; }}
.src {{ color:#6b7280; max-width:180px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }}
.kind {{ padding:1px 8px; border-radius:999px; font-size:11px; }}
.chip {{ background:#111827; border:1px solid #1f2937; border-radius:999px; padding:4px 10px;
  font-size:12px; display:inline-block; margin:3px; }}
.footer {{ color:#4b5563; font-size:11px; margin-top:24px; }}
</style></head><body>
<h1>🧠 上下文记忆引擎 · 仪表盘</h1>
<div class="sub">确定性采集 · 多信号检索 · 预算贪心注入 · 全链路 fail-open</div>
<div class="grid">
  <div class="card"><div class="num">{total}</div><div class="lbl">观测总数</div></div>
  <div class="card"><div class="num">{st.get('unembedded',0)}</div><div class="lbl">未向量化</div></div>
  <div class="card"><div class="num">{len(recent)}</div><div class="lbl">最近观测(≤40)</div></div>
  <div class="card"><div class="num">{'✓' if bridge_ready else '✗'}</div><div class="lbl">语义桥(LanceDB)</div></div>
  <div class="card"><div class="num">{llm_rounds}</div><div class="lbl">LLM 摘要批次数</div></div>
</div>

<h2>事实分布 (by kind)</h2>
<div class="card">{''.join(bars)}</div>

<h2>近 30 天采集时间线</h2>
<div class="card"><div class="timeline">{tl_bars}</div></div>

<h2>Redis 热缓存 (ctxmem:*)</h2>
<div class="card">{rstats if rstats else '<div class="sub">Redis 不可用或未配置 (fail-open)</div>'}</div>

<h2>intent → kind 检索权重</h2>
<div class="card"><table><tr><th>intent</th><th>kind 权重</th></tr>{w_rows}</table></div>

<h2>最近观测</h2>
<div class="card"><table><tr><th>时间</th><th>kind</th><th>来源</th><th>内容</th></tr>{rows}</table></div>
<div class="footer">生成于 {gen} · source of truth: {_PP_DATA_DIR}/context_memory.db · 引擎: {_PP_DATA_DIR}/context_memory.py</div>
</body></html>"""


def write(store, path: Optional[str] = None,
          weights: Optional[Dict] = None, redis_stats: Optional[Dict] = None,
          bridge_ready: bool = False, llm_rounds: int = 0) -> str:
    if path is None:
        path = str(_PP_DATA_DIR / "ctxmem_dashboard.html")
    w = weights if weights is not None else {}
    html_text = render(store, w, redis_stats=redis_stats,
                       bridge_ready=bridge_ready, llm_rounds=llm_rounds)
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(html_text)
        log.info("dashboard written: %s", path)
    except Exception as e:
        log.warning("dashboard write failed (fail-open): %s", e)
    return path


if __name__ == "__main__":
    from context_memory import MemoryStore
    print(write(MemoryStore()))
