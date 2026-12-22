import json

from bozo import app, apphub_feedback


def test_footer_feedback_is_logged_as_the_signed_in_viewer(monkeypatch):
    got = []
    monkeypatch.setattr(apphub_feedback, "web_submit", lambda **kw: got.append(kw) or "FB-ABCDEF")
    req = app.Req({"body": json.dumps({"text": "the vote button is hidden", "page": "/vote"})},
                  {"email": "pat@example.test", "role": "viewer"}, {})
    assert app.feedback(req) == {"id": "FB-ABCDEF"}
    assert got[0]["app"] == "bozobet" and got[0]["email"] == "pat@example.test"
