#!/usr/bin/env python3
"""Algorithm-Driven Multi-Channel Dispatcher (v2).

Architecture:
  - Telegram bot MUST run in main thread (python-telegram-bot's run_polling
    installs SIGINT/SIGTERM handlers via loop.add_signal_handler which only
    works from the main thread; the previous version tried to run it in a
    daemon thread and crashed with `set_wakeup_fd only works in main thread`).
  - Feishu and Discord each run in their own subprocess because they have
    their own asyncio loops and `aiohttp.web.run_app()` / `discord.py.Client`
    need a main thread too.
  - Prometheus metrics server runs in a daemon thread (start_http_server is
    threaded-safe and never installs signal handlers).

Run:  python dispatcher.py
"""
import os
import sys
import asyncio
import logging
import threading
import subprocess
import time
from pathlib import Path

# ── 跨平台路径引导 (Linux 兼容老 /root, macOS/Windows 走 PROJECT_ROOT) ──
try:
    from platform_paths import PROJECT_ROOT, DEFAULT_CWD, bootstrap_algorithm_path
    bootstrap_algorithm_path()
except ImportError:
    PROJECT_ROOT = Path("/root")
    DEFAULT_CWD = Path("/root")
# NOTE (Aug-3 micro-opt): skills-path insert removed.
# /root/.hermes/skills/algorithm-router/algorithm_router.py is the stale
# Aug-1 copy (no ML Layer 2, no feedback loop). Inserting it as the
# head of sys.path would let a cold-start of this script shadow the live
# /root/algorithm_router.py. /root is sufficient — keeps the live module
# first and avoids any future stale-cache footgun.

# Optional metrics
try:
    import metrics
    METRICS_ENABLED = True
except ImportError:
    METRICS_ENABLED = False

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s [%(name)s] %(message)s',
)
log = logging.getLogger("dispatcher")


# Per-channel subprocesses (Feishu / Discord)
_subprocesses: list[subprocess.Popen] = []


# All enabled channels by default; 可通过 VIA54_SINGLE_CHANNEL=telegram 收窄.
_ALL_CHANNELS = ("telegram", "feishu", "discord")


def _parse_single_channel() -> tuple[str, ...]:
    """Parse VIA54_SINGLE_CHANNEL env → tuple of allowed channel names.

    Examples:
      VIA54_SINGLE_CHANNEL=telegram        → ("telegram",)
      VIA54_SINGLE_CHANNEL=telegram,feishu → ("telegram", "feishu")
      unset / empty                        → _ALL_CHANNELS
    """
    raw = os.environ.get("VIA54_SINGLE_CHANNEL", "").strip().lower()
    if not raw:
        return _ALL_CHANNELS
    out = tuple(c.strip() for c in raw.split(",") if c.strip())
    valid = tuple(c for c in out if c in _ALL_CHANNELS)
    if not valid:
        log.warning("VIA54_SINGLE_CHANNEL=%r invalid; falling back to all channels", raw)
        return _ALL_CHANNELS
    log.info("VIA54_SINGLE_CHANNEL=%r → restricting to: %s", raw, valid)
    return valid


def _start_metrics_server():
    if not METRICS_ENABLED:
        log.info("metrics.py not available, skipping Prometheus endpoint")
        return
    port = int(os.environ.get("METRICS_PORT", "9090"))
    addr = os.environ.get("METRICS_ADDR", "0.0.0.0")
    metrics.start_metrics_server(port, addr)
    log.info(f"Prometheus metrics on http://{addr}:{port}/metrics")


def _start_channel_subprocess(label: str, script: str) -> subprocess.Popen | None:
    """Start a Feishu/Discord adapter in its own subprocess."""
    log_file = os.environ.get(f"{label.upper()}_LOG_FILE", f"/var/log/algorithm-bot/{label}.log")
    try:
        Path(log_file).parent.mkdir(parents=True, exist_ok=True)
    except Exception:
        log_file = f"/tmp/{label}.log"
    log_out = open(log_file, "ab", buffering=0)
    proc = subprocess.Popen(
        [sys.executable, script],
        stdout=log_out,
        stderr=subprocess.STDOUT,
        env=os.environ.copy(),
        cwd=str(DEFAULT_CWD),
    )
    log.info(f"{label} subprocess started (PID {proc.pid}) log={log_file}")
    _subprocesses.append(proc)
    return proc


def _healthcheck_loop():
    """Watch subprocesses; respawn on crash."""
    while True:
        for proc in list(_subprocesses):
            if proc.poll() is not None:
                log.warning(f"subprocess PID={proc.pid} exited rc={proc.returncode}; "
                            f"consider manual restart (auto-respawn disabled)")
        threading.Event().wait(timeout=30)


def main():
    """Telegram runs in MAIN thread; Feishu/Discord as subprocesses."""
    log.info("=" * 70)
    log.info("Algorithm-Driven Multi-Channel Dispatcher v2")
    log.info("=" * 70)
    log.info(f"Redis: {os.environ.get('REDIS_URL', 'redis://localhost:6379/0')}")

    # 1. Metrics server (daemon thread)
    _start_metrics_server()

    # 2. Feishu + Discord as subprocesses (they have their own event loops)
    # 单通道降级模式 (2026-08-11 加固): VIA54_SINGLE_CHANNEL=telegram / feishu / discord
    # 只允许指定的那个 channel 启动, 用于灰度切流 / 临时单通道调试.
    _allowed_channels = _parse_single_channel()
    if "feishu" in _allowed_channels and os.environ.get("FEISHU_APP_ID") and os.environ.get("FEISHU_APP_SECRET"):
        if os.environ.get("FEISHU_APP_ID", "").startswith("cli_TEST_"):
            log.warning("FEISHU_APP_ID looks like a dummy (cli_TEST_*); skipping real run")
        else:
            _start_channel_subprocess("feishu", str(DEFAULT_CWD / "feishu_adapter.py"))

    if "discord" in _allowed_channels and os.environ.get("DISCORD_BOT_TOKEN"):
        _start_channel_subprocess("discord", str(DEFAULT_CWD / "discord_adapter.py"))

    # 3. Background healthcheck (daemon thread)
    t = threading.Thread(target=_healthcheck_loop, name="healthcheck", daemon=True)
    t.start()

    # 4. Telegram in MAIN thread (must be main thread for run_polling)
    if "telegram" in _allowed_channels and os.environ.get("TELEGRAM_BOT_TOKEN"):
        from telegram_adapter import main as telegram_main
        log.info("Starting Telegram bot in MAIN thread...")
        # telegram_main() calls app.run_polling() which installs signal handlers
        telegram_main()
    else:
        log.info("TELEGRAM_BOT_TOKEN not set; running dispatcher headless (metrics only).")
        try:
            while True:
                threading.Event().wait(timeout=60)
        except KeyboardInterrupt:
            log.info("Stopping...")
            sys.exit(0)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log.info("Dispatcher shutting down...")
        for p in _subprocesses:
            try:
                p.terminate()
                p.wait(timeout=5)
            except Exception:
                p.kill()
        sys.exit(0)