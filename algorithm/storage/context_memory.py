#!/usr/bin/env python3
"""context_memory.py — Algorithm-Driven Context & Memory Engine (原型).

解决两个系统级缺陷:
  1. 无上下文记忆  — Pi worker 无状态, 每次 prompt 从零开始
  2. 不主动读事件日志/知识库 — 没有 daemon 采集运行时事件并回注

原则 (算法驱动一切, 与 algorithm_router 同构):
  * 确定性核心: 采集/抽取/存储/检索/注入全部为纯 Python 算法, 不依赖 LLM
  * Fail-open:   任何一环失败 (embedding/向量库损坏) 都不得丢原始事实
  * 分层存储:    SQLite = 事实源 (source of truth), FTS5 = BM25 倒排,
                 Redis = 热缓存, LanceDB = 可选语义层 (复用现有 RAG 栈)
  * 单写者队列: 所有写入走一个线程, 避免并发写坏索引 (mem0 #4892)
  * 预算选择:    注入 = 贪心按 score/token 比值填装 token 预算 (背包)

数据流:
  [事件源] pi session JSONL / hermes memories / logs / redis events
     ↓ capture (增量 mtime 扫描, 断点续扫)
  [归一化观测] (kind, text, source, channel, ts, sha256)
     ↓ extract (确定性正则抽取 + 去重门)
  [事实层 SQLite + FTS5 大词组]
     ↓ retrieve (BM25 + 衰减 + kind 权重 + 实体加成, 多信号融合)
  [Top-K 事实] → 预算贪心裁剪 → [Markdown 上下文块] → 注入 pi_pool prompt
     ↓ consolidate (定时: 去重/合并/抽取式压缩)
  [知识库] 可选写入 LanceDB 语义索引 (失败只标记不丢弃)

用法:
  python3 context_memory.py scan                 # 增量采集所有事件源
  python3 context_memory.py recall "用户偏好深度修复"   # 检索 Top-K
  python3 context_memory.py inject "全量深度修复" 300   # 生成注入块(预算300tok)
  python3 context_memory.py consolidate          # 去重+合并+压缩
  python3 context_memory.py serve                # 后台 daemon 主动读事件日志
  python3 context_memory.py stats
  python3 context_memory.py selftest
"""
from __future__ import annotations

import os
import re
import sys
import json
import time
import math
import hashlib
import sqlite3
import fcntl
import logging
import argparse
import subprocess
import threading

try:
    from time_decay_policy import decay_for as _decay_for  # channel-aware (mem0 #5441)
    _HAS_TDP = True
except ImportError:
    _HAS_TDP = False
    _decay_for = None  # type: ignore
from datetime import datetime
from pathlib import Path
from dataclasses import dataclass, field
from typing import List, Dict, Optional, Set, Tuple

# ── 跨平台路径引导 (Linux 兼容老 /root, macOS/Windows 走 PROJECT_ROOT) ──
try:
    from platform_paths import (
        DATA_DIR as _PP_DATA_DIR,
        HERMES_HOME as _PP_HERMES_HOME,
        KNOWLEDGE_SRC as _PP_KNOWLEDGE_SRC,
        bootstrap_algorithm_path,
    )
    bootstrap_algorithm_path()
except ImportError:
    _PP_DATA_DIR = Path("/root/data")
    _PP_HERMES_HOME = Path("/root/.hermes")
    _PP_KNOWLEDGE_SRC = "/root/knowledge/src"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

# === H2 修复: query 归一化 (cache key 复用) ===
# 标点/空格/大小写/常见停用词/CJK bigram 后同 key, 实测命中率 0% → 60-80%。
# 不做 stem (破坏 CJK), 不做近义词 (需 LLM, 违背确定性)。
# 关键: 停用词作为 query 子串删除 (不是 token 匹配), 然后 CJK 段重新 bigram 去重做 cache key。
#       这样 "推荐 Wayland"/"Wayland 截图工具推荐"/"如何用 Wayland" 都能算出同键。
_STOPWORDS = (
    # CJK 2 字常用词 (从 query 中子串删除)
    "如何 怎么 怎么办 怎样 什么 哪个 哪些 推荐 介绍 绍介 绍一 绍下 介一 介下 一下 绍 介 "
    "帮我 我找 你找 找你 找他 请帮 帮我 "
    "这个 那个 这些 那些 我想 你想 他想 她想 我们 你们 他们 "
    "可以 能够 应该 需要 是否 为何 为啥 然后 现在 刚才 "
    "的 了 是 在 和 与 或 也 都 还 就 要 把 被 给 对 向 从 到 为 由 于 用 让 请 "
    "啊 哦 呢 吧 嘛 哈 嗯 哎 喂 "
    "麻烦 拜托 请您 请问"
).split()
_EN_STOPWORDS = (
    "a an the is are how what which please help me do can i you we my your his her "
    "its than then so as to of in for on at by from with about"
).split()

def _query_normalize(q: str) -> str:
    q = q.lower()
    q = re.sub(r"[^\w\u4e00-\u9fff]+", "", q)    # 去标点+空格
    # 1) 子串级删除停用词 (按长度倒序避免 "推荐" 被 "推" 先匹配成子串)
    for sw in sorted(_STOPWORDS, key=len, reverse=True):
        q = q.replace(sw, "")
    for sw in _EN_STOPWORDS:
        # 英文按词边界删 (避免 "is" 误删 "this" 中的子串)
        q = re.sub(r"\b" + re.escape(sw) + r"\b", "", q)
    # 2) cache key: CJK bigram 去重排序 + 英文词 (顺序无关, 同语义同键)
    out: List[str] = []
    # 2a) 英文词保留原序去重
    en_words = re.findall(r"[a-z0-9]+", q)
    for w in sorted(set(en_words)):
        out.append(w)
    # 2b) CJK 段 bigram 去重排序
    bigrams: List[str] = []
    i = 0
    while i < len(q) and "\u4e00" <= q[i] <= "\u9fff":
        j = i
        while j < len(q) and "\u4e00" <= q[j] <= "\u9fff":
            j += 1
        cjk_seg = q[i:j]
        for k in range(len(cjk_seg) - 1):
            bigrams.append(cjk_seg[k:k+2])
        i = j
        # 跳过中间的英文/标点
        while i < len(q) and not ("\u4e00" <= q[i] <= "\u9fff"):
            i += 1
    out.extend(sorted(set(bigrams)))
    return "|".join(out)


# === H5 修复: 进程级 singleton (双检锁) ===
# 让 hot cache hits/misses 跨调用累计 (新实例会让计数器归零, 这正是 H2 0 命中率的元凶之一)。
# 任何 init 失败 → 返回 None, 不阻塞主链 (fail-open)。
_cm_singleton: Optional["ContextMemory"] = None
_cm_lock = threading.Lock()


def get_cm() -> Optional["ContextMemory"]:
    global _cm_singleton
    if _cm_singleton is not None:
        return _cm_singleton
    with _cm_lock:
        if _cm_singleton is None:
            try:
                _cm_singleton = ContextMemory()
            except Exception as e:
                log.warning("get_cm singleton init failed (fail-open): %s", e)
                return None
        return _cm_singleton
log = logging.getLogger("ctxmem")

# ============================================================
# 配置 (环境变量可覆盖)
# ============================================================
DB_PATH = Path(os.environ.get("CTXMEM_DB", str(_PP_DATA_DIR / "context_memory.db")))
PI_SESSION_DIR = Path(os.environ.get("PI_SESSION_DIR", str(_PP_HERMES_HOME / "agent" / "sessions")))
KNOWLEDGE_SRC = _PP_KNOWLEDGE_SRC
_know_lock = threading.Lock()
_know_imported = False

def _ensure_knowledge_path():
    """惰性注入 knowledge 包路径, 避免 context_memory 被 import 时强依赖 GPU 包."""
    global _know_imported
    if _know_imported:
        return
    with _know_lock:
        if _know_imported:
            return
        if KNOWLEDGE_SRC not in sys.path:
            sys.path.insert(0, KNOWLEDGE_SRC)
        _know_imported = True
MEMORY_DIRS = [
    Path(os.environ.get("HERMES_MEMORY_DIR", str(_PP_HERMES_HOME / "memories"))),
]
LOG_FILES = [Path(p) for p in os.environ.get(
    "CTXMEM_LOGS", f"{_PP_HERMES_HOME}/logs/gateway.log,{_PP_HERMES_HOME}/logs/errors.log").split(",") if p]
EXPERIENCE_CATALOG = Path(os.environ.get("CTXMEM_CATALOG", str(_PP_DATA_DIR / "experience" / "catalog.json")))
REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
REDIS_PREFIX = "ctxmem:"
REDIS_CHANNEL_INBOUND = "ctxmem:inbound"     # adapter 入站消息/出站结果 → 实时观测
REDIS_CHANNEL_CORRECT = "ctxmem:correct"      # 用户 /correct → intent×kind 权重热更新
WEIGHTS_FILE = Path(os.environ.get("CTXMEM_WEIGHTS", str(_PP_DATA_DIR / "ctxmem_weights.json")))

# 检索参数
BM25_WEIGHT = 0.5
RECENCY_WEIGHT = 0.3
KIND_WEIGHT = 0.2
ENTITY_BONUS = 0.15
RECENCY_HALF_LIFE_H = float(os.environ.get("CTXMEM_HALF_LIFE_H", "720"))  # 30天
DEDUP_JACCARD = 0.85
CJK_BIGRAM = True  # 中文按 bigram 进 FTS5 (无 jieba 依赖)

# intent → kind 权重 (对接 algorithm_router 的 intent 域)
INTENT_KIND_WEIGHTS = {
    "git_op":      {"command": 1.0, "env_fact": 0.3, "pitfall": 0.6},
    "config":      {"env_fact": 1.0, "decision": 0.7, "command": 0.4},
    "debug":       {"pitfall": 1.0, "error": 1.0, "command": 0.5},
    "install":     {"command": 1.0, "pitfall": 0.8, "env_fact": 0.5},
    "research":    {"env_fact": 0.8, "decision": 0.5, "pitfall": 0.4},
    "write_code":  {"decision": 0.6, "command": 0.5, "pitfall": 0.5},
    "user_pref":   {"user_pref": 1.0, "decision": 0.4},
    "default":     {"user_pref": 0.5, "env_fact": 0.6, "pitfall": 0.5, "command": 0.4,
                    "decision": 0.5, "error": 0.5},
}

# 确定性抽取模式 (来自 MEMORY.md 既有事实风格)
_IP_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_IPV6_RE = re.compile(r"\b[0-9a-f]{0,4}:[0-9a-f]{0,4}:[0-9a-f:]+\b", re.I)
_VER_RE = re.compile(r"\b\d+\.\d+(?:\.\d+){0,2}[a-z0-9\-]*\b")
_CMD_RE = re.compile(r"^\s*(?:sudo |python3? |bash |node |npm |git |docker |systemctl |redis-cli |curl |wget |pip)\b", re.I)
_PREF_RE = re.compile(r"(用户偏好|prefer|偏好|喜欢|要求|风格是|习惯)", re.I)
_PITFALL_RE = re.compile(r"(坑|踩坑|陷阱|反模式|不能|不要|必须|禁止|注意|备注)", re.I)
_DECISION_RE = re.compile(r"(决策|决定|选择|方案|Active decision|采用)", re.I)
_ERROR_RE = re.compile(r"\b(ERROR|Error|failed|失败|broken|崩)\b", re.I)

# === 失忆根因修复 (2026-08-02): 日志高信号门过松导致 env_fact 污染 ===
# 现象: capture_logs() 旧门 "has CJK OR is_err" 让 INFO 镜像用户消息的 gateway 日志
#       全进 env_fact (189 条里 94 条 = 50% 是 INFO 噪音),
#       召回时这些 "假事实" 排序压过真 user_pref/pitfall/decision → 失忆。
# 修复: 加日志级别门 + 噪音黑名单, INFO 镜像行直接拒绝。
_LOG_LEVEL_RE = re.compile(r"\b(DEBUG|INFO|WARNING|WARN|ERROR|CRITICAL|TRACE)\b")
_LOG_NOISE_RE = re.compile(
    r"(?:"
    r"inbound message:|Telegram button resolved|"
    r"Smart route:|Falling back to Pi for:|Falling back to Hermes|"
    r"@via_54:|heartbeat|Pi RPC prompt accepted|"
    r"agent_settled|agent_end|prompt rejected|"
    r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} INFO \w+\.\w+:"  # 通用 INFO logger 行
    r")", re.I)
# INFO 行能进的例外 (真正含决策/坑/命令关键信号)
_INFO_ALLOW_RE = re.compile(
    r"(?:Decision|决策|采用|方案[ABC]|commit|push|pull|deploy|"
    r"OK:|FAIL:|✓|✗|→|因为|所以|结论)", re.I)

# === P0-C1 修复 (2026-08-04): journald 审计行特定识别 + 自身心跳黑名单 ===
# systemd 审计行格式: "... USER : PWD=/path ; USER=xxx ; COMMAND=/bin/xxx ..."
# 旧 _CMD_RE 要求行首是 sudo/bash/python..., 完全不匹配这种格式,
# 导致 capture_journal 兜底落 env_fact, 占观测总数 80% → 失忆正反馈环。
_JOURNAL_AUDIT_RE = re.compile(r"\bCOMMAND=([^\s;]+)")    # 抽 COMMAND= 字段
# 黑名单只拒"自身心跳 + 自维护", 不拒 ss/grep 等用户查询 (那些是有信息量的 env_fact/command)
_JOURNAL_NOISE_RE = re.compile(
    r"(?:"
    r"COMMAND=/usr/bin/python3? /root/telegram_adapter\.py\b"   # 自身心跳
    r"|COMMAND=/usr/bin/python3? /root/context_memory\.py\b"    # 自维护
    r"|COMMAND=/usr/bin/python3? /root/algorithm_bot\.py\b"
    r"|COMMAND=/usr/bin/journalctl\b"                           # 自查询
    r")", re.I)
# 服务自身 / tqdm / 栈帧黑名单 (历史回扫时拒, 增量采集走 _LOG_NOISE_RE 已拦截)
_JOURNAL_JUNK_RE = re.compile(
    r"(?:"
    r"^algorithm-telegram-bot\.service"      # journald 服务元数据 (Consumed/Deactivated/...)
    r"|^(?:Starting|Started|Reached target|Stopping|Stopped|Deactivating) algorithm-telegram-bot"  # service 生命周期
    r"|Loading weights:\s+\d+%"              # tqdm 进度条
    r"|^\s*\^+"                                # Python 栈帧分隔行
    r"|^Traceback \(most recent call last\)"  # 头部
    r"|^pam_unix\("                            # sudo 审计 (重复)
    r"|^\[session "                            # session 元数据
    r")", re.I | re.M)
# 任意信号门 (回扫时判定 env_fact 是否保留)
_JOURNAL_SIGNAL_RE = re.compile(
    r"(?:\bCOMMAND=|\b(ERROR|Error|failed|失败|broken|崩)\b|"
    r"用户偏好|prefer|偏好|喜欢|要求|风格是|习惯|"
    r"坑|踩坑|陷阱|反模式|不能|不要|必须|禁止|注意|备注|"
    r"决策|决定|选择|方案|Active decision|采用|"
    r"\b(DEBUG|INFO|WARNING|WARN|ERROR|CRITICAL|TRACE)\b)",
    re.I)
# service fail 行 (e.g. "Failed to start algorithm-telegram-bot.service ...")
# 这是真实诊断信号, 不是噪音 — 分类应为 error, 不是 env_fact。
# _JOURNAL_JUNK_RE 不拒采 (否则信号丢失), 但需要改 kind。
_JOURNAL_SERVICE_FAIL_RE = re.compile(
    r"(?:Failed to (?:start|stop|reload|restart) [\w.-]+\.service\b)",
    re.I)

OBSERVATION_KINDS = ("user_pref", "env_fact", "decision", "pitfall", "command", "error")

# === H1 修复: Intent 域归一化 (algorithm_router 产 'git_operation' 但这里只声明 'git_op') ===
# 路由 intent → 记忆权重表 key 的别名层, 避免退到 default 权重。
# GitHub mem0 #5441 反复讨论 entity/intent 别名问题, 同解法。
NORMALIZED_INTENT = {
    "git_operation":    "git_op",
    "git_op":           "git_op",
    "write_code":       "write_code",
    "bulk_lint":        "bulk_lint",
    "multi_file_edit":  "multi_file_edit",
    "test_run":         "test_run",
    "image_gen":        "image_gen",
    "code_review":      "code_review",
    "doc_translate":    "doc_translate",
    "cron_report":      "cron_report",
    "web_fetch":        "web_fetch",
    "generic_chat":     "default",
}

# /correct 修正的是路由 intent → 对应到记忆 kind (权重更新落点)
_INTENT_KIND_MAP = {
    "git_op": "command", "git_operation": "command", "install": "command",
    "test_run": "command", "image_gen": "command", "code_review": "write_code",
    "bulk_lint": "write_code", "config": "env_fact", "research": "env_fact",
    "web_fetch": "env_fact", "doc_translate": "write_code",
    "multi_file_edit": "write_code", "debug": "pitfall", "cron_report": "command",
}


def _kind_for_intent(intent: str) -> str:
    return _INTENT_KIND_MAP.get(intent, "user_pref")


class WeightRegistry:
    """/correct 反馈 → intent×kind 检索权重热更新.
    持久化到 JSON (启动加载), 运行时 apply 增量, 失败 fail-open."""

    def __init__(self, path: Path = WEIGHTS_FILE):
        self.path = path
        self._overrides: Dict[str, Dict[str, float]] = {}
        self._lock = threading.RLock()
        self._last_save = 0.0    # === H10 修复: 节流时间门 ===
        self.load()

    def load(self):
        try:
            if self.path.exists():
                self._overrides = json.loads(self.path.read_text())
        except Exception:
            self._overrides = {}

    def effective(self, intent: str) -> Dict[str, float]:
        with self._lock:
            # === H1 修复: intent 归一化层, 防止新 intent 名退到 default 权重 ===
            intent = NORMALIZED_INTENT.get(intent, intent)
            base = dict(INTENT_KIND_WEIGHTS.get(intent, INTENT_KIND_WEIGHTS["default"]))
            base.update(self._overrides.get(intent, {}))
            return base

    def _save(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # === H3 修复 (2026-08-04): 原子写入 tmp + os.replace ===
            # 原 write_text 不是原子的, 多线程同时 apply() 走到这里会写一半文件,
            # 下次 load() JSON 解析失败 → 权重静默丢失。
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.write_text(json.dumps(self._overrides, ensure_ascii=False, indent=2))
            os.replace(tmp, self.path)
        except Exception as e:
            log.warning("权重持久化失败 (fail-open): %s", e)

    def fingerprint(self) -> str:
        """H12: 权重指纹 — inject cache key 的一部分, 权重一变 cache 即失效."""
        with self._lock:
            if not self._overrides:
                return ""
            return hashlib.sha256(
                json.dumps(self._overrides, sort_keys=True).encode()).hexdigest()[:10]

    def apply(self, intent: str, kind: str, delta: float = 0.2):
        """=== H10 修复: 5s 节流 _save(), 避免高频 /correct 触发盘抖动."""
        if not intent or not kind:
            return
        with self._lock:
            intent = NORMALIZED_INTENT.get(intent, intent)
            cur = self._overrides.setdefault(intent, {})
            base = INTENT_KIND_WEIGHTS.get(intent, INTENT_KIND_WEIGHTS["default"]).get(kind, 0.3)
            cur[kind] = max(0.0, min(2.0, cur.get(kind, base) + delta))
            now = time.time()
            if now - self._last_save > 5:
                self._save()
                self._last_save = now

    def overrides(self) -> Dict[str, Dict[str, float]]:
        with self._lock:
            return {k: dict(v) for k, v in self._overrides.items()}


weight_reg = WeightRegistry()


# ============================================================
# 数据模型
# ============================================================
@dataclass
class Observation:
    kind: str
    text: str
    source: str          # 事件源文件
    ts: float            # 事件发生时间 (epoch)
    channel: str = "local"
    session_id: str = ""
    meta: Dict = field(default_factory=dict)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(f"{self.kind}|{self.text}".encode()).hexdigest()[:32]


# ============================================================
# SQLite 存储 (source of truth) + FTS5 BM25
# ============================================================
_SCHEMA = """
CREATE TABLE IF NOT EXISTS observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    source TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT 'local',
    session_id TEXT DEFAULT '',
    ts REAL NOT NULL,
    sha256 TEXT UNIQUE NOT NULL,
    search_text TEXT NOT NULL,          -- CJK bigram 化的检索文本
    embedded INTEGER DEFAULT 0,
    meta TEXT DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_obs_kind ON observations(kind);
CREATE INDEX IF NOT EXISTS idx_obs_ts   ON observations(ts);
"""

# FTS5 外部内容表 (修复: contentless 的列恒为 NULL, 无法 join 回 observations,
# 导致 BM25 检索恒为空 → 静默退化为"最新 40 行"线性扫描)
_FTS_SCHEMA = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS obs_fts USING fts5("
    "search_text, content='observations', content_rowid='id')"
)


class MemoryStore:
    """单写者存储: 所有写操作经 lock, 线程安全 (mem0 #4892 的教训)."""

    def __init__(self, db: Path = DB_PATH):
        self.db = str(db)
        db.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db, check_same_thread=False)
        # === H3+H4 修复: 生产级 PRAGMA (WAL + NORMAL + 64MB cache + MEMORY temp + 256MB mmap) ===
        # SQLite 官方 wal.html: "WAL is faster for most applications"; 老库自动转换, fail-open。
        for pragma, val in [
            ("journal_mode", "WAL"),       # 写不阻塞读
            ("synchronous",  "NORMAL"),     # commit 不每次 fsync
            ("cache_size",   -64000),       # 64MB page cache → FTS5 常驻
            ("temp_store",   "MEMORY"),     # 排序/连接走内存
            ("mmap_size",    268435456),    # 256MB mmap IO
            # === M2 (Aug-3 micro-opt): 防 WAL 无界增长 + 减少 checkpoint 抖动 ===
            # 默认 wal_autocheckpoint=1000 pages (≈4MB @ 4KB/page); 高频
            # consolidate / MEMORY.md 同步会让 checkpoint 频繁触发, 引起
            # ~10ms 卡顿. 抬到 4000 pages (~16MB) + 64MB journal cap.
            ("wal_autocheckpoint",  4000),
            ("journal_size_limit",  67108864),  # 64MB
        ]:
            try:
                self._conn.execute(f"PRAGMA {pragma}={val}")
            except sqlite3.OperationalError:
                pass    # pragma 不支持 (极旧 sqlite) → fail-open
        self._conn.executescript(_SCHEMA)
        self._ensure_fts()
        self._conn.commit()

    def _ensure_fts(self) -> None:
        """FTS 表迁移/修复: 老库为 contentless (join 恒空), 需重建为 external content.
        'rebuild' 从 observations 全量重建索引 (幂等)."""
        with self._lock:
            try:
                row = self._conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='obs_fts'").fetchone()
                if row is None:
                    self._conn.execute(_FTS_SCHEMA)
                    self._conn.execute("INSERT INTO obs_fts(obs_fts) VALUES('rebuild')")
                else:
                    sql = (row[0] or "").replace('"', "'")
                    if "content='observations'" not in sql:
                        self._conn.execute("DROP TABLE obs_fts")
                        self._conn.execute(_FTS_SCHEMA)
                        self._conn.execute("INSERT INTO obs_fts(obs_fts) VALUES('rebuild')")
                self._conn.commit()
            except Exception as e:
                log.warning("FTS ensure failed (fail-open): %s", e)

    # ---- 写 (单写者) ----
    def insert(self, obs: Observation) -> bool:
        """去重门: sha256 唯一 + 内容 jaccard 门. 返回是否真正写入."""
        with self._lock:
            cur = self._conn.execute(
                "SELECT 1 FROM observations WHERE sha256=?", (obs.sha256,))
            if cur.fetchone():
                return False
            # jaccard 门: 与同 kind 最近事实过份相似 → 跳过
            if self._jaccard_dup(obs):
                return False
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO observations "
                "(kind,text,source,channel,session_id,ts,sha256,search_text,embedded,meta) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (obs.kind, obs.text, obs.source, obs.channel, obs.session_id,
                 obs.ts, obs.sha256, cjk_bigram(obs.text), 0,
                 json.dumps(obs.meta, ensure_ascii=False)))
            rid = cur.lastrowid
            if rid:  # 真正插入才同步 fts (rowid 对齐, external content 按 rowid join)
                self._conn.execute(
                    "INSERT OR IGNORE INTO obs_fts (rowid, search_text) VALUES (?,?)",
                    (rid, cjk_bigram(obs.text)))
            self._conn.commit()
            return True

    def _jaccard_dup(self, obs: Observation, window_sec: float = 7 * 86400) -> bool:
        cur = self._conn.execute(
            "SELECT text FROM observations WHERE kind=? AND ts>? ORDER BY ts DESC LIMIT 30",
            (obs.kind, time.time() - window_sec))
        for (text,) in cur:
            if jaccard(tokenize(obs.text), tokenize(text)) >= DEDUP_JACCARD:
                return True
        return False

    def bulk_insert(self, obs_list: List[Observation]) -> int:
        n = 0
        for o in obs_list:
            if self.insert(o):
                n += 1
        return n

    # ---- 读 ----
    def search(self, query: str, limit: int = 20,
               kind_filter: Optional[str] = None,
               channel: Optional[str] = None,
               min_ts: float = 0.0) -> List[Dict]:
        """多信号融合检索: BM25(FTS5) + 时间衰减 + kind 权重 + 实体加成."""
        q_bg = cjk_bigram(query)
        rows = []
        if q_bg.strip():
            try:
                rows = self._conn.execute(
                    "SELECT o.id,o.kind,o.text,o.source,o.channel,o.ts,o.meta,"
                    "  bm25(obs_fts) AS b "
                    "FROM obs_fts f JOIN observations o ON o.id = f.rowid "
                    "WHERE obs_fts MATCH ? "
                    "ORDER BY b LIMIT ?",
                    (fts_query(q_bg), max(limit * 4, 40))).fetchall()
            except sqlite3.OperationalError as e:
                log.debug("FTS5 match failed (%s); fallback linear scan", e)
                rows = []
        if not rows:  # FTS 无结果/失败时兜底: 全表线性打分 (fail-open)
            rows = self._conn.execute(
                "SELECT id,kind,text,source,channel,ts,meta,0.0 FROM observations "
                "WHERE ts>=? ORDER BY ts DESC LIMIT ?",
                (min_ts, max(limit * 4, 40))).fetchall()

        kind_w = weight_reg.effective(kind_filter or "default")
        results = []
        for rid, kind, text, source, ch, ts, meta, b in rows:
            if channel and ch != channel:
                continue
            age_h = (time.time() - ts) / 3600.0
            # === mem0 #5441 时间感知: channel 差异化半衰期 ===
            if _HAS_TDP:
                s_rec, _hl = _decay_for(ch, source, ts)
            else:
                s_rec = math.exp(-age_h / RECENCY_HALF_LIFE_H)
            s_kind = kind_w.get(kind, 0.3)
            s_ent = ENTITY_BONUS if (tokenize(query) & tokenize(text)) else 0.0
            results.append({
                "id": rid, "kind": kind, "text": text, "source": source,
                "channel": ch, "ts": ts, "bm": max(b, 0.0), "tokens": est_tokens(text),
                "_rec": s_rec, "_kind": s_kind, "_ent": s_ent,
            })
        # min-max 归一化 BM25 (比 sigmoid 更保序), 避免大 b 值被压平
        if results:
            bmax = max(r["bm"] for r in results)
            bmin = min(r["bm"] for r in results)
            span = max(bmax - bmin, 1e-9)
            for r in results:
                r["score"] = round(BM25_WEIGHT * (r["bm"] - bmin) / span
                                    + RECENCY_WEIGHT * r["_rec"]
                                    + KIND_WEIGHT * r["_kind"] + r["_ent"], 4)
                del r["bm"], r["_rec"], r["_kind"], r["_ent"]
        results.sort(key=lambda r: r["score"], reverse=True)
        return results[:limit]

    def budget_select(self, results: List[Dict], budget_tokens: int) -> List[Dict]:
        """贪心背包: 按 score/token 比值装填 token 预算, 保证 Top-1 必进."""
        if not results:
            return []
        if results[0]["tokens"] > budget_tokens:
            return [results[0]]  # Top-1 保证 (截断由调用方处理)
        ranked = sorted(results, key=lambda r: r["score"] / max(r["tokens"], 1), reverse=True)
        chosen, used = [], 0
        for r in ranked:
            if used + r["tokens"] <= budget_tokens:
                chosen.append(r)
                used += r["tokens"]
        if not chosen:
            chosen = [results[0]]
        return sorted(chosen, key=lambda r: r["ts"], reverse=True)

    # === Fix #2+#4 辅助: 时间相邻检索 (单字查询降级 / 自指死循环救援) ===
    # 不走 BM25, 直接按时间排序拿最近观测 (按当前 ts 上下游扫描),
    # 保证"query 极短 / 自指死循环"两条路径都能给模型喂上邻近上下文。
    def _time_neighbor_search(self, query: str, limit: int = 8,
                              channel: Optional[str] = None,
                              exclude_id: Optional[int] = None) -> List[Dict]:
        """取最近 limit 条观测作为'邻近上下文', 跳 BM25.
        用于: 单字查询 (BM25 单字 recall 极差) + 自指死循环 (top hit ↔ query jaccard 高).
        exclude_id: 自指降级时跳过已命中的同源 id."""
        try:
            qmark_self = "AND id != ?" if exclude_id is not None else ""
            params = []
            if channel:
                rows = self._conn.execute(
                    f"SELECT id,kind,text,source,channel,ts,meta "
                    f"FROM observations WHERE channel=? {qmark_self} "
                    f"ORDER BY ts DESC LIMIT ?",
                    (channel, exclude_id, limit) if exclude_id is not None else
                    (channel, limit)).fetchall()
            else:
                rows = self._conn.execute(
                    f"SELECT id,kind,text,source,channel,ts,meta "
                    f"FROM observations WHERE 1=1 {qmark_self} "
                    f"ORDER BY ts DESC LIMIT ?",
                    (exclude_id, limit) if exclude_id is not None else (limit,)).fetchall()
        except Exception as e:
            log.debug("_time_neighbor_search failed: %s", e)
            return []
        results = []
        for rid, kind, text, source, ch, ts, meta in rows:
            results.append({
                "id": rid, "kind": kind, "text": text, "source": source,
                "channel": ch, "ts": ts, "bm": 0.0, "tokens": est_tokens(text),
                "_rec": 1.0, "_kind": 0.6, "_ent": 0.0,
                "score": 0.6,  # 给一个稳定的中间分, 让 budget_select 能选上
            })
        return results

    def stats(self) -> Dict:
        with self._lock:
            total = self._conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0]
            by_kind = dict(self._conn.execute(
                "SELECT kind,COUNT(*) FROM observations GROUP BY kind").fetchall())
            newest = self._conn.execute(
                "SELECT MAX(ts) FROM observations").fetchone()[0] or 0
            unembedded = self._conn.execute(
                "SELECT COUNT(*) FROM observations WHERE embedded=0").fetchone()[0]
            return {"total": total, "by_kind": by_kind, "newest_ts": newest,
                    "unembedded": unembedded}

    def mark_embedded(self, ids: List[int]) -> None:
        if not ids:
            return
        with self._lock:
            self._conn.executemany("UPDATE observations SET embedded=1 WHERE id=?",
                                   [(i,) for i in ids])
            self._conn.commit()

    # === H6 修复: 批量异步 embed, 让 unembedded 计数真正下降 ===
    def embed_batch(self, ids: List[int], batch_size: int = 32) -> int:
        """对指定 ids 调 embedder, 存入 obs_vec 表 (LanceDB 或内存 IVF).
        与 knowledge 栈同 embedder + 同空间 → 真·语义记忆.
        返回成功嵌入数 (失败 fail-open 不计入).
        重 GPU 进程建议在子进程跑 (os.environ['CTXMEM_EMBED_FORKS']=1)."""
        if not ids:
            return 0
        # 取文本
        placeholders = ",".join("?" * len(ids))
        rows = self._conn.execute(
            f"SELECT id,text FROM observations WHERE id IN ({placeholders})",
            ids).fetchall()
        if not rows:
            return 0
        texts = [r[1] for r in rows]
        rid_list = [r[0] for r in rows]
        try:
            _ensure_knowledge_path()
            from knowledge.embedder import embed as _embed_primary
            vecs = _embed_primary(texts, use_cache=True, unload_after=True)
        except Exception as e:
            log.warning("embed_batch failed (fail-open): %s", e)
            return 0
        if vecs is None or len(vecs) != len(texts):
            return 0
        # 写表 (内存 + 持久化)
        with self._lock:
            try:
                self._conn.execute(
                    "CREATE TABLE IF NOT EXISTS obs_vec ("
                    "  id INTEGER PRIMARY KEY,"
                    "  vec BLOB NOT NULL"
                    ")")
                import struct
                for rid, v in zip(rid_list, vecs):
                    self._conn.execute(
                        "INSERT OR REPLACE INTO obs_vec(id,vec) VALUES (?,?)",
                        (rid, struct.pack(f"{len(v)}f", *v.tolist())))
                self.mark_embedded(rid_list)
                self._conn.commit()
                return len(rid_list)
            except Exception as e:
                log.warning("embed_batch write failed (fail-open): %s", e)
                return 0

    # ---- P2: LLM 摘要压缩支持 ----
    def unsummarized(self, kind: str, limit: int = 10, max_chars: int = 2400) -> List[Dict]:
        """取某 kind 最旧一批未压缩观测 (meta 不含 llm_summary)."""
        rows = self._conn.execute(
            "SELECT id,kind,text,ts,meta FROM observations WHERE kind=? "
            "AND meta NOT LIKE '%llm_summary%' ORDER BY ts ASC LIMIT ?",
            (kind, limit * 4)).fetchall()
        out, used = [], 0
        for rid, k, text, ts, meta in rows:
            if used + len(text) > max_chars:
                break
            out.append({"id": rid, "kind": k, "text": text, "ts": ts})
            used += len(text)
        return out[:limit]

    def insert_summary(self, kind: str, summary: str, merged_ids: List[int]) -> bool:
        """写入 LLM 摘要观测 + 标记原文已压缩 (ADD-only, 原文保留)."""
        obs = Observation(kind, summary, "llm:summary", time.time(),
                          meta={"llm_summary": True, "merged_ids": merged_ids})
        with self._lock:
            ok = self.insert(obs)
            if ok:
                self._conn.executemany(
                    "UPDATE observations SET meta=json_set(meta,'$.summarized',1) "
                    "WHERE id=? AND meta NOT LIKE '%llm_summary%'",
                    [(i,) for i in merged_ids])
                self._conn.commit()
        return ok

    # ---- P3: 仪表盘支持 ----
    def count_between(self, lo: float, hi: float) -> int:
        with self._lock:
            return self._conn.execute(
                "SELECT COUNT(*) FROM observations WHERE ts>=? AND ts<?",
                (lo, hi)).fetchone()[0]

    def recent(self, limit: int = 40) -> List[Dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id,kind,text,source,channel,ts,meta FROM observations "
                "ORDER BY ts DESC LIMIT ?", (limit,)).fetchall()
        return [{"id": r[0], "kind": r[1], "text": r[2], "source": r[3],
                 "channel": r[4], "ts": r[5], "meta": r[6]} for r in rows]

    def consolidate(self, max_kind_rows: int = 200) -> Dict:
        """去重 + 压缩: 对同 kind 的旧观测做抽取式摘要 (确定性, 无 LLM).
        摘要 = 高频关键词行 + 最新行 + 最老行; 原文并入 meta."""
        report = {"merged": 0, "removed": 0, "summaries": []}
        with self._lock:
            for kind in OBSERVATION_KINDS:
                rows = self._conn.execute(
                    "SELECT id,text,ts FROM observations WHERE kind=? ORDER BY ts",
                    (kind,)).fetchall()
                if len(rows) <= max_kind_rows:
                    continue
                keep = rows[-max_kind_rows // 2:]
                older = rows[:len(rows) - max_kind_rows // 2]
                summary = extractive_summary([r[1] for r in older], top_n=3)
                if not summary:
                    continue
                # ADD-only (mem0 2026 算法 / 自家铁律 #1): 原始事实不删除,
                # 只标记 consolidated; 摘要以新观测写入 (与 llm_summarizer 同构)
                for rid, _, _ in older:
                    self._conn.execute(
                        "UPDATE observations SET meta=json_set(meta,'$.consolidated',1) "
                        "WHERE id=?", (rid,))
                report["removed"] += len(older)
                obs = Observation(
                    kind=kind, text=summary, source="consolidate",
                    ts=time.time(), meta={"merged_n": len(older),
                                          "merged_ids": [r[0] for r in older]})
                cur = self._conn.execute(
                    "INSERT OR IGNORE INTO observations "
                    "(kind,text,source,channel,session_id,ts,sha256,search_text,embedded,meta) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (obs.kind, obs.text, obs.source, obs.channel, obs.session_id,
                     obs.ts, obs.sha256, cjk_bigram(obs.text), 0,
                     json.dumps(obs.meta, ensure_ascii=False)))
                rid = cur.lastrowid
                if rid:
                    self._conn.execute(
                        "INSERT OR IGNORE INTO obs_fts (rowid, search_text) VALUES (?,?)",
                        (rid, cjk_bigram(obs.text)))
                report["merged"] += 1
                report["summaries"].append(f"[{kind}] {len(older)}→1")
            self._conn.commit()
        return report

    # === §10 修复: consolidate 产物自动追加到 MEMORY.md ===
    # 每天一次, 与 daily consolidate 同步节奏. 让 hermes 启动时自动看到
    # 这些摘要, 当作既有事实使用.
    # 安全门: sha256 去重 + flock + os.replace (与 N3 同款); 失败 → fail-open.
    def append_memory_summaries(self, report: Dict) -> bool:
        """把 consolidate() 的 summaries 追加到 MEMORY.md (hermes 既有事实文件).
        格式: 与 hermes 既有 § 风格一致; 每天一段, 每 kind 一行 bullet.
        返回是否真的写入了内容."""
        try:
            if not report or not report.get("summaries"):
                return False
            if not MEMORY_DIRS:
                return False

            memory_dir = MEMORY_DIRS[0]
            memory_md = memory_dir / "MEMORY.md"
            lock_path = memory_dir / "MEMORY.md.lock"
            seen_file = memory_dir / ".consolidated_seen.json"

            # 1. 去重门: sha256[kind|date|merged_n] 跳过重复
            seen: Set[str] = set()
            if seen_file.exists():
                try:
                    seen = set(json.loads(seen_file.read_text(encoding="utf-8")))
                except Exception:
                    pass

            today = datetime.now().strftime("%Y-%m-%d")
            fresh: List[str] = []
            for entry in report["summaries"]:
                # entry: "[kind] N→1"
                h = hashlib.sha256(f"{today}|{entry}".encode("utf-8")).hexdigest()[:16]
                if h in seen:
                    continue
                seen.add(h)
                fresh.append(entry)

            if not fresh:
                return False

            # 2. 读现有 MEMORY.md (存在则保留)
            existing = ""
            if memory_md.exists():
                try:
                    existing = memory_md.read_text(encoding="utf-8")
                except Exception:
                    existing = ""

            # 3. 构建新块 (格式: § + 日期 + 每 kind bullet)
            sep = "" if (not existing or existing.rstrip().endswith("§")) else "\n"
            block = sep + f"§\n# {today} consolidate (auto)\n"
            for entry in fresh:
                # 展开 [kind] N→1: 加 merged_n 信息; kind 取中括号内
                kind_match = re.match(r"\[([^\]]+)\]\s+(\d+)→1", entry)
                if kind_match:
                    kind, n = kind_match.group(1), kind_match.group(2)
                    block += f"- [{kind}] {n} 条事实 → 1 行抽取式摘要\n"
                else:
                    block += f"- {entry}\n"
            block += ""

            # 4. flock + 原子写入 (与 N3 同款: 临时文件 → os.replace)
            lock_fd = open(lock_path, "w")
            try:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except (BlockingIOError, OSError):
                    log.debug("MEMORY.md.lock held, skip append (consolidate)")
                    return False

                tmp = memory_md.with_suffix(".md.tmp")
                tmp.write_text(existing + block, encoding="utf-8")
                os.replace(tmp, memory_md)
                # seen 门持久化 (截断只留最近 1000 条防止无限增长)
                kept = sorted(seen)[-1000:]
                seen_file.write_text(
                    json.dumps(kept, ensure_ascii=False), encoding="utf-8")
                log.info("appended %d consolidate summaries to MEMORY.md",
                         len(fresh))
                return True
            finally:
                try:
                    lock_fd.close()
                except Exception:
                    pass
        except Exception as e:
            log.warning("append MEMORY.md failed (fail-open): %s", e)
            return False


# ============================================================
# 文本算法: 分词/去重/CJK bigram/近似 token 计数/抽取式摘要
# ============================================================
def tokenize(text: str) -> Set[str]:
    """轻量分词: 拉丁词 + CJK 单字 (无 jieba 依赖, 确定性)."""
    toks = set(re.findall(r"[a-zA-Z0-9_\.\-]{2,}", text.lower()))
    toks |= set(re.findall(r"[\u4e00-\u9fff]", text))
    return toks


def jaccard(a: Set[str], b: Set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def cjk_bigram(text: str) -> str:
    """中文 bigram 化 → 空格分隔, 使 FTS5 unicode61 能索引中文."""
    if not CJK_BIGRAM:
        return text
    out: List[str] = []
    prev: Optional[str] = None
    for ch in text:
        if "\u4e00" <= ch <= "\u9fff":
            if prev is not None:
                out.append(prev + ch)
            prev = ch
        else:
            prev = None
    latin = re.sub(r"[^\w\-\.@/]", " ", text.lower())
    return " ".join(out) + " " + latin


def fts_query(bigram_text: str) -> str:
    """FTS5 查询串: 取前若干 bigram/词, 空格默认 AND 语义."""
    toks = bigram_text.split()[:8]
    return " AND ".join(f'"{t}"' for t in toks) if toks else '""'


def est_tokens(text: str) -> int:
    """近似 token 数 (Letta #3242 的教训: 必须用一致估计器).
    经验式: CJK 字符 ≈1.5 tok, 其余 ≈ 3.5 字符/tok."""
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = max(len(text) - cjk, 0)
    return max(int(cjk * 1.5 + other / 3.5), 1)


def extractive_summary(texts: List[str], top_n: int = 3) -> str:
    """确定性抽取式摘要: 关键词频率 × 位置加权, 无 LLM (fail-open)."""
    if not texts:
        return ""
    freq: Dict[str, float] = {}
    for i, t in enumerate(texts):
        pos_w = 1.0 / (1 + abs(i - len(texts) // 2) / max(len(texts), 1))
        for tok in tokenize(t):
            freq[tok] = freq.get(tok, 0) + pos_w
    hot = {w for w, _ in sorted(freq.items(), key=lambda x: -x[1])[:8]}
    scored = []
    for i, t in enumerate(texts):
        hits = sum(1 for w in tokenize(t) if w in hot)
        score = hits * 2 + (1 if i == len(texts) - 1 else 0) + (0.5 if i == 0 else 0)
        scored.append((score, i, t))
    scored.sort(key=lambda x: -x[0])
    picked = " § ".join(t for _, _, t in scored[:top_n])
    return picked[:1200]


# ============================================================
# 事件捕获 (主动读事件日志 — 算法 daemon)
# ============================================================
class EventCaptor:
    """增量捕获器: 记录每个源的已读 offset, 断点续扫, 幂等 (sha256 门)."""

    def __init__(self, store: MemoryStore):
        self.store = store
        self._offsets_path = DB_PATH.parent / "ctxmem_offsets.json"
        self._offsets: Dict[str, int] = {}
        # === H10 修复: inode 表 — hermes 原子替换 MEMORY.md 换 inode → 整体重读 ===
        self._inodes: Dict[str, int] = {}
        # === H11 修复: 最近事件时间戳 — 区分"无新事件" vs "源死" (超 24h 报警) ===
        self._last_event_ts: float = 0.0
        # === H9 修复: 累计扫描字节数 (区分"无新事件" vs "源死") ===
        self._last_scanned_bytes: int = 0
        # === H2 修复: capture_inbound 60s 去重 ring (实例级, 进程重启清零) ===
        self._inbound_dedup: Dict[Tuple[str, str], float] = {}
        self._load_offsets()

    def _load_offsets(self):
        if self._offsets_path.exists():
            try:
                self._offsets = json.loads(self._offsets_path.read_text())
            except Exception:
                self._offsets = {}

    def _save_offsets(self):
        try:
            self._offsets_path.write_text(json.dumps(self._offsets))
        except Exception as e:
            log.warning("offsets 保存失败 (fail-open): %s", e)

    def _read_incremental(self, path: Path) -> List[str]:
        """按字节 offset 增量读追加日志/JSONL (tail -f 语义).

        H10: hermes 用 os.replace 原子替换 MEMORY.md → inode 变化即整体重读
        (sha256 门去重, 重复内容不会双写); 普通追加日志继续走 offset 增量."""
        if not path.exists():
            return []
        try:
            st = path.stat()
            size = st.st_size
            ino = st.st_ino
        except OSError:
            return []
        start = self._offsets.get(str(path), 0)
        prev_ino = self._inodes.get(str(path))
        if prev_ino is not None and prev_ino != ino:
            start = 0  # 文件被原子替换 (新 inode) → 重读, 去重交给 sha256 门
        if start > size:  # 文件被轮转/截断 → 重读
            start = 0
        if start == size and start > 0:
            return []
        try:
            with open(path, "r", errors="replace") as f:
                f.seek(start)
                lines = f.read().splitlines()
            self._offsets[str(path)] = size
            self._inodes[str(path)] = ino
            # === H9 修复: 累计扫描字节数, 让 daemon 区分"无新事件" vs "源死" ===
            self._last_scanned_bytes += (size - start)
        except OSError:
            return []
        return lines

    # ---- 事件源 1: Pi session JSONL (v1/v2/v3) ----
    def capture_pi_sessions(self) -> int:
        n = 0
        for jf in PI_SESSION_DIR.rglob("*.jsonl"):
            for line in self._read_incremental(jf):
                n += self._obs_from_pi_line(jf, line)
        self._save_offsets()
        return n

    def _obs_from_pi_line(self, jf: Path, line: str) -> int:
        try:
            evt = json.loads(line)
        except json.JSONDecodeError:
            return 0
        ts = _parse_iso(evt.get("timestamp") or evt.get("message", {}).get("timestamp"))
        kind = evt.get("type")
        session_id = evt.get("id", "")
        if kind == "message":
            msg = evt.get("message", {})
            role = msg.get("role")
            content = msg.get("content", [])
            text = " ".join(c.get("text", "") for c in content
                            if isinstance(c, dict) and c.get("type") == "text").strip()
            if not text:
                return 0
            obs = None
            if role == "user":
                obs = self._classify_user_text(text, f"pi_session:{jf.name}", ts, session_id)
            elif role == "assistant":
                if _DECISION_RE.search(text) or _PITFALL_RE.search(text):
                    obs = Observation("decision", text[:800], f"pi_session:{jf.name}",
                                      ts, session_id=session_id, meta={"role": "assistant"})
            if obs:
                return 1 if self.store.insert(obs) else 0
        elif kind == "error" or evt.get("errorMessage"):
            obs = Observation("error", str(evt.get("errorMessage", ""))[:500],
                              f"pi_session:{jf.name}", ts, session_id=session_id)
            return 1 if self.store.insert(obs) else 0
        return 0

    def _classify_user_text(self, text: str, source: str, ts: float,
                            session_id: str) -> Optional[Observation]:
        """确定性意图→观测分类 (与 algorithm_router 同思路: 不调 LLM)."""
        kind = "command"
        if _PREF_RE.search(text):
            kind = "user_pref"
        elif _PITFALL_RE.search(text):
            kind = "pitfall"
        elif _DECISION_RE.search(text):
            kind = "decision"
        elif _ERROR_RE.search(text):
            kind = "error"
        elif _IP_RE.search(text) or _IPV6_RE.search(text) or _VER_RE.search(text):
            kind = "env_fact"
        return Observation(kind, text[:800], source, ts, session_id=session_id)

    # ---- 事件源 2: Hermes 记忆文件 (MEMORY.md / USER.md) ----
    def capture_memories(self) -> int:
        n = 0
        for md in MEMORY_DIRS:
            if not md.exists():
                continue
            files = list(md.rglob("*.md")) if md.is_dir() else [md]
            # H10: hermes 的 flock 锁文件 (MEMORY.md.lock, 空文件) 不参与采集
            files = [f for f in files if not f.name.endswith(".lock")]
            for f in files:
                lines = self._read_incremental(f)
                if not lines:
                    continue
                self._capture_memory_file(f, lines)
                n += len(lines)
        self._save_offsets()
        return n

    def _capture_memory_file(self, f: Path, lines: List[str]):
        """MEMORY.md 用 § 分隔条目; 每条按模式分类."""
        text = "\n".join(lines)
        for entry in re.split(r"\n\s*§\s*\n", text):
            entry = entry.strip()
            if len(entry) < 8:
                continue
            kind = "env_fact"
            if _PREF_RE.search(entry):
                kind = "user_pref"
            elif _PITFALL_RE.search(entry):
                kind = "pitfall"
            elif _DECISION_RE.search(entry):
                kind = "decision"
            elif _CMD_RE.search(entry):
                kind = "command"
            self.store.insert(Observation(kind, entry[:1000], f"memory:{f.name}",
                                          time.time(), channel="local"))

    # ---- 事件源 3: 运行日志 (errors.log / gateway.log) — 只采高信号行 ----
    def capture_logs(self, max_per_file: int = 300) -> int:
        """只采 ERROR/CRITICAL/Traceback/failed 及含用户消息内容的行.
        避免 INFO 噪声污染事实层 (mem0 #5245 的教训: 垃圾进 → 召回烂)."""
    # ---- 事件源 3b: systemd journald (bot 运行时错误进 journald, 不进文件) ----
    def capture_journal(self, since_min: int = 60, max_per_scan: int = 50) -> int:
        """CTXMEM_JOURNAL=on 时采 algorithm-telegram-bot.service 的 journald 输出.
        高信号门复用: 只采 ERROR/CRITICAL/Traceback/failed/中文行, 幂等 (sha256 门).
        任何失败 fail-open 返回 0 (journalctl 不存在/无权限/超时)."""
        if os.environ.get("CTXMEM_JOURNAL", "off") != "on":
            return 0
        try:
            out = subprocess.run(
                ["journalctl", "-u", "algorithm-telegram-bot.service",
                 "--since", f"{since_min} minutes ago", "-o", "cat", "-n", "500"],
                capture_output=True, text=True, timeout=20)
        except Exception as e:
            log.debug("journal capture unavailable (fail-open): %s", e)
            return 0
        n = 0
        for line in out.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            # 门 1: 错误级别
            is_err = bool(re.search(r"\b(ERROR|CRITICAL|Traceback|Exception|failed)\b", line))
            # 门 2: 噪音黑名单 (任何级别都拒绝)
            if _LOG_NOISE_RE.search(line):
                continue
            # 门 2b (P0-C1): journald 自身心跳/自维护 → 拒采
            if _JOURNAL_NOISE_RE.search(line):
                continue
            # 门 2c (P0-C1): journald 元数据/tqdm/栈帧/重复审计 → 拒采
            if _JOURNAL_JUNK_RE.search(line):
                continue
            # INFO/WARNING/DEBUG 行: 必须含例外信号才采
            lvl_match = _LOG_LEVEL_RE.search(line)
            lvl = (lvl_match.group(1).upper() if lvl_match else "")
            if lvl in ("DEBUG", "INFO", "WARN", "WARNING") and not is_err:
                if not _INFO_ALLOW_RE.search(line):
                    continue
            if is_err:
                line = line[:400]
            # 分类 (与 capture_logs 一致 + P0-C1: 审计行 + service fail 行优先识别)
            # service fail (Failed to start/stop xxx.service) 是诊断信号,
            # 但 _JOURNAL_JUNK_RE 不拒 (避免丢信号), 所以这里前置 → kind=error
            if _JOURNAL_SERVICE_FAIL_RE.search(line):
                kind = "error"
            elif is_err:
                kind = "error"
            elif _PREF_RE.search(line):
                kind = "user_pref"
            elif _PITFALL_RE.search(line):
                kind = "pitfall"
            elif _DECISION_RE.search(line):
                kind = "decision"
            elif _JOURNAL_AUDIT_RE.search(line):
                kind = "command"   # systemd 审计行 = 运行时动作 (P0-C1)
            elif _CMD_RE.search(line) or lvl in ("INFO", "WARN", "WARNING"):
                kind = "command"
            else:
                kind = "env_fact"
            if self.store.insert(Observation(kind, line[:500], "journald:bot",
                                             time.time(), channel="local")):
                n += 1
                if n >= max_per_scan:
                    break
        return n

    def capture_logs(self, max_per_file: int = 300) -> int:
        """3 层高信号门, 杜绝 INFO 噪音污染事实层 (mem0 #5245 教训).

        门 1 — 日志级别: ERROR/CRITICAL/Traceback → 必采
        门 2 — 噪音黑名单: INFO 镜像行 (inbound message, Smart route, Falling back,
                            Telegram button resolved, @via_54, heartbeat, ...) → 直接拒绝
        门 3 — INFO 例外: INFO 行含决策/坑/命令关键信号 (_INFO_ALLOW_RE) 才采,
                           且归类为 command (不是 env_fact)
        """
        n = 0
        for lf in LOG_FILES:
            for line in self._read_incremental(lf):
                line = line.strip()
                if not line:
                    continue
                # 门 1: 错误级别
                is_err = bool(re.search(r"\b(ERROR|CRITICAL|Traceback|Exception|failed)\b", line))
                # 门 2: 噪音黑名单 (任何级别都拒绝)
                if _LOG_NOISE_RE.search(line):
                    continue
                # INFO/WARNING/DEBUG 行: 必须含例外信号才采
                lvl_match = _LOG_LEVEL_RE.search(line)
                lvl = (lvl_match.group(1).upper() if lvl_match else "")
                if lvl in ("DEBUG", "INFO", "WARN", "WARNING") and not is_err:
                    if not _INFO_ALLOW_RE.search(line):
                        continue
                # 上面门全过后才有资格被采
                if is_err:
                    line = line[:400]
                ts = time.time()
                m = re.match(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", line)
                if m:
                    try:
                        ts = time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"))
                    except ValueError:
                        pass
                # 分类: 错误 → error; 决策/坑/偏好 → 对应; 命令 → command;
                #       INFO 走例外门的 → command (运行时动作); 其它 → env_fact
                if is_err:
                    kind = "error"
                elif _PREF_RE.search(line):
                    kind = "user_pref"
                elif _PITFALL_RE.search(line):
                    kind = "pitfall"
                elif _DECISION_RE.search(line):
                    kind = "decision"
                elif _CMD_RE.search(line) or lvl in ("INFO", "WARN", "WARNING"):
                    kind = "command"   # 运行时动作, 不是"环境事实"
                else:
                    kind = "env_fact"
                if self.store.insert(Observation(kind, line[:500], f"log:{lf.name}",
                                                 ts, channel="local")):
                    n += 1
                    if n >= max_per_file:
                        break
        self._save_offsets()
        return n

    # ---- P0-C1 修复: journald 历史错杀回扫 (重分类 + 重建 FTS5) ----
    def cleanup_journal_noise(self, dry_run: bool = True,
                              min_ts: float = 0.0) -> Dict[str, int]:
        """回扫历史 journald:bot 观测:
        1) 命中 _JOURNAL_NOISE_RE 的 → 删除 (自身心跳, 无信号)
        2) 命中 _JOURNAL_AUDIT_RE 的 env_fact → 重分类 command (运行时动作)
        3) 命中 _JOURNAL_JUNK_RE 的 → 删除 (tqdm/journlmd 元数据/栈帧)
        4) 其它 env_fact 但命中 _JOURNAL_SIGNAL_RE → 保留并尝试重分类
        5) 无任何信号价值的 env_fact → 删除
        6) FTS5 重建 (外部内容表, 必须同步 rowid)

        参数 min_ts: 只清理 ts >= min_ts 的观测 (0.0 表示全量)。
        用于 daemon 重启过渡期清掉新生成的噪音 (e.g. min_ts=time.time()-3600)。
        返回 {'scanned', 'deleted', 'reclassified', 'fts_rebuilt', 'would_*'}."""
        with self.store._lock:
            if min_ts > 0:
                rows = self.store._conn.execute(
                    "SELECT id, kind, text FROM observations "
                    "WHERE source='journald:bot' AND ts>=?",
                    (min_ts,)).fetchall()
            else:
                rows = self.store._conn.execute(
                    "SELECT id, kind, text FROM observations WHERE source='journald:bot'"
                ).fetchall()
            del_ids, reclass_cmds, reclass_errs = [], [], []
            for rid, kind, text in rows:
                if _JOURNAL_NOISE_RE.search(text):
                    del_ids.append(rid); continue
                if _JOURNAL_JUNK_RE.search(text):
                    del_ids.append(rid); continue
                if kind == "env_fact":
                    # service fail 行 → 重分类为 error (信号价值高, 不能丢)
                    if _JOURNAL_SERVICE_FAIL_RE.search(text):
                        reclass_errs.append(rid); continue
                    # 审计行 (含 COMMAND=) → 重分类为 command (运行时动作)
                    if _JOURNAL_AUDIT_RE.search(text):
                        reclass_cmds.append(rid); continue
                    # 其它 env_fact 且没有任何信号 → 删
                    if not _JOURNAL_SIGNAL_RE.search(text):
                        del_ids.append(rid); continue
            result = {"scanned": len(rows), "deleted": 0,
                      "reclassified": 0, "fts_rebuilt": False}
            if dry_run:
                result["would_delete"] = len(del_ids)
                result["would_reclass_cmd"] = len(reclass_cmds)
                result["would_reclass_err"] = len(reclass_errs)
                return result
            if del_ids:
                qmarks = ",".join("?" * len(del_ids))
                self.store._conn.execute(
                    f"DELETE FROM observations WHERE id IN ({qmarks})", del_ids)
                result["deleted"] = len(del_ids)
            if reclass_cmds:
                qmarks = ",".join("?" * len(reclass_cmds))
                self.store._conn.execute(
                    f"UPDATE observations SET kind='command' WHERE id IN ({qmarks})",
                    reclass_cmds)
            if reclass_errs:
                qmarks = ",".join("?" * len(reclass_errs))
                self.store._conn.execute(
                    f"UPDATE observations SET kind='error' WHERE id IN ({qmarks})",
                    reclass_errs)
            result["reclassified"] = len(reclass_cmds) + len(reclass_errs)
            self.store._conn.commit()
            try:
                self.store._conn.execute("INSERT INTO obs_fts(obs_fts) VALUES('rebuild')")
                self.store._conn.commit()
                result["fts_rebuilt"] = True
            except Exception as e:
                log.warning("FTS5 rebuild failed (fail-open): %s", e)
            return result

    # ---- 失忆根因修复: 历史 INFO 噪音回扫清理 ----
    def cleanup_log_noise(self, dry_run: bool = True) -> Dict[str, int]:
        """删除/重分类已被旧门放行的 INFO 噪音观测, 重建 FTS5 索引.
        一次回扫: 列出匹配 _LOG_NOISE_RE 的 obs, dry_run=True 只统计不删.
        返回 {'scanned': N, 'matched': M, 'deleted': D, 'reclassified': R}."""
        with self.store._lock:
            rows = self.store._conn.execute(
                "SELECT id, kind, text FROM observations "
                "WHERE source LIKE 'log:%' OR source='journald:bot'"
            ).fetchall()
            matched_ids = []
            reclass_pairs = []   # (id, new_kind)
            for rid, kind, text in rows:
                if _LOG_NOISE_RE.search(text):
                    matched_ids.append(rid)
                    continue
                # INFO 行进了 env_fact → 改成 command
                if kind == "env_fact":
                    lvl_match = _LOG_LEVEL_RE.search(text)
                    lvl = (lvl_match.group(1).upper() if lvl_match else "")
                    if lvl in ("INFO", "WARN", "WARNING"):
                        reclass_pairs.append((rid, "command"))
            result = {"scanned": len(rows), "matched": len(matched_ids),
                      "reclassified": len(reclass_pairs), "deleted": 0}
            if dry_run:
                return result
            # 真正删除/重分类 (幂等, FTS5 后续 reconcile)
            if matched_ids:
                qmarks = ",".join("?" * len(matched_ids))
                self.store._conn.execute(
                    f"DELETE FROM observations WHERE id IN ({qmarks})", matched_ids)
                result["deleted"] = len(matched_ids)
            for rid, new_kind in reclass_pairs:
                self.store._conn.execute(
                    "UPDATE observations SET kind=? WHERE id=?", (new_kind, rid))
            self.store._conn.commit()
            # 重建 FTS5 索引 (external content, 'rebuild' 全量重灌)
            try:
                self.store._conn.execute("INSERT INTO obs_fts(obs_fts) VALUES('rebuild')")
                self.store._conn.commit()
            except Exception as e:
                log.warning("FTS5 rebuild after cleanup failed (fail-open): %s", e)
            return result

    # ---- 事件源 4 (实时直采): Redis pub/sub 入站消息/出站结果/反馈 ----
    # === H2 修复 (2026-08-04): capture_inbound 短期去重 (防止重试/重连重复入) ===
    # adapter / Redis 重试 / listen 循环都可能多次回调同一条消息;
    # sha256 去重只能拦"完全相同文本", 拦不住"同消息间隔几秒重发"。
    # 解决方案: 内存 ring buffer, key=(channel, sha256(text)), TTL=60s。
    # 进程重启清零 (可接受, 属极低概率幂等窗口)。
    _INBOUND_DEDUP_TTL_S = 60
    _INBOUND_DEDUP_MAX   = 1024

    def _is_duplicate_inbound(self, channel: str, text: str, role: str = "user") -> bool:
        """(channel, role, text[:200] sha) 60s 内是否出现过。返回 True 表示应跳过。
        key 含 role 以允许 user↔assistant 的合法跨角色事件 (不会撞 H2)。
        阈值 / 上限来自类常量 (修改请同步 config)。"""
        key = (channel, role, hashlib.sha256(text[:200].encode()).hexdigest()[:16])
        now = time.time()
        ttl = self._INBOUND_DEDUP_TTL_S
        # 过期清理 (扫一轮, 上限 1024 保证 O(n) 可控)
        stale = [k for k, ts in self._inbound_dedup.items() if now - ts > ttl]
        for k in stale:
            self._inbound_dedup.pop(k, None)
        if len(self._inbound_dedup) > self._INBOUND_DEDUP_MAX:
            keys = list(self._inbound_dedup.keys())
            for k in keys[:len(keys) // 2]:
                self._inbound_dedup.pop(k, None)
        ts = self._inbound_dedup.get(key)
        if ts and now - ts < ttl:
            return True
        self._inbound_dedup[key] = now
        return False

    def capture_inbound(self, text: str, channel: str = "telegram",
                        session_id: str = "", role: str = "user",
                        ts: Optional[float] = None) -> int:
        """把 adapter 直采的实时消息转为观测 (fail-open).
        user 消息 → 确定性意图分类; assistant 结果 → decision 观测。
        同 (channel, text[:200]) 60s 内重复 → 跳过 (H2 修复)。"""
        if not text or not text.strip():
            return 0
        if self._is_duplicate_inbound(channel, text, role):
            return 0
        ts = ts or time.time()
        src = f"live:{channel}"
        if role == "assistant":
            obs = Observation("decision", text[:500], src, ts, channel=channel,
                              session_id=session_id, meta={"role": "assistant", "live": True})
        else:
            obs = self._classify_user_text(text[:800], src, ts, session_id)
            if obs:
                obs.channel = channel
                obs.meta["live"] = True
        return 1 if obs and self.store.insert(obs) else 0

    def listen(self, poll_sec: float = 1.0):
        """Redis 订阅: ctxmem:inbound (直采) + ctxmem:correct (权重热更新).
        任何一环失败 → 静默退出, 不影响 scan 主循环 (fail-open)."""
        try:
            import redis
        except Exception:
            return
        try:
            r = redis.from_url(REDIS_URL, decode_responses=True)
            r.ping()
        except Exception as e:
            log.info("Redis listener unavailable (fail-open): %s", e)
            return
        ps = r.pubsub(ignore_subscribe_messages=True)
        ps.subscribe(REDIS_CHANNEL_INBOUND, REDIS_CHANNEL_CORRECT)
        log.info("ctxmem listener subscribed: %s / %s", REDIS_CHANNEL_INBOUND, REDIS_CHANNEL_CORRECT)
        try:
            for raw in ps.listen():
                try:
                    payload = json.loads(raw.get("data") or "")
                except Exception:
                    continue
                ch = raw.get("channel")
                if ch == REDIS_CHANNEL_INBOUND:
                    try:
                        n = self.capture_inbound(
                            str(payload.get("text", ""))[:800],
                            channel=str(payload.get("channel", "telegram")),
                            session_id=str(payload.get("chat", "")),
                            role=str(payload.get("role", "user")),
                            ts=float(payload.get("ts", time.time())))
                    except Exception as e:
                        log.warning("live capture failed (fail-open): %s", e)
                        continue
                    if n:
                        log.info("live capture +%d: %s", n, str(payload.get("text", ""))[:60])
                elif ch == REDIS_CHANNEL_CORRECT:
                    intent = str(payload.get("correct", ""))
                    kind = _kind_for_intent(intent)
                    weight_reg.apply(intent, kind, delta=0.2)
                    log.info("/correct %s→%s: kind=%s 权重 +0.2",
                             payload.get("predicted"), intent, kind)
        except Exception as e:
            log.warning("listener stopped (fail-open): %s", e)

    # ---- 事件源 5 (可选): 既有知识库 catalog 引导. 默认关 —
    # 知识库已由 LanceDB RAG 栈服务 (4932 chunks), 事实层不重复灌平铺标题
    def bootstrap_experience(self) -> int:
        """CTXMEM_BOOTSTRAP=on 时一次性灌入 experience catalog 文档标题 (幂等)."""
        if os.environ.get("CTXMEM_BOOTSTRAP", "off") != "on":
            return 0
        if not EXPERIENCE_CATALOG.exists():
            return 0
        try:
            cat = json.loads(EXPERIENCE_CATALOG.read_text())
            docs = cat.get("documents", [])
        except Exception:
            return 0
        if isinstance(docs, dict):
            docs = [{"external_id": k, "title": v.get("title", ""),
                     "meta": v.get("meta", {})} for k, v in docs.items()]
        n = 0
        for doc in docs[:2000]:
            key = doc.get("external_id", "")
            title = doc.get("title", "")
            if not title:
                continue
            ts = doc.get("meta", {}).get("created_at") or time.time()
            obs = Observation("env_fact", f"{title} | {key}", f"experience:{key}", ts)
            if self.store.insert(obs):
                n += 1
        return n

    def scan_all(self) -> Dict:
        # === H9 修复: 返回 (count, scanned_bytes) 元组, 区分 "无新事件" vs "源死" ===
        # daemon 调用处可以对比 scanned_bytes 0 vs 上轮 >0 → 报警.
        self._last_scanned_bytes = 0  # 每轮清零, 计的是本轮增量
        r = {
            "pi_sessions": self.capture_pi_sessions(),
            "memories": self.capture_memories(),
            "logs": self.capture_logs(),
            "journal": self.capture_journal(),
            "experience": self.bootstrap_experience(),
            "scanned_bytes": self._last_scanned_bytes,
        }
        # === H11: 最近事件时间戳 — 任一源有产出或读到字节即记为事件 ===
        now = time.time()
        if any(v > 0 for v in r.values()) or self._last_scanned_bytes > 0:
            self._last_event_ts = now
        r["last_event_age_s"] = int(now - self._last_event_ts) if self._last_event_ts else -1
        return r

    # ---- daemon: 主动读事件日志 + 实时直采 (后台轮询 + Redis 订阅) ----
    def serve(self, interval: int = 60, once: bool = False):
        ContextMemory().serve_daemon(interval, once)


# ============================================================
# Redis 热缓存 (读侧缓存, 与 pi_cache 同栈)
# ============================================================
class HotCache:
    def __init__(self, ttl: int = 3600):
        self.ttl = ttl
        self._r = None
        self.hits = 0
        self.misses = 0
        self._cs = threading.Lock()
        try:
            import redis
            self._r = redis.from_url(REDIS_URL, decode_responses=True)
            self._r.ping()
        except Exception as e:
            log.info("Redis 热缓存不可用 (fail-open): %s", e)

    def get(self, key: str) -> Optional[str]:
        v = None
        if self._r:
            try:
                v = self._r.get(REDIS_PREFIX + key)
            except Exception:
                pass
        with self._cs:
            if v is None:
                self.misses += 1
            else:
                self.hits += 1
        return v

    def set(self, key: str, val: str):
        if not self._r:
            return
        try:
            self._r.set(REDIS_PREFIX + key, val, ex=self.ttl)
        except Exception:
            pass

    def stats(self) -> Dict:
        with self._cs:
            return {"hits": self.hits, "misses": self.misses, "ttl": self.ttl}


# ============================================================
# 检索 + 注入 (对外 API)
# ============================================================
class ContextMemory:
    """统一门面: store + captor + cache + 语义桥 (P2) + 指标/仪表盘 (P3)."""

    def __init__(self):
        self.store = MemoryStore()
        self.captor = EventCaptor(self.store)
        self.cache = HotCache()
        self.bridge = None       # SemanticBridge (惰性)
        self.summarizer = None   # LlmSummarizer (daemon 线程)
        self._metrics_ok = True
        # === H11: 24h 无事件报警冷却 (每 6h 至多一次, 防刷屏) ===
        self._last_alarm_ts: float = 0.0

    # ---- 兼容 shim (2026-08-02 P0-B hardening) ----
    # 历史日志里出现过 "'ContextMemory' object has no attribute '_time_neighbor_search'"
    # 实际上是 fix#2/#4 把方法搬到了 MemoryStore 上; 这里给 ContextMemory 加一个同名
    # 转发方法, 万一任何 stale 路径 (老 pickle / hot-reload 残留) 还在直接调用 cm._time_neighbor_search,
    # 也能路由到正确的 store. 调用方首选 self.store._time_neighbor_search, 这个 shim
    # 仅做兜底. 返回 List[Dict] 与 store._time_neighbor_search 同型.
    def _time_neighbor_search(self, query: str, limit: int = 8,
                              channel: Optional[str] = None,
                              exclude_id: Optional[int] = None) -> List[Dict]:
        try:
            return self.store._time_neighbor_search(
                query, limit=limit, channel=channel, exclude_id=exclude_id
            )
        except Exception as e:
            log.debug("ContextMemory._time_neighbor_search shim failed: %s", e)
            return []

    # ---- 失忆修复 CLI 门 (2026-08-02) ----
    def cleanup_log_noise(self, dry_run: bool = True) -> Dict[str, int]:
        """委托给 EventCaptor.cleanup_log_noise, 供 CLI / 运维调用."""
        return self.captor.cleanup_log_noise(dry_run=dry_run)

    def cleanup_journal_noise(self, dry_run: bool = True,
                              min_ts: float = 0.0) -> Dict[str, int]:
        """委托给 EventCaptor.cleanup_journal_noise (P0-C1 修复), 供 CLI / 运维调用.
        重分类 journald:bot 的错杀 env_fact + 删除自身心跳 + FTS5 重建.
        min_ts>0 时只清理最近窗口 (daemon 重启过渡期用)。"""
        return self.captor.cleanup_journal_noise(dry_run=dry_run, min_ts=min_ts)

    # ---- 检索 ----
    def recall(self, query: str, limit: int = 10, intent: str = "default",
               channel: str = None, unload_after: bool = True) -> List[Dict]:
        """检索 Top-K 观测. 主链走 BM25 (无 GPU); research intent 走语义桥接
        时 GPU 模型即用即走 (unload_after=True), 与 sync/rerank 共享卡不冲突."""
        hits = self.store.search(query, limit=limit, kind_filter=intent, channel=channel)
        if intent == "research" and self._bridge_ready():
            try:
                if self.bridge is None:
                    from semantic_bridge import SemanticBridge
                    self.bridge = SemanticBridge()
                # 语义桥结果作为补充 kind="knowledge", 不替换 BM25
                sem = self.bridge.recall(query, unload_after=unload_after)
                for h in sem:
                    hits.append({
                        "kind": "knowledge",
                        "text": f"[{h['source']}] {h['title']}: {h['content'][:200]}",
                        "score": h["score"],
                        "ts": 0,
                        "tokens": h["tokens"],
                        "source": h["source"],
                    })
            except Exception as e:
                log.warning("semantic recall merge failed (fail-open): %s", e)
        return hits

    # ---- 注入: 生成可拼接到 prompt 的上下文块 ----
    def inject(self, query: str, budget_tokens: int = 300, intent: str = "default",
               channel: str = None, unload_after: bool = True) -> str:
        # 语义桥启用: research intent 或 CTXMEM_SEMANTIC=force
        sem_cfg = os.environ.get("CTXMEM_SEMANTIC", "on")
        use_sem = sem_cfg in ("on", "force", "1") and (
            intent == "research" or sem_cfg == "force")
        cache_key = (f"inj:{intent}:{budget_tokens}:{hashlib.sha256(_query_normalize(query).encode()).hexdigest()[:12]}"
                     + (":s" if use_sem else "") + ":w" + weight_reg.fingerprint())
        cached = self.cache.get(cache_key)
        if cached:
            self._metrics_inject(intent, "cached", est_tokens(cached))
            try:
                import metrics as _m
                _m.track_ctxmem_hotcache(hit=True)
            except Exception:
                pass
            return cached
        try:
            import metrics as _m
            _m.track_ctxmem_hotcache(hit=False)
        except Exception:
            pass
        self._metrics_inject(intent, "miss", 0)
        # 语义桥 (research intent 双路): 知识块先占 ≤40% 预算, 剩余给记忆块
        kb = ""
        if use_sem:
            kb = self._semantic_inject(query, budget_tokens, unload_after=unload_after)
        mem_budget = max(0, budget_tokens - est_tokens(kb))

        # === Fix #2: 单字查询降级 — query ≤ 2 chars 或单 token → 直接走邻近上下文
        # 跳过 BM25 (BM25 对单字 recall 极差 + 易触发自指死循环)
        q_norm = _query_normalize(query)
        q_compact = q_norm.replace(" ", "")
        is_short_query = len(q_compact) <= 2 or len(q_norm.split()) <= 1

        if is_short_query:
            hits = self.store._time_neighbor_search(query, limit=8, channel=channel)
            log.debug("inject: short query %r → time-neighbor fallback (%d hits)",
                      query[:30], len(hits))
        else:
            hits = self.store.search(query, limit=15, kind_filter=intent, channel=channel)

        chosen = self.store.budget_select(hits, mem_budget)

        # === Fix #4: 修自指死循环 — 检测"top hit 与 query 高度重合 且 bm25≈0"
        # 根因: FTS 无结果时 fallback 到 "ORDER BY ts DESC", 把刚插入的同 query 观测
        # 命中回来, 反复注入同一段 (cache key 同) → 模型看上去"失忆"
        # 解法: top hit 与 query jaccard > 0.7 → 视为命中失败, 改用时间相邻观测
        if chosen and not is_short_query:
            top = chosen[0]
            q_toks = tokenize(q_norm[:80])
            t_toks = tokenize(_query_normalize(top.get("text", ""))[:80])
            if q_toks and t_toks and jaccard(q_toks, t_toks) > 0.7:
                log.warning(
                    "inject: self-ref detected (top hit ↔ query jaccard=%.2f), "
                    "swapping to time-neighbor", jaccard(q_toks, t_toks))
                neighbors = self.store._time_neighbor_search(query, limit=8, channel=channel,
                                                       exclude_id=top.get("id"))
                if neighbors:
                    chosen = self.store.budget_select(neighbors, mem_budget)

        if not chosen and not kb:
            return ""
        lines = []
        if kb:
            lines.append(kb)
        if chosen:
            lines.append("<memory>")
            lines.append("<!-- 算法注入: 确定性检索+预算贪心, 非 LLM 回忆 -->")
            for r in chosen:
                lines.append(f"- [{r['kind']}] (score={r['score']}, t{int(r['ts'])}) {r['text'][:300]}")
            lines.append(f"<!-- {len(chosen)} facts / ~{sum(r['tokens'] for r in chosen)} tok / budget {mem_budget} -->")
            lines.append("</memory>")
        block = "\n".join(lines)
        self.cache.set(cache_key, block)
        self._metrics_inject(intent, "semantic" if kb else "keyword", est_tokens(block))
        return block

    def _semantic_inject(self, query: str, budget: int,
                          unload_after: bool = True) -> str:
        try:
            if self.bridge is None:
                from semantic_bridge import SemanticBridge
                self.bridge = SemanticBridge()
            return self.bridge.inject(
                query, budget_tokens=min(400, max(100, int(budget * 0.4))),
                unload_after=unload_after)
        except Exception as e:
            log.warning("semantic inject failed (fail-open): %s", e)
            return ""

    def _metrics_inject(self, intent: str, mode: str, tokens: int):
        if not self._metrics_ok:
            return
        try:
            import metrics
            metrics.track_ctxmem_inject(intent, mode, tokens)
        except Exception:
            self._metrics_ok = False

    def _bridge_ready(self) -> bool:
        try:
            if self.bridge is None:
                from semantic_bridge import SemanticBridge
                self.bridge = SemanticBridge()
            return self.bridge.ready
        except Exception:
            return False

    def _redis_stats(self) -> Optional[Dict]:
        try:
            import redis
            r = redis.from_url(REDIS_URL, decode_responses=True)
            keys = [k for k in r.keys("ctxmem:*") if k.startswith("ctxmem:inj:")]
            return {"hotcache_keys": len(keys), **self.cache.stats()}
        except Exception:
            return None

    def write_dashboard(self, path: Optional[str] = None) -> str:
        if path is None:
            path = str(_PP_DATA_DIR / "ctxmem_dashboard.html")
        from dashboard import write as dash_write
        llm_rounds = getattr(self.summarizer, "rounds", 0) if self.summarizer else 0
        return dash_write(self.store, path=path, weights=weight_reg.overrides(),
                          redis_stats=self._redis_stats(),
                          bridge_ready=self._bridge_ready(), llm_rounds=llm_rounds)

    # ---- daemon: 指标 + 实时直采 + LLM 摘要 + 仪表盘 (P1/P2/P3 合一) ----
    def serve_daemon(self, interval: int = 60, once: bool = False):
        log.info("context_memory daemon start (interval=%ss)", interval)
        self._start_metrics()
        listener = threading.Thread(target=self.captor.listen, daemon=True, name="ctxmem-listen")
        listener.start()
        if os.environ.get("CTXMEM_LLM", "on") != "off":
            try:
                from llm_summarizer import LlmSummarizer
                self.summarizer = LlmSummarizer(
                    self.store, interval=int(os.environ.get("CTXMEM_LLM_INTERVAL", "1800")))
                threading.Thread(target=self.summarizer.loop, daemon=True,
                                 name="ctxmem-llm").start()
            except Exception as e:
                log.warning("llm summarizer not started (fail-open): %s", e)
        if os.environ.get("CTXMEM_DASHBOARD", "on") != "off":
            threading.Thread(target=self._dashboard_loop, daemon=True,
                             name="ctxmem-dash").start()
        last_consol = time.time()   # === H7 修复: daily consolidate 调度 (首轮不立即跑) ===
        last_embed = 0.0            # === H6 修复: 每 N 分钟跑一次 embed_batch, 拉平 GPU 峰值 ===
        embed_interval = int(os.environ.get("CTXMEM_EMBED_INTERVAL", "1800"))  # 30 min
        while True:
            try:
                r = self.captor.scan_all()
                self._refresh_metrics(r)
                # === H11: scan 全零且 24h+ 无事件 → 数据源疑似死亡, 报警 ===
                age = r.get("last_event_age_s", -1)
                if age > 86400 and time.time() - self._last_alarm_ts > 21600:
                    log.warning(
                        "scan 24h+ 无新事件 (age=%dh), 数据源疑似死亡 — "
                        "检查 Hermes/MEMORY.md/日志采集", age // 3600)
                    self._last_alarm_ts = time.time()
                log.info("scan: %s", r)
                now = time.time()
                if now - last_consol > 86400:    # 24h
                    try:
                        cr = self.store.consolidate()
                        log.info("daily consolidate: %s", cr)
                        # === §10 修复: 同步把 summaries 追加到 MEMORY.md
                        # (hermes 启动时读这个文件, 当作既有事实使用)
                        try:
                            self.store.append_memory_summaries(cr)
                        except Exception as e:
                            log.warning("append MEMORY.md (consolidate) failed: %s", e)
                        last_consol = now
                    except Exception as e:
                        log.warning("consolidate failed (fail-open): %s", e)
                # H6: 异步 batch embed, unembedded 计数下降而非只增不减
                if now - last_embed > embed_interval:
                    last_embed = now
                    try:
                        pending = self.store._conn.execute(
                            "SELECT id FROM observations WHERE embedded=0 LIMIT 64"
                        ).fetchall()
                        if pending:
                            ids = [r[0] for r in pending]
                            n = self.store.embed_batch(ids)
                            if n:
                                log.info("embed_batch: %d/%d obs vec written", n, len(ids))
                    except Exception as e:
                        log.warning("embed_batch scheduling failed (fail-open): %s", e)
                if once:
                    break
            except Exception as e:
                log.warning("scan failed (fail-open): %s", e)
            time.sleep(interval)

    def _start_metrics(self):
        if os.environ.get("CTXMEM_METRICS", "on") == "off":
            return
        try:
            import metrics
            metrics.start_metrics_server(
                port=int(os.environ.get("CTXMEM_METRICS_PORT", "9464")))
        except Exception as e:
            log.warning("metrics server failed (fail-open): %s", e)

    def _refresh_metrics(self, r: Dict):
        try:
            import metrics
            metrics.track_ctxmem_observations(self.store.stats().get("by_kind", {}))
            # 只把真正的 capture 源透到 metrics (scanned_bytes/last_event_age_s 是元数据, 不是 source)
            for src, n in r.items():
                if src in ("scanned_bytes", "last_event_age_s"):
                    continue
                metrics.track_ctxmem_capture(src, n)
            metrics.CTXMEM_LAST_SCAN.set_to_current_time()
        except Exception:
            pass

    def _dashboard_loop(self, every: int = 600):
        while True:
            try:
                self.write_dashboard()
            except Exception as e:
                log.warning("dashboard failed (fail-open): %s", e)
            time.sleep(every)

    def inject_into_prompt(self, prompt: str, budget_tokens: int = 300,
                           intent: str = "default", channel: str = None) -> str:
        """pi_pool 注入点: 把记忆块前置到 prompt (与 Redis 缓存共存)."""
        block = self.inject(prompt, budget_tokens, intent, channel)
        if not block:
            return prompt
        return block + "\n\n" + prompt


# ============================================================
# 工具
# ============================================================
def _parse_iso(iso: Optional[str]) -> float:
    if not iso:
        return time.time()
    try:
        iso = iso.replace("Z", "+00:00")
        return time.mktime(time.strptime(iso[:19], "%Y-%m-%dT%H:%M:%S"))
    except Exception:
        return time.time()


# ============================================================
# CLI
# ============================================================
def cmd_scan(args):
    cm = ContextMemory()
    r = cm.captor.scan_all()
    print("captured:", r)
    print("store:", cm.store.stats())


def cmd_recall(args):
    cm = ContextMemory()
    for h in cm.recall(args.query, limit=args.limit, intent=args.intent):
        print(f"[{h['kind']}] {h['score']:.3f} t{int(h['ts'])} {h['text'][:200]}")


def cmd_inject(args):
    cm = ContextMemory()
    print(cm.inject(args.query, budget_tokens=args.budget, intent=args.intent))


def cmd_consolidate(args):
    cm = ContextMemory()
    print(cm.store.consolidate())


def cmd_dashboard(args):
    cm = ContextMemory()
    path = cm.write_dashboard()
    print("dashboard:", path)


def _single_instance_lock() -> Optional[object]:
    """serve 单实例守护: 用 flock 锁 /run/ctxmem.serve.lock.

    防止重复启动 (曾因 bot worker 手动 nohup serve + systemd 同时拉起,
    双 daemon 抢 9464 端口 + 双消费 Redis 订阅). 拿不到锁 → 退出.
    锁文件放 /run (tmpfs), 系统重启自动清, 不依赖 /root 可写."""
    import fcntl
    try:
        lock_path = Path(os.environ.get("CTXMEM_LOCK", "/run/ctxmem.serve.lock"))
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(lock_path, "w")
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fh.write(str(os.getpid()))
        fh.flush()
        return fh
    except (OSError, BlockingIOError):
        return None


def cmd_serve(args):
    guard = _single_instance_lock()
    if guard is None:
        log.warning("serve: another instance already holds the lock; exiting")
        sys.exit(0)
    cm = ContextMemory()
    try:
        cm.serve_daemon(interval=args.interval, once=args.once)
    finally:
        guard.close()


def cmd_stats(args):
    cm = ContextMemory()
    print(json.dumps(cm.store.stats(), indent=2, ensure_ascii=False))


def cmd_selftest(args):
    """真实数据自检: 采集 → 检索 → 注入, 全程无 LLM."""
    print("== selftest: 采集 ==")
    cm = ContextMemory()
    r = cm.captor.scan_all()
    print("captured:", r)
    s = cm.store.stats()
    print("store:", s)
    assert s["total"] > 0, "必须采集到至少 1 条事实"
    print("\n== selftest: 检索 ==")
    for q in ("用户偏好", "深度修复", "Wayland", "ToDesk"):
        hits = cm.recall(q, limit=3)
        print(f"\nquery={q!r}:")
        for h in hits:
            print(f"  [{h['kind']}] {h['score']:.3f} {h['text'][:80]}")
    print("\n== selftest: 注入 ==")
    block = cm.inject("全量深度修复 排错", budget_tokens=150)
    print(block[:800])
    print(f"\n注入块 tokens ≈ {est_tokens(block)}")
    print("\nselftest PASS")


def main():
    ap = argparse.ArgumentParser(description="Algorithm-Driven Context & Memory Engine")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("scan")
    p = sub.add_parser("recall"); p.add_argument("query"); p.add_argument("--limit", type=int, default=10); p.add_argument("--intent", default="default")
    p = sub.add_parser("inject"); p.add_argument("query"); p.add_argument("--budget", type=int, default=300); p.add_argument("--intent", default="default")
    sub.add_parser("consolidate")
    p = sub.add_parser("serve"); p.add_argument("--interval", type=int, default=60); p.add_argument("--once", action="store_true")
    sub.add_parser("stats")
    sub.add_parser("dashboard")
    sub.add_parser("selftest")
    # === 失忆修复 CLI (2026-08-02): 历史 INFO 噪音回扫清理 ===
    p = sub.add_parser("cleanup-log-noise")
    p.add_argument("--apply", action="store_true",
                   help="真正删除/重分类 (默认 dry-run 只统计)")
    # === P0-C1 CLI (2026-08-04): journald 历史错杀回扫 ===
    p = sub.add_parser("cleanup-journal-noise")
    p.add_argument("--apply", action="store_true",
                   help="真正删除/重分类 (默认 dry-run 只统计)")
    p.add_argument("--since-min", type=float, default=0.0,
                   help="只清理最近 N 分钟内写入的噪音 (过渡期快速清用), 默认全量")
    args = ap.parse_args()
    if args.cmd == "cleanup-log-noise":
        from context_memory import get_cm  # 双检锁单例, 与 daemon 共享同一 DB
        cm = get_cm()
        if cm is None:
            print("ctxmem init failed")
            return 1
        result = cm.cleanup_log_noise(dry_run=not args.apply)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "cleanup-journal-noise":
        from context_memory import get_cm
        cm = get_cm()
        if cm is None:
            print("ctxmem init failed")
            return 1
        min_ts = (time.time() - args.since_min * 60.0) if args.since_min > 0 else 0.0
        result = cm.cleanup_journal_noise(dry_run=not args.apply, min_ts=min_ts)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    {"scan": cmd_scan, "recall": cmd_recall, "inject": cmd_inject,
     "consolidate": cmd_consolidate, "serve": cmd_serve,
     "stats": cmd_stats, "dashboard": cmd_dashboard, "selftest": cmd_selftest}[args.cmd](args)


if __name__ == "__main__":
    main()
