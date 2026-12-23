"""App Hub: each model call reports who asked and the task (token counts only); web actions report a name."""
from bozo import app, apphub_signin, apphub_usage, llm


class FakeClient:
    class exceptions:  # noqa: N801
        class AccessDeniedException(Exception):
            pass

    def converse(self, **kw):
        return {"usage": {"inputTokens": 12, "outputTokens": 3},
                "output": {"message": {"content": [{"text": "hi"}]}}}


def test_model_calls_report_caller_task_and_tokens(monkeypatch):
    sent = []
    monkeypatch.setattr(llm, "client", lambda: FakeClient())
    monkeypatch.setattr(apphub_usage, "report", lambda **kw: sent.append(kw))
    llm.CALLER.set({"email": "a@example.test"})
    assert llm.text("sys", "prompt", model="m1", task="writer") == "hi"
    r = sent[0]
    assert r["app"] == "bozobet" and r["model"] == "m1" and r["email"] == "a@example.test"
    assert r["feature"] == "writer" and r["tokens"]["input"] == 12 and r["ok"] is True
    assert llm._TASK.get() is None


def test_web_actions(monkeypatch):
    sent = []
    monkeypatch.setattr(apphub_usage, "event", lambda **kw: sent.append(kw))
    app._activity("submit_my_leg", {"email": "a@example.test"})
    app._activity("get_bets", {"email": "a@example.test"})
    assert sent == [{"app": "bozobet", "action": "leg_submit", "email": "a@example.test"}]
    assert all(callable(getattr(app, n)) for n in app.WEB_ACTIONS)


def test_signin_trigger_never_blocks(monkeypatch):
    monkeypatch.setenv("APPHUB_APP", "bozobet")
    monkeypatch.delenv("APPHUB_USAGE", raising=False)

    def boom(*a):
        raise RuntimeError("down")
    monkeypatch.setattr(apphub_signin, "_send", boom)
    e = {"triggerSource": "TokenGeneration_HostedAuth", "request": {"userAttributes": {"email": "a@example.test"}}, "response": {}}
    assert apphub_signin.handler(e, None) is e
