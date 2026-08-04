#!/usr/bin/env python3
"""LLM 异步摘要增强 (P2) — 压缩最旧观测, fail-open 保留原文 (ADD-only).

路由: sensenova/deepseek-v4-flash (OpenAI 兼容, 实测可用)
      → mmx MiniMax-M3 (Token Plan 配额, 可能 429) → None (fail-open).
压缩策略: 每 interval 秒取各 kind 最旧一批未压缩观测 → LLM 一句话摘要 →
写入新观测 (meta.llm_summary=true, merged_ids 可回溯), 原文标记 summarized.
原始事实永不删除 (mem0 #5245 铁律), 只做标记 + 摘要。
"""
import os
import json
import time
import logging
import subprocess
import threading
from typing import List, Optional

log = logging.getLogger("ctxmem.llm")

# ---- LLM 路由配置 ----
SENSENOVA_URL = "https://token.sensenova.cn/v1/chat/completions"
SENSENOVA_MODEL = os.environ.get("CTXMEM_LLM_MODEL", "deepseek-v4-flash")
SENSENOVA_KEY = os.environ.get("SENSENOVA_API_KEY", "")

BATCH_SIZE = int(os.environ.get("CTXMEM_LLM_BATCH", "10"))     # 每 kind 每批条数
BATCH_CHARS = int(os.environ.get("CTXMEM_LLM_CHARS", "2400"))  # 每批输入字符上限
SYSTEM_PROMPT = (
    "你是记忆压缩器。把给定的一组原始观测条目压缩成一条精炼的中文摘要, "
    "保留关键事实/命令/踩坑点, 不遗漏重要信息, 不超过150字。只输出摘要本身。"
)


def _sensenova_key() -> str:
    if SENSENOVA_KEY:
        return SENSENOVA_KEY
    try:  # 兜底: pi agent 配置里的 sensenova key
        settings = json.load(open("/root/.pi/agent/settings.json"))
        prov = settings.get("providers", {}).get("sensenova", {})
        return prov.get("apiKey", "")
    except Exception:
        return ""


def llm_summarize(entries: List[str]) -> Optional[str]:
    """多路 LLM 摘要, 全失败返回 None (fail-open)."""
    if not entries:
        return None
    payload = "\n".join(f"- {e}" for e in entries)
    # 路 1: sensenova (OpenAI 兼容)
    key = _sensenova_key()
    if key:
        try:
            import requests
            r = requests.post(SENSENOVA_URL,
                              headers={"Authorization": f"Bearer {key}",
                                       "Content-Type": "application/json"},
                              json={"model": SENSENOVA_MODEL,
                                    "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                                                 {"role": "user", "content": payload}],
                                    "max_tokens": 300},
                              timeout=60)
            if r.status_code == 200:
                out = (r.json().get("choices") or [{}])[0].get("message", {}).get("content", "").strip()
                if out:
                    return out[:600]
            else:
                log.info("sensenova %s (fail-open, try next): %s", r.status_code,
                         (r.text or "")[:80])
        except Exception as e:
            log.info("sensenova failed (fail-open): %s", str(e)[:120])
    # 路 2: mmx MiniMax-M3 (配额可能 429)
    try:
        proc = subprocess.run(
            ["mmx", "text", "chat", "--non-interactive", "--quiet", "--output", "json",
             "--system", SYSTEM_PROMPT, "--message", f"user:{payload}"],
            capture_output=True, text=True, timeout=90)
        if proc.returncode == 0:
            data = json.loads(proc.stdout)
            out = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") \
                  or data.get("content") or data.get("output") or ""
            if out and isinstance(out, str) and out.strip():
                return out.strip()[:600]
            log.info("mmx empty/failed output (fail-open): %.100s", proc.stdout)
        else:
            log.info("mmx rc=%s (fail-open): %.120s", proc.returncode, proc.stderr[:120])
    except Exception as e:
        log.info("mmx failed (fail-open): %s", str(e)[:120])
    return None


class LlmSummarizer:
    """后台压缩线程: 取各 kind 最旧未压缩观测 → LLM 摘要 → 新观测 + 标记."""

    def __init__(self, store, interval: int = 1800):
        self.store = store
        self.interval = interval
        self.rounds = 0
        self._stop = threading.Event()

    def run_once(self) -> int:
        n = 0
        self.rounds += 1
        for kind in ("pitfall", "error", "decision", "user_pref", "env_fact", "command"):
            try:
                rows = self.store.unsummarized(kind, limit=BATCH_SIZE,
                                               max_chars=BATCH_CHARS)
            except Exception:
                continue
            if not rows:
                continue
            summary = llm_summarize([r["text"] for r in rows])
            if not summary:
                continue
            try:
                ok = self.store.insert_summary(kind, summary, [r["id"] for r in rows])
                if ok:
                    n += 1
                    # === H8 修复: 递增 ctxmem_llm_summaries_total 指标 (跨进程 Redis) ===
                    try:
                        import metrics
                        metrics.track_ctxmem_llm_summary()
                    except Exception:
                        pass
                    log.info("llm summary +1 kind=%s merged=%d: %.80s",
                             kind, len(rows), summary)
            except Exception as e:
                log.warning("summary insert failed (fail-open): %s", e)
        return n

    def loop(self):
        log.info("llm summarizer started (interval=%ss)", self.interval)
        while not self._stop.wait(self.interval):
            try:
                n = self.run_once()
                log.info("llm summarize round: +%d summaries", n)
            except Exception as e:
                log.warning("llm summarize round failed (fail-open): %s", e)

    def stop(self):
        self._stop.set()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    from context_memory import MemoryStore
    s = LlmSummarizer(MemoryStore(), interval=1)
    print("run_once →", s.run_once())
