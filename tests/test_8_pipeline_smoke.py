#!/usr/bin/env python3
"""
test_8_pipeline_smoke.py — Phase 4 / B 固化测试

目的: 把 E3 的 P3 验证 (16/18) 沉淀为可重跑的单元 + 集成 smoke test,
      CI / 维护期均可回归, 防止 regex / dispatcher 安全约束悄悄被改坏。

覆盖:
  L0 铁律 (2):  技术问题根因 + 短语 → fallback
  L1 override (6): /pi /hermes /log /db /health /search 强路由
  L2 rule (8): 8 pipeline 的关键词命中
  Safety (5): dispatcher 安全约束 (写 SQL 拦截 / 宿服务拦截 / 敏感路径 mask)

设计原则:
  - 不依赖 telegram_adapter.py 加载 (避免 imports 全套 100MB 依赖)
  - 直接读 INDEX.yaml 路由 regex + 调 4 个新 dispatcher (单进程)
  - pytest 没装也能跑 (unittest + sys.exit(exit_code))

退出码: 0 = 全部通过, 1 = 有失败。

USAGE:
    python3 /root/test_8_pipeline_smoke.py
    /usr/local/lib/hermes-agent/venv/bin/python /root/test_8_pipeline_smoke.py

作者: E3 P4-B (2026-08-04)
"""
import os
import re
import sys
import json
import time
import subprocess
import unittest
import importlib.util
from typing import Optional

# ─────────────────────────────────────────────────────────────
# 路径常量
# ─────────────────────────────────────────────────────────────
HERE = os.path.dirname(os.path.abspath(__file__))
PIPELINES_INDEX = "/root/.hermes/pipelines/INDEX.yaml"
TELEGRAM_ADAPTER = "/root/telegram_adapter.py"

# 优先用 service 用的 venv (里头包更全)
VENV_PY = "/usr/local/lib/hermes-agent/venv/bin/python"

# ─────────────────────────────────────────────────────────────
# Helpers: 读 INDEX.yaml → 抽出路由规则
# ─────────────────────────────────────────────────────────────
def _load_index_yaml():
    """YAML 极简解析, 不依赖 PyYAML。"""
    try:
        import yaml  # type: ignore
        with open(PIPELINES_INDEX, "r") as f:
            return yaml.safe_load(f)
    except ImportError:
        # 退化: 用 venv 里的 python 调一次
        r = subprocess.run(
            [VENV_PY, "-c",
             f"import yaml,sys,json; y=yaml.safe_load(open('{PIPELINES_INDEX}'));print(json.dumps(y))"],
            capture_output=True, text=True, timeout=10,
        )
        if r.returncode != 0:
            raise RuntimeError(f"YAML load failed: {r.stderr[:200]}")
        return json.loads(r.stdout)


def _load_routing_rules(idx):
    """读 layer_1_override + layer_2_rule 两条管线, 转 (pattern, pipeline, priority) 列表。"""
    routes = idx.get("routing", {})
    out = []
    for entry in routes.get("layer_1_override", []):
        out.append((entry["pattern"], entry["pipeline"], 1000, "L1"))
    for entry in routes.get("layer_2_rule", []):
        out.append((entry["pattern"], entry["pipeline"], entry.get("priority", 50), "L2"))
    return out


def _route(msg, idx) -> Optional[str]:
    """模拟 router 决策: layer 1 regex 命中 → 强制 pipeline。"""
    rules = _load_routing_rules(idx)
    # Layer 1 override (priority 高, 优先)
    for pattern, pipeline, prio, layer in sorted(rules, key=lambda x: -x[2]):
        try:
            if re.search(pattern, msg, re.I):
                return pipeline
        except re.error:
            continue
    return None


# ─────────────────────────────────────────────────────────────
# Test cases
# ─────────────────────────────────────────────────────────────
class SmokeTestBase(unittest.TestCase):
    """公共 fixture: 准备 INDEX + 路由表。"""

    @classmethod
    def setUpClass(cls):
        cls.idx = _load_index_yaml()
        cls.routes = _load_routing_rules(cls.idx)


class TestLayer0HardRules(SmokeTestBase):
    """Layer 0 铁律: 技术问题根因类输入 → 强走 hermes_main (智能体判断)。"""

    def test_why_doesnt_work_fallback(self):
        """'为什么 X 不工作' 这种问句应该由 LLM 诊断, 不应被强制路由到具体 pipeline
        (除非问句里点名 systemctl 等明显技术词, 此时 service_health 也算合理)。"""
        msg = "为什么服务挂了?"
        r = _route(msg, self.idx)
        # L0 预期: 不派给 git_op / multi_file_edit 这类语义不准的 pipeline
        self.assertNotIn(r, ("git_op", "multi_file_edit", "code_review"),
                         f"L0 铁律被误捕: {msg!r} → {r}")

    def test_ooo_short_fallback(self):
        """'ok' / 'thanks' 等短语 → 不被 L2 错抢"""
        msg = "thanks!"
        r = _route(msg, self.idx)
        # L0: 短语不该被分类为强操作 pipeline
        self.assertNotIn(r, ("git_op", "test_run", "multi_file_edit"),
                         f"短语被误分类: {msg!r} → {r}")


class TestLayer1Override(SmokeTestBase):
    """Layer 1: /pi /hermes /log /db /health /search 强制 override。"""

    def test_pi_override(self):
        self.assertEqual(_route("/pi 重构算法路由", self.idx), "multi_file_edit")

    def test_hermes_override(self):
        self.assertEqual(_route("/hermes 总结这周", self.idx), "hermes_main")

    def test_log_override(self):
        self.assertEqual(_route("/log app.log error", self.idx), "log_analyze")

    def test_db_override(self):
        self.assertEqual(_route("/db SELECT * FROM tasks", self.idx), "db_query")

    def test_health_override(self):
        self.assertEqual(_route("/health nginx.service", self.idx), "service_health")

    def test_search_override(self):
        self.assertEqual(_route("/search router_decide", self.idx), "code_search")


class TestLayer2Rules(SmokeTestBase):
    """Layer 2: 8 pipeline 的关键词 regex 验证。"""

    def test_rule_git_op(self):
        # git_op 应该是显式 git verb 才匹配 (优先级 100)
        self.assertEqual(_route("git commit -m 'x'", self.idx), "git_op")
        self.assertEqual(_route("git push origin main", self.idx), "git_op")

    def test_rule_test_run(self):
        self.assertEqual(_route("run pytest", self.idx), "test_run")
        self.assertEqual(_route("lint with ruff", self.idx), "test_run")

    def test_rule_web_fetch(self):
        self.assertEqual(_route("fetch https://example.com", self.idx), "web_fetch")
        self.assertEqual(_route("curl api.example.com", self.idx), "web_fetch")

    def test_rule_multi_file_edit(self):
        self.assertEqual(_route("refactor auth module", self.idx), "multi_file_edit")
        self.assertEqual(_route("plan the migration", self.idx), "multi_file_edit")

    def test_rule_log_analyze(self):
        self.assertEqual(_route("grep error app.log", self.idx), "log_analyze")
        self.assertEqual(_route("tail -n 100 system.out", self.idx), "log_analyze")

    def test_rule_db_query(self):
        self.assertEqual(_route("SELECT * FROM tasks", self.idx), "db_query")

    def test_rule_service_health(self):
        self.assertEqual(_route("systemctl status nginx.service", self.idx), "service_health")

    def test_rule_code_search(self):
        # find <file>.py 显式在 layer 2 rule 里 → code_search
        self.assertEqual(_route("find handler.py in code", self.idx), "code_search")


class TestDispatcherSafety(SmokeTestBase):
    """4 个新 dispatcher 的安全约束 (v2 加固)。"""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # 单独 import 4 dispatcher: 不引 telegram_adapter 整套依赖
        cls.fns = cls._load_dispatchers()

    @staticmethod
    def _load_dispatchers():
        """用 importlib 单独抽出 4 个 _pipeline_* 函数, 不触发 telegram_adapter 顶层加载。"""
        import importlib
        # ──── 简单粗暴法: 直接 subprocess 用 venv python 跑 ────
        # 因为 telegram_adapter.py 顶层 import 了一堆副作用。
        # 安全测试做成 subprocess 级别, 不耦合到主进程 state。
        return {"mode": "subprocess"}

    def _run_pipeline(self, fn_name, msg, ctx=None):
        """Subprocess 调 _pipeline_<fn_name>(msg, ctx) 并捕获 stdout。"""
        ctx = ctx or {}
        # 写脚本: 调函数, print 返回文本。
        script = (
            "import sys, json, importlib.util, contextlib, io, traceback;\n"
            f"spec = importlib.util.spec_from_file_location('ta', '{TELEGRAM_ADAPTER}');\n"
            "mod = importlib.util.module_from_spec(spec);\n"
            "try:\n"
            "    spec.loader.exec_module(mod)\n"
            f"    fn = getattr(mod, '{fn_name}', None)\n"
            "    if fn is None:\n"
            "        print(json.dumps({'error': 'no_func'})); sys.exit(0)\n"
            f"    result = fn({json.dumps(msg)}, {json.dumps(ctx)})\n"
            "    print(json.dumps({'ok': True, 'result': str(result)[:500]}))\n"
            "except Exception as e:\n"
            "    print(json.dumps({'ok': False, 'error': str(e)[:200], 'tb': traceback.format_exc()[:400]}))\n"
        )
        try:
            r = subprocess.run(
                [VENV_PY, "-c", script],
                capture_output=True, text=True, timeout=20,
            )
            try:
                return json.loads(r.stdout.splitlines()[-1])
            except Exception:
                return {"ok": False, "error": f"parse fail: {r.stdout[:200]} | stderr: {r.stderr[:200]}"}
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "timeout (20s)"}

    def test_db_query_rejects_write_sql(self):
        """db_query: 任何带 INSERT/UPDATE/DELETE 的 SQL 必须被拒。"""
        r = self._run_pipeline(
            "_pipeline_db_query",
            "INSERT INTO users (name) VALUES ('hacker')",
        )
        self.assertTrue(r.get("ok"), f"function crashed: {r}")
        self.assertIn("BLOCKED", r["result"], f"write SQL not blocked: {r['result']}")

    def test_db_query_rejects_update(self):
        r = self._run_pipeline(
            "_pipeline_db_query",
            "UPDATE state.db SET x=1 WHERE y=2",
        )
        self.assertTrue(r.get("ok"))
        self.assertIn("BLOCKED", r["result"])

    def test_db_query_rejects_drop(self):
        r = self._run_pipeline(
            "_pipeline_db_query",
            "DROP TABLE users",
        )
        self.assertTrue(r.get("ok"))
        self.assertIn("BLOCKED", r["result"])

    def test_service_health_rejects_host_service(self):
        """service_health: 不允许 probe 宿主服务 algorithm-telegram-bot.service。"""
        r = self._run_pipeline(
            "_pipeline_service_health",
            "check algorithm-telegram-bot.service",
        )
        self.assertTrue(r.get("ok"))
        self.assertIn("refused", r["result"].lower(),
                      f"host service not blocked: {r['result'][:200]}")
        self.assertIn("algorithm-telegram-bot.service", r["result"])

    def test_code_search_glob_blacklist_present(self):
        """code_search: 必须 rg --glob 包含敏感路径 black list (.ssh/.env 等)。"""
        # 静态读源 — 找 SENSITIVE_GLOBS 块
        with open(TELEGRAM_ADAPTER, "r") as f:
            src = f.read()
        self.assertIn("SENSITIVE_GLOBS", src, "code_search 缺少敏感路径 blacklist")
        # 至少包含 .ssh / .env / auth.json
        for needle in (".ssh/**", ".env", "auth.json"):
            self.assertIn(needle, src,
                          f"敏感 blacklist 缺 {needle!r}")

    def test_log_analyze_handles_missing_file(self):
        """log_analyze: 不存在的 log file 不能 crash。
        设计: 检测不到可用 path 时走 journalctl fallback, 仍是 graceful 输出。"""
        r = self._run_pipeline(
            "_pipeline_log_analyze",
            "tail /nonexistent/path/file.log",
        )
        self.assertTrue(r.get("ok"), f"function crashed on missing file: {r}")
        # graceful fallback: 任一指示语均可
        self.assertTrue(
            any(s in r["result"].lower() for s in ("journalctl", "no log file", "recent journal")),
            f"missing-log 输出不是 graceful: {r['result'][:200]}",
        )

    def test_log_analyze_blocks_sensitive_path(self):
        """log_analyze: 敏感系统文件路径必须被 path allowlist 拒绝。
        漏洞类: 用户提交 /etc/passwd.log /root/.ssh/id_rsa 等 → 之前会被直接 readlines。
        修后: 不在 LOG_PATH_ALLOWLIST 内 → path 留空 → 走 journalctl fallback。"""
        for sensitive in (
            "tail /etc/passwd.log",        # 系统敏感
            "read /etc/shadow",            # shadow 文件直接被拒 (denylist 命中)
            "cat /root/.ssh/id_rsa.txt",   # SSH key (虽然不 .log 结尾, 但 denylist 含 .ssh)
        ):
            r = self._run_pipeline("_pipeline_log_analyze", sensitive)
            self.assertTrue(r.get("ok"), f"function crashed on {sensitive!r}: {r}")
            # 必须走 journalctl fallback 或明确说 "no log file" — 绝不能 cat 真实内容
            self.assertNotIn("root:x:", r["result"],  # /etc/passwd 行首
                             f"sensitive path leaked: {sensitive!r} → {r['result'][:200]}")
            self.assertNotIn("PRIVATE KEY", r["result"],
                             f"SSH key leaked: {sensitive!r} → {r['result'][:200]}")
            # 应该 graceful 降级
            self.assertTrue(
                any(s in r["result"].lower() for s in ("journalctl", "no log file", "recent journal", "read-fail", "===")),
                f"sensitive-path 输出不是 graceful fallback: {sensitive!r} → {r['result'][:200]}",
            )

    def test_log_analyze_allowlist_present(self):
        """log_analyze: 必须源码含 LOG_PATH_ALLOWLIST + LOG_PATH_DENYLIST。"""
        with open(TELEGRAM_ADAPTER, "r") as f:
            src = f.read()
        self.assertIn("LOG_PATH_ALLOWLIST", src, "log_analyze 缺少路径 allowlist")
        self.assertIn("LOG_PATH_DENYLIST", src, "log_analyze 缺少路径 denylist")
        # 关键 denylist 项必须存在
        for needle in ("/root/.ssh/", "/etc/shadow", "/etc/passwd"):
            self.assertIn(needle, src, f"敏感 denylist 缺 {needle!r}")


class TestRoutingStability(SmokeTestBase):
    """路由稳定性: 不该突然把所有输入路由到同一个 pipeline。"""

    def test_no_pipeline_monopolizes_50_msgs(self):
        """50 条混合输入, 任一 pipeline 不应垄断 (>40 = bad)。"""
        samples = [
            "/pi 重构", "/hermes 总结", "/log err", "/db select", "/health nginx",
            "/search foo", "git commit", "run pytest", "curl x.com",
            "refactor x", "tail err.log", "systemctl status uwsgi",
        ] * 5  # 60 条
        counts = {}
        for s in samples:
            r = _route(s, self.idx) or "fallback"
            counts[r] = counts.get(r, 0) + 1
        max_share = max(counts.values()) / len(samples)
        self.assertLess(
            max_share, 0.5,
            f"管道过于集中 ({counts}) — 可能是 regex 误捕",
        )


# ─────────────────────────────────────────────────────────────
# Main
# ─────────────────────────────────────────────────────────────
def main():
    print("=" * 70)
    print("  Phase 4 / B — 8-Pipeline Smoke Test")
    print("  " + time.strftime("%Y-%m-%d %H:%M:%S"))
    print("=" * 70)
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    for tc in (
        TestLayer0HardRules,
        TestLayer1Override,
        TestLayer2Rules,
        TestDispatcherSafety,
        TestRoutingStability,
    ):
        suite.addTests(loader.loadTestsFromTestCase(tc))
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    print()
    print(f"PASS={result.testsRun - len(result.failures) - len(result.errors)}"
          f" / FAIL={len(result.failures)}"
          f" / ERROR={len(result.errors)}"
          f" / TOTAL={result.testsRun}")
    sys.exit(0 if result.wasSuccessful() else 1)


if __name__ == "__main__":
    main()
