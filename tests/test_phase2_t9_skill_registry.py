#!/usr/bin/env python3
"""Test for Phase 2 Task 9 — skill registry (3 core skills + discover)."""
import sys, os, json, tempfile, shutil
from pathlib import Path
sys.path.insert(0, "/root")

# 使用临时索引避免污染 prod
tmpdir = tempfile.mkdtemp()
os.environ["CTXMEM_SKILL_INDEX"] = f"{tmpdir}/index.json"

from skill_registry import (
    SkillRegistry, Skill, get_registry, _parse_skill_md, _tokenize, INDEX_FILE,
    DEFAULT_SKILL_DIRS,
)

# === 1. 单测: SKILL.md frontmatter 解析 ===
sample_skill = """---
name: test-skill
description: A test skill for unit testing
version: 1.2.3
author: Tester
license: MIT
platforms: [linux, macos]
metadata:
  hermes:
    tags: [Test, UnitTest]
    related_skills: [other-skill]
---

# Test Skill

This is the body summary.
"""
tmp = Path(tmpdir)
skill_md = tmp / "test-skill" / "SKILL.md"
skill_md.parent.mkdir(parents=True)
skill_md.write_text(sample_skill)
sk = _parse_skill_md(skill_md)
assert sk.name == "test-skill"
assert sk.description == "A test skill for unit testing"
assert sk.version == "1.2.3"
assert sk.author == "Tester"
assert sk.license == "MIT"
assert "linux" in sk.platforms
assert "Test" in sk.tags
assert "other-skill" in sk.related
assert "body summary" in sk.summary
print(f"[1/9] parse SKILL.md: name={sk.name}, v={sk.version}, tags={sk.tags}")

# === 2. 单测: 无 frontmatter 退化 ===
plain_skill = "# Plain\n\nNo frontmatter here."
plain_md = tmp / "plain" / "SKILL.md"
plain_md.parent.mkdir(parents=True)
plain_md.write_text(plain_skill)
sk2 = _parse_skill_md(plain_md)
assert sk2.name == "plain"
assert "no frontmatter" in sk2.description.lower()
print(f"[2/9] no-frontmatter fallback: name={sk2.name}")

# === 3. 单测: CJK + ASCII tokenizer ===
tokens_en = _tokenize("hello world hello")
assert tokens_en == {"hello", "world"}
tokens_cjk = _tokenize("代码审查")
assert "代码" in tokens_cjk and "码审" in tokens_cjk and "审查" in tokens_cjk
print(f"[3/9] tokenizer: en={tokens_en}, cjk={sorted(tokens_cjk)}")

# === 4. SkillRegistry: register / list / get / has ===
reg = SkillRegistry(skill_dirs=[], index_file=Path(f"{tmpdir}/idx.json"))
reg.register(Skill(name="custom-skill", description="custom desc",
                   tags=["alpha", "beta"]))
assert reg.has("custom-skill")
assert reg.get("custom-skill").description == "custom desc"
assert "custom-skill" in reg.names()
assert reg.count() == 1
print(f"[4/9] register/list: count={reg.count()}, names={reg.names()}")

# === 5. SkillRegistry: discover() 扫描 + 自动注册 ===
reg2 = SkillRegistry(skill_dirs=[tmp], index_file=Path(f"{tmpdir}/idx2.json"))
added = reg2.discover()
assert added >= 2, f"expected ≥2 (test + plain), got {added}"
assert reg2.has("test-skill")
assert reg2.has("plain")
print(f"[5/9] discover: added={added}, total={reg2.count()}")

# === 6. SkillRegistry: bootstrap_core() 注入 3 个核心 skill ===
reg3 = SkillRegistry(skill_dirs=[], index_file=Path(f"{tmpdir}/idx3.json"))
core_added = reg3.bootstrap_core()
assert core_added == 3, f"expected 3 core skills added, got {core_added}"
assert reg3.has("algorithm-router")
assert reg3.has("memory-engine")
assert reg3.has("pi-coding-agent")
print(f"[6/9] bootstrap_core: {core_added} core skills injected")

# === 7. SkillRegistry: match() 关键词检索 (用 bootstrap 后未被 discover 覆盖的注册) ===
# 先注册 1 个能匹配 "代码审查" 的 skill, 测试匹配算法本身
reg3.register(Skill(name="code-review-skill",
                    description="代码审查 / pull request review",
                    tags=["code", "review", "审查"]))
matches = reg3.match("代码审查", top_k=5)
assert len(matches) >= 1, f"expected ≥1 match for '代码审查', got 0"
top = matches[0]
assert top.name == "code-review-skill"
print(f"[7/9] match('代码审查') → top: {top.name} (desc={top.description[:60]}...)")

# === 8. SkillRegistry: 持久化往返 ===
idx_path = Path(f"{tmpdir}/idx4.json")
reg4 = SkillRegistry(skill_dirs=[], index_file=idx_path)
reg4.register(Skill(name="persist-test", description="durable"))
assert idx_path.exists()
reg5 = SkillRegistry(skill_dirs=[], index_file=idx_path)
assert reg5.has("persist-test")
print(f"[8/9] persistence: reload ok, has persist-test={reg5.has('persist-test')}")

# === 9. singleton + 自动 bootstrap ===
reg6 = get_registry()
assert reg6.has("algorithm-router")
assert reg6.has("memory-engine")
assert reg6.has("pi-coding-agent")
print(f"[9/9] singleton: {reg6.count()} skills (3 core + {reg6.count()-3} discovered)")

# 清理临时目录
shutil.rmtree(tmpdir)
print(f"\n✅ ALL 9 ASSERTIONS PASSED — Task 9 (skill registry) DONE")