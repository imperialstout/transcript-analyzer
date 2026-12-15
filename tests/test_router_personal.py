"""router.looks_personal: a cheap yes/no second check that never raises."""
import pytest

from analyzer import claude_cli, router
from analyzer.config import CONFIG

SECRET = "my oncologist said the biopsy results"


class _Stub:
    def __init__(self, reply=None, exc=None):
        self.reply, self.exc, self.calls = reply, exc, []

    def __call__(self, prompt, *, model, system=None, timeout=None):
        self.calls.append({"prompt": prompt, "model": model, "system": system})
        if self.exc is not None:
            raise self.exc
        return {"result": self.reply, "usage": {}}


@pytest.fixture
def stub(monkeypatch):
    def _install(**kw):
        s = _Stub(**kw)
        monkeypatch.setattr(claude_cli, "run_claude_p", s)
        return s
    return _install


@pytest.mark.parametrize("reply", ["PERSONAL", " personal\n", "PERSONAL."])
def test_personal_reply_is_true(stub, reply):
    stub(reply=reply)
    assert router.looks_personal("Mom: dinner Sunday?") is True


@pytest.mark.parametrize("reply", ["WORK", "work", "", "not sure"])
def test_work_or_unrecognized_reply_is_false(stub, reply):
    stub(reply=reply)
    assert router.looks_personal("Alice: cutover plan review.") is False


def test_uses_classifier_model_snippet_budget_and_own_system_prompt(stub):
    s = stub(reply="WORK")
    router.looks_personal("x" * 20000)
    (call,) = s.calls
    assert call["model"] == CONFIG.classifier_model
    assert call["system"] == router._PERSONAL_SYSTEM
    assert call["system"] != router._ACTIVE.system
    assert call["prompt"] == "Transcript:\n\n" + "x" * router._CLASSIFY_CHAR_BUDGET


def test_explicit_model_wins(stub):
    s = stub(reply="WORK")
    router.looks_personal("hello", model="m-test")
    assert s.calls[0]["model"] == "m-test"


def test_error_returns_false_and_logs_without_content(stub, capsys):
    stub(exc=claude_cli.ClaudeCliError(f"boom: {SECRET}"))
    assert router.looks_personal(SECRET) is False
    err = capsys.readouterr().err
    assert "[router] personal check failed (ClaudeCliError)" in err
    assert SECRET not in err
