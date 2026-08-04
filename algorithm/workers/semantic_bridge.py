#!/usr/bin/env python3
"""LanceDB 语义桥接 (P2) — research intent 双路召回的第二路.

主链 (context_memory FTS5 关键词) 管"传记" (观测事实);
本模块管"百科" (LanceDB 知识库 4936 chunks), 与 knowledge 栈同源同向量空间:
  - chunks      表 ← Qwen3-Embedding-0.6B (主 embedder)    → embed_query 主
  - chunks_bge  表 ← BAAI/bge-large-zh-v1.5 (副 embedder)  → embed_query_secondary
查询用**同一 embedder**, 保证查询与库在同一向量空间 (跨空间匹配 cos≈0.06, 不可用).

检索: LanceDB top-100 (L2 平扫) → 精确余弦重排 → 阈值门控 → 预算贪心.
任何环节失败 → fail-open 返回空, 不阻塞主链; GPU 模型用 unload_after=True 即用即走.
"""
import os
import sys
import json
import time
import logging
import threading
from pathlib import Path
from typing import List, Dict, Optional

log = logging.getLogger("ctxmem.bridge")

LANCEDB_PATH = os.environ.get("CTXMEM_LANCEDB", "/root/data/lancedb")
KNOWLEDGE_SRC = "/root/knowledge/src"
PRIMARY_TABLE = "chunks"          # Qwen3-Embed 主
SECONDARY_TABLE = "chunks_bge"    # bge-large-zh 副
PRIMARY_THRESHOLD = float(os.environ.get("CTXMEM_SEM_THRESH", "0.32"))
SECONDARY_THRESHOLD = float(os.environ.get("CTXMEM_SEM_THRESH_BGE", "0.42"))
TOP_K = int(os.environ.get("CTXMEM_SEM_TOP_K", "4"))
RERANK_POOL = int(os.environ.get("CTXMEM_SEM_POOL", "100"))

_import_lock = threading.Lock()
_imported = False


def _ensure_knowledge_path():
    global _imported
    if _imported:
        return
    with _import_lock:
        if _imported:
            return
        if KNOWLEDGE_SRC not in sys.path:
            sys.path.insert(0, KNOWLEDGE_SRC)
        _imported = True


class SemanticBridge:
    """知识库语义召回 (只读, 无副作用). 惰性加载 GPU embedder, fail-open."""

    def __init__(self, path: str = LANCEDB_PATH, top_k: int = TOP_K,
                 primary_threshold: float = PRIMARY_THRESHOLD,
                 secondary_threshold: float = SECONDARY_THRESHOLD):
        self.path = path
        self.top_k = top_k
        self.primary_threshold = primary_threshold
        self.secondary_threshold = secondary_threshold
        self._db = None
        self._tables: Dict[str, object] = {}
        self._lock = threading.RLock()
        # === H1 修复 (2026-08-04): 失败状态跨重启持久化 ===
        # 原 _failed 只存在内存, 重启后重复撞墙 (LanceDB 坏了仍反复去 connect)。
        # 落盘到 /root/data/semantic_bridge.failed (flag 文件), 启动检查存在 → 直接 fail-open,
        # 避免热路径反复冲错。默认 TTL 1 小时, 超过后重试一次 (给运维恢复机会)。
        self._fail_flag = Path(os.environ.get(
            "CTXMEM_SEM_FAIL_FLAG",
            str(Path(LANCEDB_PATH).parent / "semantic_bridge.failed")))
        try:
            if self._fail_flag.exists():
                age_s = time.time() - self._fail_flag.stat().st_mtime
                if age_s < 3600:
                    self._failed = True
                    log.info("semantic_bridge fail-flag persists (age=%ds), skip connect", int(age_s))
                else:
                    log.info("semantic_bridge fail-flag expired (%ds), retry", int(age_s))
                    try:
                        self._fail_flag.unlink()
                    except OSError:
                        pass
                    self._failed = False
            else:
                self._failed = False
        except Exception:
            self._failed = False

    def _mark_failed(self) -> None:
        """记录本次失败到磁盘 (避免重启后重撞)。TTL 1h。"""
        self._failed = True
        try:
            self._fail_flag.parent.mkdir(parents=True, exist_ok=True)
            self._fail_flag.write_text(
                json.dumps({"ts": time.time(), "path": self.path}))
        except Exception:
            pass

    # ---- 惰性连接 ----
    def _connect(self) -> bool:
        if self._failed:
            return False
        try:
            if self._db is None:
                import lancedb
                self._db = lancedb.connect(self.path)
            for name in (PRIMARY_TABLE, SECONDARY_TABLE):
                if name not in self._tables and name in self._db.table_names():
                    self._tables[name] = self._db.open_table(name)
            return bool(self._tables)
        except Exception as e:
            self._mark_failed()
            log.warning("semantic bridge unavailable (fail-open, persisted): %s", e)
            return False

    @property
    def ready(self) -> bool:
        """廉价就绪检查 (不加载 GPU 模型)."""
        if self._failed:
            return False
        try:
            import lancedb
            db = lancedb.connect(self.path)
            names = db.table_names()
            return PRIMARY_TABLE in names or SECONDARY_TABLE in names
        except Exception:
            return False

    # ---- 单表: top-100 cosine → 精确余弦重排 ----
    def _search_table(self, table_name: str, query_vec, k: int) -> List[Dict]:
        tbl = self._tables.get(table_name)
        if tbl is None:
            return []
        import numpy as np
        # 直接用 cosine metric 取 top-N (L2 平扫的 top-100 不一定含真正的 cosine top-K)
        rows = tbl.search(query_vec.tolist()).metric("cosine").limit(RERANK_POOL).to_list()
        hits = []
        q = np.asarray(query_vec, dtype=np.float32)
        for r in rows:
            v = np.asarray(r["vector"], dtype=np.float32)
            qn = float(np.linalg.norm(q)); vn = float(np.linalg.norm(v))
            if qn < 1e-9 or vn < 1e-9:
                continue
            cos = float(np.dot(q, v) / (qn * vn))
            hits.append({"cos": cos, "row": r})
        hits.sort(key=lambda h: h["cos"], reverse=True)
        return hits[:k]

    # ---- 双路召回 + 合并去重 ----
    def recall(self, query: str, k: int = None,
               unload_after: bool = True) -> List[Dict]:
        """返回 [{'title','source','content','score','tokens'}] 按 cos 降序.

        unload_after=True (默认): 编码完即释放 GPU (Qwen3-Embed ~1.2GB + bge-large ~1.3GB),
        让单次召回的显存峰值而非平均, 与 sync/rerank 共享卡时不冲突.
        False: 模型常驻, 适合 batch 调用.
        Fail-open: 释放失败不抛, 只 warn 一次 (避免刷屏)."""
        k = k or self.top_k
        if not query.strip():
            return []
        if not self._connect():
            return []
        results: List[Dict] = []
        try:
            _ensure_knowledge_path()
            # === Phase 2 T7: 主路动态选优 (selector) ===
            try:
                from lancedb_embedder_selector import get_selector as _get_sel
                _sel_choice = _get_sel().choice().primary
            except Exception:
                _sel_choice = "qwen3"  # fallback
            _primary_table = PRIMARY_TABLE if _sel_choice == "qwen3" else SECONDARY_TABLE
            _primary_threshold = (self.primary_threshold if _sel_choice == "qwen3"
                                   else self.secondary_threshold)
            _primary_use_first = (_sel_choice == "qwen3")
            # 主路: 即用即走 (默认) vs 常驻 (batch)
            if unload_after:
                q1 = _embed_with_unload(query, primary=_primary_use_first)
            else:
                if _primary_use_first:
                    from knowledge.embedder import embed_query
                    q1 = embed_query(query)
                else:
                    from knowledge.embedder_secondary import embed_query_secondary
                    q1 = embed_query_secondary(query)
            primary_cosines: List[float] = []
            for h in self._search_table(_primary_table, q1, k):
                if h["cos"] >= _primary_threshold:
                    primary_cosines.append(h["cos"])
                    results.append(self._entry(h, _primary_table))
            # 副路: 另一路 (永远跑, 用来给 selector 提供对照数据)
            _secondary_table = SECONDARY_TABLE if _sel_choice == "qwen3" else PRIMARY_TABLE
            _secondary_threshold = (self.secondary_threshold if _sel_choice == "qwen3"
                                     else self.primary_threshold)
            secondary_cosines: List[float] = []
            try:
                q2 = _embed_with_unload(query, primary=not _primary_use_first)
                for h in self._search_table(_secondary_table, q2, k):
                    if h["cos"] >= _secondary_threshold:
                        secondary_cosines.append(h["cos"])
                        results.append(self._entry(h, _secondary_table))
            except Exception as e:
                log.debug("secondary embed unavailable (fail-open): %s", e)
            # === Phase 2 T7: observe → selector (反馈窗口统计) ===
            try:
                from lancedb_embedder_selector import get_selector as _get_sel
                _get_sel().observe(
                    primary_hits=len(primary_cosines),
                    primary_avg_cos=sum(primary_cosines) / len(primary_cosines) if primary_cosines else 0.0,
                    secondary_hits=len(secondary_cosines),
                    secondary_avg_cos=sum(secondary_cosines) / len(secondary_cosines) if secondary_cosines else 0.0,
                )
            except Exception:
                pass
            # 去重 (同 title+content) + 降序 + 截断
            seen, merged = set(), []
            for r in sorted(results, key=lambda r: r["score"], reverse=True):
                key = f"{r['source']}|{r['title'][:40]}|{r['content'][:60]}"
                if key in seen:
                    continue
                seen.add(key)
                merged.append(r)
            return merged[:k]
        except Exception as e:
            log.warning("semantic recall failed (fail-open): %s", e)
            return []

    @staticmethod
    def _entry(h: Dict, table: str) -> Dict:
        row = h["row"]
        content = str(row.get("content") or "")[:500]
        try:
            meta = json.loads(row.get("meta") or "{}")
        except Exception:
            meta = {}
        title = str(row.get("title") or meta.get("title") or row.get("source") or table)
        source = str(row.get("source") or table)
        return {"kind": "knowledge", "title": title, "source": source,
                "content": content, "score": round(h["cos"], 4),
                "tokens": _est_tokens(f"{title}\n{content}")}

    # ---- 注入块 (预算贪心, 与主链同一把尺子) ----
    def inject(self, query: str, budget_tokens: int = 400,
               unload_after: bool = True) -> str:
        hits = self.recall(query, unload_after=unload_after)
        if not hits:
            return ""
        chosen, used = [], 0
        for h in sorted(hits, key=lambda h: h["score"] / max(h["tokens"], 1), reverse=True):
            if used + h["tokens"] <= budget_tokens:
                chosen.append(h)
                used += h["tokens"]
            if len(chosen) >= self.top_k:
                break
        if not chosen:
            return ""
        lines = ["<knowledge>",
                 "<!-- 语义桥接: LanceDB 知识库双路召回, 与记忆块互补 (百科≠传记) -->"]
        for h in sorted(chosen, key=lambda h: h["score"], reverse=True):
            lines.append(f"- [{h['source']}] (cos={h['score']}, {h['tokens']}tok) "
                         f"**{h['title'][:80]}**: {h['content'][:260]}")
        lines.append(f"<!-- {len(chosen)} chunks / ~{sum(h['tokens'] for h in chosen)} tok / budget {budget_tokens} -->")
        lines.append("</knowledge>")
        return "\n".join(lines)


# === P2 补丁: 即用即走的 embed, 避免 GPU 模型长驻 ===
def _embed_with_unload(query: str, primary: bool):
    """编码一次后立即释放 GPU. 主/副 embedder 各自独立处理."""
    if primary:
        from knowledge.embedder import embed as _embed
    else:
        from knowledge.embedder_secondary import embed_secondary as _embed
    try:
        # embed(texts) 接受 list, 我们只传一个; use_cache=True 复用哈希缓存
        vecs = _embed([query], use_cache=True, unload_after=True)
        return vecs[0]
    except TypeError:
        # 副 embedder 旧签名可能没有 unload_after, fallback (同样即用即走)
        if not primary:
            from knowledge.embedder_secondary import embed_query_secondary
            return embed_query_secondary(query, unload_after=True)
        raise


# 独立 token 估计 (与 context_memory.est_tokens 一致; 惰性导入避免环依赖)
def _est_tokens(text: str) -> int:
    try:
        from context_memory import est_tokens
        return est_tokens(text)
    except Exception:
        cjk = sum(1 for c in text if '\u4e00' <= c <= '\u9fff')
        return max(1, int(len(text) / 3.5 + cjk * 0.5))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    b = SemanticBridge()
    print("ready:", b.ready)
    for q in sys.argv[1:] or ["如何用 redis 做热缓存", "Wayland 桌面截图工具"]:
        print(f"\n== {q} ==")
        block = b.inject(q, budget_tokens=400)
        print(block[:1500] if block else "(no hits above threshold)")
