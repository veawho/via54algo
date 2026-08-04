#!/usr/bin/env python3
"""Algorithm-Driven Multi-Agent Router (smista 3-layer architecture + ML Layer 2).

Architecture (inspired by smista.ai's RouteSource):
  Layer 1 (Override):   User explicit override / context-bound rules
                        "I want Pi for this", "use Claude for security review"
  Layer 2 (Learnable):  ML classifier (Qwen3-Embedding + LogReg/MLP)
                        Trained from real user feedback. Wins when confidence
                        >= CONFIDENCE_THRESHOLD and model is warm.
  Layer 2b (Rule):      Demoted regex/keyword rules
                        Only consulted when ML is uncertain (cold start,
                        confidence < threshold, or model not fitted).
                        Most specific match wins.
  Layer 3 (Default):    hermes_main fallback for ambiguous intents

Key invariants (from AtlasOmnia/hermes-tool-router + smista):
  1. Never calls LLM for routing decisions
  2. Pure deterministic Python — same input → same pipeline
  3. Fail-open: low confidence → hermes fallback (never silent miss-route)
  4. Override beats ML beats Rule beats Default (priority)
  5. Specificity tiebreak (most specific rule wins)
  6. ML is opt-in (env LEARNABLE_ROUTER=off → Layer 2 disabled)
  7. Feedback loop is opt-in (env ROUTER_FEEDBACK=on → record to store)

ML feedback loop:
  real_query → predict(intent, conf) → pipeline runs
       ↑                                  ↓
       └── user /correct <intent> ──→ feedback_store
                                          ↓
                                    online partial_fit (immediate)
                                          ↓ (every N feedbacks)
                                    offline MLP retrain (daemon)
"""
import os
import re
import json
import time
import logging
from enum import Enum
from dataclasses import dataclass, field
from typing import Optional, List, Callable, Dict, Any, Tuple

try:
    import metrics
    METRICS_ENABLED = True
except ImportError:
    metrics = None
    METRICS_ENABLED = False


logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger("router")


# ============================================================
# Layer-2 ML configuration
# ============================================================

# Opt-in env flags (invariants 6, 7)
LEARNABLE_ENABLED = os.environ.get("LEARNABLE_ROUTER", "on").lower() in ("1", "on", "true", "yes")
FEEDBACK_ENABLED  = os.environ.get("ROUTER_FEEDBACK", "on").lower() in ("1", "on", "true", "yes")

# Lazy imports — these modules pull in sentence-transformers/sklearn, which
# take ~2s to import. We delay them until classify() actually needs the ML
# layer so the regex-only path stays fast (~0.015 ms/msg).
_learn_router = None
_learn_router_init_ts: Optional[float] = None


def _get_learn_router():
    """Lazy singleton accessor for LearnableRouter."""
    global _learn_router, _learn_router_init_ts
    if _learn_router is None and LEARNABLE_ENABLED:
        try:
            from learnable_router import LearnableRouter
            t0 = time.time()
            _learn_router = LearnableRouter()
            _learn_router_init_ts = time.time() - t0
            log.info(
                f"LearnableRouter loaded in {_learn_router_init_ts:.2f}s "
                f"(n_feedback={_learn_router.store.n_examples()})"
            )
        except Exception as e:
            log.warning(f"LearnableRouter unavailable: {e}")
            _learn_router = None
    return _learn_router


# ============================================================
# Layer 1: Intents (10)
# ============================================================

class Intent(Enum):
    CODE_REVIEW = "code_review"
    BULK_LINT = "bulk_lint"
    DOC_TRANSLATE = "doc_translate"
    MULTI_FILE_EDIT = "multi_file_edit"
    GIT_OPERATION = "git_operation"
    TEST_RUN = "test_run"
    IMAGE_GEN = "image_gen"
    WEB_FETCH = "web_fetch"
    CRON_REPORT = "cron_report"
    GENERIC_CHAT = "generic_chat"
    CONTINUATION = "continuation"   # === Fix #3: 延续上一轮对话 (让 chat_history 起作用)
    TECHNICAL_ISSUE_ROOTCAUSE = "technical_issue_rootcause"  # === 铁律: 技术问题强制根因分析
    # === v2 expansion: 4 new intents (8-pipeline target) ===
    LOG_ANALYZE = "log_analyze"           # P1: log parsing
    DB_QUERY = "db_query"                 # P2: sqlite query
    SERVICE_HEALTH = "service_health"     # P3: systemd probe
    CODE_SEARCH = "code_search"           # P4: ripgrep search


# ============================================================
# Routing decision (smista style)
# ============================================================

@dataclass
class RouteSource:
    """Where a routing decision came from (smista's RouteSource)."""
    OVERRIDE = "override"
    RULE = "rule"
    DEFAULT = "default"
    ML_ONLINE = "ml_online"          # Layer 2: online LogReg
    ML_OFFLINE = "ml_offline"        # Layer 2: offline MLP
    ML_COLD_START = "ml_cold_start"  # Layer 2: ML disabled (cold start)
    ML_UNCERTAIN = "ml_uncertain"    # Layer 2: ML below threshold, fell back


@dataclass
class RoutingDecision:
    intent: Intent
    confidence: float
    pipeline: str
    n_workers: int
    model: str
    timeout_sec: int
    reasoning: str
    source: str  # RouteSource
    specificity: int = 0  # higher = more specific rule matched


# ============================================================
# Layer 1: OVERRIDE rules (user explicit)
# ============================================================

@dataclass
class Override:
    """Explicit override from user (highest priority)."""
    pattern: str  # exact phrase or regex
    intent: Intent
    pipeline: str
    n_workers: int = 1
    model: str = "MiniMax-M3"
    timeout_sec: int = 300
    description: str = ""

    def matches(self, message: str) -> bool:
        return bool(re.search(self.pattern, message, re.IGNORECASE))


OVERRIDES: List[Override] = [
    Override(
        pattern=r"\b(use\s+)?(claude|sonnet)\b.*\b(for\s+)?(security\s+)?(review|audit)\b",
        intent=Intent.CODE_REVIEW,
        pipeline="claude_security_review",
        timeout_sec=600,
        description="User explicitly wants Claude for security review",
    ),
    Override(
        pattern=r"\bpi\s+(批量|parallel|fanout|all)\b",
        intent=Intent.CODE_REVIEW,
        pipeline="code_review_fanout",
        n_workers=8,
        description="User wants Pi parallel fan-out",
    ),
    Override(
        pattern=r"^/pi\s+",
        intent=Intent.GENERIC_CHAT,
        pipeline="pi_prompt",
        description="Slash command: route to Pi directly",
    ),
    Override(
        pattern=r"^/hermes\s+",
        intent=Intent.GENERIC_CHAT,
        pipeline="hermes_main",
        description="Slash command: force Hermes",
    ),
    Override(
        pattern=r"^/cron\s+",
        intent=Intent.CRON_REPORT,
        pipeline="cron_report",
        description="Slash command: cron",
    ),
    # === v2 expansion: 4 new override entries ===
    Override(
        pattern=r"^/log\s+",
        intent=Intent.LOG_ANALYZE,
        pipeline="log_analyze",
        timeout_sec=90,
        description="Slash command: explicit log analyze",
    ),
    Override(
        pattern=r"^/db\s+",
        intent=Intent.DB_QUERY,
        pipeline="db_query",
        timeout_sec=60,
        description="Slash command: explicit db query",
    ),
    Override(
        pattern=r"^/health\s+",
        intent=Intent.SERVICE_HEALTH,
        pipeline="service_health",
        timeout_sec=60,
        description="Slash command: explicit service health",
    ),
    Override(
        pattern=r"^/search\s+",
        intent=Intent.CODE_SEARCH,
        pipeline="code_search",
        timeout_sec=90,
        description="Slash command: explicit code search",
    ),
    Override(
        pattern=r"^/services?\s*$",
        intent=Intent.SERVICE_HEALTH,
        pipeline="service_health",
        timeout_sec=60,
        description="Slash command: bare /service — broad health sweep",
    ),
    # === v2 expansion: regex overrides (stronger than ML) for new intents ===
    # Log analyze — bare 'tail/grep/cat X.log' / X.out / X.json should always win
    # Allow common flags (-f, -n, -F) between verb and path; also match bare /var/log paths.
    Override(
        pattern=r"\b(?:tail|head|cat|less|grep)\b(?:\s+-\w+)*(?:\s+\d+)?\s+[^\n]*\.(?:log|out|json)\b|\b(?:tail|head|cat|less)\b(?:\s+-\w+)*(?:\s+\d+)?\s+/?(?:var/)?log/\S*",
        intent=Intent.LOG_ANALYZE,
        pipeline="log_analyze",
        timeout_sec=90,
        description="Force log_analyze when message is a tail/grep on a log file (with/without extension)",
    ),
    # DB query — explicit SELECT / sqlite3. Use a callable matches() so the pattern
    # is permissive enough for SELECT * / SELECT col FROM / INSERT-look-alikes etc.
    # but still specific enough not to swallow normal chat.
    Override(
        pattern=r"(?:\bSELECT\s+\*(?=\s|$)|\bSELECT\s+\w[\w,\s.*()+-]*\s+FROM\b|\bsqlite3?\s+[^\n]+\.db|\bsqlite3?\s+-\w+)",
        intent=Intent.DB_QUERY,
        pipeline="db_query",
        timeout_sec=60,
        description="Force db_query when message is explicit SQL",
    ),
    # Service health — explicit systemctl / journalctl
    Override(
        pattern=r"\b(?:systemctl\s+(?:status|is-active|is-failed|list-units)|journalctl)\b",
        intent=Intent.SERVICE_HEALTH,
        pipeline="service_health",
        timeout_sec=60,
        description="Force service_health on explicit systemd probes",
    ),
    # Code search — explicit ripgrep / rg with file pattern
    Override(
        pattern=r"\b(?:rg|ripgrep)\b\s+[^\n]*",
        intent=Intent.CODE_SEARCH,
        pipeline="code_search",
        timeout_sec=90,
        description="Force code_search on explicit rg/ripgrep",
    ),
]


# ============================================================
# Layer 2: RULES (regex, specificity-sorted)
# ============================================================

@dataclass
class Rule:
    """Specificity-sorted routing rule."""
    pattern: str
    intent: Intent
    pipeline: str
    n_workers: int = 1
    model: str = "MiniMax-M3"
    timeout_sec: int = 300
    confidence: float = 0.9
    description: str = ""
    specificity: int = 0  # computed

    def matches(self, message: str) -> bool:
        return bool(re.search(self.pattern, message, re.IGNORECASE))


def _calc_specificity(pattern: str) -> int:
    """Heuristic: longer/more specific patterns rank higher."""
    score = 0
    score += len(pattern) * 2  # length matters most
    score += pattern.count("?") * 1  # character class
    score += pattern.count("|") * 1  # alternation
    score -= pattern.count(".*") * 2  # wildcards reduce specificity
    return max(0, score)


# All rules, specificity computed from pattern
RULES: List[Rule] = [
    # Code review
    Rule(r"\breview\s+(?:all\s+files\s+in\s+|files?\s+in\s+)?(?:src|lib|tests?|app|cmd|internal)/", Intent.CODE_REVIEW, "code_review_fanout", n_workers=4),
    Rule(r"(?:审查|审计).*(?:[\w./-]+\.(?:py|js|ts|go|rs|java|cpp|c|h|md)|代码|安全|漏洞)", Intent.CODE_REVIEW, "code_review_fanout", confidence=0.9),
    Rule(r"\b(?:review|audit)\b(?=.*[\w/.-]+\.(?:py|js|ts|go|rs|java|cpp|c|h|md))", Intent.CODE_REVIEW, "code_review_fanout", confidence=0.9),
    Rule(r"\b(?:review|audit|security|vulnerability)\b(?=.*(?:src|lib|tests?|app|cmd|internal)/)", Intent.CODE_REVIEW, "code_review_fanout", confidence=0.85),
    # Bulk lint
    Rule(r"\b(?:lint|format|检查|格式化)\s+(?:all|every|全部|所有)", Intent.BULK_LINT, "bulk_lint_fanout", n_workers=8),
    Rule(r"\b(?:lint|format|检查|格式化)\s+\*", Intent.BULK_LINT, "bulk_lint_fanout", n_workers=4),
    # Doc translate
    Rule(r"\btranslate\b.*\bto\s+\w+", Intent.DOC_TRANSLATE, "doc_translate_fanout", n_workers=4),
    Rule(r"翻译.*(?:成|为|到)(?:中文|英文|英语|日文|日语|韩文|韩语|法文|法语|德文|德语|西班牙文|西班牙语|\w+)", Intent.DOC_TRANSLATE, "doc_translate_fanout", n_workers=4),
    Rule(r"(?:translate|翻译)", Intent.DOC_TRANSLATE, "doc_translate_fanout", n_workers=2, confidence=0.85),
    # Multi-file edit
    Rule(r"\b(?:rename|refactor)\b.*\bin\s+[\w./]+", Intent.MULTI_FILE_EDIT, "multi_file_edit", n_workers=4),
    Rule(r"\b(?:rename|refactor|改|替换)\b", Intent.MULTI_FILE_EDIT, "multi_file_edit", confidence=0.85),
    # Git
    Rule(r"\bgit\s+(commit|push|pull|merge|rebase|branch|status|diff|log|fetch|clone)\b", Intent.GIT_OPERATION, "git_op"),
    Rule(r"\b(?:PR|pull request)\b", Intent.GIT_OPERATION, "git_op"),
    # Test
    Rule(r"\b(?:run\s+)?(?:pytest|jest|mocha|cargo\s+test|go\s+test|npm\s+test|yarn\s+test)\b", Intent.TEST_RUN, "test_run"),
    Rule(r"\b(?:测试|test)\s+(?:all|every|全部)", Intent.TEST_RUN, "test_run", confidence=0.85),
    # Image
    Rule(r"\b(?:draw|画|generate\s+image|生成图|image\s+gen)\b", Intent.IMAGE_GEN, "image_gen"),
    # Web
    Rule(r"https?://\S+", Intent.WEB_FETCH, "web_fetch"),
    Rule(r"\b(?:fetch|download|下载)\b\s+\S+", Intent.WEB_FETCH, "web_fetch", confidence=0.8),
    # Cron
    Rule(r"\b(?:cron|定时|schedule)\b", Intent.CRON_REPORT, "cron_report", confidence=0.85),
    # === v2 expansion: 4 new pipeline rules ===
    # Log analyze
    Rule(r"\b(?:tail|grep|cat|less|head)\b[^\n]*\.(?:log|out|json)\b", Intent.LOG_ANALYZE, "log_analyze", confidence=0.9),
    Rule(r"\b(?:log|日志)\s+(?:analyze|分析|check|查看|读)[^\n]*\.(?:log|out|json)?", Intent.LOG_ANALYZE, "log_analyze", confidence=0.85),
    # DB query
    Rule(r"\b(?:SELECT|sqlite3?)\b[^\n]*\.(?:db|sqlite)", Intent.DB_QUERY, "db_query", confidence=0.92),
    Rule(r"\b(?:query|查询)\b[^\n]*(?:state|kanban|verification_evidence)\.db", Intent.DB_QUERY, "db_query", confidence=0.88),
    # Service health
    Rule(r"\b(?:systemctl|service\s+status|journalctl)\b", Intent.SERVICE_HEALTH, "service_health", confidence=0.9),
    Rule(r"\b(?:check|看|查)\b[^\n]*(?:service|服务)\b[^\n]*(?:status|状态|health|健康)", Intent.SERVICE_HEALTH, "service_health", confidence=0.85),
    # Code search
    Rule(r"\b(?:grep|rg|ripgrep|find\s+[^\n]*-name)\b[^\n]*\.(?:py|js|ts|go|rs|java|cpp|c|h|md)\b", Intent.CODE_SEARCH, "code_search", confidence=0.88),
    Rule(r"\b(?:find|search|grep|找|搜)\b[^\n]*\b(?:function|class|def\s+\w+|method)\b[^\n]*\b(?:in|at|on)\b", Intent.CODE_SEARCH, "code_search", confidence=0.85),
]

# Compute specificity once
for rule in RULES:
    rule.specificity = _calc_specificity(rule.pattern)
RULES.sort(key=lambda r: r.specificity, reverse=True)


# ============================================================
# Layer 3: DEFAULT (hermes fallback)
# ============================================================

@dataclass
class DefaultRoute:
    """Fallback for unmatched intents."""
    pipeline: str = "hermes_main"
    n_workers: int = 1
    model: str = "MiniMax-M3"
    timeout_sec: int = 300
    confidence: float = 0.5
    description: str = "Fallback to hermes LLM-driven handling"


DEFAULT_ROUTE = DefaultRoute()


# ============================================================
# Intent → pipeline binding (single source of truth)
# ============================================================
# Both the regex rules AND the ML classifier resolve to an Intent, and this
# table is the bridge from Intent to the dispatchable pipeline. Centralising
# it here means the ML layer doesn't need to know about pipelines — only
# about intents. Same confidence / worker / timeout regardless of which
# layer picked the intent, which keeps the router's observable behaviour
# stable across upgrades.

INTENT_BINDINGS: Dict[str, Dict[str, Any]] = {
    Intent.CODE_REVIEW.value: {
        "pipeline":   "code_review_fanout",
        "n_workers":  4,
        "model":      "MiniMax-M3",
        "timeout_sec": 600,
        "min_conf":   0.70,  # ML must reach this to win
    },
    Intent.BULK_LINT.value: {
        "pipeline":   "bulk_lint_fanout",
        "n_workers":  8,
        "model":      "MiniMax-M3",
        "timeout_sec": 240,
        "min_conf":   0.65,
    },
    Intent.DOC_TRANSLATE.value: {
        "pipeline":   "doc_translate_fanout",
        "n_workers":  4,
        "model":      "MiniMax-M3",
        "timeout_sec": 240,
        "min_conf":   0.60,
    },
    Intent.MULTI_FILE_EDIT.value: {
        "pipeline":   "multi_file_edit",
        "n_workers":  4,
        "model":      "MiniMax-M3",
        "timeout_sec": 300,
        "min_conf":   0.60,
    },
    Intent.GIT_OPERATION.value: {
        "pipeline":   "git_op",
        "n_workers":  1,
        "model":      "MiniMax-M3",
        "timeout_sec": 60,
        "min_conf":   0.85,  # git operations are sensitive — stay conservative
    },
    Intent.TEST_RUN.value: {
        "pipeline":   "test_run",
        "n_workers":  1,
        "model":      "MiniMax-M3",
        "timeout_sec": 180,
        "min_conf":   0.70,
    },
    Intent.IMAGE_GEN.value: {
        "pipeline":   "image_gen",
        "n_workers":  1,
        "model":      "MiniMax-M3",
        "timeout_sec": 120,
        "min_conf":   0.70,
    },
    Intent.WEB_FETCH.value: {
        "pipeline":   "web_fetch",
        "n_workers":  1,
        "model":      "MiniMax-M3",
        "timeout_sec": 60,
        "min_conf":   0.65,
    },
    Intent.CRON_REPORT.value: {
        "pipeline":   "cron_report",
        "n_workers":  1,
        "model":      "MiniMax-M3",
        "timeout_sec": 60,
        "min_conf":   0.70,
    },
    Intent.GENERIC_CHAT.value: {
        "pipeline":   "hermes_main",
        "n_workers":  1,
        "model":      "MiniMax-M3",
        "timeout_sec": 300,
        "min_conf":   0.0,  # generic_chat is the sink — no min
    },
    Intent.TECHNICAL_ISSUE_ROOTCAUSE.value: {
        "pipeline":   "rootcause_analysis",
        "n_workers":  1,
        "model":      "MiniMax-M3",
        "timeout_sec": 120,
        "min_conf":   0.0,  # 铁律规则，无条件触发
    },
    # === v2 expansion: 4 new pipeline bindings ===
    Intent.LOG_ANALYZE.value: {
        "pipeline":   "log_analyze",
        "n_workers":  1,
        "model":      "MiniMax-M3",
        "timeout_sec": 90,
        "min_conf":   0.65,
    },
    Intent.DB_QUERY.value: {
        "pipeline":   "db_query",
        "n_workers":  1,
        "model":      "MiniMax-M3",
        "timeout_sec": 60,
        "min_conf":   0.80,  # SQL is sensitive — stay conservative
    },
    Intent.SERVICE_HEALTH.value: {
        "pipeline":   "service_health",
        "n_workers":  1,
        "model":      "MiniMax-M3",
        "timeout_sec": 60,
        "min_conf":   0.75,
    },
    Intent.CODE_SEARCH.value: {
        "pipeline":   "code_search",
        "n_workers":  1,
        "model":      "MiniMax-M3",
        "timeout_sec": 90,
        "min_conf":   0.65,
    },
}


def _binding_for(intent_name: str, fallback: Optional[Dict] = None) -> Dict[str, Any]:
    """Look up the dispatchable config for an intent. Safe defaults."""
    return INTENT_BINDINGS.get(intent_name, fallback or {
        "pipeline": DEFAULT_ROUTE.pipeline,
        "n_workers": DEFAULT_ROUTE.n_workers,
        "model": DEFAULT_ROUTE.model,
        "timeout_sec": DEFAULT_ROUTE.timeout_sec,
        "min_conf": 0.0,
    })


# ============================================================
# Main router (3-layer)
# ============================================================



# ============================================================
# Invariants (combined from AtlasOmnia/hermes-tool-router + smista.ai)
# ============================================================
# 1. Route before schema assembly or do not claim savings
# 2. Classify once per session (缓存 decisions in context)
# 3. active_pipelines is monotonic (只能加, 不能删; 用户可以 Override 但不能 downgrade)
# 4. Missing/invalid confidence fails open (退回 hermes_main, 不静默选错)
# 5. Dynamic registry names drive recovery (pipeline 不存在 → NoRouteError)
# 6. Override > Rule > Default (3 层优先级, NEVER inverse)
# 7. External classification is opt-in (默认纯 deterministic, 不要 LLM 选)
# ============================================================


# === Override caching (invariant 2) ===
_DECISION_CACHE: Dict[str, RoutingDecision] = {}


# Lazy module-level cache for KNN lookup — avoid re-importing knowledge.* and
# re-resolving sys.path on every classify() call (H1 perf fix).
_KNN_DEPS: Optional[Tuple[Any, Any, Any]] = None


def _knn_get_deps():
    """Resolve & cache (embed, lance, ksettings) once per process."""
    global _KNN_DEPS
    if _KNN_DEPS is not None:
        return _KNN_DEPS
    import sys
    try:
        from platform_paths import KNOWLEDGE_SRC
        _know = str(KNOWLEDGE_SRC)
    except ImportError:
        _know = "/root/knowledge/src"
    if _know not in sys.path:
        sys.path.insert(0, _know)
    from knowledge.embedder import embed
    from knowledge.store import lance, settings as ksettings
    _KNN_DEPS = (embed, lance, ksettings)
    return _KNN_DEPS


def _knn_lookup(message: str) -> Tuple[Optional[str], float]:
    """Nearest-neighbour intent lookup over the LanceDB knowledge base.

    Searches the primary chunk table for the closest historical sample and
    returns (intent, similarity) when a correction row is hit, else (None, 0).
    Only rows with meta.kind == "feedback" (human corrections) are used, so
    ordinary documents never steer the router.
    """
    embed, lance, ksettings = _knn_get_deps()

    db = lance()
    name = ksettings.lancedb_table
    if name not in db.table_names():
        return None, 0.0
    # unload_after: the bot embeds one query per message; keep the GPU card
    # free for sync/rerank jobs instead of pinning ~2.4 GiB VRAM 24/7.
    vec = embed([message], unload_after=True)
    if vec.size == 0:
        return None, 0.0
    tbl = db.open_table(name)
    results = tbl.search(vec[0].tolist()).limit(5).to_list()
    for row in results:
        try:
            meta = json.loads(row.get("meta") or "{}")
        except Exception:
            continue
        sim = float(row.get("_distance", 1.0))
        conf = max(0.0, 1.0 - sim)
        kind = meta.get("kind")
        if kind == "feedback":
            intent = meta.get("intent")
            if intent:
                return intent, conf
        # OKF human-reviewed concept rows: only trust high-similarity hits
        if (
            meta.get("okf_type") in ("Playbook", "Reference", "Skill", "Tool")
            and meta.get("okf_trust") == "human-reviewed"
            and conf >= 0.72
        ):
            intent = meta.get("intent") or _intent_from_title(meta.get("title", ""))
            if intent:
                return intent, conf * 0.9
    return None, 0.0


def _intent_from_title(title: str):
    """Map an OKF concept title to a router intent by keyword."""
    t = (title or "").lower()
    for intent, words in (
        ("code_review", ("review", "pull request", "pr ")),
        ("git_operation", ("git", "commit", "branch", "merge")),
        ("test_run", ("test", "pytest", "run tests")),
        ("web_fetch", ("http", "https", "fetch", "download")),
        ("image_gen", ("image", "png", "generate")),
        ("doc_translate", ("translate", "中文", "english")),
        ("bulk_lint", ("lint", "format", "cleanup")),
    ):
        if any(w in t for w in words):
            return intent
    return None


def _classify_ml(message: str, ctx: Dict) -> Optional[RoutingDecision]:
    """Layer 2 (Learnable). Returns a RoutingDecision or None if ML is silent.

    ML is silent when:
      - LEARNABLE_ENABLED is False
      - LearnableRouter failed to load (cold start, OOM, etc.)
      - n_examples < MIN_TRAINING_EXAMPLES (cold start)
      - no fitted model yet (need `learnable_router train` first)
      - intent_to_binding lookup fails (defensive)
    """
    if not LEARNABLE_ENABLED:
        return None
    lr = _get_learn_router()
    if lr is None:
        return None
    # Layer 2.5: KNN pre-retrieval from the LanceDB knowledge base. Historical
    # user-correction samples (written by LearnableRouter._feedback_to_lancedb)
    # outrank a cold ML prediction: if the closest past correction agrees with
    # the ML guess we boost confidence; if it disagrees with high similarity we
    # trust the recorded human correction instead. Fail soft on RAG unavailability.
    knn_intent = None
    knn_conf = 0.0
    try:
        knn_intent, knn_conf = _knn_lookup(message)
    except Exception as e:
        log.debug(f"KNN lookup skipped: {e}")
    try:
        intent, conf, src = lr.predict(message)
    except Exception as e:
        log.warning(f"ML predict failed: {e}")
        return None
    # [Phase 2 U2] KNN 三路决策:
    #   override:    knn 高置信且反对 ML → 直接信任历史纠正 (>= 0.55)
    #   boost:       knn 同向 → 加权 (>= 0.45)
    #   downgrade:   knn 中等反对 → 保留 ML intent, 但压低 conf (0.45-0.55)
    # 阈值从 0.70 → 0.55: 让 0.50-0.70 区间的中等信号真正发挥作用
    if knn_intent and knn_conf >= 0.55 and knn_intent != intent:
        # Human-corrected history disagrees with the fresh ML guess
        # -> trust the recorded correction (it is ground truth).
        log.info(f"KNN override: {intent} -> {knn_intent} (sim={knn_conf:.2f})")
        intent, conf, src = knn_intent, max(knn_conf, conf), "knn_override"
    elif knn_intent == intent and knn_conf >= 0.45:
        # boost: agree with recorded feedback, bump ML confidence
        conf = min(1.0, conf + 0.15 * knn_conf)
        src = f"{src}+knn"
    elif knn_intent and knn_conf >= 0.45 and knn_intent != intent:
        # downgrade: ML 与中等 KNN 反对 → 保留 ML intent 但乘 0.7 抑信
        # 避免 100% 错误的 ML 自信满格 (例如 default 黑洞)
        conf = conf * 0.7
        src = f"{src}+knn_disagree"
    if not intent:
        # cold_start / no_model / embed_error / class_mismatch → silent
        if src in ("no_model", "cold_start"):
            log.debug(f"ML silent (src={src}); falling back to rule")
        return None
    binding = _binding_for(intent)
    if conf < binding["min_conf"]:
        log.debug(f"ML below min_conf ({conf:.3f} < {binding['min_conf']:.2f}); falling back")
        return None  # caller will fall through to regex
    decision = RoutingDecision(
        intent=Intent(intent),
        confidence=conf,
        pipeline=binding["pipeline"],
        n_workers=binding["n_workers"],
        model=binding["model"],
        timeout_sec=binding["timeout_sec"],
        reasoning=f"ML ({src}, conf={conf:.3f}) → intent={intent}",
        source=src,
        specificity=5_000,  # beats rule, loses to override
    )
    return decision


def _classify_inner(message: str, context: Optional[Dict] = None) -> RoutingDecision:
    """Pure routing logic — no observability side-effects.

    Layer 0 (铁律) > Layer 1 (Override) > Layer 2 (ML) > Layer 2b (Rule) > Layer 3 (Default).
    Caches decision per session_id (hermes-tool-router invariant #2).
    """
    ctx = context or {}

    # Invariant 2: classify once per session
    session_id = ctx.get("session_id")
    if session_id and session_id in _DECISION_CACHE:
        log.debug(f"Using cached decision for session {session_id}")
        return _DECISION_CACHE[session_id]

    # ============================================================
    # Layer 0: 铁律规则 — 技术问题根因分析（最高优先级）
    # ============================================================
    # 在消息进入正常路由前，先检测是否包含技术问题信号。
    # 如果是，直接路由到 rootcause_analysis pipeline，
    # 由 rootcause_analyzer 完成完整分析。
    # 此规则不可关闭，不可被 override 覆盖。
    try:
        from rootcause_analyzer import detect_technical_signal
        tech_signal = detect_technical_signal(message, context=ctx)
        if tech_signal is not None and tech_signal.confidence >= 0.60:
            log.info(
                f"Layer 0 铁律触发: kind={tech_signal.kind} "
                f"conf={tech_signal.confidence:.2f} "
                f"error={tech_signal.error_text[:60] if tech_signal.error_text else ''}"
            )
            return RoutingDecision(
                intent=Intent.TECHNICAL_ISSUE_ROOTCAUSE,
                confidence=tech_signal.confidence,
                pipeline="rootcause_analysis",
                n_workers=1,
                model="MiniMax-M3",
                timeout_sec=120,
                reasoning=f"Layer 0 铁律: 检测到技术问题({tech_signal.kind}, conf={tech_signal.confidence:.2f})",
                source="rootcause_rule",
                specificity=100_000,  # 最高优先级 — 铁律不可被任何规则覆盖
            )
    except Exception as e:
        # 铁律引擎不可用时降级（fail-open），不阻塞正常路由
        log.debug(f"Layer 0 铁律 skipped (engine unavailable): {e}")

    # Layer 1: Override
    for ov in OVERRIDES:
        if ov.matches(message):
            log.debug(f"Override matched: {ov.description}")
            return RoutingDecision(
                intent=ov.intent,
                confidence=1.0,
                pipeline=ov.pipeline,
                n_workers=ov.n_workers,
                model=ov.model,
                timeout_sec=ov.timeout_sec,
                reasoning=f"Override: {ov.description}",
                source=RouteSource.OVERRIDE,
                specificity=10_000,  # always wins
            )

    # Layer 2: ML classifier (Qwen3-Embedding + LR/MLP)
    ml_decision = _classify_ml(message, ctx)
    if ml_decision is not None:
        # === Fix #3: 短 + 有最近对话 + ML 低 conf → 升级为 continuation (让 chat_history 起作用)
        if ml_decision.confidence < 0.6 and ctx.get("recent_turns"):
            msg_compact = re.sub(r"[？?！!,。.\s]+", "", message.strip())
            if len(msg_compact) <= 8 and len(message.strip()) <= 25:
                log.debug("Fix #3: ML low conf (%.2f) + short msg + recent_turns → continuation",
                          ml_decision.confidence)
                ml_decision = RoutingDecision(
                    intent=Intent.CONTINUATION,
                    confidence=0.85,
                    pipeline="hermes_main",
                    n_workers=1,
                    model=DEFAULT_ROUTE.model,
                    timeout_sec=DEFAULT_ROUTE.timeout_sec,
                    reasoning=f"Fix #3: continuation override (was ML→{ml_decision.intent.value}@{ml_decision.confidence:.2f})",
                    source=RouteSource.RULE,
                    specificity=6000,
                )
        log.debug(f"ML matched: {ml_decision.reasoning}")
        if session_id:
            _DECISION_CACHE[session_id] = ml_decision
        return ml_decision

    # Layer 2b: Rule (regex, specificity-sorted) — fallback when ML is silent
    for rule in RULES:
        if rule.matches(message):
            log.debug(f"Rule matched: {rule.description} (spec={rule.specificity})")
            return RoutingDecision(
                intent=rule.intent,
                confidence=rule.confidence,
                pipeline=rule.pipeline,
                n_workers=rule.n_workers,
                model=rule.model,
                timeout_sec=rule.timeout_sec,
                reasoning=f"Rule: {rule.description}",
                source=RouteSource.RULE,
                specificity=rule.specificity,
            )

    # Layer 3: Default
    # === Fix #3: 延续上一轮 — 短查询 + 有最近对话 → 按 continuation 路由
    # 让 chat_history (Fix #1) 被准确利用, 而不是被低 confidence 抹平
    if ctx.get("recent_turns"):
        msg_compact = message.strip()
        msg_no_punct = re.sub(r"[？?！!,。.\s]+", "", msg_compact)
        # 条件: 短 (< 15 chars 实际字符) 且去除标点后剩 < 8 个
        is_short = len(msg_no_punct) <= 8 and len(msg_compact) <= 25
        # 同时不能被上面任何 Layer 匹配 (一般默认路径才走到这里)
        if is_short:
            log.debug("Fix #3: continuation intent detected (short msg + chat_history)")
            return RoutingDecision(
                intent=Intent.CONTINUATION,
                confidence=0.85,    # 足以跨过 smart_route 的 0.7 threshold
                pipeline="hermes_main",
                n_workers=1,
                model=DEFAULT_ROUTE.model,
                timeout_sec=DEFAULT_ROUTE.timeout_sec,
                reasoning="Fix #3: continuation (short follow-up + recent turns)",
                source=RouteSource.RULE,
                specificity=5000,   # 低于 Override(10000) 高于通用 Rule (≤50)
            )

    # Special case: cron context
    if ctx.get("trigger") == "cron":
        return RoutingDecision(
            intent=Intent.CRON_REPORT,
            confidence=0.99,
            pipeline="cron_report",
            n_workers=1,
            model=DEFAULT_ROUTE.model,
            timeout_sec=60,
            reasoning="Cron trigger context",
            source=RouteSource.DEFAULT,
        )

    decision = RoutingDecision(
        intent=Intent.GENERIC_CHAT,
        confidence=DEFAULT_ROUTE.confidence,
        pipeline=DEFAULT_ROUTE.pipeline,
        n_workers=DEFAULT_ROUTE.n_workers,
        model=DEFAULT_ROUTE.model,
        timeout_sec=DEFAULT_ROUTE.timeout_sec,
        reasoning=f"Default: {DEFAULT_ROUTE.description}",
        source=RouteSource.DEFAULT,
        specificity=0,
    )
    if session_id:
        _DECISION_CACHE[session_id] = decision
    return decision


def classify(message: str, context: Optional[Dict] = None) -> RoutingDecision:
    """Public entry point — wraps _classify_inner with observability.

    Layer 0 — 铁律规则：
      凡是遇到技术问题，不论是自己发现的，还是用户提示的，都必须整理完整的根因信息，
      然后用根因信息去 GitHub 搜索高 star 的生产级成熟的相关项目、相关 skills，
      以及类似问题的 issues，综合整理推理后，给出最佳路径/最优解决方案。
      这是必须默认触发的铁律，优先级高于所有其他层。

    Side effects (best-effort, fail-open):
      - Append one JSONL line to /root/data/algorithm_traces.jsonl
        (algorithm layer observability; enabled by default, opt-out via
        ROUTER_TRACE=0). See trace_writer.py for schema.
      - Increment Prometheus Counter/Histogram in metrics.py.
        (Prometheus was dead before because all callers used `classify`,
        not `classify_with_metrics`; this wrapper now makes both work
        from any caller.)

    Returns:
        RoutingDecision (identical to _classify_inner).
    """
    ctx = context or {}
    t0 = time.monotonic()
    try:
        decision = _classify_inner(message, ctx)
    except Exception:
        # If inner blows up, re-raise — observability hooks below must
        # not silently swallow routing errors.
        raise
    elapsed_ms = (time.monotonic() - t0) * 1000.0

    # ---- observability: trace + metrics (best-effort, fail-open) ----
    # Detect Layer 0 铁律 fire for trace annotation
    try:
        source_val = (
            decision.source.value
            if hasattr(decision.source, "value")
            else str(decision.source)
        )
    except Exception:
        source_val = "unknown"
    layer0_fired = source_val == "rootcause_rule"

    try:
        from trace_writer import get_trace_writer
        get_trace_writer().record(
            decision, message, ctx,
            elapsed_ms=elapsed_ms,
            layer0_fired=layer0_fired,
        )
    except Exception as e:
        # Promote first-failure to WARNING so we don't silently lose traces
        # (see trace_writer.py: init EROFS used to disable tracing forever).
        # Demote back to DEBUG after 3 consecutive failures so we don't spam.
        _tw_fail_key = "_tw_fail_count"
        cur = getattr(classify, _tw_fail_key, 0)
        if cur < 3:
            log.warning(f"trace_writer.record failed (non-fatal): {e}")
        elif cur == 3:
            log.warning(f"trace_writer.record failed {cur} times, demoting to debug: {e}")
        elif cur % 100 == 0:
            log.debug(f"trace_writer.record still failing ({cur} total): {e}")
        setattr(classify, _tw_fail_key, cur + 1)

    # ---- P1 hardening: skip_trace audit row (2026-08-02) ----
    # Before this, when L0/L1/L2 hit a high-confidence decision that
    # routed directly to a specialized pipeline (NOT fallback_to_pi),
    # the algorithm_traces.jsonl file got one entry per message —
    # but operational dashboards couldn't tell "no fallback was
    # considered" from "trace writer silently broke". We now emit a
    # guaranteed audit row whose intent=="skip_trace" so every incoming
    # message leaves at least one JSONL line for forensics.
    # - When pipeline=="hermes_main": fallback_to_pi IS the dispatch,
    #   so we do NOT write skip_trace (fallback_to_pi writes its own
    #   entry on observe side).
    # - When pipeline=="pi_prompt": direct Pi RPC, also bypasses
    #   fallback_to_pi, so we still write skip_trace.
    # - For all other pipelines: specialized dispatch, skip_trace.
    try:
        from trace_writer import get_trace_writer as _tw
        _pipeline = getattr(decision, "pipeline", "") or ""
        _uses_fallback = _pipeline == "hermes_main"
        if not _uses_fallback:
            try:
                _src_label = (
                    decision.source.value
                    if hasattr(decision.source, "value")
                    else str(decision.source)
                )
            except Exception:
                _src_label = "unknown"
            try:
                _intent_label = (
                    decision.intent.value
                    if hasattr(decision, "intent") and hasattr(decision.intent, "value")
                    else str(getattr(decision, "intent", "unknown"))
                )
            except Exception:
                _intent_label = "unknown"
            _reason = (
                f"L={_src_label} hit: {_intent_label} -> {_pipeline} "
                f"(conf={decision.confidence:.2f}); fallback_to_pi bypassed"
            )
            _tw().record_skip_trace(
                reason=_reason,
                message=message,
                context=ctx,
                bypass_target="fallback_to_pi",
                decision=decision,
            )
    except Exception as _e:
        # Audit row is best-effort — never block classify().
        log.debug(f"skip_trace audit write failed (non-fatal): {_e}")

    try:
        if METRICS_ENABLED:
            import metrics
            metrics.track_route(
                intent=decision.intent.value if hasattr(decision.intent, "value") else str(decision.intent),
                source=source_val,
                pipeline=decision.pipeline,
                confidence=decision.confidence,
                latency_ms=elapsed_ms,
            )
    except Exception as e:
        log.debug(f"metrics.track_route skipped (non-fatal): {e}")

    return decision


# ============================================================
# Pipeline registry (smista-style extension points)
# ============================================================

PIPELINES: Dict[str, Callable[..., str]] = {}


def register_pipeline(name: str):
    """Decorator to register a pipeline function."""
    def decorator(fn):
        PIPELINES[name] = fn
        log.info(f"Registered pipeline: {name}")
        return fn
    return decorator


# ============================================================
# Convenience: dispatch (route + execute)
# ============================================================

def route_and_dispatch(
    message: str,
    context: Optional[Dict] = None,
    cwd: Optional[str] = None,
) -> Dict[str, Any]:
    if cwd is None:
        try:
            from platform_paths import DEFAULT_CWD
            cwd = str(DEFAULT_CWD)
        except ImportError:
            cwd = "/root"
    """Route and dispatch to pipeline. Returns dict with result."""
    ctx = context or {}
    decision = classify(message, ctx)

    log.info(
        f"Route: intent={decision.intent.value} "
        f"pipeline={decision.pipeline} "
        f"conf={decision.confidence:.2f} "
        f"source={decision.source} "
        f"spec={decision.specificity}"
    )

    pipeline_fn = PIPELINES.get(decision.pipeline)
    if not pipeline_fn:
        # Try to load from telegram_adapter (which has all built-ins)
        try:
            from telegram_adapter import PIPELINE_DISPATCH
            pipeline_fn = PIPELINE_DISPATCH.get(decision.pipeline)
        except ImportError:
            pass

    # 铁律规则 — 如果路由到 rootcause_analysis，使用 rootcause_analyzer 处理
    if decision.intent == Intent.TECHNICAL_ISSUE_ROOTCAUSE:
        try:
            from rootcause_analyzer import get_analyzer
            rca = get_analyzer()
            result = rca.analyze_message(message, channel=ctx.get("channel"), provider=ctx.get("provider"))
            if result:
                report = rca.format_report(result)
                log.info(f"铁律分析完成: {result.category}/{result.severity} elapsed={result.elapsed_ms:.0f}ms")
                return {
                    "status": "ok",
                    "result": report,
                    "decision": _decision_to_dict(decision),
                    "rootcause": {
                        "signal_hash": result.signal_hash,
                        "root_cause": result.root_cause,
                        "best_path": result.best_path[:200],
                        "severity": result.severity,
                    }
                }
            return {
                "status": "ok",
                "result": "未检测到技术问题信号，跳过铁律分析。",
                "decision": _decision_to_dict(decision),
            }
        except Exception as e:
            log.exception(f"铁律分析失败: {e}")
            return {
                "status": "error",
                "error": f"铁律分析失败: {e}",
                "decision": _decision_to_dict(decision),
            }

    pipeline_fn = PIPELINES.get(decision.pipeline)
    if not pipeline_fn:
        # Try to load from telegram_adapter (which has all built-ins)
        try:
            from telegram_adapter import PIPELINE_DISPATCH
            pipeline_fn = PIPELINE_DISPATCH.get(decision.pipeline)
        except ImportError:
            pass

    if not pipeline_fn:
        return {
            "status": "error",
            "error": f"Pipeline {decision.pipeline} not registered",
            "decision": _decision_to_dict(decision),
        }

    try:
        result = pipeline_fn(message, {**ctx, "cwd": cwd})
        return {
            "status": "ok",
            "result": result,
            "decision": _decision_to_dict(decision),
        }
    except Exception as e:
        log.exception(f"Pipeline {decision.pipeline} failed")
        # 铁律规则：pipeline 执行失败后，自动触发根因分析
        try:
            from rootcause_analyzer import get_analyzer
            rca = get_analyzer()
            rc_result = rca.analyze_error(
                error=str(e),
                channel=ctx.get("channel"),
                provider=decision.model,
                context={"pipeline": decision.pipeline, "intent": decision.intent.value},
            )
            if rc_result:
                log.info(f"铁律错误分析: {rc_result.category}/{rc_result.severity} — {rc_result.best_path[:100]}")
        except Exception as rce:
            log.debug(f"铁律错误分析降级: {rce}")

        return {
            "status": "error",
            "error": str(e),
            "decision": _decision_to_dict(decision),
        }


def _decision_to_dict(d: RoutingDecision) -> dict:
    return {
        "intent": d.intent.value,
        "confidence": d.confidence,
        "pipeline": d.pipeline,
        "n_workers": d.n_workers,
        "model": d.model,
        "timeout_sec": d.timeout_sec,
        "reasoning": d.reasoning,
        "source": d.source,
        "specificity": d.specificity,
    }


# === Metrics wrapper ===
def classify_with_metrics(message, context=None):
    """classify with metrics tracking."""
    start = time.time()
    d = classify(message, context)
    elapsed_ms = (time.time() - start) * 1000
    if METRICS_ENABLED:
        try:
            metrics.track_route(
                intent=d.intent.value,
                source=d.source,
                pipeline=d.pipeline,
                confidence=d.confidence,
                latency_ms=elapsed_ms,
            )
        except Exception:
            pass
    return d


# === Feedback loop (online + offline) ===
def record_feedback(
    query: str,
    predicted: str,
    correct: str,
    user_id: str = "anon",
    channel: str = "telegram",
    confidence: float = 0.0,
    source: str = "user_feedback",
    auto_train_threshold: Optional[int] = None,
) -> Dict[str, Any]:
    """Record a single (query, predicted, correct) tuple for online learning.

    Side effects:
      - Persists to FeedbackStore (Redis + JSONL).
      - Triggers online partial_fit on LearnableRouter (immediate).
      - Triggers full offline MLP retrain when n_since_fit exceeds the
        threshold (default 80 new feedbacks).

    [Phase 1] `source` 参数: 用于统计分桶 (user_feedback / implicit_positive /
    implicit_correction / seed / history_rule)。stats() 会按 source 切分桶。

    Opt-out via ROUTER_FEEDBACK=off. Returns an empty dict in that case.
    """
    if not FEEDBACK_ENABLED:
        return {"status": "disabled"}
    lr = _get_learn_router()
    if lr is None:
        return {"status": "no_learnable_router"}

    out = lr.feedback(
        query=query,
        predicted=predicted,
        correct=correct,
        user_id=user_id,
        channel=channel,
        confidence=confidence,
        source=source,
    )

    # Optional auto-retrain: caller can request offline retrain on demand.
    if auto_train_threshold is not None and out.get("online", {}).get(
        "n_since_fit", 0
    ) >= auto_train_threshold:
        log.info("record_feedback: triggering offline retrain (threshold met)")
        out["offline_retrain"] = lr.retrain()
    return out


def get_router_stats() -> Dict[str, Any]:
    """Public stats view: counts by intent, ML status, last retrain."""
    lr = _get_learn_router()
    if lr is None:
        return {
            "learnable_enabled": LEARNABLE_ENABLED,
            "feedback_enabled": FEEDBACK_ENABLED,
            "learn_router_loaded": False,
            "intents_configured": list(INTENT_BINDINGS.keys()),
        }
    s = lr.stats()
    s["learnable_enabled"] = LEARNABLE_ENABLED
    s["feedback_enabled"] = FEEDBACK_ENABLED
    s["intents_configured"] = list(INTENT_BINDINGS.keys())
    return s


# ============================================================
# CLI
# ============================================================

if __name__ == "__main__":
    import sys
    if len(sys.argv) < 2:
        print("Usage:")
        print("  algorithm_router.py <message>            # classify once")
        print("  algorithm_router.py feedback <q> <pred> <correct> [--user X]")
        print("  algorithm_router.py train [--bootstrap]  # offline MLP retrain")
        print("  algorithm_router.py stats               # router + ML stats")
        sys.exit(0)

    subcmd = sys.argv[1]
    if subcmd == "feedback":
        # algorithm_router.py feedback <query> <predicted> <correct> [--user X]
        if len(sys.argv) < 5:
            print("usage: algorithm_router.py feedback <q> <pred> <correct> [--user X]")
            sys.exit(1)
        user = "anon"
        args = sys.argv[5:]
        if "--user" in args:
            i = args.index("--user")
            user = args[i + 1]
        out = record_feedback(
            query=sys.argv[2],
            predicted=sys.argv[3],
            correct=sys.argv[4],
            user_id=user,
            channel="cli",
        )
        print(json.dumps(out, indent=2, ensure_ascii=False))
        sys.exit(0)

    if subcmd == "train":
        lr = _get_learn_router()
        if lr is None:
            print("LearnableRouter not loaded")
            sys.exit(1)
        if "--bootstrap" in sys.argv:
            lr.bootstrap(force=True)
        out = lr.retrain()
        print(json.dumps(out, indent=2))
        sys.exit(0)

    if subcmd == "stats":
        print(json.dumps(get_router_stats(), indent=2, default=str))
        sys.exit(0)

    # Default: classify <message>
    msg = " ".join(sys.argv[1:])
    d = classify(msg)
    print(json.dumps(_decision_to_dict(d), indent=2, ensure_ascii=False))