#!/usr/bin/env python3
"""rootcause_analyzer.py — 技术问题根因分析引擎（铁律强制触发）。

铁律规则（默认触发，不可关闭）：
  凡是遇到技术问题，不论是自己发现的，还是用户提示的，都必须整理完整的根因信息，
  然后用根因信息去 GitHub 搜索高 star 的生产级成熟的相关项目、相关 skills，
  以及类似问题的 issues，综合整理推理后，给出最佳路径/最优解决方案。

设计原则：
  * 纯确定性分析：不依赖 LLM 做根因判断，只使用正则/规则匹配 + 本地缓存
  * 渐进式搜索：先本地缓存 → 再 GitHub API（带限流保护）
  * 预算约束：所有输出受 token 预算限制（复用 context_memory 的 budget 贪心）
  * 降级安全：GitHub API 不可用时回退到本地 skill 匹配 + 已知问题库
  * 幂等写入：结果写入 SQLite 缓存，重复问题不重复搜索

数据流：
  技术问题信号 → compile_rootcause() → github_search() → synthesize() → 最佳路径

用法：
    from rootcause_analyzer import RootCauseAnalyzer
    rca = RootCauseAnalyzer()
    result = rca.analyze(
        signal="rate limit 429 on pi RPC",
        context={"provider": "minimax-cn", "channel": "telegram", "error": "429 Too Many Requests"}
    )
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import time
import hashlib
import threading
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

# ── 跨平台路径引导 ──
try:
    from platform_paths import DATA_DIR as _PP_DATA_DIR, bootstrap_algorithm_path
    bootstrap_algorithm_path()
except ImportError:
    _PP_DATA_DIR = Path("/root/data")
from urllib.parse import quote_plus

log = logging.getLogger("rootcause-analyzer")

# ============================================================
# 配置
# ============================================================

# GitHub API 配置（可选，无 token 时走降级路径）
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
GITHUB_API_BASE = "https://api.github.com"
GITHUB_SEARCH_CACHE_TTL = 3600 * 24  # 24h 缓存

# 本地缓存数据库
CACHE_DIR = Path(os.environ.get("ROOTCAUSE_CACHE_DIR", str(_PP_DATA_DIR / "rootcause")))
CACHE_DB = CACHE_DIR / "rootcause_cache.db"

# 已知问题库（内置常见问题模式，无需联网）
KNOWN_ISSUES_DB = CACHE_DIR / "known_issues.json"

# Token 预算
MAX_ANALYSIS_TOKENS = 1500  # 分析报告最大 token
MAX_SEARCH_RESULTS = 5      # 每类搜索结果上限

# 锁
_cache_lock = threading.Lock()

# ============================================================
# 数据结构
# ============================================================

@dataclass
class TechnicalSignal:
    """描述一个技术问题信号。"""
    raw: str                          # 原始消息/错误文本
    kind: str = "unknown"             # error | rate_limit | timeout | crash | network | config | user_report
    confidence: float = 0.0           # 0-1 信号可信度
    provider: Optional[str] = None    # 哪个 provider 产生的
    channel: Optional[str] = None     # 哪个 channel
    error_text: Optional[str] = None  # 提取的错误信息
    stack_trace: Optional[str] = None # 堆栈（如果有）
    context: dict = field(default_factory=dict)


@dataclass
class RootCause:
    """根因分析结果。"""
    signal_hash: str                  # 信号的 sha256 前缀
    root_cause: str                   # 根因描述
    impact: str                       # 影响范围
    category: str                     # 分类: network | provider | config | code | dependency | rate_limit
    severity: str                     # critical | high | medium | low
    similar_projects: List[dict] = field(default_factory=list)   # 搜索到的 GitHub 项目
    similar_skills: List[dict] = field(default_factory=list)      # 本地匹配的 skills
    similar_issues: List[dict] = field(default_factory=list)      # 类似问题/解决方案
    best_path: str = ""               # 最优解决方案
    alternatives: List[str] = field(default_factory=list)         # 备选方案
    confidence: float = 0.0           # 分析的置信度
    elapsed_ms: float = 0.0
    cached: bool = False
    timestamp: float = 0.0


# ============================================================
# 技术问题信号检测器（确定性规则）
# ============================================================

# 技术问题正则模式（按优先级排序）
_TECHNICAL_PATTERNS: List[Tuple[str, str, float, str]] = [
    # 错误/异常
    (r"(?i)(error|exception|traceback|failed|failure|crash|oom|killed)", "error", 0.95, "exception"),
    (r"(?i)(stack trace|at\s+\S+\.\w+\(|File\s+\"|line \d+,\s+in)", "error", 0.98, "stack_trace"),
    (r"(?i)(segmentation fault|segfault|SIGSEGV|SIGKILL|SIGTERM)", "crash", 0.99, "crash"),
    # 限流
    (r"(?i)(429|rate.limit|too many requests|throttle|retry after)", "rate_limit", 0.95, "rate_limit"),
    (r"(?i)(503|502|504|service unavailable|bad gateway|temporarily unavailable)", "rate_limit", 0.90, "service_down"),
    # 网络
    (r"(?i)(timeout|connection refused|connection reset|connection closed|network.*unreachable|dns.*fail)", "network", 0.95, "network"),
    (r"(?i)(api\.telegram\.org|149\.154\.\d+\.\d+).*(fail|timeout|error)", "network", 0.98, "telegram_network"),
    # 配置
    (r"(?i)(missing.*env|env.*not.*set|config.*error|configuration.*invalid)", "config", 0.90, "config"),
    (r"(?i)(permission denied|access denied|unauthorized|403|401)", "config", 0.95, "auth"),
    # 依赖
    (r"(?i)(import.*error|module.*not.*found|no module named|package.*not.*found)", "dependency", 0.95, "import_error"),
    (r"(?i)(pip install|install.*failed|dependency.*conflict|version.*mismatch)", "dependency", 0.90, "install"),
    # 内存/资源
    (r"(?i)(out of memory|memory.*exhaust|cannot allocate|cuda.*out of memory)", "error", 0.98, "oom"),
    (r"(?i)(disk full|no space left|storage.*exhaust|inode)", "error", 0.95, "disk_full"),
    # 用户报告的技术问题
    (r"(?i)(bug|issue|problem|wrong|incorrect|not working|broken|malfunction)", "user_report", 0.70, "user_report"),
    (r"(?i)(为什么.*(失败|错误|不行)|怎么.*(修|解决|fix)|help.*(error|issue))", "user_report", 0.75, "user_help"),
]


def detect_technical_signal(
    message: str,
    error: Optional[str] = None,
    context: Optional[Dict] = None,
) -> Optional[TechnicalSignal]:
    """检测消息中是否包含技术问题信号。

    Args:
        message: 用户消息或错误消息
        error: 可选的错误文本（优先级高于 message）
        context: 可选的上下文信息

    Returns:
        检测到信号时返回 TechnicalSignal，否则 None
    """
    source = error or message
    if not source:
        return None

    ctx = context or {}

    # 用户主动报告技术问题
    user_report_patterns = [
        r"(?i)(有.*(bug|问题|错误)|出.*(问题|故障)|报错|异常|挂了|崩了)",
        r"(?i)(技术.*问题|系统.*错误|程序.*崩溃|服务器.*异常)",
        r"(?i)(how.*(fix|solve|resolve|debug|handle)|what.*(error|issue|problem|wrong))",
        r"(?i)(为什么.*(失败|错误|不行|不能用)|怎么.*(修|解决|fix))",
    ]
    for pat in user_report_patterns:
        if re.search(pat, message):
            return TechnicalSignal(
                raw=message,
                kind="user_report",
                confidence=0.80,
                error_text=message,
                context=ctx,
            )

    # 确定性模式匹配
    best_signal = None
    best_conf = 0.0
    for pattern, kind, conf, sub_kind in _TECHNICAL_PATTERNS:
        m = re.search(pattern, source)
        if m:
            # extract error text around the match
            start = max(0, m.start() - 60)
            end = min(len(source), m.end() + 60)
            excerpt = source[start:end].strip()
            if conf > best_conf:
                best_conf = conf
                best_signal = TechnicalSignal(
                    raw=source,
                    kind=kind,
                    confidence=conf,
                    error_text=excerpt,
                    provider=ctx.get("provider"),
                    channel=ctx.get("channel"),
                    context=ctx,
                )

    # 如果错误参数存在但无模式匹配，按 error 处理
    if best_signal is None and error:
        return TechnicalSignal(
            raw=source,
            kind="error",
            confidence=0.80,
            error_text=source[:200],
            provider=ctx.get("provider"),
            channel=ctx.get("channel"),
            context=ctx,
        )

    return best_signal


# ============================================================
# 已知问题库（内置，无需联网）
# ============================================================

_KNOWN_ISSUES: Optional[Dict[str, List[Dict]]] = None


def _load_known_issues() -> Dict[str, List[Dict]]:
    """加载已知问题库。"""
    global _KNOWN_ISSUES
    if _KNOWN_ISSUES is not None:
        return _KNOWN_ISSUES

    default_issues = {
        "rate_limit": [
            {
                "pattern": "429",
                "title": "Pi RPC 429 限流",
                "cause": "Pi CLI 对 provider API 调用频次超过限制（默认 60 req/min）",
                "fix": "回退到降级链下一 provider（sensenova/deepseek-v4-flash），同时增加指数退避重试",
                "projects": ["pi-coding-agent (本地)", "tenacity (Python 重试库)"],
                "skills": ["algorithm-router (路由降级链已在 provider_adapter.py 实现)"],
            },
            {
                "pattern": "rate limit",
                "title": "GitHub API 限流",
                "cause": "未认证请求 60 req/h，已认证 5000 req/h",
                "fix": "设置 GITHUB_TOKEN 环境变量，或使用 GH_ENTERPRISE_TOKEN",
                "projects": ["PyGithub", "gh CLI"],
                "skills": [],
            },
        ],
        "network": [
            {
                "pattern": "Telegram",
                "title": "Telegram API 连接失败",
                "cause": "Telegram API 服务器（api.telegram.org / 149.154.166.110）不可达，可能因 DNS 污染或网络防火墙",
                "fix": "1) 配置备用 DNS（8.8.8.8 / 1.1.1.1）\n2) 使用代理连接\n3) 切换到 Discord/Feishu 通道",
                "projects": ["python-telegram-bot", "telethon"],
                "skills": ["channel_adapter (已有 TelegramAdapter 重连机制)"],
            },
            {
                "pattern": "timeout",
                "title": "Provider API 超时",
                "cause": "模型推理超时（默认 300s）或网络连接慢",
                "fix": "1) 增加 timeout 参数\n2) 切换到更快的模型（deepseek-v4-flash）\n3) 检查网络延迟",
                "projects": ["httpx (超时配置)", "aiometer (并发限流)"],
                "skills": ["provider_adapter (降级链)"],
            },
        ],
        "config": [
            {
                "pattern": "env",
                "title": "环境变量缺失",
                "cause": "必需的环境变量未设置（如 PI_API_KEY, GITHUB_TOKEN, TELEGRAM_TOKEN 等）",
                "fix": "检查 .env 文件或环境变量设置，参考 .env.example",
                "projects": ["python-dotenv", "direnv"],
                "skills": [],
            },
            {
                "pattern": "permission",
                "title": "权限不足",
                "cause": "文件/目录权限不正确，或 API token 无足够权限",
                "fix": "chmod 修复文件权限，检查 API token scope",
                "projects": [],
                "skills": [],
            },
        ],
        "dependency": [
            {
                "pattern": "import",
                "title": "Python 模块导入失败",
                "cause": "依赖未安装或版本冲突",
                "fix": "pip install -r requirements.txt 或 uv sync",
                "projects": ["uv (快速包管理器)", "pip-tools"],
                "skills": [],
            },
        ],
        "oom": [
            {
                "pattern": "CUDA",
                "title": "GPU 显存不足（CUDA OOM）",
                "cause": "模型推理或 embedding 占满 GPU 显存",
                "fix": "1) 设置 CUDA_VISIBLE_DEVICES 限制 GPU\n2) 使用 unload_after=True 及时释放\n3) 切换到 CPU 推理",
                "projects": ["sentence-transformers (支持 device 参数)", "transformers (device_map)"],
                "skills": ["algorithm_router (已实现 unload_after=True)"],
            },
        ],
    }

    # 尝试从文件加载扩展库
    try:
        if CACHE_DIR.exists():
            issues_file = CACHE_DIR / "known_issues.json"
            if issues_file.exists():
                with open(issues_file) as f:
                    custom = json.load(f)
                for k, v in custom.items():
                    if k in default_issues:
                        default_issues[k].extend(v)
                    else:
                        default_issues[k] = v
    except Exception as e:
        log.debug(f"known_issues.json load skipped: {e}")

    _KNOWN_ISSUES = default_issues
    return _KNOWN_ISSUES


# ============================================================
# 本地 skill 匹配（复用 skill_registry）
# ============================================================

def _match_local_skills(signal: TechnicalSignal) -> List[Dict]:
    """匹配本地注册的 skills。

    返回匹配的 skill 列表，按相关性排序。
    """
    results = []
    try:
        from skill_registry import get_registry
        reg = get_registry()
        # 根据信号关键词搜索
        keywords = re.findall(r'\w+', signal.error_text or signal.raw)[:10]
        seen = set()
        for kw in keywords:
            if len(kw) < 3:
                continue
            matches = reg.match(kw)
            for m in matches:
                if m.name not in seen:
                    seen.add(m.name)
                    results.append({
                        "name": m.name,
                        "description": m.description[:200],
                        "path": m.path,
                        "tags": m.tags,
                    })
    except Exception as e:
        log.debug(f"skill registry match skipped: {e}")

    return results[:MAX_SEARCH_RESULTS]


# ============================================================
# GitHub 搜索（可选，带限流保护）
# ============================================================

def _github_search_repos(query: str) -> List[Dict]:
    """搜索 GitHub 高 star 仓库。

    降级安全：无 token / 网络不可用 → 返回空列表。
    """
    if not GITHUB_TOKEN:
        return []

    try:
        import urllib.request
        import urllib.error

        encoded_q = quote_plus(f"{query} stars:>100")
        url = f"{GITHUB_API_BASE}/search/repositories?q={encoded_q}&sort=stars&per_page={MAX_SEARCH_RESULTS}"
        req = urllib.request.Request(url)
        req.add_header("Authorization", f"token {GITHUB_TOKEN}")
        req.add_header("Accept", "application/vnd.github.v3+json")

        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())

        results = []
        for item in data.get("items", [])[:MAX_SEARCH_RESULTS]:
            results.append({
                "name": item.get("full_name", ""),
                "stars": item.get("stargazers_count", 0),
                "description": (item.get("description") or "")[:200],
                "url": item.get("html_url", ""),
                "language": item.get("language", ""),
                "topics": item.get("topics", []),
            })
        return results
    except Exception as e:
        log.debug(f"GitHub search skipped: {e}")
        return []


def _github_search_issues(query: str) -> List[Dict]:
    """搜索 GitHub 相关 issues。

    降级安全：无 token / 网络不可用 → 返回空列表。
    """
    if not GITHUB_TOKEN:
        return []

    try:
        import urllib.request
        import urllib.error

        encoded_q = quote_plus(f"{query} is:issue is:closed")
        url = f"{GITHUB_API_BASE}/search/issues?q={encoded_q}&sort=comments&per_page={MAX_SEARCH_RESULTS}"
        req = urllib.request.Request(url)
        req.add_header("Authorization", f"token {GITHUB_TOKEN}")
        req.add_header("Accept", "application/vnd.github.v3+json")

        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())

        results = []
        for item in data.get("items", [])[:MAX_SEARCH_RESULTS]:
            results.append({
                "title": item.get("title", ""),
                "url": item.get("html_url", ""),
                "state": item.get("state", ""),
                "comments": item.get("comments", 0),
                "body": (item.get("body") or "")[:300],
            })
        return results
    except Exception as e:
        log.debug(f"GitHub issues search skipped: {e}")
        return []


def _github_search(query: str) -> Tuple[List[Dict], List[Dict]]:
    """GitHub 搜索入口（仓库 + issues）。

    先查缓存，再查 API。
    """
    # 缓存检查
    cache_key = hashlib.sha256(query.encode()).hexdigest()[:16]
    cached = _cache_get(f"github_{cache_key}")
    if cached is not None:
        return cached.get("repos", []), cached.get("issues", [])

    repos = _github_search_repos(query)
    issues = _github_search_issues(query)

    # 写入缓存
    _cache_set(f"github_{cache_key}", {"repos": repos, "issues": issues}, ttl=GITHUB_SEARCH_CACHE_TTL)
    return repos, issues


# ============================================================
# 本地缓存（SQLite）
# ============================================================

def _init_cache():
    """初始化 SQLite 缓存数据库。"""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    with _cache_lock:
        conn = sqlite3.connect(str(CACHE_DB))
        conn.execute("""
            CREATE TABLE IF NOT EXISTS rootcause_cache (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                created_at REAL NOT NULL DEFAULT (julianday('now')),
                expires_at REAL NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS rootcause_results (
                signal_hash TEXT PRIMARY KEY,
                signal_raw TEXT NOT NULL,
                result TEXT NOT NULL,
                created_at REAL NOT NULL DEFAULT (julianday('now')),
                cached_count INTEGER DEFAULT 0
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_rootcause_expires
            ON rootcause_cache(expires_at)
        """)
        conn.commit()
        conn.close()


def _cache_get(key: str) -> Optional[Any]:
    """从缓存读取。"""
    try:
        conn = sqlite3.connect(str(CACHE_DB))
        row = conn.execute(
            "SELECT value FROM rootcause_cache WHERE key = ? AND expires_at > julianday('now')",
            (key,)
        ).fetchone()
        conn.close()
        if row:
            return json.loads(row[0])
    except Exception:
        pass
    return None


def _cache_set(key: str, value: Any, ttl: int = 3600):
    """写入缓存。"""
    try:
        import datetime
        conn = sqlite3.connect(str(CACHE_DB))
        expires = (datetime.datetime.utcnow().timestamp() + ttl) / 86400.0  # julianday
        conn.execute(
            "INSERT OR REPLACE INTO rootcause_cache (key, value, expires_at) VALUES (?, ?, ?)",
            (key, json.dumps(value), expires)
        )
        conn.commit()
        conn.close()
    except Exception as e:
        log.debug(f"cache write skipped: {e}")


# ============================================================
# 根因分析器
# ============================================================

class RootCauseAnalyzer:
    """技术问题根因分析器。

    铁律规则的核心引擎。分析技术问题信号，搜索 GitHub，
    匹配本地 skills，综合推理出最佳路径。

    线程安全。
    """

    def __init__(self):
        _init_cache()
        self._known_issues = _load_known_issues()
        self._lock = threading.Lock()

    # ------------------------------------------------------------------
    # 主入口
    # ------------------------------------------------------------------

    def analyze(
        self,
        signal: Optional[TechnicalSignal] = None,
        message: str = "",
        error: Optional[str] = None,
        context: Optional[Dict] = None,
    ) -> Optional[RootCause]:
        """分析技术问题信号。

        Args:
            signal: 已检测到的 TechnicalSignal
            message: 原始消息（当 signal 为 None 时自动检测）
            error: 错误文本
            context: 上下文

        Returns:
            RootCause 分析结果，未检测到信号时返回 None
        """
        t0 = time.monotonic()

        # 步骤 1: 检测信号
        if signal is None:
            signal = detect_technical_signal(message, error, context)
        if signal is None:
            return None

        # 步骤 2: 计算信号 hash（用于缓存/去重）
        signal_hash = hashlib.sha256(
            f"{signal.kind}:{signal.error_text or signal.raw}".encode()
        ).hexdigest()[:16]

        # 检查缓存
        cached = self._load_cached(signal_hash)
        if cached:
            return cached

        # 步骤 3: 匹配已知问题库
        known_match = self._match_known_issues(signal)

        # 步骤 4: 搜索本地 skills
        skills = _match_local_skills(signal)

        # 步骤 5: GitHub 搜索（带限流保护）
        search_query = self._build_search_query(signal)
        repos, issues = [], []
        if search_query:
            repos, issues = _github_search(search_query)

        # 步骤 6: 综合推理 → 最佳路径
        root_cause, impact, category, severity, best_path, alternatives = (
            self._synthesize(signal, known_match, repos, skills, issues)
        )

        result = RootCause(
            signal_hash=signal_hash,
            root_cause=root_cause,
            impact=impact,
            category=category,
            severity=severity,
            similar_projects=repos,
            similar_skills=skills,
            similar_issues=issues + ([known_match] if known_match else []),
            best_path=best_path,
            alternatives=alternatives,
            confidence=signal.confidence * (0.9 if known_match else 0.6),
            elapsed_ms=(time.monotonic() - t0) * 1000,
            timestamp=time.time(),
        )

        # 缓存结果
        self._save_cached(result)
        log.info(
            f"RootCause分析完成: {category}/{severity} "
            f"conf={result.confidence:.2f} "
            f"elapsed={result.elapsed_ms:.0f}ms "
            f"projects={len(repos)} skills={len(skills)} issues={len(issues)}"
        )
        return result

    # ------------------------------------------------------------------
    # 内部方法
    # ------------------------------------------------------------------

    def _load_cached(self, signal_hash: str) -> Optional[RootCause]:
        """从缓存加载分析结果。"""
        try:
            conn = sqlite3.connect(str(CACHE_DB))
            row = conn.execute(
                "SELECT result FROM rootcause_results WHERE signal_hash = ?",
                (signal_hash,)
            ).fetchone()
            conn.close()
            if row:
                data = json.loads(row[0])
                rc = RootCause(**data)
                rc.cached = True
                log.debug(f"RootCause cache hit: {signal_hash}")
                return rc
        except Exception:
            pass
        return None

    def _save_cached(self, result: RootCause):
        """缓存分析结果。"""
        try:
            conn = sqlite3.connect(str(CACHE_DB))
            conn.execute(
                """INSERT OR REPLACE INTO rootcause_results
                   (signal_hash, signal_raw, result, cached_count)
                   VALUES (?, ?, ?,
                       COALESCE((SELECT cached_count + 1 FROM rootcause_results
                                 WHERE signal_hash = ?), 0))""",
                (result.signal_hash, result.root_cause[:200],
                 json.dumps(asdict(result)), result.signal_hash)
            )
            conn.commit()
            conn.close()
        except Exception as e:
            log.debug(f"cache save skipped: {e}")

    def _match_known_issues(self, signal: TechnicalSignal) -> Optional[Dict]:
        """匹配已知问题库。"""
        text = signal.error_text or signal.raw
        for category, issues in self._known_issues.items():
            for issue in issues:
                if re.search(issue["pattern"], text, re.IGNORECASE):
                    return {
                        "category": category,
                        "title": issue["title"],
                        "cause": issue["cause"],
                        "fix": issue["fix"],
                        "projects": issue.get("projects", []),
                        "skills": issue.get("skills", []),
                    }
        return None

    def _build_search_query(self, signal: TechnicalSignal) -> str:
        """构建 GitHub 搜索查询。"""
        parts = []
        if signal.error_text:
            # 提取关键词
            words = re.findall(r'\w+', signal.error_text)
            # 过滤常见词
            stopwords = {'the', 'a', 'an', 'is', 'was', 'are', 'were', 'be',
                         'has', 'have', 'had', 'do', 'does', 'did', 'not',
                         'error', 'failed', 'failure', 'exception', 'get',
                         'got', 'this', 'that', 'it', 'in', 'on', 'at', 'to',
                         'for', 'of', 'with', 'by', 'from', 'as', 'at'}
            keywords = [w for w in words if w.lower() not in stopwords and len(w) > 2][:5]
            parts.extend(keywords)
        if signal.provider:
            parts.append(signal.provider)
        if signal.channel:
            parts.append(signal.channel)
        return " ".join(parts) if parts else ""

    def _synthesize(
        self,
        signal: TechnicalSignal,
        known_match: Optional[Dict],
        repos: List[Dict],
        skills: List[Dict],
        issues: List[Dict],
    ) -> Tuple[str, str, str, str, str, List[str]]:
        """综合推理，生成最佳路径。

        这是铁律规则的核心推理步骤。
        """
        # 1. 根因
        if known_match:
            root_cause = known_match["cause"]
            category = known_match["category"]
        else:
            root_cause = self._infer_root_cause(signal)
            category = signal.kind

        # 2. 影响范围
        impact = self._infer_impact(signal, category)

        # 3. 严重程度
        severity = self._infer_severity(signal, category)

        # 4. 最佳路径
        best_path = self._infer_best_path(signal, known_match, repos, skills, issues)

        # 5. 备选方案
        alternatives = self._infer_alternatives(signal, known_match, repos, skills)

        return root_cause, impact, category, severity, best_path, alternatives

    def _infer_root_cause(self, signal: TechnicalSignal) -> str:
        """根据信号类型推断根因。"""
        text = signal.error_text or signal.raw
        kind = signal.kind

        if kind == "rate_limit":
            return (
                f"API 限流触发：{signal.provider or 'provider'} 返回 429 状态码。"
                f"限流通常因请求频率超过 provider 的配额限制（默认 ~60 req/min）。"
                f"降级链已配置（minimax-cn → sensenova → deepseek），但需确保重试策略正确。"
            )
        elif kind == "network":
            return (
                f"网络连接失败：{signal.provider or 'unknown'} 不可达。"
                f"可能原因：DNS 解析失败、防火墙拦截、或 API 服务器宕机。"
            )
        elif kind == "config":
            return (
                f"配置错误：{text[:100]}。"
                f"环境变量缺失或权限配置不正确。"
            )
        elif kind == "dependency":
            return (
                f"依赖缺失：{text[:100]}。"
                f"Python 包未安装或版本冲突。"
            )
        elif kind == "error":
            return (
                f"运行时错误：{text[:150]}。"
                f"需要进一步分析错误上下文确定精确根因。"
            )
        else:
            return (
                f"技术问题（{kind}）：{text[:100]}。"
                f"建议检查日志和错误上下文。"
            )

    def _infer_impact(self, signal: TechnicalSignal, category: str) -> str:
        """推断影响范围。"""
        if signal.channel:
            base = f"影响 channel: {signal.channel}"
        else:
            base = "影响当前服务"

        if category in ("rate_limit", "network"):
            return f"{base} — 服务暂时不可用，降级链生效"
        elif category in ("config", "auth"):
            return f"{base} — 需要管理员介入修复配置"
        elif category in ("dependency",):
            return f"{base} — 需要重新安装依赖"
        elif category in ("oom", "crash"):
            return f"{base} — 严重稳定性问题，可能导致服务重启"
        else:
            return f"{base} — 功能受限"

    def _infer_severity(self, signal: TechnicalSignal, category: str) -> str:
        """推断严重程度。"""
        if category in ("crash", "oom", "auth"):
            return "critical"
        elif category in ("rate_limit", "network", "config"):
            return "high"
        elif category in ("dependency",):
            return "medium"
        else:
            return "low"

    def _infer_best_path(
        self,
        signal: TechnicalSignal,
        known_match: Optional[Dict],
        repos: List[Dict],
        skills: List[Dict],
        issues: List[Dict],
    ) -> str:
        """综合所有信息，推理最佳路径。"""
        parts = []

        # 如果有已知匹配，优先使用已知修复方案
        if known_match:
            parts.append(f"【已知问题匹配】{known_match['title']}")
            parts.append(f"📋 根因：{known_match['cause']}")
            parts.append(f"🔧 修复方案：{known_match['fix']}")
            if known_match.get('projects'):
                parts.append(f"📦 参考项目：{', '.join(known_match['projects'])}")
            if known_match.get('skills'):
                parts.append(f"🎯 相关 Skills：{', '.join(known_match['skills'])}")
            return "\n".join(parts)

        # 构建最佳路径
        parts.append(f"【技术问题诊断】{signal.kind.upper()}")

        # 来自 GitHub 的高 star 项目
        if repos:
            parts.append("\n📦 高 Star 参考项目（GitHub）：")
            for r in repos[:3]:
                parts.append(f"  - {r['name']} ⭐{r['stars']} — {r['description']}")

        # 本地 skills
        if skills:
            parts.append("\n🎯 本地匹配 Skills：")
            for s in skills[:3]:
                parts.append(f"  - {s['name']}: {s['description']}")

        # 类似 issues
        if issues:
            parts.append("\n🔍 类似 Issues 解决方案：")
            for i in issues[:3]:
                parts.append(f"  - {i['title']}: {i['url']}")

        # 通用最佳路径
        parts.append(f"\n🛠 最优路径建议：")
        if signal.kind == "rate_limit":
            parts.append("  1. 立即切换到降级链下一 provider（sensenova/deepseek-v4-flash）")
            parts.append("  2. 对当前 provider 增加指数退避重试（间隔 1s, 2s, 4s, 8s...）")
            parts.append("  3. 如频繁触发，联系 provider 提升配额")
        elif signal.kind == "network":
            parts.append("  1. 检查 DNS 配置（尝试 8.8.8.8 / 1.1.1.1）")
            parts.append("  2. 检查网络连通性（ping / curl -v）")
            parts.append("  3. 如使用代理，检查代理配置")
            parts.append("  4. 切换到备用网络通道（如 Discord → Telegram）")
        elif signal.kind == "config":
            parts.append("  1. 检查 .env 文件是否完整")
            parts.append("  2. 验证必需环境变量已设置")
            parts.append("  3. 检查文件/目录权限")
        elif signal.kind == "dependency":
            parts.append("  1. 运行 pip install -r requirements.txt")
            parts.append("  2. 检查 Python 版本兼容性")
            parts.append("  3. 使用 uv sync 快速重装")
        else:
            parts.append("  1. 查看完整错误日志（journalctl / log file）")
            parts.append("  2. 根据错误类型查阅 GitHub issues")
            parts.append("  3. 如为新问题，提交 issue 并附上完整上下文")

        return "\n".join(parts)

    def _infer_alternatives(
        self,
        signal: TechnicalSignal,
        known_match: Optional[Dict],
        repos: List[Dict],
        skills: List[Dict],
    ) -> List[str]:
        """生成备选方案。"""
        alts = []

        if signal.kind == "rate_limit":
            alts.append("使用 provider_adapter 的降级链自动切换")
            alts.append("增加请求间隔，减少并发数")
        elif signal.kind == "network":
            alts.append("配置 SOCKS5/HTTP 代理")
            alts.append("切换到 ChannelAdapter 的备用通道")
        elif signal.kind == "config":
            alts.append("重新运行 setup/install 脚本")
            alts.append("检查 .env.example 对比缺失配置")
        else:
            alts.append("在 GitHub 搜索类似 issue 获取社区方案")
            alts.append("检查 skill_registry 中是否有相关技能")

        return alts[:3]

    # ------------------------------------------------------------------
    # 便捷方法
    # ------------------------------------------------------------------

    def analyze_message(
        self,
        message: str,
        channel: Optional[str] = None,
        provider: Optional[str] = None,
    ) -> Optional[RootCause]:
        """便捷方法：从消息直接分析。"""
        signal = detect_technical_signal(message, context={
            "channel": channel,
            "provider": provider,
        })
        if signal is None:
            return None
        return self.analyze(signal=signal)

    def analyze_error(
        self,
        error: str,
        channel: Optional[str] = None,
        provider: Optional[str] = None,
        context: Optional[Dict] = None,
    ) -> Optional[RootCause]:
        """便捷方法：从错误文本分析。"""
        signal = TechnicalSignal(
            raw=error,
            kind="error",
            confidence=0.95,
            error_text=error[:500],
            provider=provider,
            channel=channel,
            context=context or {},
        )
        return self.analyze(signal=signal)

    def format_report(self, result: RootCause) -> str:
        """格式化分析报告为可读文本。"""
        lines = []
        lines.append("=" * 60)
        lines.append("🔍 技术问题根因分析报告（铁律强制触发）")
        lines.append("=" * 60)
        lines.append(f"⚠️ 严重程度：{result.severity.upper()}")
        lines.append(f"📂 分类：{result.category}")
        lines.append(f"📋 根因：{result.root_cause}")
        lines.append(f"🎯 影响范围：{result.impact}")
        lines.append("")
        lines.append(f"🛠 最优路径：")
        for line in result.best_path.split("\n"):
            lines.append(f"  {line}")
        if result.alternatives:
            lines.append("")
            lines.append("🔄 备选方案：")
            for i, alt in enumerate(result.alternatives, 1):
                lines.append(f"  {i}. {alt}")
        if result.similar_projects:
            lines.append("")
            lines.append("📦 GitHub 参考项目：")
            for p in result.similar_projects[:3]:
                lines.append(f"  - {p['name']} ⭐{p['stars']}")
        if result.similar_skills:
            lines.append("")
            lines.append("🎯 本地 Skills：")
            for s in result.similar_skills[:3]:
                lines.append(f"  - {s['name']}")
        lines.append("")
        lines.append(f"⏱ 分析耗时：{result.elapsed_ms:.0f}ms")
        lines.append(f"📊 置信度：{result.confidence:.1%}")
        if result.cached:
            lines.append("💾 缓存命中")
        lines.append("=" * 60)
        return "\n".join(lines)


# ============================================================
# 全局单例
# ============================================================

_analyzer: Optional[RootCauseAnalyzer] = None
_analyzer_lock = threading.Lock()


def get_analyzer() -> RootCauseAnalyzer:
    """获取全局单例分析器。"""
    global _analyzer
    if _analyzer is None:
        with _analyzer_lock:
            if _analyzer is None:
                _analyzer = RootCauseAnalyzer()
    return _analyzer


# ============================================================
# CLI
# ============================================================

if __name__ == "__main__":
    import sys

    CACHE_DIR.mkdir(parents=True, exist_ok=True)

    if len(sys.argv) < 2:
        print("用法:")
        print("  rootcause_analyzer.py <message>              # 分析消息中的技术问题")
        print("  rootcause_analyzer.py --error <error_text>   # 分析错误文本")
        print("  rootcause_analyzer.py --signal <kind> <text> # 指定信号类型分析")
        print("  rootcause_analyzer.py --clear-cache          # 清除缓存")
        print("  rootcause_analyzer.py --stats                # 统计信息")
        sys.exit(0)

    if sys.argv[1] == "--clear-cache":
        try:
            conn = sqlite3.connect(str(CACHE_DB))
            conn.execute("DELETE FROM rootcause_cache")
            conn.execute("DELETE FROM rootcause_results")
            conn.commit()
            conn.close()
            print("缓存已清除")
        except Exception as e:
            print(f"清除失败: {e}")
        sys.exit(0)

    if sys.argv[1] == "--stats":
        try:
            conn = sqlite3.connect(str(CACHE_DB))
            cache_count = conn.execute("SELECT COUNT(*) FROM rootcause_cache").fetchone()[0]
            result_count = conn.execute("SELECT COUNT(*) FROM rootcause_results").fetchone()[0]
            conn.close()
            print(f"缓存条目: {cache_count}")
            print(f"分析结果: {result_count}")
        except Exception as e:
            print(f"统计失败: {e}")
        sys.exit(0)

    if sys.argv[1] == "--error":
        text = " ".join(sys.argv[2:])
        rca = get_analyzer()
        result = rca.analyze_error(text)
    elif sys.argv[1] == "--signal":
        kind = sys.argv[2] if len(sys.argv) > 2 else "error"
        text = " ".join(sys.argv[3:])
        signal = TechnicalSignal(raw=text, kind=kind, confidence=0.9, error_text=text)
        rca = get_analyzer()
        result = rca.analyze(signal=signal)
    else:
        msg = " ".join(sys.argv[1:])
        rca = get_analyzer()
        result = rca.analyze_message(msg)

    if result:
        print(rca.format_report(result))
    else:
        print("未检测到技术问题信号")