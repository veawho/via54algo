#!/usr/bin/env python3
"""Pi RPC Worker Pool — Algorithm-Driven Pipeline Runner.

Spawns Pi workers on demand and runs them in parallel.
NO hermes-agent dependency.  Just Python + Pi subprocess + JSONL.
"""
import json
import subprocess
import time
import select
import re
import os
import logging
import shutil
import signal
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
import pi_cache  # Redis cache layer (Phase 3)
from dataclasses import dataclass, field
from typing import Callable, Optional, List, Dict, Any, Tuple

# ── 跨平台路径引导 ──
try:
    from platform_paths import LOGS_DIR as _PP_LOGS_DIR, DEFAULT_CWD as _PP_DEFAULT_CWD
    _PP_LAST_PARTIAL_LOG = str(_PP_LOGS_DIR / "pi_pool_last_partial.log")
except ImportError:
    _PP_DEFAULT_CWD = "/root"
    _PP_LAST_PARTIAL_LOG = "/root/.pi_pool_last_partial.log"


def _resolve_cwd(cwd: Optional[str]) -> str:
    """跨平台 cwd 默认值解析 (None / 未传 → DEFAULT_CWD)."""
    return str(_PP_DEFAULT_CWD) if cwd is None else cwd


logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger("pi-pool")


# 对话 LLM 统一降级链 (2026-08-01; 2026-08-02 扩展):main minimax-cn/MiniMax-M3 →
# fallback1 sensenova/deepseek-v4-flash → fallback2 deepseek(官方)/deepseek-v4-flash。
# 触发降级的错误:
#   - 网络/transient: 429 / 5xx / 连接重置 / 超时握手 — 显式重试安全。
#   - 计费/额度 (2026-08-02 新增): 402 / insufficient balance / payment required /
#     quota exceeded / billing。Pi 在 prompt 被处理之前就拒了, 不会污染用户状态,
#     可以立即切换到 sensenova/deepseek, 不打断执行。
# 不触发降级的错误:
#   - idle timeout / 协议错误 (Pi worker 可能在中途改过文件, 换 provider 风险大)；
#   - cancelled (优雅关闭, 不重试)。
DEFAULT_FALLBACK_CHAIN = [
    ("minimax-cn", "MiniMax-M3"),
    ("sensenova", "deepseek-v4-flash"),
    ("deepseek", "deepseek-v4-flash"),
]


@dataclass
class PiResult:
    """Result from a Pi worker.

    provider: the (provider, model) pair that actually produced this result.
    With the fallback chain this is NOT necessarily the provider the caller
    requested — e.g. a 402 from minimax-cn lands on sensenova. Callers use it
    for health bookkeeping so a success/failure is attributed to the provider
    that actually served it.
    """
    text: str
    events_count: int
    elapsed: float
    model: str = "MiniMax-M3"
    error: Optional[str] = None
    provider: Optional[str] = None


def _resolve_timeout(default: int, env_var: str) -> int:
    """Read timeout from env, fall back to default. Logs override."""
    raw = os.environ.get(env_var)
    if not raw:
        return default
    try:
        val = int(raw)
        if val <= 0:
            return default
        log.info("timeout override: %s=%s (default=%s)", env_var, val, default)
        return val
    except ValueError:
        log.warning("invalid %s=%r; using default=%s", env_var, raw, default)
        return default


def _terminate_process(proc: subprocess.Popen, grace_sec: float = 5.0) -> None:
    """Stop a Pi worker and its child tools without jumping straight to SIGKILL."""
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        try:
            proc.terminate()
        except ProcessLookupError:
            return
    try:
        proc.wait(timeout=max(0.1, grace_sec))
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        log.error("Pi worker pid=%s survived SIGKILL", proc.pid)


def _is_transient_error(error: Optional[str]) -> bool:
    """Return True for provider failures that should advance the fallback chain.

    The gate has TWO meanings in run_pi_rpc():
      1. Should we move to the next candidate (provider,model) pair?
      2. Should we delay+retry vs. surface the error to the caller?

    Network/HTTP-transient markers (429/5xx/connection) are obviously safe.
    Billing/quota markers (402, "insufficient balance", "payment required",
    "quota", "billing") are ALSO safe here: the provider rejected the prompt
    before doing any work, so retrying on a different provider (sensenova →
    deepseek) cannot corrupt user state. Without this, a 402 from minimax-cn
    would short-circuit the chain and surface "Pi worker failed" to the user,
    breaking execution. See provider_health.classify_error() for the parallel
    set used to decide provider cooldown.
    """
    if not error:
        return False
    text = error.lower()
    markers = (
        # --- network / capacity (the original set) ---
        "429", "rate limit", "too many requests", "overloaded", "capacity",
        "502", "503", "504", "bad gateway", "service unavailable",
        "connection reset", "connection refused", "socket hang up",
        "remoteprotocolerror", "server disconnected", "network error",
        "econnreset", "etimedout",
        # --- billing / quota: trigger fallback to next provider (2026-08-02) ---
        "402",  # HTTP Payment Required (Pi surfaces as "Pi provider error: 402: ...")
        "insufficient balance", "insufficient credit", "insufficient funds",
        "payment required", "quota exceeded", "quota_exceeded", "quota limit",
        "billing", "out of credit", "balance exhausted", "credit exhausted",
    )
    return any(marker in text for marker in markers)


# === 优雅关闭钩子 (2026-08-02) ===
# SIGTERM 到达时 terminate_all_workers() 置位停止标记并杀掉全部在途 Pi worker,
# 阻塞读循环 ~0.5s 内退出并返回 "cancelled", 让 run_pi_rpc 快速返回上层,
# PTB 的优雅停止 (update_queue.join) 随即完成 —— 不再拖到 900s 超时被 systemd SIGKILL。
_stop_requested = False
_workers_lock = threading.Lock()
_active_workers = set()


def _register_worker(proc: subprocess.Popen) -> bool:
    """Track an in-flight Pi worker. Returns True if shutdown already requested."""
    global _stop_requested
    with _workers_lock:
        if _stop_requested:
            return True
        _active_workers.add(proc)
        return False


def _unregister_worker(proc: subprocess.Popen) -> None:
    with _workers_lock:
        _active_workers.discard(proc)


def shutdown_requested() -> bool:
    with _workers_lock:
        return _stop_requested


def terminate_all_workers(grace_sec: float = 2.0) -> int:
    """Kill all in-flight Pi workers; called on SIGTERM. Returns count killed.

    Blocking reads then return promptly and run_pi_rpc surfaces a 'cancelled'
    error instead of hanging until the wall-clock timeout.
    """
    global _stop_requested
    with _workers_lock:
        _stop_requested = True
        procs = list(_active_workers)
    for proc in procs:
        try:
            _terminate_process(proc, grace_sec=grace_sec)
        except Exception:
            pass
    return len(procs)


def _sleep_interruptible(seconds: float) -> None:
    """Sleep in small slices so a shutdown request can abort the retry backoff."""
    deadline = time.monotonic() + max(0.0, seconds)
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or shutdown_requested():
            return
        time.sleep(min(0.2, remaining))


def _run_pi_rpc_once(
    prompt: str,
    cwd: str,
    model: str,
    provider: str,
    timeout: int,
    idle_timeout_sec: int,
    on_progress: Optional[Callable[[str, dict], None]],
    heartbeat_sec: float,
    terminate_grace_sec: float,
    intent: str = "default",
) -> PiResult:
    """Run one fresh Pi process. Retries are owned by run_pi_rpc()."""
    # === 上下文记忆注入点 (算法驱动, 无 LLM, fail-open) ===
    # CTXMEM=on 时: context_memory.inject_into_prompt 在 prompt 前前置记忆块.
    # intent 复用算法路由意图 → 记忆检索权重对齐 (intent→kind 映射).
    # 热缓存路径 ~1.3ms; 任何异常 → 原 prompt 原样放行 (不阻塞主链路).
    if os.environ.get("CTXMEM", "off") == "on":
        try:
            # === H5 修复: 用进程级 singleton (双检锁), 让 hot cache 计数跨调用累计 ===
            from context_memory import get_cm
            _cm = get_cm()
            if _cm is not None:
                prompt = _cm.inject_into_prompt(prompt, budget_tokens=300, intent=intent)
        except Exception as e:
            log.warning("context_memory inject failed (fail-open): %s", e)
    # === 安全约束注入 (2026-08-02 root cause #3): 防止 Pi worker 自杀式重启 ===
    # Pi 是 coding agent, 有完整 shell 权限。排查/部署类任务里它可能执行
    # `systemctl restart algorithm-telegram-bot` 或 `systemd-run --on-active`
    # 创建延迟重启 timer, 把正在运行的宿主 bot 杀掉 (03:00:31 的
    # bot-graceful-deploy.timer 就是 bot 进程自己创建的), 导致任务中断 +
    # 用户消息丢失。这里注入不可协商的系统约束。
    _SAFETY_PROMPT = (
        "\n\n[系统安全约束 - 必须无条件遵守]\n"
        "1. 你是 algorithm-telegram-bot 服务内的 worker, 宿主 systemd 服务名是 "
        "algorithm-telegram-bot.service。\n"
        "2. 严禁执行任何会停止/重启/禁用宿主服务或其进程的命令, 包括但不限于: "
        "systemctl stop/restart/disable algorithm-telegram-bot, "
        "systemctl stop/restart/disable hermes-gateway, "
        "systemd-run 创建延迟重启 timer, kill 宿主 python 进程, "
        "pkill -f telegram_adapter。\n"
        "3. 如果任务确实需要重启服务才能生效, 不要执行, 直接告诉用户: "
        "\"需要人工重启服务, 我不允许自己重启宿主\"。\n"
        "4. 排查问题只读: journalctl / systemctl status / ps / 日志文件都可以看, "
        "但绝不允许改变服务运行状态。\n"
    )
    prompt = prompt + _SAFETY_PROMPT
    proc = subprocess.Popen(
        ["pi", "--mode", "rpc", "--provider", provider,
         "--model", model, "--no-session"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=cwd,
        start_new_session=True,
    )
    # 优雅关闭: 若停止已在 worker 启动前请求, 直接快速失败 (不进入阻塞读循环)
    if _register_worker(proc):
        _terminate_process(proc, grace_sec=0.5)
        return PiResult(text="", events_count=0, elapsed=0.0, model=model,
                        provider=provider,
                        error="Pi worker cancelled: service is shutting down")
    request_id = f"pi-{time.time_ns()}"
    payload = json.dumps({"id": request_id, "type": "prompt", "message": prompt}) + "\n"
    proc.stdin.write(payload)
    proc.stdin.flush()

    start = time.time()
    final = ""
    events_count = 0
    last_heartbeat = start
    last_event_at = start
    error: Optional[str] = None
    error_kind: Optional[str] = None
    prompt_accepted = False

    def consume_line(line: str, now: float) -> Optional[str]:
        nonlocal events_count, last_event_at, final, prompt_accepted, error, error_kind
        try:
            evt = json.loads(line)
        except json.JSONDecodeError:
            return None
        events_count += 1
        last_event_at = now
        if evt.get("type") == "response" and evt.get("id") == request_id:
            if evt.get("success") is False:
                detail = evt.get("error") or evt.get("message") or "prompt rejected"
                error = f"Pi RPC rejected prompt: {detail}"
                error_kind = "protocol"
                return "stop"
            prompt_accepted = True
        if evt.get("type") == "message_update":
            ame = evt.get("assistantMessageEvent", {})
            if ame.get("type") == "text_delta":
                delta = ame.get("delta", "")
                final += delta
                if on_progress:
                    try:
                        on_progress("delta", {
                            "elapsed": now - start,
                            "delta": delta,
                            "total_text": len(final),
                        })
                    except Exception:
                        pass
        if evt.get("type") == "agent_settled":
            return "settled"
        if evt.get("type") == "agent_end":
            # 提取 assistant 消息里的 provider 错误(429 额度用尽 / 401 / 5xx)。
            # pi 会把部分错误标 willRetry=true,若不识别会拿到"空文本无 error",
            # 上层误判成功,降级链也不触发。
            for m in evt.get("messages") or []:
                if m.get("role") == "assistant" and m.get("errorMessage"):
                    error = "Pi provider error: {}".format(str(m.get("errorMessage"))[:300])
                    error_kind = "provider"
                    return "stop"
            if evt.get("willRetry") is False:
                return "settled"
            return None
        return None

    # ── 跨平台非阻塞管道读取 (Windows select 限制解决) ──
    use_queue = (os.name == 'nt')
    q: Optional[Any] = None
    if use_queue:
        import queue
        q = queue.Queue()
        def read_pipe(stream, out_q):
            for l in iter(stream.readline, ''):
                out_q.put(l)
            out_q.put(None)
        t = threading.Thread(target=read_pipe, args=(proc.stdout, q))
        t.daemon = True
        t.start()

    while True:
        if shutdown_requested():
            error = "Pi worker cancelled: service is shutting down"
            error_kind = "cancelled"
            break
        now = time.time()
        if now - start > timeout:
            error = (
                f"timeout after {now - start:.1f}s "
                f"(events={events_count}, output_chars={len(final)}, "
                f"idle={now - last_event_at:.1f}s)"
            )
            error_kind = "timeout"
            break
        if proc.poll() is not None:
            remaining = proc.stdout.read() if proc.stdout else ""
            for line in remaining.splitlines():
                consume_line(line, time.time())
            break

        if use_queue and q is not None:
            try:
                line = q.get(timeout=0.5)
                now = time.time()
                if line is None:
                    break
                terminal_event = consume_line(line, now)
                if terminal_event:
                    break
            except queue.Empty:
                now = time.time()
                idle = now - last_event_at
                if idle > idle_timeout_sec:
                    error = (
                        f"idle timeout after {idle:.1f}s without worker events "
                        f"(elapsed={now - start:.1f}s, events={events_count}, "
                        f"output_chars={len(final)})"
                    )
                    error_kind = "idle"
                    break
                if on_progress and (now - last_heartbeat) >= heartbeat_sec:
                    try:
                        on_progress("heartbeat", {
                            "elapsed": now - start,
                            "events": events_count,
                            "bytes": len(final),
                            "idle": idle,
                        })
                    except Exception:
                        pass
                    last_heartbeat = now
        else:
            r, _, _ = select.select([proc.stdout], [], [], 0.5)
            now = time.time()
            if r:
                line = proc.stdout.readline()
                if not line:
                    if proc.poll() is not None:
                        break
                    continue
                terminal_event = consume_line(line, now)
                if terminal_event:
                    break
            else:
                idle = now - last_event_at
                if idle > idle_timeout_sec:
                    error = (
                        f"idle timeout after {idle:.1f}s without worker events "
                        f"(elapsed={now - start:.1f}s, events={events_count}, "
                        f"output_chars={len(final)})"
                    )
                    error_kind = "idle"
                    break
                if on_progress and (now - last_heartbeat) >= heartbeat_sec:
                    try:
                        on_progress("heartbeat", {
                            "elapsed": now - start,
                            "events": events_count,
                            "bytes": len(final),
                            "idle": idle,
                        })
                    except Exception:
                        pass
                    last_heartbeat = now

    _unregister_worker(proc)
    try:
        proc.stdin.close()
    except Exception:
        pass
    if proc.poll() is None:
        _terminate_process(proc, terminate_grace_sec)

    elapsed = time.time() - start
    stderr_text = proc.stderr.read().strip() if proc.stderr else ""
    if shutdown_requested() and not error:
        # 优雅关闭时 worker 被 terminate_all_workers() 杀掉 → 统一上报 cancelled
        error = "Pi worker cancelled: service is shutting down"
        error_kind = "cancelled"
    if proc.returncode not in (0, None) and not error:
        error = stderr_text[-2000:] or f"pi exited with code {proc.returncode}"
        error_kind = "exit"
    if not prompt_accepted and not error:
        error = stderr_text[-2000:] or "Pi RPC exited before accepting the prompt"
        error_kind = "protocol"
    final = re.sub(r"<think>.*?</think>\n*", "", final, flags=re.DOTALL).strip()

    if error and final:
        partial_header = (
            "# run_pi_rpc partial output\n"
            f"# elapsed={elapsed:.1f}s events={events_count} "
            f"bytes={len(final)} error={error}\n"
            f"# cmd: pi --mode rpc --provider {provider} "
            f"--model {model} --no-session\n---\n"
        )
        # Try several candidate paths so we don't lose diagnostics when one
        # mount is read-only (e.g. after a rogue bind-mount). The state dir
        # /var/lib/<service> is the canonical systemd-managed location.
        candidate_paths = [
            _PP_LAST_PARTIAL_LOG,                             # default (cross-platform)
            "/var/lib/algorithm-telegram-bot/partial.log",    # systemd StateDirectory
            "/tmp/pi_pool_last_partial.log",                  # always-tmp fallback
        ]
        saved = False
        last_err: Optional[Exception] = None
        for log_path in candidate_paths:
            try:
                os.makedirs(os.path.dirname(log_path), exist_ok=True)
                with open(log_path, "w", encoding="utf-8") as fh:
                    fh.write(partial_header)
                    fh.write(final)
                log.warning("saved partial output to %s (%d chars)", log_path, len(final))
                saved = True
                break
            except Exception as exc:
                last_err = exc
                log.warning("partial write failed at %s: %s; trying next path", log_path, exc)
        if not saved:
            log.error("all partial-write paths failed; last error=%s; %d chars lost",
                      last_err, len(final))

    return PiResult(text=final, events_count=events_count, elapsed=elapsed,
                    model=model, provider=provider, error=error)


def run_pi_rpc(
    prompt: str,
    cwd: Optional[str] = None,
    model: str = "MiniMax-M3",
    provider: str = "minimax-cn",
    timeout: int = None,  # type: ignore[assignment]
    idle_timeout_sec: int = None,  # type: ignore[assignment]
    on_progress: Optional[Callable[[str, dict], None]] = None,
    heartbeat_sec: float = 3.0,
    max_attempts: int = None,  # type: ignore[assignment]
    retry_backoff_sec: float = None,  # type: ignore[assignment]
    terminate_grace_sec: float = 5.0,
    fallback_chain: Optional[List[tuple]] = None,
    intent: str = "default",
    user_id: Optional[str] = None,  # G8: token-budget attribution
) -> PiResult:
    """Run a Pi RPC worker with lifecycle-safe cleanup and bounded retries.

    The wall-clock timeout is a ceiling for each attempt. Idle timeout detects
    a worker that emits no RPC events. Only clearly transient provider/network
    failures are retried; hard/idle timeouts are reported with diagnostics.

    G8 (2026-08-05): if `user_id` is provided and TOKEN_BUDGET_ENABLED=1,
    a per-user daily budget gate runs before the worker is spawned. A user
    who exhausted their daily quota gets an immediate
    error="token_budget_exceeded" without burning provider capacity on a
    doomed call. After a successful call the actual input+output tokens
    are recorded for accounting.
    """
    if timeout is None:
        timeout = _resolve_timeout(900, "PI_RPC_TIMEOUT_SEC")
    if idle_timeout_sec is None:
        idle_timeout_sec = _resolve_timeout(300, "PI_RPC_IDLE_TIMEOUT_SEC")
    if max_attempts is None:
        max_attempts = _resolve_timeout(2, "PI_RPC_MAX_ATTEMPTS")
    if retry_backoff_sec is None:
        try:
            retry_backoff_sec = float(os.environ.get("PI_RPC_RETRY_BACKOFF_SEC", "2"))
        except ValueError:
            retry_backoff_sec = 2.0
    max_attempts = max(1, int(max_attempts))

    # 候选序列 = 用户指定的 (provider, model) 在前,随后沿降级链补未用过的 provider。
    chain = list(fallback_chain or DEFAULT_FALLBACK_CHAIN)
    candidates = [(provider, model)]
    seen = {(provider, model)}
    for _p, _m in chain:
        if (_p, _m) not in seen:
            candidates.append((_p, _m))
            seen.add((_p, _m))
    max_attempts = max(max_attempts, min(len(candidates), 3))

    # === P1-A 加固 (2026-08-02): provider health gate — 在派发前过滤冷却中的 provider.
    # 设计契约 (与 provider_health.py 头注释一致):
    # - 用户显式选择的 (provider, model) 永远不被跳过 (即使冷却中).
    # - 冷却中的降级链候选项被静默移除, 不参与 attempts; 如果移除后无候选可降级,
    #   会通过 on_progress 告知 caller "所有 fallback 都被冷却中", 由 caller 决定是否直接返回错误.
    # - is_provider_cooling_down 永远 best-effort (异常 → 不 gate, 维持原链).
    try:
        import provider_health as _ph
        filtered = [candidates[0]]  # 用户显式 provider 保留
        skipped: List[Tuple[str, str, int]] = []  # (provider, model, remaining_sec)
        for _p, _m in candidates[1:]:
            if _ph.is_provider_cooling_down(_p):
                skipped.append((_p, _m, _ph.cooldown_remaining_sec(_p)))
            else:
                filtered.append((_p, _m))
        if skipped:
            log.warning(
                "P1-A gate: skipping cooled-down providers %s "
                "(user-explicit %s/%s preserved)",
                [(p, m, "{}s".format(r)) for p, m, r in skipped],
                candidates[0][0], candidates[0][1],
            )
            if on_progress:
                try:
                    on_progress("provider_cooldown_skip", {
                        "skipped": [
                            {"provider": p, "model": m, "remaining_sec": r}
                            for p, m, r in skipped
                        ],
                        "user_explicit": {"provider": candidates[0][0],
                                          "model": candidates[0][1]},
                    })
                except Exception:
                    pass
        candidates = filtered
        # 重新算 max_attempts: 如果所有 fallback 都被跳了, 仍允许 1 次 (用户显式).
        max_attempts = max(1, min(max_attempts, len(candidates)))
        if len(candidates) == 0:
            # 不太可能 (用户显式永远保留), 但防御性返回.
            return PiResult(
                text="", events_count=0, elapsed=0.0, model=model,
                error="all providers cooled down (including user-explicit)",
            )
    except Exception as _e:
        # provider_health 模块不可用 / 异常 → 保留原链 (fail-open).
        log.debug("P1-A gate skipped (provider_health unavailable): %s", _e)

    if on_progress:
        try:
            on_progress("start", {
                "prompt_preview": prompt[:120],
                "timeout": timeout,
                "idle_timeout": idle_timeout_sec,
                "max_attempts": max_attempts,
            })
        except Exception:
            pass

    # === G8: Token-budget gate (best-effort, fail-open) ===
    _budget_reserved = 0
    if user_id:
        try:
            from token_budget import is_enabled as _tb_enabled, get_budget as _tb_get, \
                estimate_tokens as _tb_est, record as _tb_record
            from metrics import track_token_budget_reserve
            if _tb_enabled():
                est = _tb_est(prompt)
                allowed, _remaining, reason = _tb_get().reserve(user_id, est)
                track_token_budget_reserve(reason if not allowed else "ok")
                if not allowed:
                    log.info("[g8] token budget gate: user=%s denied (%s) est=%d",
                             user_id, reason, est)
                    if on_progress:
                        try:
                            on_progress("token_budget_denied", {
                                "user_id": user_id,
                                "reason": reason,
                                "estimated": est,
                            })
                        except Exception:
                            pass
                    return PiResult(
                        text="", events_count=0, elapsed=0.0, model=model,
                        provider=provider,
                        error=f"token_budget_exceeded: {reason}",
                    )
                _budget_reserved = est
        except Exception as _e:
            log.debug("[g8] token budget gate skipped (module unavailable): %s", _e)

    total_started = time.time()
    total_events = 0
    last = PiResult(text="", events_count=0, elapsed=0, model=model,
                    error="Pi worker did not start")
    for attempt in range(1, max_attempts + 1):
        cur_provider, cur_model = candidates[min(attempt - 1, len(candidates) - 1)]
        if attempt > 1 and on_progress:
            try:
                on_progress("retry", {
                    "attempt": attempt,
                    "max_attempts": max_attempts,
                    "error": last.error,
                    "provider": cur_provider,
                    "model": cur_model,
                })
            except Exception:
                pass
        last = _run_pi_rpc_once(
            prompt=prompt,
            cwd=cwd,
            model=cur_model,
            provider=cur_provider,
            timeout=timeout,
            idle_timeout_sec=idle_timeout_sec,
            on_progress=on_progress,
            heartbeat_sec=heartbeat_sec,
            terminate_grace_sec=terminate_grace_sec,
            intent=intent,
        )
        # Attribution (2026-08-02): this attempt was served by cur_provider —
        # carry it forward so callers record health against the provider that
        # actually produced the outcome (e.g. minimax 402 → sensenova success
        # must attribute success to sensenova, not minimax).
        last.provider = cur_provider
        total_events += last.events_count
        if not last.error:
            break
        if "cancelled" in last.error.lower():
            # 优雅关闭: 不重试、不降级, 直接返回给上层
            break
        if attempt >= max_attempts or not _is_transient_error(last.error):
            break
        if attempt >= len(candidates):
            break
        delay = max(0.0, retry_backoff_sec) * (2 ** (attempt - 1))
        log.warning("Pi transient failure on attempt %d/%d (%s/%s): %s; "
                    "falling back to %s/%s in %.1fs",
                    attempt, max_attempts, cur_provider, cur_model, last.error,
                    candidates[min(attempt, len(candidates) - 1)][0],
                    candidates[min(attempt, len(candidates) - 1)][1], delay)
        if delay:
            # 退避睡眠可被关闭信号打断
            _sleep_interruptible(delay)
            if shutdown_requested():
                last = PiResult(text=last.text, events_count=total_events,
                                elapsed=time.time() - total_started,
                                model=last.model or model,
                                provider=last.provider or provider,
                                error="Pi worker cancelled: service is shutting down")
                break

    total_elapsed = time.time() - total_started
    result = PiResult(text=last.text, events_count=total_events,
                      elapsed=total_elapsed, model=last.model or model,
                      provider=last.provider or provider,
                      error=last.error)

    # === G8: record actual usage (best-effort, fail-open) ===
    if user_id and not result.error:
        try:
            from token_budget import estimate_tokens as _tb_est, record as _tb_record
            input_est = _tb_est(prompt)
            output_est = _tb_est(result.text)
            _tb_record(user_id, input_est, output_est, reserved=_budget_reserved)
        except Exception as _e:
            log.debug("[g8] token budget record skipped: %s", _e)

    if on_progress:
        try:
            on_progress("done", {
                "elapsed": total_elapsed,
                "events": total_events,
                "ok": result.error is None,
                "error_kind": None if result.error is None else result.error.split(" ", 1)[0],
                "bytes": len(result.text),
                "provider": result.provider or provider,
                "model": result.model or model,
            })
        except Exception:
            pass
    return result


def fanout(
    prompts: List[str],
    n_workers: int = 4,
    cwd: Optional[str] = None,
    model: str = "MiniMax-M3",
    provider: str = "minimax-cn",
    timeout: int = None,  # type: ignore[assignment]
    idle_timeout_sec: int = None,  # type: ignore[assignment]
    use_cache: bool = False,
    cache_ttl: int = 3600,
    on_progress: Optional[Callable[[str, dict], None]] = None,
    intent: str = "default",
) -> List[PiResult]:
    """Fan out N Pi workers in parallel.

    on_progress(event, info) is invoked for:
      - "start":       {"total": N, "n_workers": W, "cache": bool}
      - "worker_done": {"index": i, "total": N, "completed": k,
                        "elapsed": float, "error": Optional[str],
                        "label": Optional[str]}
      - "worker_fail": {"index": i, "total": N, "completed": k,
                        "elapsed": float, "error": str, "label": Optional[str]}
      - "done":        {"completed": k, "total": N, "elapsed": float}
    """
    log.info(f"Fanning out {len(prompts)} tasks across {n_workers} Pi workers")
    if on_progress:
        try:
            on_progress("start", {"total": len(prompts), "n_workers": n_workers, "cache": use_cache})
        except Exception:
            pass

    def worker(prompt: str) -> PiResult:
        if use_cache:
            # pi_cache.cached_pi_rpc doesn't accept idle_timeout_sec yet,
            # so only forward the wall-clock timeout there.
            result, _ = pi_cache.cached_pi_rpc(
                prompt, cwd=cwd, model=model, provider=provider,
                timeout=timeout, cache_ttl=cache_ttl,
            )
            return result
        return run_pi_rpc(
            prompt, cwd=cwd, model=model, provider=provider,
            timeout=timeout, idle_timeout_sec=idle_timeout_sec, intent=intent,
        )

    results: List[Optional[PiResult]] = [None] * len(prompts)
    started = time.time()
    completed = 0
    with ThreadPoolExecutor(max_workers=n_workers) as ex:
        futures = {ex.submit(worker, p): i for i, p in enumerate(prompts)}
        for f in as_completed(futures):
            idx = futures[f]
            err: Optional[str] = None
            try:
                results[idx] = f.result()
                if results[idx] is not None:
                    err = results[idx].error
            except Exception as e:
                results[idx] = PiResult(text="", events_count=0, elapsed=0,
                                        model=model, error=str(e))
                err = str(e)
            completed += 1
            if on_progress:
                try:
                    on_progress(
                        "worker_fail" if err else "worker_done",
                        {
                            "index": idx,
                            "total": len(prompts),
                            "completed": completed,
                            "elapsed": time.time() - started,
                            "error": err,
                        },
                    )
                except Exception:
                    pass
    if on_progress:
        try:
            on_progress(
                "done",
                {"completed": completed, "total": len(prompts), "elapsed": time.time() - started},
            )
        except Exception:
            pass
    return [r for r in results if r is not None]


# === Pipeline implementations ===

def pipeline_code_review(files: List[str], cwd: Optional[str] = None,
                          n_workers: int = None,
                          model: str = "MiniMax-M3",
                          on_progress: Optional[Callable[[str, dict], None]] = None) -> str:
    """Run code review on multiple files in parallel."""
    if not files:
        return "No files to review"
    n_workers = n_workers or min(len(files), 8)

    def _cb(event: str, info: dict) -> None:
        if not on_progress:
            return
        if event in ("worker_done", "worker_fail") and "label" not in info:
            idx = info.get("index")
            if idx is not None and 0 <= idx < len(files):
                info["label"] = files[idx]
        on_progress(event, info)

    prompts = [
        # MiniMax best-practice structure (2026-08-01): 角色/任务/素材/约束/输出格式
        f"""角色：资深代码 reviewer，重点关注正确性、可靠性和可维护性。
任务：审查文件 {f}。
素材：先用 bash 读取该文件（例如 `cat {f}`），再基于真实内容审查，不要臆测。
约束：不要修改或重写文件，只报告问题。
输出格式：严格按三节返回——
1. 安全问题（最多 3 条）
2. Bug（最多 3 条）
3. 代码味道 / 改进建议（最多 3 条）
每条一句话，标出具体行号或符号名；没有问题的类别写“无”。"""
        for f in files
    ]
    results = fanout(prompts, n_workers=n_workers, cwd=cwd, model=model, on_progress=_cb,
                     intent="write_code")
    def _err(r): return r.get("error") if isinstance(r, dict) else r.error
    def _txt(r): return r.get("text", "") if isinstance(r, dict) else r.text
    def _elapsed(r): return r.get("elapsed", 0) if isinstance(r, dict) else r.elapsed
    def _events(r): return r.get("events_count", 0) if isinstance(r, dict) else r.events_count

    response = f"# Code Review ({len(results)} files, {n_workers} workers)\n\n"
    for f, r in zip(files, results):
        status = "✓" if not _err(r) else "✗"
        response += f"## {status} `{f}`\n"
        if _err(r):
            response += f"Error: {_err(r)}\n\n"
        else:
            response += f"{_txt(r)}\n"
            response += f"_({_elapsed(r):.1f}s, {_events(r)} events)_\n\n"
    return response


def pipeline_bulk_lint(cwd: Optional[str] = None, ext: str = "py",
                         n_workers: int = 8,
                         model: str = "MiniMax-M3",
                         use_cache: bool = True,
                         on_progress: Optional[Callable[[str, dict], None]] = None) -> str:
    """Run linter on all matching files in a project."""
    cwd = _resolve_cwd(cwd)
    # Find files
    r = subprocess.run(
        f"find {cwd} -name '*.{ext}' -not -path '*/node_modules/*' -not -path '*/venv/*' -not -path '*/.git/*' 2>/dev/null | head -20",
        shell=True, capture_output=True, text=True, timeout=30
    )
    files = [f for f in r.stdout.strip().split("\n") if f]
    if not files:
        return f"No *.{ext} files found in {cwd}"

    log.info(f"Bulk lint: {len(files)} files")
    prompts = [
        # MiniMax best-practice structure: 明确任务 + 输出契约
        f"""任务：对文件 {f} 做语法检查（编译检查）。
素材：用 bash 运行 `python -m py_compile {f}`。
约束：不要修复代码，只报告结果。
输出格式：编译通过则只回复 `OK`；有错误则列出前 3 条错误信息（文件名:行号: 错误）。"""
        for f in files
    ]

    def _cb(event: str, info: dict) -> None:
        if not on_progress:
            return
        if event in ("worker_done", "worker_fail") and "label" not in info:
            idx = info.get("index")
            if idx is not None and 0 <= idx < len(files):
                # Show only basename to keep status lines short
                info["label"] = os.path.basename(files[idx])
        on_progress(event, info)

    results = fanout(prompts, n_workers=n_workers, cwd=cwd, model=model, timeout=60,
                     use_cache=use_cache, cache_ttl=1800, on_progress=_cb,
                     intent="write_code")

    def _result_error(r):
        if isinstance(r, dict):
            return r.get("error") or ("error" in r.get("text", "").lower() and "ok" not in r.get("text", "").lower())
        return r.error or ("error" in r.text.lower() and "ok" not in r.text.lower())
    def _result_text(r):
        if isinstance(r, dict):
            return r.get("text", "")
        return r.text
    errors = [(f, r) for f, r in zip(files, results) if _result_error(r)]
    ok_count = len(files) - len(errors)

    response = f"# Bulk Lint ({len(files)} files)\n\n"
    response += f"✓ Passed: {ok_count}\n"
    response += f"✗ Errors: {len(errors)}\n\n"
    if errors:
        response += "## Files with errors\n\n"
        for f, r in errors[:5]:
            response += f"### `{f}`\n{r.text[:500]}\n\n"
    return response


def pipeline_git_op(message: str, cwd: Optional[str] = None,
                     on_progress: Optional[Callable[[str, dict], None]] = None) -> str:
    """Git operations: status, log, branch, etc."""
    cwd = _resolve_cwd(cwd)
    if on_progress:
        try: on_progress("start", {"phase": "git_op"})
        except Exception: pass
    if "commit" in message.lower():
        # Build commit
        status = subprocess.run("git status --short", shell=True, capture_output=True, text=True, cwd=cwd, timeout=10)
        if not status.stdout.strip():
            return "Nothing to commit"
        diff = subprocess.run("git diff --stat", shell=True, capture_output=True, text=True, cwd=cwd, timeout=10)
        # Use Pi to write commit message
        commit_msg = run_pi_rpc(
            # 任务置末尾 + 明确约束 (MiniMax best practice)
            f"""背景：以下为本次代码变更的统计信息。\n{diff.stdout[:500]}\n\n任务：写一条 1 行的 git commit message（中文）。\n约束：只返回 commit message 正文，不要 Markdown、不要引号、不要多余文字。""",
            cwd=cwd, timeout=30, intent="git_op"
        ).text
        # Stage and commit
        subprocess.run("git add -A", shell=True, cwd=cwd)
        subprocess.run(["git", "commit", "-m", commit_msg], cwd=cwd, check=False)
        return f"Committed: {commit_msg}"
    elif "branch" in message.lower():
        out = subprocess.run("git branch -vv", shell=True, capture_output=True, text=True, cwd=cwd, timeout=10)
        return f"Branches:\n```\n{out.stdout}\n```"
    else:
        out = subprocess.run("git status", shell=True, capture_output=True, text=True, cwd=cwd, timeout=10)
        return f"Status:\n```\n{out.stdout}\n```"


def pipeline_test_run(cwd: Optional[str] = None, model: str = "MiniMax-M3",
                       on_progress: Optional[Callable[[str, dict], None]] = None) -> str:
    if on_progress:
        try: on_progress("start", {"phase": "test_run"})
        except Exception: pass
    """Detect a test framework, run it directly, and return bounded output."""
    cwd = _resolve_cwd(cwd)
    has_pytest = any(os.path.exists(os.path.join(cwd, name)) for name in (
        "pytest.ini", "pyproject.toml", "setup.py", "tox.ini",
    )) or os.path.isdir(os.path.join(cwd, "tests"))
    has_npm = os.path.isfile(os.path.join(cwd, "package.json"))
    has_cargo = os.path.isfile(os.path.join(cwd, "Cargo.toml"))

    if has_pytest:
        pytest_bin = shutil.which("pytest")
        if not pytest_bin:
            return "Pytest project detected, but pytest is not installed in the bot environment"
        cmd = [pytest_bin, "-q", "--tb=short"]
    elif has_npm:
        cmd = ["npm", "test", "--", "--runInBand"]
    elif has_cargo:
        cmd = ["cargo", "test"]
    else:
        return "No test framework detected (pytest, npm, cargo)"

    log.info("Running tests: %s", " ".join(cmd))
    try:
        completed = subprocess.run(
            cmd, cwd=cwd, capture_output=True, text=True, timeout=180,
        )
    except subprocess.TimeoutExpired as exc:
        partial = (exc.stdout or "") + (exc.stderr or "")
        return f"Tests timed out after 180s\n\n{partial[-3500:]}"

    output = (completed.stdout + completed.stderr).strip()
    if len(output) > 3500:
        output = output[-3500:]
    status = "passed" if completed.returncode == 0 else f"failed (exit {completed.returncode})"
    return f"Tests {status}\n\n{output or '(no output)'}"


def pipeline_web_fetch(url: str, cwd: Optional[str] = None,
                        on_progress: Optional[Callable[[str, dict], None]] = None) -> str:
    if on_progress:
        try: on_progress("start", {"phase": "web_fetch", "url": url})
        except Exception: pass
    """Fetch URL and summarize."""
    cwd = _resolve_cwd(cwd)
    # MiniMax best practice: 素材在前 + 任务置末尾 + 输出契约
    return run_pi_rpc(
        f"""素材：请先用 bash 执行 `curl -sL --max-time 30 '{url}' | head -200` 读取页面内容。
任务：总结该页面的核心内容。\n输出格式：三段式——1) 页面主题（1 句） 2) 关键要点（最多 5 条） 3) 对我方（自动化 Agent 系统）的可操作建议（最多 3 条）。\n约束：仅基于抓取到的真实内容，不要编造；如果页面抓取失败，说明失败原因。""",
        cwd=cwd, timeout=60, intent="web_fetch"
    ).text