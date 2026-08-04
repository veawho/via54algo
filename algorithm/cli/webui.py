#!/usr/bin/env python3
"""via54algo webui — 轻量 Web 配置界面 (借鉴 openclaw Control UI / hermes Web SPA).

特点:
  - FastAPI + uvicorn (已在 requirements.txt 中作为可选依赖)
  - 单页应用 (vanilla JS, 无 CDN, 无构建链, 适合内网/SSH 转发)
  - API:
      GET  /api/sections        列出全部 section + 字段 schema + 当前值
      GET  /api/current         列出当前所有 section 实际值 (masked secrets)
      POST /api/apply           {section, key, value} → 写盘
      POST /api/reload          重新读盘
      GET  /api/health          健康检查
      GET  /                    返回单页 HTML
  - 默认端口 8765 (可由 VIA54_WEBUI_PORT 覆盖)
  - 仅监听 127.0.0.1 (安全: 默认不暴露到 0.0.0.0)

用法:
  via54algo webui                  # 启动 (默认 127.0.0.1:8765)
  via54algo webui --host 0.0.0.0   # 暴露给局域网 (慎用)
  via54algo webui --port 9000
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

from _config_schema import (  # type: ignore
    SECTIONS, Section, Field, load_current, apply_change,
)


# ---------------------------------------------------------------------------
# HTML / JS (single-page, no CDN, no build)
# ---------------------------------------------------------------------------

INDEX_HTML = """<!doctype html>
<html lang="zh">
<head>
<meta charset="utf-8" />
<title>via54algo webui</title>
<meta name="viewport" content="width=device-width, initial-scale=1" />
<style>
  :root {
    --bg: #0f172a; --panel: #1e293b; --border: #334155;
    --text: #e2e8f0; --muted: #94a3b8;
    --accent: #60a5fa; --ok: #34d399; --warn: #fbbf24; --err: #f87171;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font: 14px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif;
         background: var(--bg); color: var(--text); }
  .app { display: grid; grid-template-columns: 240px 1fr; height: 100vh; }
  .sidebar { background: var(--panel); border-right: 1px solid var(--border);
             padding: 16px 0; overflow-y: auto; }
  .sidebar h1 { font-size: 16px; padding: 0 16px; margin: 0 0 12px; color: var(--accent); }
  .sidebar .sec { padding: 10px 16px; cursor: pointer; border-left: 3px solid transparent; }
  .sidebar .sec:hover { background: rgba(96,165,250,.08); }
  .sidebar .sec.active { background: rgba(96,165,250,.15); border-left-color: var(--accent); }
  .sidebar .sec small { display: block; color: var(--muted); font-size: 11px; margin-top: 2px; }
  .main { padding: 24px 32px; overflow-y: auto; }
  .main h2 { margin: 0 0 8px; }
  .main .desc { color: var(--muted); margin-bottom: 20px; }
  .group { margin: 16px 0; }
  .group h3 { font-size: 12px; text-transform: uppercase; color: var(--accent);
              letter-spacing: .05em; margin: 0 0 8px; }
  .field { display: grid; grid-template-columns: 220px 1fr; gap: 8px 12px;
           align-items: center; padding: 8px 0; border-bottom: 1px solid var(--border); }
  .field label { font-weight: 500; }
  .field .help { font-size: 11px; color: var(--muted); grid-column: 2; margin-top: 4px; }
  .field input, .field select { background: var(--panel); border: 1px solid var(--border);
             color: var(--text); padding: 6px 10px; border-radius: 4px; font-size: 13px; }
  .field input[type=password] { font-family: monospace; }
  .field input:focus, .field select:focus { outline: 1px solid var(--accent); }
  .actions { display: flex; gap: 8px; margin-top: 16px; }
  button { background: var(--accent); color: #0f172a; border: 0; padding: 8px 16px;
           border-radius: 4px; cursor: pointer; font-weight: 500; }
  button.secondary { background: var(--panel); color: var(--text); border: 1px solid var(--border); }
  button:hover { opacity: .85; }
  .toast { position: fixed; bottom: 16px; right: 16px; padding: 12px 16px;
           border-radius: 4px; background: var(--panel); border: 1px solid var(--border);
           max-width: 400px; }
  .toast.ok { border-color: var(--ok); }
  .toast.err { border-color: var(--err); }
  .toast.warn { border-color: var(--warn); }
  .badge { font-size: 11px; padding: 2px 6px; border-radius: 3px;
           background: rgba(96,165,250,.2); color: var(--accent); margin-left: 8px; }
  .current { font-size: 11px; color: var(--muted); margin-top: 4px; }
</style>
</head>
<body>
<div class="app">
  <div class="sidebar">
    <h1>via54algo webui</h1>
    <div id="sections"></div>
    <div style="padding: 16px; color: var(--muted); font-size: 11px;">
      借鉴 openclaw Control UI / hermes Web<br/>
      Vanilla JS · 无 CDN · 无构建链
    </div>
  </div>
  <div class="main">
    <div id="content"><p>加载中...</p></div>
    <div class="actions">
      <button onclick="reloadAll()">↻ 重新加载</button>
      <button onclick="saveAll()">💾 保存全部</button>
    </div>
  </div>
</div>
<div id="toast" class="toast" style="display:none"></div>
<script>
const SECTIONS = [];
let CURRENT = {};
let EDITS = {};

async function api(path, opts = {}) {
  const r = await fetch(path, {
    method: opts.method || "GET",
    headers: {"Content-Type": "application/json"},
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  if (!r.ok) throw new Error(`${r.status} ${await r.text()}`);
  return r.json();
}

function toast(msg, kind = "ok") {
  const t = document.getElementById("toast");
  t.textContent = msg;
  t.className = "toast " + kind;
  t.style.display = "block";
  setTimeout(() => t.style.display = "none", 3500);
}

function renderSidebar() {
  const el = document.getElementById("sections");
  el.innerHTML = SECTIONS.map((s, i) =>
    `<div class="sec ${i === activeIdx ? "active" : ""}" onclick="setActive(${i})">
       <div>${s.icon} ${s.title}</div>
       <small>${s.name}</small>
     </div>`
  ).join("");
}

let activeIdx = 0;
function setActive(i) {
  activeIdx = i;
  renderSidebar();
  renderMain();
}

function fieldInput(secName, f, val) {
  const cur = CURRENT[secName]?.[f.key] || "";
  let html = "";
  if (f.kind === "secret") {
    const masked = cur ? "*".repeat(Math.min(cur.length, 12)) + ` (${cur.length} chars)` : "(unset)";
    html = `<input type="password" value="" placeholder="${masked}" onchange="onEdit('${secName}','${f.key}', this.value)" />
            <div class="current">current: ${masked}</div>`;
  } else if (f.kind === "choice") {
    html = `<select onchange="onEdit('${secName}','${f.key}', this.value)">
              ${(f.choices || []).map(c => `<option value="${c}" ${c === val ? "selected" : ""}>${c}</option>`).join("")}
            </select>`;
  } else if (f.kind === "int") {
    html = `<input type="number" value="${val || ""}" onchange="onEdit('${secName}','${f.key}', this.value)" />`;
  } else {
    html = `<input type="text" value="${val || ""}" placeholder="${f.default || ""}" onchange="onEdit('${secName}','${f.key}', this.value)" />`;
  }
  return html;
}

function onEdit(sec, key, val) {
  EDITS[sec] = EDITS[sec] || {};
  EDITS[sec][key] = val;
}

function renderMain() {
  const sec = SECTIONS[activeIdx];
  const cur = CURRENT[sec.name] || {};
  const ed = EDITS[sec.name] || {};
  let html = `<h2>${sec.icon} ${sec.title}</h2>
              <p class="desc">${sec.description}</p>`;
  const groups = {};
  for (const f of sec.fields) (groups[f.group] = groups[f.group] || []).push(f);
  for (const [gname, fs] of Object.entries(groups)) {
    html += `<div class="group"><h3>${gname}</h3>`;
    for (const f of fs) {
      const val = ed[f.key] !== undefined ? ed[f.key] : cur[f.key] || "";
      html += `<div class="field">
                 <label>${f.label} <span class="badge">${f.kind}</span></label>
                 ${fieldInput(sec.name, f, val)}
                 ${f.help ? `<div class="help">${f.help}</div>` : ""}
               </div>`;
    }
    html += `</div>`;
  }
  document.getElementById("content").innerHTML = html;
}

async function reloadAll() {
  try {
    const data = await api("/api/current");
    CURRENT = data.sections;
    EDITS = {};
    renderSidebar();
    renderMain();
    toast("已重新加载", "ok");
  } catch (e) {
    toast("加载失败: " + e.message, "err");
  }
}

async function saveAll() {
  let count = 0;
  try {
    for (const secName of Object.keys(EDITS)) {
      for (const [key, val] of Object.entries(EDITS[secName])) {
        await api("/api/apply", {method: "POST", body: {section: secName, key, value: val}});
        count++;
      }
    }
    EDITS = {};
    await reloadAll();
    toast(`✓ 保存 ${count} 个字段`, "ok");
  } catch (e) {
    toast("保存失败: " + e.message, "err");
  }
}

async function init() {
  try {
    const data = await api("/api/sections");
    SECTIONS.length = 0;
    SECTIONS.push(...data.sections);
    await reloadAll();
  } catch (e) {
    document.getElementById("content").innerHTML = `<p style="color: var(--err)">初始化失败: ${e.message}</p>`;
  }
}

init();
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# FastAPI app factory
# ---------------------------------------------------------------------------

def _make_app() -> Any:
    try:
        from fastapi import FastAPI, HTTPException
        from fastapi.responses import HTMLResponse, JSONResponse
    except ImportError as e:
        raise RuntimeError(f"fastapi not installed: {e}. pip install fastapi uvicorn") from e

    app = FastAPI(title="via54algo webui", version="0.5.0")

    @app.get("/", response_class=HTMLResponse)
    async def index():
        return INDEX_HTML

    @app.get("/api/health")
    async def health():
        return {"status": "ok", "service": "via54algo-webui", "version": "0.5.0"}

    @app.get("/api/sections")
    async def sections():
        return {
            "sections": [
                {
                    "name": s.name, "title": s.title, "icon": s.icon,
                    "description": s.description,
                    "fields": [
                        {
                            "key": f.key, "label": f.label, "kind": f.kind,
                            "help": f.help, "default": f.default,
                            "choices": f.choices_callable() if f.choices_callable else f.choices,
                            "group": f.group, "target": f.target,
                        }
                        for f in s.fields
                    ],
                }
                for s in SECTIONS
            ],
        }

    @app.get("/api/current")
    async def current():
        cur = load_current()
        # Mask secrets for display
        masked: Dict[str, Dict[str, str]] = {}
        for sec in SECTIONS:
            masked[sec.name] = {}
            for f in sec.fields:
                v = cur.get(sec.name, {}).get(f.key, "")
                if f.kind == "secret" and v:
                    masked[sec.name][f.key] = "*" * min(len(v), 12) + f" ({len(v)} chars)"
                else:
                    masked[sec.name][f.key] = v
        return {"sections": masked}

    @app.post("/api/apply")
    async def apply(body: Dict[str, Any]):
        section = body.get("section", "")
        key = body.get("key", "")
        value = str(body.get("value", ""))
        if not section or not key:
            raise HTTPException(400, "section and key required")
        actions = apply_change(section, key, value)
        if "error" in actions:
            raise HTTPException(400, actions["error"])
        return {"ok": True, "actions": actions}

    @app.post("/api/reload")
    async def reload():
        return {"ok": True}

    return app


# ---------------------------------------------------------------------------
# CLI entry
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="via54algo webui",
        description="轻量 Web 配置界面 (默认 127.0.0.1:8765)",
    )
    p.add_argument("--host", default="127.0.0.1", help="绑定地址 (default: 127.0.0.1)")
    p.add_argument("--port", type=int, default=0,
                   help="端口 (default: VIA54_WEBUI_PORT 或 8765)")
    p.add_argument("--reload", action="store_true", help="启用 uvicorn 自动重载 (dev)")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    # 默认端口解析
    if args.port == 0:
        try:
            from _config_schema import _all_env_sources  # type: ignore
            env = _all_env_sources()
            args.port = int(env.get("VIA54_WEBUI_PORT", "8765"))
        except Exception:
            args.port = 8765

    try:
        import uvicorn  # noqa: F401
    except ImportError:
        print("[via54algo webui] uvicorn not installed.", file=sys.stderr)
        print("  install: pip install uvicorn", file=sys.stderr)
        return 1

    app = _make_app()
    print(f"via54algo webui → http://{args.host}:{args.port}")
    print("  Ctrl-C to stop.")
    print(f"  sections loaded: {len(SECTIONS)} ({', '.join(s.name for s in SECTIONS)})")
    import uvicorn
    uvicorn.run(app, host=args.host, port=args.port, log_level="info", reload=args.reload)
    return 0


if __name__ == "__main__":
    sys.exit(main())
