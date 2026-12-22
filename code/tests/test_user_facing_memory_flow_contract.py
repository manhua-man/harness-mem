from inspect import signature
from pathlib import Path

from harness_mem.distill import Distill


ROOT = Path(__file__).resolve().parents[2]


def test_agent_has_one_way_to_read_and_author_notes():
    public = {name for name in vars(Distill) if not name.startswith("_")}
    assert public == {"sessions", "source", "open", "advance", "find", "save", "cleanup"}
    signature(Distill.save).bind(None, "page", [], session_notes=["Today only."], pending=["Check later."])
    signature(Distill.save).bind(None, "page", [{"title": "Policy", "text": "Keep attributable records."}])
    assert not {"semantic_review", "lease_owner", "memory_points"} & signature(Distill.save).parameters.keys()


def test_hook_templates_do_not_teach_manual_reinstallation() -> None:
    template_root = ROOT / "harness_mem/integration/templates"
    for name in ("cursor_after_agent.sh.template", "claude_code_hook.sh.template"):
        text = (template_root / name).read_text(encoding="utf-8")
        assert "Reinstall via" not in text
        assert "integration install-" not in text
