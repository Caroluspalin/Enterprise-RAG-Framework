"""Tests for chat session endpoints.

A session belongs to the user who created it.  Nobody else can list, read or
delete it, and an API key cannot open the history at all.
"""

import pytest

import db
from tests.helpers import auth

URL = "/api/v1/chat/sessions"


@pytest.fixture()
def other_user():
    return db.create_user("other", "password", "Other", role="admin")


class TestSessionCRUD:
    def test_create_session(self, client, member_user):
        resp = client.post(URL, json={"title": "Test session"}, headers=auth(member_user))
        assert resp.status_code == 200
        assert resp.json()["title"] == "Test session"
        assert resp.json()["user_id"] == member_user["id"]

    def test_list_sessions(self, client, member_user):
        for title in ("A", "B"):
            client.post(URL, json={"title": title}, headers=auth(member_user))
        resp = client.get(URL, headers=auth(member_user))
        assert resp.status_code == 200
        assert {s["title"] for s in resp.json()["sessions"]} == {"A", "B"}

    def test_get_session_messages(self, client, member_user):
        session = db.create_session(member_user["id"])
        resp = client.get(f"{URL}/{session['id']}", headers=auth(member_user))
        assert resp.status_code == 200
        assert resp.json()["session"]["id"] == session["id"]
        assert resp.json()["messages"] == []

    def test_get_nonexistent_session(self, client, member_user):
        assert client.get(f"{URL}/no-such-id", headers=auth(member_user)).status_code == 404

    def test_delete_session(self, client, member_user):
        session = db.create_session(member_user["id"])
        url = f"{URL}/{session['id']}"
        assert client.delete(url, headers=auth(member_user)).status_code == 200
        assert client.get(url, headers=auth(member_user)).status_code == 404

    def test_delete_nonexistent_session(self, client, member_user):
        assert client.delete(f"{URL}/nope", headers=auth(member_user)).status_code == 404


class TestSessionPrivacy:
    @pytest.fixture()
    def private(self, member_user):
        session = db.create_session(member_user["id"], "Private")
        db.add_message(session["id"], "user", "a private question")
        return session

    def test_anonymous_is_refused(self, client, private):
        url = f"{URL}/{private['id']}"
        assert client.get(URL).status_code == 403
        assert client.post(URL, json={}).status_code == 403
        assert client.get(url).status_code == 403
        assert client.delete(url).status_code == 403
        assert db.get_session(private["id"]) is not None

    def test_user_id_in_the_request_does_not_open_anything(
        self, client, private, member_user, other_user,
    ):
        params = {"user_id": member_user["id"]}
        assert client.get(URL, params=params).status_code == 403
        resp = client.get(URL, params=params, headers=auth(other_user))
        assert resp.json()["sessions"] == []

    def test_other_users_cannot_read_or_delete(self, client, private, other_user):
        """Not even an admin: the answer is the same as for a missing session."""
        url = f"{URL}/{private['id']}"
        resp = client.get(url, headers=auth(other_user))
        assert resp.status_code == 404
        assert "a private question" not in resp.text
        assert client.delete(url, headers=auth(other_user)).status_code == 404
        assert db.get_session(private["id"]) is not None

    def test_api_key_cannot_open_history(self, client, private, member_user):
        key = db.create_api_key(member_user["id"], "site")
        headers = {"X-Widget-Key": key["raw_key"]}
        assert client.get(URL, headers=headers).status_code == 403
        assert client.get(f"{URL}/{private['id']}", headers=headers).status_code == 403

    def test_cannot_write_into_another_users_session(
        self, chat_client, private, other_user,
    ):
        resp = chat_client.post(
            "/api/v1/chat",
            json={"question": "Injected", "session_id": private["id"]},
            headers=auth(other_user),
        )
        assert resp.status_code == 404
        assert len(db.get_messages(private["id"])) == 1

    def test_widget_session_is_stored_once_under_the_key(self, chat_client, member_user):
        key = db.create_api_key(member_user["id"], "site")
        resp = chat_client.post(
            "/api/v1/chat",
            json={"question": "Hi", "session_id": "visitor-1"},
            headers={"X-Widget-Key": key["raw_key"]},
        )
        assert resp.status_code == 200
        owner = f"widget:{key['id']}"
        assert [s["id"] for s in db.get_sessions(owner)] == ["visitor-1"]
