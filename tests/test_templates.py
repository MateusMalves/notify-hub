from tests.conftest import notify  # noqa: F401  (re-exported helper)


def test_create_template_ok(client, auth_headers):
    resp = client.post(
        "/templates",
        headers=auth_headers,
        json={
            "key": "welcome",
            "channel": "email",
            "category": "transactional",
            "subject": "Welcome, {name}",
            "body": "Hi {name}, confirm your account.",
        },
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert data["key"] == "welcome"
    assert data["is_active"] is True


def test_duplicate_template_key_conflict(client, auth_headers, templates):
    resp = client.post(
        "/templates",
        headers=auth_headers,
        json={
            "key": "order_shipped",
            "channel": "sms",
            "category": "marketing",
            "body": "duplicate",
        },
    )
    assert resp.status_code == 409, resp.text


def test_malformed_template_rejected(client, auth_headers):
    resp = client.post(
        "/templates",
        headers=auth_headers,
        json={
            "key": "broken",
            "channel": "email",
            "category": "transactional",
            "body": "Hi {name, your order",
        },
    )
    assert resp.status_code == 422, resp.text


def test_dotted_placeholder_rejected(client, auth_headers):
    resp = client.post(
        "/templates",
        headers=auth_headers,
        json={
            "key": "dotted",
            "channel": "email",
            "category": "transactional",
            "body": "Hi {user.name}",
        },
    )
    assert resp.status_code == 422, resp.text


def test_missing_auth_rejected(client):
    resp = client.get("/templates")
    assert resp.status_code == 401


def test_get_and_list_templates(client, auth_headers, templates):
    resp = client.get("/templates/order_shipped", headers=auth_headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["channel"] == "email"

    resp = client.get("/templates", headers=auth_headers)
    assert resp.status_code == 200
    assert {t["key"] for t in resp.json()} == {"order_shipped", "promo_weekend"}

    resp = client.get("/templates/nope", headers=auth_headers)
    assert resp.status_code == 404


def test_escaped_braces_are_literal(client, auth_headers):
    resp = client.post(
        "/templates",
        headers=auth_headers,
        json={
            "key": "literal_braces",
            "channel": "push",
            "category": "marketing",
            "body": "Use code {{NAME}} for {name}",
        },
    )
    assert resp.status_code == 201, resp.text
    resp = notify(
        client,
        auth_headers,
        template_key="literal_braces",
        variables={"name": "Ana"},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["status"] == "queued"
    assert resp.json()["rendered_body"] == "Use code {NAME} for Ana"


def test_conversion_and_format_spec_rejected(client, auth_headers):
    for key, body in [
        ("conv", "Hi {name!r}"),
        ("spec", "Hi {name:>20}"),
        ("nested", "Hi {name:{width}}"),
        ("conv_spec", "Hi {name!s:>10}"),
    ]:
        resp = client.post(
            "/templates",
            headers=auth_headers,
            json={
                "key": key,
                "channel": "email",
                "category": "transactional",
                "body": body,
            },
        )
        assert resp.status_code == 422, (body, resp.text)
