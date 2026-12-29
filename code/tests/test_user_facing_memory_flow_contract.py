import ast
from inspect import signature
from pathlib import Path

from harness_mem.distill import Distill


ROOT = Path(__file__).resolve().parents[2]


def test_agent_has_one_way_to_read_and_author_notes():
    public = {name for name in vars(Distill) if not name.startswith("_")}
    assert public == {"sessions", "source", "open", "advance", "find", "read", "save", "cleanup"}
    signature(Distill.read).bind(None, "page", 1, 8)
    signature(Distill.advance).bind(None, "page", note="Temporary reading note.")
    signature(Distill.find).bind(None, "page", "policy", where="knowledge", offset=8)
    signature(Distill.save).bind(None, "page", [], outcome="No changes.", pending=[], conflicts=[],
                                 session_notes=[], decisions=None)
    signature(Distill.save).bind(None, "page", [{"title": "Policy", "text": "Keep attributable records."}])
    assert not {"semantic_review", "lease_owner", "memory_points"} & signature(Distill.save).parameters.keys()


def test_hook_templates_do_not_teach_manual_reinstallation() -> None:
    template_root = ROOT / "harness_mem/integration/templates"
    for name in ("cursor_after_agent.sh.template", "claude_code_hook.sh.template"):
        text = (template_root / name).read_text(encoding="utf-8")
        assert "Reinstall via" not in text
        assert "integration install-" not in text


def test_regression_suites_do_not_substitute_a_different_distill_entry():
    """Reject class aliases in the test modules and their embedded Python clients."""
    def check_imports(tree, filename):
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "harness_mem.distill":
                for alias in node.names:
                    if (alias.asname or alias.name) == "Distill":
                        assert alias.name == "Distill", (filename, node.lineno, alias.name)
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if "from harness_mem.distill import " in node.value and "\n" in node.value:
                    try:
                        script = ast.parse(node.value)
                    except SyntaxError:
                        continue
                    check_imports(script, filename)

    for module in Path(__file__).parent.glob("test_*.py"):
        check_imports(ast.parse(module.read_bytes()), module.name)
