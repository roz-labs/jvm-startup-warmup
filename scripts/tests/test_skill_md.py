"""
Checks for SKILL.md against the Agent Skills specification (agentskills.io/specification) and the
limits clients enforce: a skill that breaks them may be skipped without any message.

  python3 -m unittest discover -s scripts/tests -v
"""
import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
SKILL = ROOT / "SKILL.md"


def frontmatter(text):
    m = re.match(r"^---\n(.*?)\n---\n(.*)$", text, re.S)
    if not m:
        raise AssertionError("SKILL.md must start with YAML frontmatter between --- lines")
    fields = {}
    for line in m.group(1).split("\n"):
        k, sep, v = line.partition(":")
        if sep and not line.startswith(" "):
            fields[k.strip()] = v.strip()
    return fields, m.group(2)


class SkillMd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = SKILL.read_text(encoding="utf-8")
        cls.fields, cls.body = frontmatter(cls.text)

    def test_name(self):
        name = self.fields.get("name", "")
        self.assertRegex(name, r"^[a-z0-9]+(-[a-z0-9]+)*$", "lowercase letters, digits, single hyphens")
        self.assertLessEqual(len(name), 64)
        self.assertEqual(name, "jvm-startup-warmup", "must equal the skill folder name the repository is cloned as")
        self.assertNotRegex(name, "anthropic|claude")

    def test_description(self):
        d = self.fields.get("description", "")
        self.assertTrue(d)
        self.assertLessEqual(len(d), 1024)
        self.assertNotIn("<", d, "no XML tags")
        self.assertIn("Use when", d, "says when to use the skill")

    def test_compatibility(self):
        self.assertLessEqual(len(self.fields.get("compatibility", "")), 500)

    def test_only_portable_fields(self):
        portable = {"name", "description", "license", "compatibility", "metadata", "allowed-tools"}
        self.assertEqual(set(self.fields) - portable, set(), "client-specific fields are not portable")

    def test_body_size(self):
        self.assertLess(len(self.body.split("\n")), 500)
        self.assertLess(len(self.body.split()), 3500, "about 5000 tokens")

    def test_referenced_files_exist(self):
        refs = set(re.findall(r"`((?:scripts|references|assets|examples)/[^`\s<>]+)`", self.text))
        missing = [r for r in sorted(refs) if not (ROOT / r.rstrip("/")).exists()]
        self.assertEqual(missing, [])

    def test_commands_are_the_ones_lab_py_has(self):
        out = subprocess.run([sys.executable, str(ROOT / "scripts" / "lab.py"), "--help"], capture_output=True, text=True,
                             encoding="utf-8").stdout
        has = set(re.search(r"\{([a-z,]+)\}", out).group(1).split(","))
        table = set(re.findall(r"^\| `lab\.py ([a-z]+)", self.body, re.M))
        self.assertEqual(table, has, "the table in SKILL.md names every command of lab.py and no other")
        for f in [SKILL, *sorted((ROOT / "references").glob("*.md"))]:
            named = set(re.findall(r"lab\.py ([a-z]+)\b(?=[^\n]*`)", f.read_text(encoding="utf-8")))
            self.assertEqual(named - has, set(), f.name)

    def test_forward_slashes(self):
        self.assertNotRegex(self.body, r"(scripts|references|assets)\\\\")


if __name__ == "__main__":
    unittest.main()
