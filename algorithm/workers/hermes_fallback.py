#!/usr/bin/env python3
"""Standalone Pi fallback for the algorithm-driven Telegram bot.

The Telegram ingress is owned exclusively by the algorithm bot. Ambiguous
messages and failed specialized pipelines fall back to a fresh Pi RPC worker;
this module never starts or calls the Hermes gateway/agent.
"""
import logging
import sys

# ── 跨平台路径引导 ──
try:
    from platform_paths import DEFAULT_CWD as _PP_DEFAULT_CWD
except ImportError:
    _PP_DEFAULT_CWD = "/root"

log = logging.getLogger("pi-fallback")


def fallback_to_pi(message: str, context: dict, timeout: int = None,
                   on_progress=None) -> dict:
    """Handle an ambiguous or failed route with a fresh Pi RPC worker.

    on_progress(event, info) — forwarded to the Pi RPC worker so the caller
    can stream progress (heartbeats / text deltas) to its UI.

    The default timeout is 900s (15 min), overridable via the
    PI_FALLBACK_TIMEOUT_SEC env var. Long-running architecture tasks
    (router swaps, full migrations, multi-file rewrites) commonly exceed
    the previous 300s ceiling and used to die with a bare
    "Pi worker failed: timeout" message.
    """
    if timeout is None:
        import os as _os
        try:
            timeout = int(_os.environ.get("PI_FALLBACK_TIMEOUT_SEC", "900"))
            if timeout <= 0:
                timeout = 900
        except ValueError:
            timeout = 900
    from pi_pool import run_pi_rpc

    prompt_parts = []
    # === Fix #1: 拼 chat_history 到 prompt head — 让 Pi 看到上下文而不是空记忆
    recent = context.get("recent_turns") or []
    if recent:
        prompt_parts.append("<recent_turns>")
        for turn in recent[-6:]:  # 最多 6 轮
            role = turn.get("role", "user")
            text = (turn.get("text") or "").strip()
            if not text:
                continue
            tag = "USER" if role == "user" else "ASSISTANT"
            prompt_parts.append(f"[{tag}] {text[:1000]}")
        prompt_parts.append("</recent_turns>")
        prompt_parts.append("")  # 空行分隔
    prompt_parts.append(message)
    if context.get("user_id"):
        prompt_parts.append(f"\n[User: {context['user_id']}]")
    if context.get("channel"):
        prompt_parts.append(f"[Channel: {context['channel']}]")
    if context.get("cwd"):
        prompt_parts.append(f"[CWD: {context['cwd']}]")
    prompt = "\n".join(prompt_parts)

    log.info("Falling back to Pi for: %s", message[:80])
    # ---- P1 audit: record that fallback_to_pi was ACTIVATED (not bypassed) ----
    # When classify() decides to send a message through this function, the
    # decision trace was already written by algorithm_router.classify(). To
    # keep the audit trail symmetric ("every message → either skip_trace or
    # fallback_to_pi row"), we add a second JSONL line here. Best-effort,
    # never block the actual fallback on a trace write.
    try:
        from trace_writer import get_trace_writer as _tw
        _pi_provider = context.get("provider") or "minimax-cn"
        _tw().record_skip_trace(
            reason=(
                f"fallback_to_pi ACTIVATED -> provider={_pi_provider} "
                f"timeout={timeout}s"
            ),
            message=message,
            context=context,
            bypass_target="fallback_to_pi",
        )
    except Exception:
        pass
    try:
        result = run_pi_rpc(
            prompt,
            cwd=context.get("cwd") or str(_PP_DEFAULT_CWD),
            timeout=timeout,
            on_progress=on_progress,
            model=context.get("model") or "MiniMax-M3",
            provider=context.get("provider") or "minimax-cn",
            user_id=str(context.get("user_id") or "").strip() or None,
        )
        # === Provider health bookkeeping (P1-6 加固 2026-08-02 18:13) ===
        # Attribution fix (2026-08-02 22:58): run_pi_rpc may have fallen back
        # to sensenova/deepseek — attribute the outcome to the provider that
        # ACTUALLY served it, not the originally-requested one. Otherwise a
        # minimax-cn 402 followed by a sensenova success would wrongly record
        # a success for the broken minimax-cn provider.
        try:
            import provider_health as _ph
            provider_used = (getattr(result, "provider", None)
                             or context.get("provider") or "minimax-cn")
            if result.error:
                triggered = _ph.record_failure(provider_used, result.error)
                if triggered:
                    log.warning("provider_health: %s entered cool-down", provider_used)
            else:
                _ph.record_success(provider_used)
        except Exception:
            pass
        if result.error:
            return {
                "status": "error",
                "error": f"Pi worker failed: {result.error}",
                "via": "pi_fallback",
            }
        if not result.text.strip():
            return {
                "status": "error",
                "error": "Pi worker returned an empty response",
                "via": "pi_fallback",
            }
        return {
            "status": "ok",
            "result": result.text,
            "via": "pi_fallback",
        }
    except Exception as exc:
        log.exception("Pi fallback failed")
        return {
            "status": "error",
            "error": str(exc),
            "via": "pi_fallback",
        }


def fallback_to_hermes(message: str, context: dict, timeout: int = None,
                       on_progress=None) -> dict:
    """Compatibility alias retained for callers; B mode routes it to Pi."""
    log.warning("Legacy fallback_to_hermes call redirected to Pi (standalone B mode)")
    return fallback_to_pi(message, context, timeout=timeout, on_progress=on_progress)


def smart_route(
    message: str,
    context: dict,
    confidence_threshold: float = 0.7,
    force_hermes: bool = False,
    on_progress=None,
) -> dict:
    """Route deterministically, using Pi for fallback and pipeline recovery.

    on_progress(event, info) — forwarded to fallback paths so callers can
    stream progress (heartbeats / text deltas) to their UI.
    """
    sys.path.insert(0, "/root")
    # NOTE: /root/.hermes/skills/algorithm-router was previously inserted
    # here, but that copy is the stale Aug-1 version (no ML Layer 2 / feedback
    # loop). telegram_adapter is the main entrypoint and already caches the
    # /root/algorithm_router.py (Aug-2+ version) in sys.modules on its first
    # import; subsequent `import algorithm_router` calls hit that cache, so
    # the skills-path insert was a no-op (and a footgun: had import order
    # changed, the stale copy would have shadowed the live one).
    import algorithm_router

    if force_hermes:
        log.warning("force_hermes ignored in standalone B mode; routing to Pi")
        return fallback_to_pi(message, context, on_progress=on_progress)

    decision = algorithm_router.classify(message, context)
    log.info(
        "Smart route: %s → %s (conf=%.2f)",
        message[:50],
        decision.intent.value,
        decision.confidence,
    )

    if decision.confidence < confidence_threshold:
        result = fallback_to_pi(message, context, on_progress=on_progress)
        result["intent"] = decision.intent.value
        result["confidence"] = decision.confidence
        try:
            import metrics
            metrics.track_fallback(reason="low_confidence", latency_sec=0)
        except Exception:
            pass
        return result

    import telegram_adapter

    pipeline_fn = telegram_adapter.PIPELINE_DISPATCH.get(decision.pipeline)
    if not pipeline_fn:
        result = fallback_to_pi(message, context, on_progress=on_progress)
        result["intent"] = decision.intent.value
        result["confidence"] = decision.confidence
        result["pipeline"] = decision.pipeline
        result["pipeline_error"] = "pipeline not registered"
        return result

    try:
        # Pipeline dispatcher accepts (msg, ctx, on_progress); smart_route
        # never had one before. Try the new signature first.
        try:
            result_text = pipeline_fn(message, context, on_progress)
        except TypeError:
            result_text = pipeline_fn(message, context)
        if not isinstance(result_text, str) or not result_text.strip():
            raise RuntimeError(f"Pipeline {decision.pipeline} returned an empty response")
        return {
            "status": "ok",
            "intent": decision.intent.value,
            "pipeline": decision.pipeline,
            "confidence": decision.confidence,
            "result": result_text,
            "via": "algorithm",
        }
    except Exception as exc:
        log.exception("Pipeline %s failed; falling back to Pi", decision.pipeline)
        result = fallback_to_pi(message, context, on_progress=on_progress)
        result["intent"] = decision.intent.value
        result["confidence"] = decision.confidence
        result["pipeline"] = decision.pipeline
        result["pipeline_error"] = str(exc)
        return result


if __name__ == "__main__":
    import json

    if len(sys.argv) < 2:
        print("Usage: hermes_fallback.py <message>")
        raise SystemExit(1)
    ctx = {"user_id": "test", "channel": "cli", "cwd": "/root"}
    print(json.dumps(smart_route(" ".join(sys.argv[1:]), ctx), ensure_ascii=False, indent=2))
