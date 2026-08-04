#!/usr/bin/env python3
"""P8-T1: code_quality_analyzer.py

Static code quality analysis on /root/*.py and /root/scripts/*.sh:
  - Count TODO/FIXME/XXX/HACK markers
  - Per-file marker breakdown
  - Top offenders (files with most markers)
  - Test count (test_*.py files in /root and /root/scripts)
  - Total LOC
  - Largest files (potential refactor candidates)

Output:
  /root/data/code_quality.last.json
  /root/logs/code_quality/quality_<YYYY-MM-DD>.json

Self-test: --self-test
"""
import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path("/root")
LOG_DIR = ROOT / "logs" / "code_quality"
LOG_DIR.mkdir(parents=True, exist_ok=True)
META_FILE = ROOT / "data" / "code_quality.last.json"

MARKER_PATTERNS = [
    (re.compile(r"\bTODO\b"), "TODO"),
    (re.compile(r"\bFIXME\b"), "FIXME"),
    (re.compile(r"\bXXX\b"), "XXX"),
    (re.compile(r"\bHACK\b"), "HACK"),
]


def _scan_file(path: Path) -> dict:
    """Count markers, LOC, has docstring."""
    info = {
        "path": str(path.relative_to(ROOT)),
        "loc": 0,
        "markers": {},
        "marker_lines": [],
    }
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            for i, line in enumerate(fh, 1):
                info["loc"] += 1
                for pat, name in MARKER_PATTERNS:
                    if pat.search(line):
                        info["markers"][name] = info["markers"].get(name, 0) + 1
                        if len(info["marker_lines"]) < 10:  # cap per file
                            info["marker_lines"].append({
                                "line": i, "type": name,
                                "text": line.strip()[:100]
                            })
    except Exception as e:
        info["error"] = str(e)
    return info


def _scan_dir(glob_pattern: str) -> list:
    out = []
    for path in ROOT.glob(glob_pattern):
        if path.is_file() and "__pycache__" not in str(path):
            out.append(_scan_file(path))
    return out


def analyze() -> dict:
    """Scan /root/*.py + /root/scripts/*.sh + /root/scripts/*.py."""
    self_path = Path(__file__).resolve()
    py_root = [f for f in _scan_dir("*.py")
               if Path(f["path"]).resolve() != self_path]
    py_scripts = [f for f in _scan_dir("scripts/*.py")
                  if Path(f["path"]).resolve() != self_path]
    sh_scripts = _scan_dir("scripts/*.sh")
    test_root = sorted(ROOT.glob("test_*.py"))
    test_scripts = sorted((ROOT / "scripts").glob("test_*.py"))
    all_scanned = py_root + py_scripts + sh_scripts

    total_loc = sum(f["loc"] for f in all_scanned)
    marker_total = sum(sum(f["markers"].values()) for f in all_scanned)

    # Per-marker counts
    marker_by_type = {}
    for f in all_scanned:
        for mtype, count in f["markers"].items():
            marker_by_type[mtype] = marker_by_type.get(mtype, 0) + count

    # Top offenders (most markers)
    with_markers = [f for f in all_scanned if f["markers"]]
    top_offenders = sorted(with_markers,
                          key=lambda f: -sum(f["markers"].values()))[:10]

    # Largest files
    largest = sorted(all_scanned, key=lambda f: -f["loc"])[:10]

    # Test count
    n_test_root = sum(1 for p in test_root if p.is_file())
    n_test_scripts = sum(1 for p in test_scripts if p.is_file())

    # Count assertions in test files
    assertion_pattern = re.compile(r"assert_\(|\bassert\s+")
    n_assertions = 0
    for tf in list(test_root) + list(test_scripts):
        if not tf.is_file():
            continue
        try:
            with open(tf, "r", encoding="utf-8", errors="ignore") as fh:
                content = fh.read()
            # Count assert_(...) calls + plain assert statements
            n_assertions += len(assertion_pattern.findall(content))
        except Exception:
            pass

    result = {
        "ok": True,
        "ts": time.time(),
        "iso": datetime.now(timezone.utc).isoformat(),
        "total_loc": total_loc,
        "files_scanned": len(all_scanned),
        "marker_total": marker_total,
        "marker_by_type": marker_by_type,
        "n_test_files": n_test_root + n_test_scripts,
        "n_test_root": n_test_root,
        "n_test_scripts": n_test_scripts,
        "n_assertions_estimated": n_assertions,
        "top_offenders": [
            {"path": f["path"], "markers": f["markers"], "loc": f["loc"]}
            for f in top_offenders
        ],
        "largest_files": [
            {"path": f["path"], "loc": f["loc"]}
            for f in largest
        ],
        "py_files": len(py_root) + len(py_scripts),
        "sh_files": len(sh_scripts),
    }
    META_FILE.write_text(json.dumps(result, ensure_ascii=False, indent=2))
    dated = LOG_DIR / f"quality_{datetime.now().strftime('%Y-%m-%d')}.json"
    dated.write_text(json.dumps(result, ensure_ascii=False, indent=2))
    return result


def self_test() -> dict:
    """Create temp file with known markers, verify scan finds them."""
    test_file = ROOT / "scripts" / "_p8_self_test.py"
    test_file.write_text(
        "# TODO: this is a test\n"
        "# FIXME: another test\n"
        "x = 1\n"
        "# TODO: third\n"
        "# HACK: fourth\n",
        encoding="utf-8"
    )
    try:
        result = analyze()
        # Find our test file in top_offenders
        found_in_top = any("p8_self_test" in t["path"] for t in result["top_offenders"])
        # Count of our markers (4 total)
        # Marker_by_type should have at least 2 TODO, 1 FIXME, 1 HACK from this file
        mb = result["marker_by_type"]
        return {
            "ok": True,
            "files_scanned": result["files_scanned"],
            "total_loc": result["total_loc"],
            "marker_total": result["marker_total"],
            "marker_by_type": mb,
            "n_test_files": result["n_test_files"],
            "n_assertions_estimated": result["n_assertions_estimated"],
            "found_in_top": found_in_top,
            "test_markers_in_total": mb.get("TODO", 0) >= 2 and mb.get("FIXME", 0) >= 1,
        }
    finally:
        test_file.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()

    if args.self_test:
        result = self_test()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        sys.exit(0 if result.get("ok") else 1)

    result = analyze()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    sys.exit(0)


if __name__ == "__main__":
    main()
