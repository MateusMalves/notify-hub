from tests.conftest import notify, run_worker


def test_enqueue_renders_queues_and_worker_sends(client, auth_headers, templates):
    resp = notify(client, auth_headers)
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert data["status"] == "queued"
    assert run_worker(client) == 1
    data = client.get(
        f"/notifications/{data['id']}", headers=auth_headers
    ).json()
    assert data["status"] == "sent"
    assert data["channel"] == "email"
    assert data["category"] == "transactional"
    assert data["rendered_subject"] == "Your order A-1042 shipped"
    assert data["rendered_body"] == "Hi Ana, order A-1042 is on its way."
    assert data["sent_at"] is not None
    assert len(data["attempts"]) == 1
    assert data["attempts"][0]["outcome"] == "success"
    assert data["attempts"][0]["attempt_no"] == 1


def test_missing_variable_rejected_422(client, auth_headers, templates):
    resp = notify(
        client, auth_headers, variables={"name": "Ana"}  # order_id missing
    )
    assert resp.status_code == 422, resp.text
    assert "order_id" in resp.json()["detail"]


def test_unknown_template_404(client, auth_headers, templates):
    resp = notify(client, auth_headers, template_key="nope")
    assert resp.status_code == 404, resp.text


def test_extra_variables_allowed(client, auth_headers, templates):
    resp = notify(
        client,
        auth_headers,
        variables={"name": "Ana", "order_id": "A-1", "unused": "x"},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["status"] == "queued"


def test_idempotency_replay_returns_same_notification(
    client, auth_headers, templates
):
    first = notify(client, auth_headers, key="req-1")
    assert first.status_code == 201, first.text
    replay = notify(client, auth_headers, key="req-1")
    assert replay.status_code == 200, replay.text
    assert replay.json()["id"] == first.json()["id"]

    listing = client.get("/notifications", headers=auth_headers)
    assert len(listing.json()) == 1


def test_idempotency_key_with_different_payload_conflicts(
    client, auth_headers, templates
):
    first = notify(client, auth_headers, key="req-2")
    assert first.status_code == 201, first.text
    conflict = notify(
        client,
        auth_headers,
        key="req-2",
        variables={"name": "Bob", "order_id": "A-1042"},
    )
    assert conflict.status_code == 409, conflict.text


def test_get_and_list_notifications(client, auth_headers, templates):
    created = notify(client, auth_headers).json()
    resp = client.get(f"/notifications/{created['id']}", headers=auth_headers)
    assert resp.status_code == 200
    assert resp.json()["id"] == created["id"]

    resp = client.get("/notifications/nope", headers=auth_headers)
    assert resp.status_code == 404

    assert run_worker(client) == 1
    resp = client.get(
        "/notifications?status=sent", headers=auth_headers
    )
    assert len(resp.json()) == 1
    resp = client.get(
        "/notifications?status=failed", headers=auth_headers
    )
    assert resp.json() == []
    resp = client.get(
        "/notifications?user_id=someone-else", headers=auth_headers
    )
    assert resp.json() == []
