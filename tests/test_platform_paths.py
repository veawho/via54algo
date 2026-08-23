#!/usr/bin/env python3
"""test_platform_paths.py — 跨平台路径模块自检.

验证 platform_paths.py 在 Linux / macOS / Windows 三个平台上都能给出合理的默认值.
不需要真的在三个平台跑, 通过 mock sys.platform / os.geteuid 来模拟.
"""
from __future__ import annotations
import os
import sys
import platform
import importlib
from pathlib import Path
from unittest import mock


import pytest

def _reload_with_platform(platform_name: str, euid: int | None = None):
    """用 monkey-patch 重新加载 platform_paths 模块, 模拟不同 OS."""
    # 1. 卸掉旧模块
    for k in list(sys.modules.keys()):
        if k == "platform_paths" or k.startswith("platform_paths."):
            del sys.modules[k]

    # 2. 决定 geteuid 是否存在 (Windows 没有)
    patches = [
        mock.patch.object(platform, "system", return_value=platform_name),
        mock.patch.object(platform, "platform", return_value=platform_name.lower()),
    ]
    if platform_name == "Windows":
        # Windows 上 os.geteuid 不存在
        patches.append(mock.patch.object(os, "geteuid", side_effect=AttributeError, create=True))
    else:
        # 非 root 时 euid != 0
        if euid is not None:
            patches.append(mock.patch.object(os, "geteuid", return_value=euid, create=True))

    for p in patches:
        p.start()
    try:
        # 3. 重新加载
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "algorithm" / "utils"))
        import platform_paths as pp
        importlib.reload(pp)  # 再次重载, 让模块顶部代码用 patch 后的 system()
        return pp
    finally:
        for p in patches:
            try:
                p.stop()
            except Exception:
                pass


def assert_eq(actual, expected, label: str) -> bool:
    if actual == expected:
        print(f"  ✓ {label}: {actual}")
        return True
    print(f"  ✗ {label}: got {actual!r}, expected {expected!r}")
    return False


def test_linux_root() -> None:
    """Linux + root → /root/data, /root/logs, /root/.hermes"""
    print("\n[1] Linux + root user (host service scenario)")
    pp = _reload_with_platform("Linux", euid=0)
    assert_eq(pp.SYSTEM, "Linux", "SYSTEM")
    assert_eq(pp.IS_LINUX, True, "IS_LINUX")
    assert_eq(pp.IS_MACOS, False, "IS_MACOS")
    assert_eq(pp.IS_WINDOWS, False, "IS_WINDOWS")
    assert_eq(str(pp.DATA_DIR), "/root/data", "DATA_DIR")
    assert_eq(str(pp.LOGS_DIR), "/root/logs", "LOGS_DIR")
    assert_eq(str(pp.HERMES_HOME), "/root/.hermes", "HERMES_HOME")


def test_linux_user() -> None:
    """Linux + 非 root → ~/via54algo/data"""
    print("\n[2] Linux + regular user (non-root)")
    pp = _reload_with_platform("Linux", euid=1000)
    assert_eq(pp.SYSTEM, "Linux", "SYSTEM")
    expected_data = str(Path.home() / "via54algo" / "data")
    expected_logs = str(Path.home() / "via54algo" / "logs")
    assert_eq(str(pp.DATA_DIR), expected_data, "DATA_DIR")
    assert_eq(str(pp.LOGS_DIR), expected_logs, "LOGS_DIR")


def test_macos() -> None:
    """macOS → ~/Library/Application Support/via54algo/data"""
    print("\n[3] macOS")
    pp = _reload_with_platform("Darwin", euid=501)  # 501 = typical macOS user
    assert_eq(pp.SYSTEM, "Darwin", "SYSTEM")
    assert_eq(pp.IS_MACOS, True, "IS_MACOS")
    expected_data = str(Path.home() / "Library" / "Application Support" / "via54algo" / "data")
    expected_logs = str(Path.home() / "Library" / "Logs" / "via54algo")
    expected_hermes = str(Path.home() / "Library" / "Application Support" / "Hermes")
    assert_eq(str(pp.DATA_DIR), expected_data, "DATA_DIR")
    assert_eq(str(pp.LOGS_DIR), expected_logs, "LOGS_DIR")
    assert_eq(str(pp.HERMES_HOME), expected_hermes, "HERMES_HOME")


def test_windows() -> None:
    """Windows → %LOCALAPPDATA%\\via54algo\\data"""
    print("\n[4] Windows")
    # 设置 LOCALAPPDATA (mock Windows 上没有)
    saved = os.environ.get("LOCALAPPDATA")
    os.environ["LOCALAPPDATA"] = "C:\\Users\\test\\AppData\\Local"
    try:
        pp = _reload_with_platform("Windows")
        assert_eq(pp.SYSTEM, "Windows", "SYSTEM")
        assert_eq(pp.IS_WINDOWS, True, "IS_WINDOWS")
        # pathlib.Path normalizes \\ → / in __str__, but Path() comparison is separator-agnostic
        # So we compare via PureWindowsPath for cross-platform correctness.
        from pathlib import PureWindowsPath
        assert_eq(PureWindowsPath(pp.DATA_DIR), PureWindowsPath("C:/Users/test/AppData/Local/via54algo/data"), "DATA_DIR (WindowsPath)")
        assert_eq(PureWindowsPath(pp.LOGS_DIR), PureWindowsPath("C:/Users/test/AppData/Local/via54algo/logs"), "LOGS_DIR (WindowsPath)")
        assert_eq(PureWindowsPath(pp.HERMES_HOME), PureWindowsPath("C:/Users/test/AppData/Local/Hermes"), "HERMES_HOME (WindowsPath)")
    finally:
        if saved is None:
            os.environ.pop("LOCALAPPDATA", None)
        else:
            os.environ["LOCALAPPDATA"] = saved


def test_env_var_overrides() -> None:
    """环境变量优先级最高"""
    print("\n[5] Environment variable override (works on all platforms)")
    saved = {
        k: os.environ.get(k)
        for k in ("VIA54_DATA_DIR", "VIA54_LOGS_DIR", "VIA54_HERMES_HOME",
                  "VIA54_HF_CACHE_DIR", "VIA54_LEARN_DIR")
    }
    try:
        os.environ["VIA54_DATA_DIR"] = "/custom/data"
        os.environ["VIA54_LOGS_DIR"] = "/custom/logs"
        os.environ["VIA54_HERMES_HOME"] = "/custom/hermes"
        os.environ["VIA54_HF_CACHE_DIR"] = "/custom/hf"
        os.environ["VIA54_LEARN_DIR"] = "/custom/learn"

        # 在 Linux 上重载 — env vars 应该胜过平台默认
        pp = _reload_with_platform("Linux", euid=0)
        assert_eq(str(pp.DATA_DIR), "/custom/data", "DATA_DIR (override)")
        assert_eq(str(pp.LOGS_DIR), "/custom/logs", "LOGS_DIR (override)")
        assert_eq(str(pp.HERMES_HOME), "/custom/hermes", "HERMES_HOME (override)")
        assert_eq(str(pp.HF_CACHE_DIR), "/custom/hf", "HF_CACHE_DIR (override)")
        assert_eq(str(pp.LEARN_DIR), "/custom/learn", "LEARN_DIR (override)")
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@pytest.mark.skipif(sys.platform == "win32", reason="Windows does not support fcntl module")
def test_fcntl_shim_linux() -> None:
    """fcntl shim 在 Linux 上等价于真的 fcntl"""
    print("\n[6] fcntl shim — Linux behaviour")
    import tempfile
    pp = _reload_with_platform("Linux", euid=0)
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "locktest")
        fd1 = open(p, "w")
        ok = pp.fcntl.flock(fd1, pp.fcntl.LOCK_EX | pp.fcntl.LOCK_NB)
        assert_eq(ok, None, "first flock returns None on success")
        fd2 = open(p, "w")
        try:
            pp.fcntl.flock(fd2, pp.fcntl.LOCK_EX | pp.fcntl.LOCK_NB)
            print("  ✗ second flock should have raised BlockingIOError")
            ok2 = False
        except (BlockingIOError, OSError) as e:
            print(f"  ✓ second flock raised {type(e).__name__} (expected)")
            ok2 = True
        fd1.close(); fd2.close()
        assert ok2, "second lock should block"


def test_report_returns_dict() -> None:
    """report() 返回完整快照"""
    print("\n[7] report() returns full snapshot")
    pp = _reload_with_platform("Linux", euid=0)
    r = pp.report()
    required_keys = {"system", "is_windows", "is_macos", "is_linux",
                     "project_root", "data_dir", "logs_dir", "hermes_home",
                     "hf_cache_dir", "learn_dir", "knowledge_src",
                     "python_version"}
    missing = required_keys - set(r.keys())
    assert_eq(len(missing), 0, f"report() missing keys: {missing or 'none'}")


def main() -> int:
    print("=" * 60)
    print("platform_paths.py cross-platform self-test")
    print("=" * 60)

    tests = [
        test_linux_root,
        test_linux_user,
        test_macos,
        test_windows,
        test_env_var_overrides,
        test_fcntl_shim_linux,
        test_report_returns_dict,
    ]
    if sys.platform == "win32":
        tests.remove(test_fcntl_shim_linux)
    failed = 0
    for t in tests:
        try:
            t()
        except Exception as e:
            print(f"  ✗ {t.__name__}: EXCEPTION {type(e).__name__}: {e}")
            failed += 1

    print()
    print("=" * 60)
    if failed:
        print(f"❌ {failed}/{len(tests)} tests FAILED")
        return 1
    else:
        print(f"✅ {len(tests)}/{len(tests)} tests passed")
        return 0


if __name__ == "__main__":
    sys.exit(main())
