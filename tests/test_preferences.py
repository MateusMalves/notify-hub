from tests.conftest import notify, run_worker


def _set_pref(client, auth_headers, user_id, channel, category, enabled):
    resp = client.put(
        f"/preferences/{user_id}",
        headers=auth_headers,
        json={"channel": channel, "category": category, "enabled": enabled},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_marketing_opt_out_suppresses(client, auth_headers, templates):
    _set_pref(client, auth_headers, "ana", "push", "marketing", False)
    resp = notify(
        client,
        auth_headers,
        template_key="promo_weekend",
        variables={"name": "Ana", "discount": "30%"},
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert data["status"] == "suppressed"
    assert data["suppress_reason"] == "preference_opt_out"
    assert data["attempts"] == []
    assert data["sent_at"] is None


def test_transactional_ignores_opt_out(client, auth_headers, templates):
    _set_pref(client, auth_headers, "ana", "email", "transactional", False)
    resp = notify(client, auth_headers)
    assert resp.status_code == 201, resp.text
    assert resp.json()["status"] == "queued"
    assert run_worker(client) == 1


def test_opt_out_on_other_channel_does_not_suppress(
    client, auth_headers, templates
):
    _set_pref(client, auth_headers, "ana", "sms", "marketing", False)
    resp = notify(
        client,
        auth_headers,
        template_key="promo_weekend",
        variables={"name": "Ana", "discount": "30%"},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["status"] == "queued"
    assert run_worker(client) == 1


def test_no_preference_row_means_enabled(client, auth_headers, templates):
    resp = notify(
        client,
        auth_headers,
        template_key="promo_weekend",
        variables={"name": "Ana", "discount": "30%"},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["status"] == "queued"
    assert run_worker(client) == 1


def test_upsert_updates_same_row(client, auth_headers):
    first = _set_pref(client, auth_headers, "bob", "email", "marketing", False)
    second = _set_pref(client, auth_headers, "bob", "email", "marketing", True)
    assert second["id"] == first["id"]
    assert second["enabled"] is True

    listing = client.get("/preferences/bob", headers=auth_headers)
    assert listing.status_code == 200
    assert len(listing.json()) == 1


def test_re_opt_in_allows_marketing_again(client, auth_headers, templates):
    _set_pref(client, auth_headers, "ana", "push", "marketing", False)
    _set_pref(client, auth_headers, "ana", "push", "marketing", True)
    resp = notify(
        client,
        auth_headers,
        template_key="promo_weekend",
        variables={"name": "Ana", "discount": "30%"},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["status"] == "queued"
    assert run_worker(client) == 1
