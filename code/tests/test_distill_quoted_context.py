"""A quotation of an assistant answer never proves adoption of that answer."""
import pytest

from harness_mem.distill import Distill
from test_authored_distill import _message, _open, _rewrite
from test_compressed_codex_evidence import _write, archive as archive


ADVICE = "以后每次出图必须检查基准线和透明背景。"
EXTRA = "多视图必须保持服饰和灯光一致。"
DECISION = "以后发票必须按月分别存档。"


def packet(archive, reply, *additional):
    path, _ = archive
    _rewrite(path, _write(path), _message("assistant", "示例方案如下。\n- " + ADVICE + "\n- " + EXTRA),
             _message("user", reply), *additional)
    d = Distill()
    p = _open(d)
    while p["audit"]["pending_chars"]:
        p["audit"] = d.chunk(p)["audit"]
    return d, p


@pytest.mark.parametrize("structured", [False, True])
@pytest.mark.parametrize("repost", [
    "# Files pasted by the user:\n\n## 附件\n\n## My request:\n- " + ADVICE + "\n请重新分析。",
    "请脱离原项目再看一下。\n- " + ADVICE + "\n- " + EXTRA + "\n请重新分析。",
    "> " + ADVICE + "\n请重新分析。",
])
def test_quoted_advice_remains_readable_but_cannot_become_a_user_rule(archive, repost, structured):
    d, p = packet(archive, repost + "\n" + DECISION)
    assert ADVICE in d.find(p, "4", where="message")["passage"]
    assert len(p["review_points"]) == 1
    point, = p["review_points"]
    assert point["message"] == 4 and repost.count(ADVICE) == 1
    assert d.find(p, "4", where="message", offset=point["start"])["passage"].strip() == DECISION
    ref = {"quote": {"user": ADVICE}} if structured else {"quote": "必须检查基准线和透明背景", "m": 4}
    wrong = dict(title="错误归因", text=ADVICE, **ref)
    assert not d.review(p, [wrong])["ready"]
    assert not d.save(p, [wrong])["success"]
    note = dict(title="归档规范", text=DECISION, quote=DECISION, m=4)
    assert d.review(p, [note])["ready"]
    assert d.save(p, [note])["saved"] == 1
    assert d.check(p["batch_id"])["review_status"] == "passed"


def test_explicit_adoption_in_own_words_survives_quoted_context(archive):
    adoption = "我确认今后图片交付必须检查基准线和透明背景。"
    d, p = packet(archive, "> " + ADVICE + "\n" + adoption)
    n = dict(title="交付要求", text=adoption, quote=adoption, m=4)
    assert d.review(p, [n])["ready"]
    assert d.save(p, [n])["saved"] == 1


def test_quoted_withdrawal_does_not_cancel_a_real_decision(archive):
    d, p = packet(archive, DECISION, _message("assistant", "知道了。"),
                  _message("user", "> 这条作废，取消发票存档。\n请评价别人写的这句话。"))
    n = dict(title="归档规范", text=DECISION, quote=DECISION, m=4)
    assert d.review(p, [n])["ready"]
    assert d.save(p, [n])["saved"] == 1
