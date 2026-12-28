#!/bin/bash
# mkrepo.sh <dir>: a small Git repo with one Python package, one test and a Handoff config, for one pilot run.
set -euo pipefail
mkdir -p "$1/textkit" "$1/tests" "$1/.handoff"; cd "$1"; git init -q -b main .
printf '"""Small text helpers."""\n' > textkit/__init__.py
cat > textkit/case.py <<'P'
def title_case(text: str) -> str:
    """Capitalise each whitespace-separated word."""
    return " ".join(word[:1].upper() + word[1:] for word in text.split())
P
cat > tests/test_case.py <<'P'
import unittest
from textkit.case import title_case


class TitleCaseTests(unittest.TestCase):
    def test_words(self):
        self.assertEqual(title_case("hello big world"), "Hello Big World")


if __name__ == "__main__":
    unittest.main()
P
printf '.handoff/\n__pycache__/\n' > .gitignore
cat > .handoff/config.toml <<'P'
schema_version = 2
revision = 0

[deep_reasoner]
backend = "codex"
model = "gpt-6.2-sol"
effort = "low"
permission_mode = "default"
verified = false

[fast_worker]
backend = "claude"
model = "haiku"
effort = "low"
permission_mode = "default"
verified = false

[arbiter]
backend = "copilot"
model = "claude-opus-5.5"
effort = "low"
permission_mode = "default"
verified = false

[review]
spec_max_rounds = 1
implementation_max_rounds = 3
P
git add -A; git -c user.name=pilot -c user.email=pilot@example.invalid commit -qm init
