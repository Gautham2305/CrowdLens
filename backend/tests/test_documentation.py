"""What the engineering documents claim must at least exist."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs" / "engineering"


def test_every_proof_in_the_matrix_exists():
    backend = set(re.findall(r"^(?:async )?def test_(\w+)", "\n".join(
        path.read_text(encoding="utf-8") for path in (ROOT / "backend/tests").glob("test_*.py")), re.M))
    browser = set(re.findall(r'\btest\("([^"]+)"', "\n".join(
        path.read_text(encoding="utf-8") for path in (ROOT / "apps/web/tests").glob("*.spec.ts"))))
    text = (DOCS / "acceptance-matrix.md").read_text(encoding="utf-8")
    rows = re.findall(r"^\| ([A-Z]{1,3}-\d+) \| (.*) \|$", text, re.M)
    assert len({name for name, _ in rows}) == len(rows) == 131 + 90
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    missing, unproven = [], []
    for name, row in rows:
        named = re.findall(r"`(\w+)`", row)
        shown = re.findall(r"browser: ([^|]+?)(?=<br>| \||$)", row)
        missing += [(name, proof) for proof in named if proof not in backend]
        missing += [(name, proof) for proof in shown if proof not in browser]
        steps = re.findall(r'CI step "([^"]+)"', row)
        missing += [(name, step) for step in steps if f"- name: {step}\n" not in workflow]
        if not named and not shown and not steps and "| open: " not in row:
            unproven.append(name)
    assert not missing
    assert not unproven


def test_links_and_commands_in_the_documents_lead_somewhere():
    dead = []
    for page in [ROOT / "README.md", *(ROOT / "docs").rglob("*.md"), ROOT / "backend/evals/README.md"]:
        text = page.read_text(encoding="utf-8")
        for link in re.findall(r"\]\((?!https?:|#)([^)#\s]+)", text):
            if not (page.parent / link).exists():
                dead.append((page.name, link))
        for file in re.findall(r"(?:^|[\s`])((?:scripts|deploy|backend|docs|apps|packages|requirements)/[\w./-]+\.\w+)", text):
            if not (ROOT / file).exists():
                dead.append((page.name, file))
    assert not dead


def test_every_setting_in_the_documents_exists():
    known = {name.lower() for name in re.findall(r"^([A-Z][A-Z0-9_]+)=", (ROOT / ".env.example").read_text(encoding="utf-8"), re.M)}
    known |= {name.lower() for name in re.findall(r"^    (\w+): ", (ROOT / "backend/app/config.py").read_text(encoding="utf-8"), re.M)}
    code = "\n".join(path.read_text(encoding="utf-8") for path in [*(ROOT / "backend/tests").glob("*.py"), *ROOT.glob("docker-compose*.yml")])
    unknown = [(page.name, name) for page in (ROOT / "docs").rglob("*.md")
               for name in re.findall(r"`([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)(?:=[^`]*)?`", page.read_text(encoding="utf-8"))
               if name.lower() not in known and name not in code and name != "YOUR_DOMAIN"]
    assert not unknown


def test_every_setting_that_is_offered_does_something():
    code = "\n".join(path.read_text(encoding="utf-8").lower() for path in [
        *(ROOT / "backend/app").rglob("*.py"), *(ROOT / "scripts").iterdir(), *(ROOT / "deploy").rglob("*"), *ROOT.glob("docker-compose*.yml"),
        ROOT / "apps/web/next.config.ts"] if path.is_file())
    offered = re.findall(r"^([A-Z][A-Z0-9_]+)=", (ROOT / ".env.example").read_text(encoding="utf-8"), re.M)
    assert not [name for name in offered if not re.search(rf"\b{name.lower()}\b", code)]


def test_the_graders_import_nothing_from_the_product():
    for name in ("scorer", "blind_v2", "live_trial"):
        assert "backend.app" not in (ROOT / f"backend/evals/{name}.py").read_text(encoding="utf-8")
