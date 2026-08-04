#!/usr/bin/env python3
"""platform_paths.py — 跨平台路径解析 (Linux / macOS / Windows).

设计原则:
  1. 一个真理源: 整库只读这几个常量, 不允许任何模块再硬编码 /root/
  2. 环境变量优先: HERMES_HOME / VIA54_DATA_DIR 等可覆盖任何默认
  3. 平台默认合理:
       Linux  → /root/{data,logs,.hermes}
       macOS  → ~/Library/Application Support/via54algo/{data,logs}
                ~/Library/Application Support/Hermes
       Windows→ %LOCALAPPDATA%\\via54algo\\{data,logs}
                %LOCALAPPDATA%\\Hermes
  4. 一次性初始化: 启动时 mkdir parents=True, 失败 fail-open (warn 但不抛)

用法:
    from platform_paths import DATA_DIR, LOGS_DIR, HERMES_HOME, PROJECT_ROOT
    p = DATA_DIR / "traces.jsonl"

环境变量 (覆盖默认):
    VIA54_PROJECT_ROOT    — 算法源码所在根目录 (默认: 推导自 __file__)
    VIA54_DATA_DIR        — 数据/状态目录 (默认见 _default_data_dir)
    VIA54_LOGS_DIR        — 日志目录
    VIA54_HERMES_HOME     — Hermes vendor 配置目录
    VIA54_HF_CACHE_DIR    — HuggingFace 模型缓存
    VIA54_LEARN_DIR       — Learnable router 产物
    VIA54_KNOWLEDGE_SRC   — knowledge 包路径 (embedding 模型所在)
"""
from __future__ import annotations

import os
import sys
import logging
import platform as _platform
from pathlib import Path
from typing import Optional

log = logging.getLogger("via54.platform_paths")

# ── 平台检测 ──────────────────────────────────────────────────────────
SYSTEM: str = _platform.system()           # "Linux" | "Darwin" | "Windows"
IS_WINDOWS: bool = (SYSTEM == "Windows")
IS_MACOS: bool = (SYSTEM == "Darwin")
IS_LINUX: bool = (SYSTEM == "Linux")

# ── PROJECT_ROOT: 算法源码所在目录 ────────────────────────────────────
# 推导策略: 本文件位于 algorithm/utils/platform_paths.py → 上两级 = algorithm/
#          再上一级 = 仓库根。但允许 VIA54_PROJECT_ROOT 完全覆盖 (打包/嵌入场景)
_DEFAULT_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
PROJECT_ROOT: Path = Path(os.environ.get("VIA54_PROJECT_ROOT", str(_DEFAULT_PROJECT_ROOT)))


# ── 默认值工厂 ────────────────────────────────────────────────────────
def _default_data_dir() -> Path:
    """数据/状态目录 (traces / DB / 反馈 / 缓存索引等)."""
    if IS_WINDOWS:
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "via54algo" / "data"
    if IS_MACOS:
        return Path.home() / "Library" / "Application Support" / "via54algo" / "data"
    # Linux: 保持原 /root/data (host service 兼容); 普通用户回退 ~/via54algo/data
    if os.geteuid() == 0 if hasattr(os, "geteuid") else False:  # type: ignore[attr-defined]
        return Path("/root/data")
    return Path.home() / "via54algo" / "data"


def _default_logs_dir() -> Path:
    if IS_WINDOWS:
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "via54algo" / "logs"
    if IS_MACOS:
        return Path.home() / "Library" / "Logs" / "via54algo"
    if hasattr(os, "geteuid") and os.geteuid() == 0:  # type: ignore[attr-defined]
        return Path("/root/logs")
    return Path.home() / "via54algo" / "logs"


def _default_hermes_home() -> Path:
    """Hermes vendor CLI 配置目录."""
    if IS_WINDOWS:
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "Hermes"
    if IS_MACOS:
        return Path.home() / "Library" / "Application Support" / "Hermes"
    # Linux: root 用户回 /root/.hermes (host service 兼容); 普通用户 ~/.hermes
    if hasattr(os, "geteuid") and os.geteuid() == 0:  # type: ignore[attr-defined]
        return Path("/root/.hermes")
    return Path.home() / ".hermes"


def _default_hf_cache() -> Path:
    return DATA_DIR / "hf_cache"


def _default_learn_dir() -> Path:
    return DATA_DIR / "classifier"


def _default_knowledge_src() -> Path:
    """knowledge 包路径 (embedding / retriever 所在). Linux 兼容旧 /root/knowledge/src."""
    if IS_LINUX and (Path("/root/knowledge/src") / "knowledge").exists():
        return Path("/root/knowledge/src")
    # macOS / Windows: 在 PROJECT_ROOT 下找
    cand = PROJECT_ROOT / "knowledge" / "src"
    if cand.exists():
        return cand
    # 兜底: 用 PROJECT_ROOT/knowledge/src (即使不存在也不报错, 留给 _ensure_knowledge_path 处理)
    return cand


# ── 公共常量 ──────────────────────────────────────────────────────────
DATA_DIR: Path = Path(os.environ.get("VIA54_DATA_DIR", str(_default_data_dir())))
LOGS_DIR: Path = Path(os.environ.get("VIA54_LOGS_DIR", str(_default_logs_dir())))
HERMES_HOME: Path = Path(os.environ.get("VIA54_HERMES_HOME", str(_default_hermes_home())))
HF_CACHE_DIR: Path = Path(os.environ.get("VIA54_HF_CACHE_DIR", str(_default_hf_cache())))
LEARN_DIR: Path = Path(os.environ.get("VIA54_LEARN_DIR", str(_default_learn_dir())))
KNOWLEDGE_SRC: Path = Path(os.environ.get("VIA54_KNOWLEDGE_SRC", str(_default_knowledge_src())))


# ── 一次性初始化 (fail-open) ─────────────────────────────────────────
def _safe_mkdir(p: Path) -> None:
    """mkdir -p with fail-open: 权限不足时 warn, 不抛."""
    try:
        p.mkdir(parents=True, exist_ok=True)
    except (PermissionError, OSError) as e:
        log.warning("Cannot create %s: %s (continuing, may fail later)", p, e)


for _p in (DATA_DIR, LOGS_DIR, HERMES_HOME, HF_CACHE_DIR, LEARN_DIR):
    _safe_mkdir(_p)


# ── 算法包 sys.path 引导 ─────────────────────────────────────────────
# 整库用扁平 import (e.g. `from telegram_adapter import main`), 但打包时
# 文件分目录 (algorithm/routers/, algorithm/channels/, ...). 这一步把
# 所有 algorithm/ 子目录加进 sys.path, 让扁平 import 在两种部署形态
# (扁平: /root/*.py vs 嵌套: algorithm/**/*.py) 下都能工作.
def bootstrap_algorithm_path() -> None:
    """把 algorithm/ 的所有子目录加到 sys.path. Idempotent.

    Linux host 部署 (扁平 /root/*.py) — sys.path 已经有 /root, 无副作用.
    macOS / Windows GitHub 部署 (嵌套 algorithm/**/*.py) — 加 7 个子目录.
    """
    algo_root = PROJECT_ROOT / "algorithm"
    if not algo_root.is_dir():
        return
    for sub in ("routers", "channels", "workers", "storage", "hooks",
                "inference", "utils"):
        p = str(algo_root / sub)
        if p not in sys.path:
            sys.path.insert(0, p)


# 自动调用一次 — 让 `from platform_paths import DATA_DIR` 之后立即可
# 用 `import algorithm_router` (即使是从 /root 跑的扁平部署).
bootstrap_algorithm_path()


# ── 默认 cwd (subprocess 启动目录) ───────────────────────────────────
DEFAULT_CWD: Path = PROJECT_ROOT
"""subprocess.Popen(cwd=...) 的跨平台默认值. Linux 兼容 /root, 其他平台
自动 fallback 到 PROJECT_ROOT (git clone 下来的仓库根)."""


# ── 兼容旧 env var 名 (无破坏, 只是把 VIA54_* 镜像到旧名) ───────────
# 这样老代码 (algorithm/storage/context_memory.py 等) 即使读 CTXMEM_DB 也能工作
def _mirror_env(env_name: str, value: Path) -> None:
    if env_name not in os.environ:
        os.environ[env_name] = str(value)


_mirror_env("CTXMEM_DB", DATA_DIR / "context_memory.db")
_mirror_env("CTXMEM_CATALOG", DATA_DIR / "experience" / "catalog.json")
_mirror_env("CTXMEM_WEIGHTS", DATA_DIR / "ctxmem_weights.json")
_mirror_env("HERMES_MEMORY_DIR", HERMES_HOME / "memories")
_mirror_env("CTXMEM_LOGS",
            f"{HERMES_HOME / 'logs' / 'gateway.log'},{HERMES_HOME / 'logs' / 'errors.log'}")
_mirror_env("PI_SESSION_DIR", HERMES_HOME / "agent" / "sessions")
_mirror_env("LEARN_ROUTER_DIR", LEARN_DIR)
_mirror_env("HF_HOME", HF_CACHE_DIR)


# ── 跨平台 fcntl 替身 (Windows 没有 fcntl) ───────────────────────────
def _fcntl_or_msvcrt():
    """返回 (flock_func, LOCK_EX, LOCK_NB) — Linux/macOS 用 fcntl, Windows 用 msvcrt."""
    if IS_WINDOWS:
        try:
            import msvcrt
            # msvcrt 只有 LK_LOCK/LK_NBLCK/LK_UNLCK; 无 NB 概念 (永远 try 一把)
            return _msvcrt_flock, msvcrt.LK_LOCK, 0  # 0 = no extra flag
        except ImportError:
            # Python on Windows 没有 msvcrt? 几乎不可能; 抛错让上层 fail-open
            raise ImportError("Neither fcntl nor msvcrt available on this platform")
    import fcntl as _f
    return _f.flock, _f.LOCK_EX, _f.LOCK_NB


def _msvcrt_flock(fd, mode):
    """msvcrt 文件锁替身 — 没有真正的 NB, 直接 lock; 失败抛 OSError."""
    import msvcrt
    # msvcrt.locking 需要 size, 对 0 字节文件用 1
    try:
        fd.seek(0, 2)  # seek 到末尾
        size = fd.tell()
        msvcrt.locking(fd.fileno(), mode, max(size, 1))
    except OSError:
        raise


def file_lock(fd, exclusive: bool = True, nonblocking: bool = True) -> bool:
    """跨平台文件锁. exclusive=True → 排他, False → 共享. 返回是否拿到锁."""
    try:
        lock_fn, lock_ex, lock_nb = _fcntl_or_msvcrt()
    except (ImportError, AttributeError):
        # 没有任何锁机制可用 (罕见, 比如 Plan 9) — 返回 True (best-effort, 不阻塞业务)
        log.warning("No file lock available; proceeding without lock (race condition possible)")
        return True
    flag = lock_ex if exclusive else 0
    if nonblocking:
        flag |= lock_nb
    try:
        lock_fn(fd, flag)
        return True
    except (BlockingIOError, OSError, PermissionError):
        return False


# ── 跨平台 fcntl.flock 直接替身 (供老代码 `import fcntl` 后调 flock) ──
# 说明: 老代码 `import fcntl` 在 Windows 上直接 ImportError. 通过本 shim
# 提供 module-level 的 flock 替身. 调用方需要 from platform_paths import fcntl.
class _FcntlShim:
    """fcntl.flock 的 Windows 替身. Linux/macOS 上完全等同 fcntl."""
    LOCK_EX = 2
    LOCK_SH = 1
    LOCK_NB = 4
    LOCK_UN = 8

    def flock(self, fd, op):
        # 调用本模块的 file_lock — 但 file_lock 期望 fd (file obj), flock 期望 fileno
        # 简化: 用 fcntl 模块本身, Windows 上抛 OSError → 上层 catch
        if IS_WINDOWS:
            import msvcrt
            exclusive = bool(op & self.LOCK_EX)
            nonblocking = bool(op & self.LOCK_NB)
            try:
                fd.seek(0, 2)
                size = fd.tell()
                msvcrt.locking(fd.fileno(),
                               msvcrt.LK_LOCK if exclusive else msvcrt.LK_UNLCK,
                               max(size, 1))
                return
            except OSError as e:
                if nonblocking:
                    raise BlockingIOError(str(e)) from e
                raise
        import fcntl as _real
        return _real.flock(fd, op)


# 单例 shim 实例 — 让 `from platform_paths import fcntl; fcntl.flock(...)` 可用
fcntl = _FcntlShim()  # type: ignore[assignment]


# ── 报告函数 ──────────────────────────────────────────────────────────
def report() -> dict:
    """返回当前平台路径快照 (用于诊断/health endpoint)."""
    return {
        "system": SYSTEM,
        "is_windows": IS_WINDOWS,
        "is_macos": IS_MACOS,
        "is_linux": IS_LINUX,
        "project_root": str(PROJECT_ROOT),
        "data_dir": str(DATA_DIR),
        "logs_dir": str(LOGS_DIR),
        "hermes_home": str(HERMES_HOME),
        "hf_cache_dir": str(HF_CACHE_DIR),
        "learn_dir": str(LEARN_DIR),
        "knowledge_src": str(KNOWLEDGE_SRC),
        "python_version": sys.version.split()[0],
    }


if __name__ == "__main__":
    # 自检: 直接跑这个文件, 打印平台路径 + 创建目录
    import json
    info = report()
    print(json.dumps(info, indent=2, ensure_ascii=False))
    for k in ("data_dir", "logs_dir", "hermes_home", "hf_cache_dir", "learn_dir"):
        p = Path(info[k])
        exists = p.exists()
        writable = os.access(p, os.W_OK) if exists else None
        print(f"  {k}: {'OK ' if exists and writable else 'MISS'}  {p}")
