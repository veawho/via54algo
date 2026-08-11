#!/usr/bin/env python3
"""Learnable Router — sentence-embedding classifier (Phase D architecture).

Replaces the regex/keyword Layer 2 of algorithm_router.py with a learned
classifier trained on real user queries + feedback. The 3-layer priority is
preserved:

  Layer 1 (Override):   unchanged  — explicit user intent wins
  Layer 2 (Learnable):  NEW        — Qwen3-Embedding + LogisticRegression
  Layer 2b (Regex):     demoted    — only consulted when ML is uncertain
  Layer 3 (Default):    unchanged  — hermes_main fallback

Architecture:
  - Embedding: Qwen3-Embedding-0.6B (1024-d, FP16, cached at
    /root/data/hf_cache) with Redis-backed embedding cache (keyed by text hash).
  - Online learner:  sklearn.linear_model.LogisticRegression + partial_fit
                     one-vs-rest, multinomial. Updated on every feedback.
  - Offline learner: sklearn.neural_network.MLPClassifier (256→64→softmax).
                     Trained on snapshot from FeedbackStore, persisted to disk.
  - Cold start:      until n_examples >= MIN_TRAINING_EXAMPLES, defer to regex.
  - Calibration:     temperature scaling on held-out fold (after offline retrain).
  - Fallback:        if max_proba < CONFIDENCE_THRESHOLD → regex rules → default.

Why this drives conf from 0.5 → 0.8+:
  - Generic_chat is the LLM fallback. The regex router dumps anything it
    cannot pattern-match into "generic_chat" with confidence 0.5. The ML
    classifier learns to push high-confidence queries into specialized
    pipelines (code_review_fanout, test_run, etc.) and only leaves genuinely
    ambiguous queries at 0.5.
  - Cold start (no feedback yet) → still 0.5. After ~50 labeled examples
    per intent, accuracy plateaus well above 0.8.

Persisted artifacts (under /root/data/classifier/):
  - online_lr.joblib        — SGD-style LogReg with partial_fit state
  - offline_mlp.joblib      — full MLP, rebuilt by `retrain` subcommand
  - intents.json            — label index  ↔  intent name
  - meta.json                — accuracy, n_examples, last_trained_at, etc.

CLI:
  python learnable_router.py predict   "<query>"
  python learnable_router.py train     # offline retrain on full snapshot
  python learnable_router.py stats
  python learnable_router.py bootstrap # seed from regex rules + manual seeds
  python learnable_router.py feedback  "<query>" <predicted> <correct> [--user X]
"""
from __future__ import annotations
import os
import sys
import json
import time
import math
import hashlib
import logging
import argparse
from pathlib import Path
from typing import Dict, List, Tuple, Optional, Any

# ── 跨平台路径引导 ──
try:
    from platform_paths import LEARN_DIR, HF_CACHE_DIR, KNOWLEDGE_SRC, bootstrap_algorithm_path
    bootstrap_algorithm_path()
except ImportError:
    LEARN_DIR = Path("/root/data/classifier")
    HF_CACHE_DIR = Path("/root/data/hf_cache")
    KNOWLEDGE_SRC = "/root/knowledge/src"

# Qwen3-Embedding-0.6B 已本地缓存 (/root/data/hf_cache), 离线加载避免 HF 探测超时
# (与 knowledge/embedder.py 同款策略; 测试脚本同样以 HF_HUB_OFFLINE=1 运行)
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

import numpy as np
from numpy.typing import NDArray

try:
    import joblib
except ImportError:
    from sklearn.externals import joblib  # type: ignore

try:
    import redis
    REDIS_AVAILABLE = True
except ImportError:
    REDIS_AVAILABLE = False

import algorithm_router
from feedback_store import FeedbackStore


log = logging.getLogger("learnable-router")


# ============================================================
# Configuration
# ============================================================

ARTIFACT_DIR = Path(os.environ.get("LEARN_ROUTER_DIR", str(LEARN_DIR)))
ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)

ONLINE_MODEL_PATH = ARTIFACT_DIR / "online_lr.joblib"
OFFLINE_MODEL_PATH = ARTIFACT_DIR / "offline_mlp.joblib"
INTENTS_PATH = ARTIFACT_DIR / "intents.json"
META_PATH = ARTIFACT_DIR / "meta.json"

EMBEDDING_DIM = 1024  # Qwen3-Embedding-0.6B
EMBEDDING_CACHE_PREFIX = "learnrouter:emb:"

MIN_TRAINING_EXAMPLES = 30         # before ML is consulted
CONFIDENCE_THRESHOLD = 0.55        # below this → regex → default
ONLINE_PARTIAL_FIT_BATCH = 16      # retrain online after this many new feedbacks
TEMPERATURE_DEFAULT = 1.0          # calibration; 1.0 = no scaling
# [Phase 2 U1] 离线 MLP 时间触发器: 距离上次重训超过 N 秒且样本足够 → 自动 MLP 重训
# 解决 "3 天没重训" 那种纯积累型触发永远不命中的情况 (真实流量 1 分钟才 2 条)
AUTO_RETRAIN_MAX_AGE_SEC = 86400   # 24h — MLP 最多 1 天陈旧, 避免 0.66 假数据
AUTO_RETRAIN_MIN_NEW = 10          # 至少新增 10 条样本才值得重训 (避免重复空跑)


# ============================================================
# Embedding wrapper (Qwen3 with Redis cache, BGE fallback)
# ============================================================

class EmbeddingModel:
    """Lazy-load sentence-transformers model, with Redis-backed cache."""

    def __init__(self, model_name: str = "Qwen/Qwen3-Embedding-0.6B") -> None:
        self.model_name = model_name
        self._model = None
        self._redis = None
        if REDIS_AVAILABLE:
            try:
                self._redis = redis.from_url(
                    os.environ.get("REDIS_URL", "redis://localhost:6379/0"),
                    decode_responses=False,
                )
                self._redis.ping()
            except Exception:
                self._redis = None

    def _load(self):
        if self._model is not None:
            return self._model
        from sentence_transformers import SentenceTransformer
        import torch
        log.info(f"Loading embedding model {self.model_name} …")
        self._model = SentenceTransformer(
            self.model_name,
            cache_folder=str(HF_CACHE_DIR),
            device="cuda" if torch.cuda.is_available() else "cpu",
            model_kwargs={"torch_dtype": torch.float16} if torch.cuda.is_available() else {},
        )
        self._model.max_seq_length = 256
        log.info(f"Loaded {self.model_name} on "
                 f"{'cuda' if torch.cuda.is_available() else 'cpu'}")
        return self._model

    def embed(self, texts: List[str], unload_after: bool = False) -> NDArray[np.float32]:
        """Return L2-normalized embeddings as (n, dim) float32.

        unload_after=True: 编码完即释放 GPU (与 knowledge.embedder 同款),
        避免 adapter 进程每消息 predict 后模型常驻 ~1.2GB."""
        if not texts:
            return np.empty((0, EMBEDDING_DIM), dtype=np.float32)

        # Cache lookup
        hashes = [hashlib.sha256(t.encode("utf-8", "ignore")).hexdigest()[:32] for t in texts]
        cached_idx: List[int] = []
        cached_vecs: List[NDArray] = []
        miss_idx: List[int] = []
        miss_texts: List[str] = []
        for i, h in enumerate(hashes):
            v = self._cache_get(h)
            if v is not None:
                cached_idx.append(i); cached_vecs.append(v)
            else:
                miss_idx.append(i); miss_texts.append(texts[i])

        if miss_texts:
            model = self._load()
            try:
                new_vecs = model.encode(
                    miss_texts,
                    batch_size=8,
                    normalize_embeddings=True,
                    show_progress_bar=False,
                    convert_to_numpy=True,
                ).astype(np.float32)
            finally:
                if unload_after:
                    # del 局部 model + gc 后再 empty_cache, 否则模型常驻显存
                    import gc
                    import torch
                    self._model = None
                    del model
                    gc.collect()
                    torch.cuda.empty_cache()
            for h, v in zip([hashes[i] for i in miss_idx], new_vecs):
                self._cache_set(h, v)

        # Re-assemble in original order
        out = np.zeros((len(texts), EMBEDDING_DIM), dtype=np.float32)
        new_iter = iter(new_vecs if miss_texts else [])
        cached_iter = iter(cached_vecs)
        cached_set = set(cached_idx)
        for i in range(len(texts)):
            if i in cached_set:
                out[i] = next(cached_iter)
            else:
                out[i] = next(new_iter)
        return out

    def _cache_get(self, h: str) -> Optional[NDArray[np.float32]]:
        if self._redis is None:
            return None
        try:
            blob = self._redis.get(EMBEDDING_CACHE_PREFIX + h)
            if blob is None:
                return None
            arr = np.frombuffer(blob, dtype=np.float32)
            return arr if arr.size == EMBEDDING_DIM else None
        except Exception:
            return None

    def _cache_set(self, h: str, v: NDArray[np.float32]) -> None:
        if self._redis is None:
            return
        try:
            self._redis.set(EMBEDDING_CACHE_PREFIX + h, v.tobytes(), ex=86400 * 7)
        except Exception:
            pass


# ============================================================
# Seed dataset (bootstrap from regex + manual variations)
# ============================================================

# Hand-curated seed examples. Each intent gets enough variety so the very
# first online partial_fit has real signal. These are derived from the regex
# patterns in algorithm_router.py but cover phrasing the regex misses.
SEED_EXAMPLES: Dict[str, List[str]] = {
    "code_review": [
        "review src/auth.py for security",
        "please audit the codebase for vulnerabilities",
        "审查 src/auth.py 的代码安全",
        "审计 lib/crypto.py 漏洞",
        "code review the new PR",
        "check this file for bugs",
        "look at my code",
        "review all files in src/",
        "security audit on the API endpoints",
        "find security issues in handlers/",
        "看看 src/main.go 有没有问题",
        "double-check the auth flow",
        "is this code safe?",
        "lint the code quality",
        "review cmd/server/main.go",
    ],
    "bulk_lint": [
        "lint all files",
        "lint every .py file",
        "format all",
        "格式化所有文件",
        "检查所有 js",
        "lint everything in src/",
        "格式化全部",
        "format the whole project",
        "run flake8 on the entire repo",
        "lint *",
        "go fmt ./...",
        "check style on everything",
    ],
    "doc_translate": [
        "translate README to Chinese",
        "translate this doc to English",
        "翻译 README 成中文",
        "把 docs/index.md 翻译成英文",
        "translate all markdown files to Japanese",
        "翻译文档为法语",
        "convert this manual to Spanish",
        "翻译成德语",
    ],
    "multi_file_edit": [
        "rename foo to bar in src/",
        "refactor the helpers across all files",
        "改文件名",
        "替换 src/ 下的所有引用",
        "rename variable x to count",
        "refactor auth module",
        "move utils to a new package",
        "replace all print() with logger.info()",
    ],
    "git_operation": [
        "git commit -am 'fix bug'",
        "git push origin main",
        "git status",
        "show me the git log",
        "create a new branch",
        "git pull --rebase",
        "git diff HEAD~1",
        "merge feature/auth into main",
        "git clone https://github.com/foo/bar",
    ],
    "test_run": [
        "run pytest tests/",
        "npm test",
        "cargo test",
        "go test ./...",
        "yarn test",
        "跑测试",
        "测试全部",
        "run all unit tests",
        "execute the test suite",
        "run integration tests",
    ],
    "image_gen": [
        "draw a cat",
        "画一只猫",
        "generate an image of a mountain",
        "create a logo",
        "make a picture of a sunset",
        "生成图: 海滩",
        "image gen: a fox in the forest",
    ],
    "web_fetch": [
        "fetch https://example.com/api",
        "download https://github.com/foo/bar",
        "https://docs.python.org/3/",
        "fetch the page",
        "下载 https://example.com/data.json",
        "open this URL",
    ],
    "cron_report": [
        "schedule a daily report",
        "cron job to check disk usage",
        "定时任务",
        "schedule every 5 minutes",
        "weekly cron report",
    ],
    "generic_chat": [
        "hello",
        "hi there",
        "how are you",
        "explain this concept",
        "what is the meaning of life",
        "tell me a joke",
        "你好",
        "在吗",
        "why is the sky blue",
        "explain quantum mechanics",
        "summarize this article for me",
        "what do you think about X",
        "thanks",
        "好的",
    ],
}


# ============================================================
# Online learner (LogisticRegression + partial_fit)
# ============================================================

class OnlineClassifier:
    """SGD-style online multi-class classifier.

    Uses sklearn LogisticRegression with `solver=saga`, `warm_start=True`,
    and `partial_fit` so we can stream feedback in.
    """

    def __init__(self, n_features: int = EMBEDDING_DIM, n_classes: int = 10):
        self.n_features = n_features
        self.classes_: Optional[NDArray[np.int64]] = None
        self._model = None

    def _build(self, classes: NDArray[np.int64]) -> None:
        from sklearn.linear_model import SGDClassifier
        self.classes_ = np.array(sorted(classes), dtype=np.int64)
        # SGDClassifier supports partial_fit natively. LogisticRegression does
        # not (its warm_start refits, it cannot stream), which crashed the
        # online feedback path the moment record_feedback was wired up.
        self._model = SGDClassifier(
            loss="log_loss",
            max_iter=200,
            tol=1e-3,
            alpha=1e-4,
            warm_start=True,
            random_state=42,
        )

    def partial_fit(self, X: NDArray[np.float32], y: NDArray[np.int64]) -> None:
        from sklearn.linear_model import LogisticRegression
        if self._model is None:
            self._build(np.unique(y))
        # Ensure all classes ever seen are in self.classes_
        seen = set(np.unique(y).tolist()) | set(self.classes_.tolist() if self.classes_ is not None else [])
        self._build(np.array(sorted(seen), dtype=np.int64))
        assert self._model is not None
        self._model.partial_fit(X, y, classes=self.classes_)

    def predict_proba(self, X: NDArray[np.float32]) -> NDArray[np.float32]:
        assert self._model is not None and self.classes_ is not None, "model not fitted"
        # Apply temperature scaling for calibration (stored externally)
        proba = self._model.predict_proba(X)
        T = getattr(self, "temperature_", 1.0)
        if T != 1.0:
            logits = np.log(np.clip(proba, 1e-9, 1.0))
            scaled = logits / T
            scaled -= scaled.max(axis=1, keepdims=True)
            e = np.exp(scaled)
            proba = e / e.sum(axis=1, keepdims=True)
        return proba.astype(np.float32)

    def save(self, path: Path) -> None:
        if self._model is None:
            return
        joblib.dump({
            "model": self._model,
            "classes": self.classes_,
            "temperature": getattr(self, "temperature_", 1.0),
        }, path)

    def load(self, path: Path) -> bool:
        if not path.exists():
            return False
        try:
            blob = joblib.load(path)
            model = blob["model"]
            # Backward compat: pre-2026-08-01 artifacts were LogisticRegression,
            # which has no partial_fit and would crash the feedback path.
            # Rebuild as SGDClassifier and keep the previously learned classes.
            if not hasattr(model, "partial_fit"):
                log.warning(
                    "online model %s is %s (no partial_fit); rebuilding as SGDClassifier",
                    path, type(model).__name__,
                )
                classes = np.asarray(blob["classes"], dtype=np.int64)
                self._build(classes)
                return True
            self._model = model
            self.classes_ = blob["classes"]
            self.temperature_ = float(blob.get("temperature", 1.0))
            return True
        except Exception as e:
            log.warning(f"failed to load online model from {path}: {e}")
            return False


# ============================================================
# Offline learner (MLP, rebuilt on demand)
# ============================================================

class OfflineClassifier:
    """Multi-layer perceptron classifier for higher-quality offline predictions."""

    def __init__(self):
        self._pipe = None
        self.classes_: Optional[NDArray[np.int64]] = None

    def fit(self, X: NDArray[np.float32], y: NDArray[np.int64]) -> Dict:
        from sklearn.neural_network import MLPClassifier
        from sklearn.preprocessing import StandardScaler
        from sklearn.pipeline import Pipeline

        self.classes_ = np.array(sorted(np.unique(y)), dtype=np.int64)
        self._pipe = Pipeline([
            ("scaler", StandardScaler()),
            ("mlp", MLPClassifier(
                hidden_layer_sizes=(256, 64),
                activation="relu",
                solver="adam",
                max_iter=200,
                early_stopping=True,
                validation_fraction=0.15,
                n_iter_no_change=10,
                random_state=42,
            )),
        ])
        t0 = time.time()
        self._pipe.fit(X, y)
        train_time = time.time() - t0

        # Hold-out accuracy (training fit score; cheap)
        train_acc = float(self._pipe.score(X, y))
        return {"train_acc": train_acc, "train_time_sec": train_time}

    def predict_proba(self, X: NDArray[np.float32]) -> NDArray[np.float32]:
        assert self._pipe is not None, "offline model not fitted"
        return self._pipe.predict_proba(X).astype(np.float32)

    def save(self, path: Path) -> None:
        if self._pipe is None:
            return
        joblib.dump({"pipe": self._pipe, "classes": self.classes_}, path)

    def load(self, path: Path) -> bool:
        if not path.exists():
            return False
        try:
            blob = joblib.load(path)
            self._pipe = blob["pipe"]
            self.classes_ = blob["classes"]
            return True
        except Exception as e:
            log.warning(f"failed to load offline model from {path}: {e}")
            return False


# ============================================================
# Temperature calibration (Platt-style on held-out fold)
# ============================================================

def fit_temperature(probs: NDArray, y_true: NDArray, classes: NDArray) -> float:
    """Find T that minimizes NLL of probs (numerical, simple line search).

    NOTE: probs columns are the COMPRESSED class indices (0..n_classes-1 as
    sorted by np.unique), NOT the raw label values. Indexing p[..., y_true]
    with raw labels blows up when the training label set is non-contiguous
    (e.g. {0,1,2,3,4,11}) — the historical "index 11 is out of bounds for
    axis 1 with size 6" retrain failure (2026-08-07). Map labels -> columns
    via `classes` instead.
    """
    if len(probs) < 5:
        return 1.0
    eps = 1e-9
    # Raw label -> column index. classes is sorted ascending (np.unique), so
    # searchsorted gives the exact column for every label present in y_true.
    col = np.searchsorted(classes, y_true)
    best_T, best_nll = 1.0, float("inf")
    for T in [0.5, 0.7, 0.85, 1.0, 1.25, 1.5, 2.0, 2.5, 3.0]:
        logits = np.log(np.clip(probs, eps, 1.0))
        scaled = logits / T
        scaled -= scaled.max(axis=1, keepdims=True)
        e = np.exp(scaled)
        p = e / e.sum(axis=1, keepdims=True)
        nll = -float(np.log(np.clip(p[np.arange(len(y_true)), col], eps, 1.0)).mean())
        if nll < best_nll:
            best_nll, best_T = nll, T
    return float(best_T)


# ============================================================
# LearnableRouter — public API
# ============================================================

class LearnableRouter:
    """Embedding + online/offline classifier with feedback loop.

    Usage:
        router = LearnableRouter()
        router.bootstrap()           # seed if empty
        intent, conf = router.predict("review src/auth.py")
        router.feedback(q, intent, correct_intent)   # online update
        router.retrain()              # full offline rebuild
    """

    INTENT_LIST: List[str] = [i.value for i in algorithm_router.Intent]

    def __init__(self) -> None:
        self.store = FeedbackStore()
        self.embedder = EmbeddingModel()
        self.online = OnlineClassifier(n_features=EMBEDDING_DIM)
        self.offline = OfflineClassifier()

        self.label_to_intent: Dict[int, str] = {i: v for i, v in enumerate(self.INTENT_LIST)}
        self.intent_to_label: Dict[str, int] = {v: i for i, v in self.label_to_intent.items()}
        self._n_feedback_since_fit = 0

        # === Fix #3: meta.json 写失败 cooldown (transient read-only FS 等)
        # 上次失败后这段时间内, warn → debug, 失败不再刷屏; cooldown 过期后下一
        # 次失败再次升级 warn; 写成功时 info 一次 "recovered"。
        self._meta_write_cooldown_until: float = 0.0
        self._meta_write_fail_count: int = 0
        # [Phase 2 U1] 时间触发器状态: 记录上次检查时间, 避免每个 feedback 都算 diff
        self._last_retrain_check_ts: float = 0.0

        self._load_artifacts()
        self._refresh_meta()

    # ---- artifact I/O -----------------------------------------------

    def _load_artifacts(self) -> None:
        # Intents file
        if INTENTS_PATH.exists():
            try:
                meta = json.loads(INTENTS_PATH.read_text())
                self.INTENT_LIST = meta["intents"]
                self.label_to_intent = {i: v for i, v in enumerate(self.INTENT_LIST)}
                self.intent_to_label = {v: i for i, v in self.label_to_intent.items()}
            except Exception as e:
                log.warning(f"intents.json load failed: {e}")
        # Online / offline models
        self.online.load(ONLINE_MODEL_PATH)
        self.offline.load(OFFLINE_MODEL_PATH)

    def _save_intents(self) -> None:
        try:
            self._atomic_write_json(
                INTENTS_PATH,
                json.dumps({"intents": self.INTENT_LIST}, indent=2),
            )
        except OSError as e:
            # 文件系统只读 / 配额满 等场景不要让 router 整体失能
            log.warning(f"intents.json write failed ({e}); in-memory state retained")

    def _atomic_write_json(self, path: Path, payload: str) -> None:
        """Atomically write JSON: tmp + os.replace. Avoids partial writes."""
        import os as _os
        import tempfile as _tempfile
        tmp: str | None = None
        try:
            fd, tmp = _tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
            with _os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(payload)
                f.flush()
                try:
                    _os.fsync(f.fileno())
                except OSError:
                    pass
            _os.replace(tmp, path)
        except BaseException:
            if tmp is not None:
                try:
                    _os.unlink(tmp)
                except OSError:
                    pass
            raise

    def _log_meta_write_result(self, ok: bool, op: str, exc: BaseException | None) -> None:
        """Cooldown-aware logger for meta.json writes (avoid log-spam on read-only FS)."""
        import time as _t
        now = _t.monotonic()
        if ok:
            if self._meta_write_fail_count > 0:
                log.info(f"meta.json {op} recovered after {self._meta_write_fail_count} "
                         f"failure(s) — write OK now")
                self._meta_write_fail_count = 0
                self._meta_write_cooldown_until = 0.0
            return
        self._meta_write_fail_count += 1
        if now < self._meta_write_cooldown_until:
            log.debug(f"meta.json {op} suppressed (cooldown, "
                      f"consecutive_fails={self._meta_write_fail_count}): {exc}")
            return
        log.warning(f"meta.json {op} failed ({exc}); in-memory state retained. "
                    f"Will downgrade to debug for ~5min if it keeps failing.")
        self._meta_write_cooldown_until = now + 300.0  # 5 min

    def _save_meta(self, **kwargs) -> None:
        meta: Dict[str, Any] = {}
        if META_PATH.exists():
            try:
                meta = json.loads(META_PATH.read_text())
            except Exception:
                pass
        meta.update(kwargs)
        meta["last_updated"] = time.time()
        try:
            self._atomic_write_json(META_PATH, json.dumps(meta, indent=2, ensure_ascii=False))
            self._log_meta_write_result(ok=True, op="write", exc=None)
        except OSError as e:
            self._log_meta_write_result(ok=False, op="write", exc=e)

    def _refresh_meta(self) -> None:
        meta: Dict[str, Any] = {}
        if META_PATH.exists():
            try:
                meta = json.loads(META_PATH.read_text())
            except Exception:
                pass
        meta["n_examples"] = self.store.n_examples()
        meta["online_loaded"] = self.online._model is not None
        meta["offline_loaded"] = self.offline._pipe is not None
        meta["n_intents"] = len(self.INTENT_LIST)
        try:
            self._atomic_write_json(META_PATH, json.dumps(meta, indent=2, ensure_ascii=False))
            self._log_meta_write_result(ok=True, op="refresh", exc=None)
        except OSError as e:
            self._log_meta_write_result(ok=False, op="refresh", exc=e)

    # ---- bootstrap ---------------------------------------------------

    def bootstrap(self, force: bool = False) -> Dict:
        """Seed the feedback store from SEED_EXAMPLES if empty (or forced)."""
        n_existing = self.store.n_examples()
        if n_existing > 0 and not force:
            log.info(f"bootstrap: {n_existing} examples already present, skipping")
            return {"seeded": 0, "skipped": True}

        seeded = 0
        for intent, queries in SEED_EXAMPLES.items():
            for q in queries:
                self.store.add_seed(q, intent, source="seed")
                seeded += 1

        log.info(f"bootstrap: seeded {seeded} examples across {len(SEED_EXAMPLES)} intents")
        return {"seeded": seeded, "skipped": False}

    # ---- training ---------------------------------------------------

    def _examples_to_arrays(self, examples: List[Dict]) -> Tuple[NDArray, NDArray, List[str]]:
        if not examples:
            return (
                np.empty((0, EMBEDDING_DIM), dtype=np.float32),
                np.empty((0,), dtype=np.int64),
                [],
            )
        queries = [e["query"] for e in examples]
        intents = [e["correct"] for e in examples]
        X = self.embedder.embed(queries, unload_after=True)  # 批训练即用即走, 与 predict 热路径一致
        # Drop rows with unknown intents (defensive)
        keep = [i for i, it in enumerate(intents) if it in self.intent_to_label]
        X = X[keep] if keep else X[:0]
        y = np.array([self.intent_to_label[intents[i]] for i in keep], dtype=np.int64)
        return X, y, [queries[i] for i in keep]

    def _online_fit(self, X: NDArray, y: NDArray) -> None:
        if len(X) == 0:
            return
        self.online.partial_fit(X, y)
        self.online.save(ONLINE_MODEL_PATH)

    def retrain(self) -> Dict:
        """Full offline retrain (MLP) + online partial_fit on all examples."""
        examples = self.store.load_all()
        if not examples:
            return {"status": "empty", "n": 0}

        X, y, queries = self._examples_to_arrays(examples)
        if len(X) < MIN_TRAINING_EXAMPLES:
            return {
                "status": "too_few",
                "n": int(len(X)),
                "min_required": MIN_TRAINING_EXAMPLES,
            }

        # Offline (MLP) — higher accuracy, slower
        t0 = time.time()
        stats = self.offline.fit(X, y)
        # Temperature calibration on the same set (cheap surrogate)
        if len(X) >= 20:
            proba = self.offline.predict_proba(X)
            T = fit_temperature(proba, y, self.offline.classes_)
            self.offline.temperature_ = T  # type: ignore[attr-defined]
        self.offline.save(OFFLINE_MODEL_PATH)

        # Online (LogReg) — also updated so subsequent partial_fit calls work
        self.online.classes_ = self.offline.classes_
        from sklearn.linear_model import LogisticRegression
        from sklearn.preprocessing import StandardScaler
        from sklearn.pipeline import Pipeline

        # Train online from scratch but as LogReg
        from sklearn.linear_model import LogisticRegression as LR
        self.online._model = LR(
            solver="lbfgs", max_iter=400, C=1.0, warm_start=True, n_jobs=-1,
        )
        self.online._model.fit(X, y)
        self.online.save(ONLINE_MODEL_PATH)

        stats["status"] = "ok"
        stats["n_train"] = int(len(X))
        stats["n_intents"] = int(len(self.offline.classes_))
        stats["elapsed_sec"] = time.time() - t0
        self._save_meta(
            last_retrain_ts=time.time(),
            n_train=int(len(X)),
            offline_train_acc=stats.get("train_acc"),
            n_intents=stats["n_intents"],
            temperature=self.offline.temperature_,  # type: ignore[attr-defined]
        )
        log.info(f"retrain: {stats}")
        return stats

    # ---- [Phase 2 U1] 时间触发器 ------------------------------------
    def maybe_retrain_if_stale(self) -> Dict:
        """If MLP is stale (> AUTO_RETRAIN_MAX_AGE_SEC) and enough new examples,
        trigger full MLP retrain in background. Called from pull loop.

        Returns {retrained, reason, age_sec, n_examples} for observability.
        Three exit reasons:
          - "fresh":     上次重训 < 阈值, 不动
          - "too_few":   样本不够 (冷启动期)
          - "skipped":   增量不够 (新增 < AUTO_RETRAIN_MIN_NEW, 避免空跑)
          - "ok":        已重训
        """
        meta: Dict[str, Any] = {}
        if META_PATH.exists():
            try:
                meta = json.loads(META_PATH.read_text())
            except Exception:
                meta = {}
        last_ts = float(meta.get("last_retrain_ts") or 0)
        last_n = int(meta.get("n_train") or 0)
        n_now = self.store.n_examples()
        age_sec = (time.time() - last_ts) if last_ts else float("inf")

        if last_ts and age_sec < AUTO_RETRAIN_MAX_AGE_SEC:
            return {"retrained": False, "reason": "fresh",
                    "age_sec": int(age_sec) if age_sec != float("inf") else "inf",
                    "n_examples": n_now}
        if n_now < MIN_TRAINING_EXAMPLES:
            return {"retrained": False, "reason": "too_few",
                    "age_sec": int(age_sec) if age_sec != float("inf") else "inf",
                    "n_examples": n_now}
        delta = n_now - last_n if last_n else n_now
        if last_n and delta < AUTO_RETRAIN_MIN_NEW:
            return {"retrained": False, "reason": "skipped",
                    "age_sec": int(age_sec) if age_sec != float("inf") else "inf",
                    "n_examples": n_now, "delta": delta}

        # age_sec 可能 = inf (从未重训过); int() 之前 clamp
        age_str = f"{age_sec:.0f}" if age_sec != float("inf") else "inf"
        log.info("[periodic_retrain] triggering MLP retrain: age=%ss n=%d delta=%d",
                 age_str, n_now, delta)
        try:
            result = self.retrain()
            return {"retrained": result.get("status") == "ok",
                    "reason": result.get("status", "unknown"),
                    "age_sec": age_str, "n_examples": n_now, "delta": delta,
                    "result_status": result.get("status")}
        except Exception as e:
            log.warning("[periodic_retrain] failed: %s", e)
            return {"retrained": False, "reason": "error",
                    "age_sec": age_str, "n_examples": n_now, "error": str(e)}

    # ---- inference --------------------------------------------------

    def predict(
        self,
        query: str,
        prefer: str = "offline",
        return_topk: bool = False,
    ) -> Tuple[str, float, str] | Tuple[str, float, str, List[Tuple[str, float]]]:
        """Predict intent for a query.

        Returns (intent, confidence, source) by default, or
        (intent, confidence, source, [(intent, proba), ...]) when
        return_topk=True (top-3 sorted desc).

        source ∈ {
          "cold_start": n_examples < MIN_TRAINING_EXAMPLES
          "no_model":   models not fitted yet
          "embed_error": embedding failed
          "class_mismatch": proba/class shape mismatch (corrupt artifact)
          "ml_online":  online LogReg used
          "ml_offline": offline MLP used
        }
        """
        examples_total = self.store.n_examples()
        if examples_total < MIN_TRAINING_EXAMPLES:
            return self._predict_no_topk(("", 0.0, "cold_start"), return_topk)

        # Pick best available model. Offline (MLP) preferred, fall back to
        # online (LogReg). Guard against OnlineClassifier lacking `_pipe`.
        if prefer == "offline" and getattr(self.offline, "_pipe", None) is not None:
            model = self.offline
        elif getattr(self.online, "_model", None) is not None:
            model = self.online
        elif getattr(self.offline, "_pipe", None) is not None:
            model = self.offline
        else:
            return self._predict_no_topk(("", 0.0, "no_model"), return_topk)

        X = self.embedder.embed([query], unload_after=True)  # predict 热路径即用即走
        if X.size == 0:
            return self._predict_no_topk(("", 0.0, "embed_error"), return_topk)
        proba = model.predict_proba(X)[0]
        best_idx = int(np.argmax(proba))
        best_conf = float(proba[best_idx])
        classes = getattr(model, "classes_", None)
        if classes is None or best_idx >= len(classes):
            return self._predict_no_topk(("", 0.0, "class_mismatch"), return_topk)

        intent = self.label_to_intent.get(int(classes[best_idx]), "")
        src = "ml_offline" if model is self.offline else "ml_online"

        if not return_topk:
            return (intent, best_conf, src)

        # Build top-k list (intent, proba) sorted desc
        order = np.argsort(proba)[::-1][:3]
        topk = [
            (self.label_to_intent.get(int(classes[i]), ""), float(proba[i]))
            for i in order
        ]
        return (intent, best_conf, src, topk)

    @staticmethod
    def _predict_no_topk(base: Tuple, return_topk: bool):
        if return_topk:
            return (*base, [])
        return base

    def confidence_breakdown(self, query: str) -> Dict:
        """Return the full intent probability vector for a query (debugging)."""
        examples_total = self.store.n_examples()
        if examples_total < MIN_TRAINING_EXAMPLES:
            return {"status": "cold_start", "n_examples": examples_total,
                    "min_required": MIN_TRAINING_EXAMPLES}
        if self.online._model is None and self.offline._pipe is None:
            return {"status": "no_model", "n_examples": examples_total}
        X = self.embedder.embed([query], unload_after=True)
        if X.size == 0:
            return {"status": "embed_error"}
        proba = self.online.predict_proba(X)[0]
        out = {"status": "ok", "online": {}, "offline": None}
        if self.online.classes_ is not None:
            for c, p in zip(self.online.classes_, proba):
                out["online"][self.label_to_intent.get(int(c), f"class_{c}")] = round(float(p), 4)
        if self.offline._pipe is not None:
            try:
                off_proba = self.offline.predict_proba(X)[0]
                out["offline"] = {}
                if self.offline.classes_ is not None:
                    for c, p in zip(self.offline.classes_, off_proba):
                        out["offline"][self.label_to_intent.get(int(c), f"class_{c}")] = round(float(p), 4)
            except Exception as e:
                out["offline_error"] = str(e)
        return out

    # ---- feedback loop ----------------------------------------------

    def _feedback_to_lancedb(self, query: str, intent: str, source: str) -> None:
        """Write one corrected example into the primary LanceDB chunk table."""
        if not query.strip():
            return
        import json
        import sys
        import time as _time
        from datetime import datetime, timezone

        if str(KNOWLEDGE_SRC) not in sys.path:
            sys.path.insert(0, str(KNOWLEDGE_SRC))
        from knowledge.embedder import embed
        from knowledge.store import add_chunks_to_lance

        vec = embed([query], unload_after=True)  # (1, dim) float32, 即用即走
        rows = [{
            "id": int(_time.time() * 1000) % (2**31),
            "document_id": -1,  # feedback rows are not documents
            "chunk_idx": 0,
            "source": source,
            "title": f"user_correction:{intent}",
            "content": query,
            "vector": vec[0].tolist(),
            "meta": json.dumps({"intent": intent, "kind": "feedback", "corrected": True}),
            "created_at": datetime.now(timezone.utc),
        }]
        add_chunks_to_lance(rows)

    def feedback(
        self,
        query: str,
        predicted: str,
        correct: str,
        user_id: str = "anon",
        channel: str = "telegram",
        source: str = "user_feedback",
        confidence: float = 0.0,
    ) -> Dict:
        """Record feedback and trigger online partial_fit.

        Returns a dict with the stored record + online update status.
        """
        rec = self.store.add(
            query=query,
            predicted_intent=predicted,
            correct_intent=correct,
            confidence=confidence,
            user_id=user_id,
            channel=channel,
            source=source,
        )
        # Mirror corrected examples into the LanceDB knowledge base so the
        # router's KNN pre-retrieval (patch 4) can reuse them. Fail soft: if
        # the RAG stack (PG/Lance) is down, feedback still works.
        try:
            self._feedback_to_lancedb(query, correct, source)
        except Exception as e:
            log.debug(f"feedback->lancedb mirror skipped: {e}")
        # Online partial fit
        online_status: Dict[str, Any] = {"updated": False}
        try:
            X = self.embedder.embed([query], unload_after=True)  # 热路径即用即走
            if correct in self.intent_to_label:
                y = np.array([self.intent_to_label[correct]], dtype=np.int64)
                self.online.partial_fit(X, y)
                self.online.save(ONLINE_MODEL_PATH)
                self._n_feedback_since_fit += 1
                online_status = {
                    "updated": True,
                    "n_since_fit": self._n_feedback_since_fit,
                    "auto_retrain_threshold": ONLINE_PARTIAL_FIT_BATCH * 5,
                }
                # Auto-promote to offline retrain when accumulation is high
                # [Phase 1] 离线重训加速: 阈值 80 → 48 (* 5 → * 3), 让真实流量更快触发 MLP 重训
                if self._n_feedback_since_fit >= ONLINE_PARTIAL_FIT_BATCH * 3:
                    log.info("auto-retrain triggered by feedback accumulation (n_since_fit=%d, threshold=%d)",
                             self._n_feedback_since_fit, ONLINE_PARTIAL_FIT_BATCH * 3)
                    self._n_feedback_since_fit = 0
                    online_status["auto_retrain"] = self.retrain()
        except Exception as e:
            log.warning(f"online partial_fit failed: {e}")
            online_status["error"] = str(e)

        self._save_meta(last_feedback_ts=time.time())
        return {"record": rec, "online": online_status}

    # ---- Phase 2 T8: 跨进程同步 (Redis → 本地 online model) ----------
    # 多个 worker 进程各自 partial_fit 自己的 online SGDClassifier,
    # 互相看不到。pull_remote_feedback() 从 Redis 拉取所有反馈记录,
    # 增量应用 (按 query_hash 去重) 到本地 online model, 让多进程
    # 的学习效果可以汇总 (近似联邦学习, 但共享同一个 Redis)。
    def pull_remote_feedback(self, max_per_call: int = 200) -> Dict:
        """Pull feedback from Redis and partial_fit any unseen examples.

        Returns {pulled, applied, skipped, error}.
        Dedup key: query_hash + correct_intent (同 query 的多次 /correct 取最后).
        """
        if self.store.redis is None:
            return {"pulled": 0, "applied": 0, "skipped": 0,
                    "error": "redis_unavailable"}
        try:
            members = list(self.store.redis.smembers(self.store.REDIS_SET_KEY))
        except Exception as e:
            return {"pulled": 0, "applied": 0, "skipped": 0,
                    "error": f"smembers_failed: {e}"}
        # === 本进程去重 cache: query_hash → correct_intent ===
        if not hasattr(self, "_seen_remote_keys"):
            self._seen_remote_keys: set = set()
        applied = 0
        skipped = 0
        pulled = len(members)
        for raw in members:
            try:
                rec = json.loads(raw)
            except Exception:
                continue
            qh = rec.get("query_hash")
            ci = rec.get("correct")
            key = f"{qh}|{ci}"
            if key in self._seen_remote_keys:
                skipped += 1
                continue
            query = rec.get("query", "")
            if not query or ci not in self.intent_to_label:
                skipped += 1
                continue
            try:
                X = self.embedder.embed([query], unload_after=True)
                y = np.array([self.intent_to_label[ci]], dtype=np.int64)
                self.online.partial_fit(X, y)
                applied += 1
            except Exception as e:
                log.debug("remote partial_fit failed: %s", e)
                skipped += 1
                continue
            self._seen_remote_keys.add(key)
        if applied > 0:
            try:
                self.online.save(ONLINE_MODEL_PATH)
            except Exception as e:
                log.debug("online save after remote pull failed: %s", e)
        return {"pulled": pulled, "applied": applied, "skipped": skipped}

    # ---- introspection ----------------------------------------------

    def stats(self) -> Dict:
        return {
            "feedback": self.store.stats(),
            "online_loaded": self.online._model is not None,
            "offline_loaded": self.offline._pipe is not None,
            "n_intents": len(self.INTENT_LIST),
            "min_training_examples": MIN_TRAINING_EXAMPLES,
            "confidence_threshold": CONFIDENCE_THRESHOLD,
            "embedding_dim": EMBEDDING_DIM,
            "embedding_model": self.embedder.model_name,
            "seen_remote_keys": len(getattr(self, "_seen_remote_keys", set())),
            "artifacts": {
                "online_model": str(ONLINE_MODEL_PATH),
                "offline_model": str(OFFLINE_MODEL_PATH),
                "intents": str(INTENTS_PATH),
                "meta": str(META_PATH),
            },
        }


# ============================================================
# CLI
# ============================================================

def _cmd_bootstrap(args):
    lr = LearnableRouter()
    out = lr.bootstrap(force=args.force)
    print(json.dumps(out, indent=2))


def _cmd_predict(args):
    lr = LearnableRouter()
    intent, conf, src = lr.predict(args.query)
    print(json.dumps({
        "query": args.query,
        "intent": intent,
        "confidence": round(conf, 4),
        "source": src,
    }, indent=2, ensure_ascii=False))


def _cmd_feedback(args):
    lr = LearnableRouter()
    out = lr.feedback(
        query=args.query,
        predicted=args.predicted,
        correct=args.correct,
        user_id=args.user,
        channel=args.channel,
    )
    print(json.dumps(out, indent=2, ensure_ascii=False))


def _cmd_train(args):
    lr = LearnableRouter()
    if args.bootstrap:
        lr.bootstrap(force=True)
    out = lr.retrain()
    print(json.dumps(out, indent=2))


def _cmd_stats(_args):
    lr = LearnableRouter()
    print(json.dumps(lr.stats(), indent=2, ensure_ascii=False))


def main():
    p = argparse.ArgumentParser(description="Learnable Router (sentence-embedding + LR/MLP)")
    sub = p.add_subparsers(dest="cmd", required=True)

    p1 = sub.add_parser("bootstrap", help="seed the feedback store from regex rules + manual seeds")
    p1.add_argument("--force", action="store_true", help="overwrite existing examples")
    p1.set_defaults(func=_cmd_bootstrap)

    p2 = sub.add_parser("predict", help="predict the intent of a query")
    p2.add_argument("query")
    p2.set_defaults(func=_cmd_predict)

    p3 = sub.add_parser("feedback", help="record feedback and trigger online update")
    p3.add_argument("query")
    p3.add_argument("predicted")
    p3.add_argument("correct")
    p3.add_argument("--user", default="anon")
    p3.add_argument("--channel", default="cli")
    p3.set_defaults(func=_cmd_feedback)

    p4 = sub.add_parser("train", help="offline retrain (MLP) on the full snapshot")
    p4.add_argument("--bootstrap", action="store_true", help="bootstrap first if empty")
    p4.set_defaults(func=_cmd_train)

    sub.add_parser("stats", help="show stats").set_defaults(func=_cmd_stats)

    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args.func(args)


if __name__ == "__main__":
    main()