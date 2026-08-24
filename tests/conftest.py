import sys
import os
from unittest.mock import MagicMock

# 1. 尝试导入生产的 trace_writer，如果导入失败才进行 Mock
try:
    if "/root" not in sys.path:
        sys.path.insert(0, "/root")
    import trace_writer
except ImportError:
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

# 2. 尝试导入生产的 real_user_coverage，如果导入失败才进行 Mock
try:
    if "/root/scripts" not in sys.path:
        sys.path.insert(0, "/root/scripts")
    import real_user_coverage
except ImportError:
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

import pytest
from pathlib import Path

@pytest.fixture
def tmp(tmp_path):
    return tmp_path

