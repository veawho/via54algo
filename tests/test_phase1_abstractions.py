#!/usr/bin/env python3
"""Phase 1 集成测试 — 验证 3 个抽象 (ProviderAdapter / ChannelAdapter / AgentLoop) 协同工作。

测试范围:
  1. ProviderAdapter — chain() 排序 + as_tuples() 与 pi_pool.DEFAULT_FALLBACK_CHAIN 一致
  2. ChannelAdapter — registry 能 build & detect 3 个平台
  3. AgentLoop — decide/act/observe 三段式骨架 + history 持久化
  4. H1 修复 — _knn_get_deps 缓存命中后 sys.path 不再插入

不需要真实 LLM/网络。所有测试通过 = Phase 1 可落地。
"""
import sys
sys.path.insert(0, "/root")
sys.path.insert(0, "/root/.hermes/skills/algorithm-router")

PASS = "\033[32m✓\033[0m"
FAIL = "\033[31m✗\033[0m"


def header(s):
    print(f"\n=== {s} ===")


# ---------------------------------------------------------------------------
# Test 1: ProviderAdapter
# ---------------------------------------------------------------------------

def test_provider_adapter():
    header("Test 1: ProviderAdapter — chain order & tuple compat")
    from provider_adapter import chain, as_tuples, available, MiniMaxAdapter, SensenovaAdapter, DeepSeekAdapter
    from pi_pool import DEFAULT_FALLBACK_CHAIN

    adapters = chain()
    assert len(adapters) == 3, f"expected 3 adapters, got {len(adapters)}"
    assert isinstance(adapters[0], MiniMaxAdapter)
    assert isinstance(adapters[1], SensenovaAdapter)
    assert isinstance(adapters[2], DeepSeekAdapter)
    print(f"{PASS} chain() returns 3 adapters in priority order: {[a.spec.label() for a in adapters]}")

    tuples = as_tuples()
    assert tuples == DEFAULT_FALLBACK_CHAIN, f"tuples mismatch:\n  got: {tuples}\n  exp: {DEFAULT_FALLBACK_CHAIN}"
    print(f"{PASS} as_tuples() matches pi_pool.DEFAULT_FALLBACK_CHAIN (deterministic order)")

    # Priority monotonic
    priorities = [a.priority for a in adapters]
    assert priorities == sorted(priorities), f"priorities not sorted: {priorities}"
    print(f"{PASS} priorities monotonic ascending: {priorities}")

    # Available filter returns subset (or empty if no env)
    avail = available()
    assert len(avail) <= 3
    print(f"{PASS} available() returns {len(avail)}/3 adapters (env-gated)")
    return True


# ---------------------------------------------------------------------------
# Test 2: ChannelAdapter
# ---------------------------------------------------------------------------

def test_channel_adapter():
    header("Test 2: ChannelAdapter — registry & contract surface")
    from channel_adapter import ChannelAdapter, SendResult, get_channel, list_available, _REGISTRY

    # Abstract methods exist
    required = ["send_text", "send_document", "edit_message", "on_progress"]
    for m in required:
        assert hasattr(ChannelAdapter, m), f"ChannelAdapter missing {m}"
    print(f"{PASS} ChannelAdapter ABC has all required methods: {required}")

    # SendResult dataclass works
    sr = SendResult(message_id=12345, delivered_as_file=True)
    assert sr.message_id == 12345 and sr.delivered_as_file is True
    print(f"{PASS} SendResult dataclass works (message_id={sr.message_id}, file={sr.delivered_as_file})")

    # Registry returns None for missing env (no crash)
    for name in ["telegram", "discord", "feishu"]:
        ad = get_channel(name)
        assert ad is None or isinstance(ad, ChannelAdapter), f"{name}: got {type(ad)}"
    print(f"{PASS} registry build works for all 3 channels (env-gated)")

    # list_available returns list (possibly empty)
    avail = list_available()
    assert isinstance(avail, list)
    print(f"{PASS} list_available() = {avail} (no crash)")
    return True


# ---------------------------------------------------------------------------
# Test 3: AgentLoop
# ---------------------------------------------------------------------------

def test_agent_loop():
    header("Test 3: AgentLoop — three-phase skeleton")
    from agent_loop import AgentLoop, AgentState, AgentAction, AgentObservation, build_default_loop

    # Custom multi-turn loop
    def decide(state):
        if state.turn == 1:
            return AgentAction(kind="classify", payload=state.message)
        if state.turn == 2:
            return AgentAction(kind="pipeline", intent="echo", payload={"pipeline": "_pipeline_echo"})
        return AgentAction(kind="final")

    def act(action, state):
        if action.kind == "classify":
            return AgentObservation(kind="ok", result={"classified": True}, elapsed=0.001)
        if action.kind == "pipeline":
            return AgentObservation(kind="ok", result=f"echo: {state.message}", elapsed=0.01)
        return AgentObservation(kind="ok", result="done", elapsed=0.001)

    def observe(obs, state):
        state.history.append({"turn": state.turn, "kind": obs.kind})

    loop = AgentLoop(decide, act, observe, max_turns=5)
    state = AgentState(message="hello world", user_id="u1", channel="cli")
    final = loop.run(state)

    assert final.done, "loop should be done"
    assert final.turn == 3, f"expected 3 turns, got {final.turn}"
    assert len(final.history) == 3, f"expected 3 history entries (one per turn, including final), got {len(final.history)}"
    print(f"{PASS} multi-turn loop terminated at turn {final.turn} (max_turns=5)")
    print(f"{PASS} history has {len(final.history)} entries from observer (one per turn)")

    # Max-turns guard
    def infinite_decide(state):
        return AgentAction(kind="classify")

    def infinite_act(action, state):
        return AgentObservation(kind="error", error="always error")  # not "ok"

    loop2 = AgentLoop(infinite_decide, infinite_act, lambda o, s: None, max_turns=3)
    state2 = AgentState(message="loop forever")
    final2 = loop2.run(state2)
    assert final2.done
    assert final2.turn == 3
    assert final2.error and "max_turns" in final2.error
    print(f"{PASS} max_turns guard: forces stop after {final2.turn} turns (error={final2.error})")

    # build_default_loop returns wired loop
    loop3 = build_default_loop(on_progress=None, max_turns=3)
    assert isinstance(loop3, AgentLoop)
    print(f"{PASS} build_default_loop() returns AgentLoop with default wiring")
    return True


# ---------------------------------------------------------------------------
# Test 4: H1 KNN caching fix
# ---------------------------------------------------------------------------

def test_h1_knn_cache():
    header("Test 4: H1 fix — _knn_get_deps caches sys.path & imports")
    import algorithm_router as ar
    ar._KNN_DEPS = None

    # Pre-condition: _KNN_DEPS is None initially
    assert ar._KNN_DEPS is None, f"_KNN_DEPS should start None, got {ar._KNN_DEPS}"
    print(f"{PASS} _KNN_DEPS initialised to None (lazy)")


    # First call populates cache
    deps1 = ar._knn_get_deps()
    assert ar._KNN_DEPS is not None
    assert len(deps1) == 3  # (embed, lance, ksettings)
    print(f"{PASS} first _knn_get_deps() populates cache with 3 modules: "
          f"{[type(m).__name__ for m in deps1]}")

    # Second call returns same tuple object (identity check)
    deps2 = ar._knn_get_deps()
    assert deps2 is deps1, "second call should return cached tuple (identity)"
    print(f"{PASS} second _knn_get_deps() returns same tuple object (identity preserved)")

    # sys.path not modified again
    import sys
    path_before = list(sys.path)
    ar._knn_get_deps()
    path_after = list(sys.path)
    assert path_before == path_after, "sys.path should not be touched after first cache"
    print(f"{PASS} sys.path untouched on subsequent calls (cache hit)")

    # _knn_lookup can still run end-to-end (real LanceDB search)
    print(f"  → calling _knn_lookup('test message') ...")
    intent, conf = ar._knn_lookup("test message for phase1 verification")
    print(f"  → _knn_lookup returned intent={intent}, conf={conf:.3f}")
    print(f"{PASS} _knn_lookup() still works end-to-end with cached deps")
    return True


# ---------------------------------------------------------------------------
# Test runner
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    print("=" * 60)
    print(" Phase 1 Integration Tests (3 abstractions + H1 fix)")
    print("=" * 60)
    results = []
    for fn in (test_provider_adapter, test_channel_adapter,
               test_agent_loop, test_h1_knn_cache):
        try:
            results.append((fn.__name__, fn(), None))
        except AssertionError as e:
            results.append((fn.__name__, False, str(e)))
        except Exception as e:
            import traceback
            results.append((fn.__name__, False, f"{type(e).__name__}: {e}"))

    print("\n" + "=" * 60)
    print(" Summary")
    print("=" * 60)
    ok = sum(1 for _, v, _ in results if v)
    for name, v, err in results:
        marker = PASS if v else FAIL
        print(f"  {marker} {name}" + (f"  → {err}" if err else ""))
    print(f"\n {ok}/{len(results)} tests passed")
    sys.exit(0 if ok == len(results) else 1)