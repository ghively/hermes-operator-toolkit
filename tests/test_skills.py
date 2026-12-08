from conftest import SKILLS
from hermes_ops import skilllint

GOOD = """---
name: {name}
description: Does a thing. Use when the thing is needed.
---
# T
## When to Use
x
## Procedure
Run `hermes doctor`.
## Verification
y
"""


def write(tmp_path, folder, text):
    d = tmp_path / folder
    d.mkdir()
    (d / "SKILL.md").write_text(text)
    return d / "SKILL.md"


def test_bundled_skills_pass():
    count, issues = skilllint.lint_dir(SKILLS)
    assert count >= 5
    assert issues == []


def test_good_skill_passes(tmp_path):
    assert skilllint.lint_skill(write(tmp_path, "ok", GOOD.format(name="ok"))) == []


def test_name_must_match_folder(tmp_path):
    msgs = [i.message for i in skilllint.lint_skill(write(tmp_path, "a", GOOD.format(name="b")))]
    assert any("doesn't match" in m for m in msgs)


def test_bad_name(tmp_path):
    msgs = [i.message for i in skilllint.lint_skill(write(tmp_path, "Bad_Name", GOOD.format(name="Bad_Name")))]
    assert any("lowercase" in m for m in msgs)


def test_missing_front_matter(tmp_path):
    msgs = [i.message for i in skilllint.lint_skill(write(tmp_path, "x", "# no front matter"))]
    assert msgs == ["missing front matter (file must start with ---)"]


def test_description_limit(tmp_path):
    text = GOOD.format(name="x").replace("Does a thing. Use when the thing is needed.", "a" * 1025)
    assert any("max 1024" in i.message for i in skilllint.lint_skill(write(tmp_path, "x", text)))


def test_missing_section(tmp_path):
    text = GOOD.format(name="x").replace("## Verification\ny\n", "")
    assert any("Verification" in i.message for i in skilllint.lint_skill(write(tmp_path, "x", text)))


def test_unknown_hermes_command(tmp_path):
    text = GOOD.format(name="x").replace("hermes doctor", "hermes restart-everything")
    assert any("restart-everything" in i.message for i in skilllint.lint_skill(write(tmp_path, "x", text)))
