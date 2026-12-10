from app.config import settings
from tests.conftest import ScriptedSender, notify


def _setup_templates(client, auth_headers):
    resp = client.post(
        "/templates",
        headers=auth_headers,
        json={
            "key": "order_shipped",
            "channel": "email",
            "category": "transactional",
            "subject": "Your order {order_id} shipped",
            "body": "Hi {name}, order {order_id} is on its way.",
        },
    )
    assert resp.status_code == 201, resp.text


def test_retry_then_success_persists_attempts(make_client, auth_headers):
    sender = ScriptedSender(fail_times=2)
    with make_client(sender) as client:
        _setup_templates(client, auth_headers)
        resp = notify(client, auth_headers)
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["status"] == "sent"
        attempts = data["attempts"]
        assert [a["attempt_no"] for a in attempts] == [1, 2, 3]
        assert [a["outcome"] for a in attempts] == [
            "failure",
            "failure",
            "success",
        ]
        assert attempts[0]["error"] == "scripted provider failure"
        assert attempts[2]["error"] is None
        # backoff a worker would wait before the next attempt: 1s, 2s, none
        assert [a["backoff_seconds"] for a in attempts] == [1, 2, 0]
        assert sender.calls == 3


def test_exhausted_retries_mark_failed(make_client, auth_headers):
    sender = ScriptedSender(fail_times=99)
    with make_client(sender) as client:
        _setup_templates(client, auth_headers)
        resp = notify(client, auth_headers)
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["status"] == "failed"
        assert data["sent_at"] is None
        assert len(data["attempts"]) == settings.max_attempts
        assert all(a["outcome"] == "failure" for a in data["attempts"])
        assert sender.calls == settings.max_attempts


def test_stats_counts(make_client, auth_headers):
    sender = ScriptedSender(fail_times=0)
    with make_client(sender) as client:
        _setup_templates(client, auth_headers)
        notify(client, auth_headers)
        notify(client, auth_headers, user_id="bob")
        sender.fail_times = 99
        notify(client, auth_headers, user_id="carol")

        resp = client.get("/stats", headers=auth_headers)
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["by_status"] == {"sent": 2, "failed": 1}
        assert data["by_channel"] == {"email": 3}
        assert data["total_attempts"] == 2 + settings.max_attempts
        assert data["failed_attempts"] == settings.max_attempts
