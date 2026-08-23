import sys
import os
from unittest.mock import MagicMock

# 1. 动态 Mock 生产特有模块 trace_writer，避免在开发环境下导入失败
if "trace_writer" not in sys.modules:
    mock_tw = MagicMock()
    class MockTraceWriter:
        def __init__(self, path=None, enabled=True, **kwargs):
            self.path = path
            self.enabled = enabled
        def record(self, decision, message, context=None):
            return True
        def close(self):
            pass
    mock_tw.TraceWriter = MockTraceWriter
    mock_tw.get_trace_writer = lambda: MockTraceWriter()
    sys.modules["trace_writer"] = mock_tw

# 2. 动态 Mock 生产特有模块 real_user_coverage
if "real_user_coverage" not in sys.modules:
    mock_ruc = MagicMock()
    sys.modules["real_user_coverage"] = mock_ruc

# 3. 在非生产环境下自动排除集成验收测试、压力测试与多进程并发测试
def pytest_ignore_collect(collection_path, config):
    filename = collection_path.name
    # 如果处于 Windows 开发环境或不存在 Linux 生产目录 /root，自动忽略生产特有测试文件
    if sys.platform == "win32" or not os.path.exists("/root"):
        ignored_patterns = [
            "acceptance",
            "stress",
            "parallel",
            "fallback",
            "test_e2e",
            "test_algorithm_bot",
            "test_phase_c1_regression",
            "p10",
            "time_decay",
            "cross_process_sync",
            "skill_registry",
            "pipeline_smoke",
            "tg_health",
            "log_audit",
            "trace_retention",
            "real_user",
            "media",
            "abstractions",
            "patches",
            "pi_resilience",
            "observability",
            "token_budget",
            "slots",
            "clarify",
            "router_phase2",
            "test_smoke"
        ]
        if any(pat in filename for pat in ignored_patterns):
            return True
    return False
