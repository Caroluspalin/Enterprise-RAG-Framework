"""Tests for who the server believes is calling (src/rbac.py) and for the
limits that depend on it."""

import pytest

import db
from tests.conftest import TEST_ADMIN_SECRET
from tests.helpers import auth

CHAT = "/api/v1/chat"


class TestUserIdIsNotProof:
    """Knowing an admin's id used to be enough to act as that admin."""

    def test_in_chat_body(self, chat_client, admin_user):
        resp = chat_client.post(CHAT, json={"question": "Hi", "user_id": admin_user["id"]})
        assert resp.status_code == 403

    def test_in_query_string(self, client, admin_user):
        params = {"user_id": admin_user["id"]}
        assert client.get("/api/v1/documents", params=params).status_code == 403
        assert client.delete("/api/v1/documents/a.pdf", params=params).status_code == 403
        assert client.get("/api/v1/crawled-urls", params=params).status_code == 403

    def test_in_upload_form(self, client, admin_user):
        resp = client.post(
            "/api/v1/upload",
            data={"user_id": admin_user["id"]},
            files={"file": ("a.pdf", b"%PDF-1.4", "application/pdf")},
        )
        assert resp.status_code == 403

    def test_in_crawl_body(self, client, admin_user):
        resp = client.post("/api/v1/crawl", json={
            "url": "https://example.com", "user_id": admin_user["id"],
        })
        assert resp.status_code == 403

    def test_in_header_without_the_secret(self, client, admin_user):
        headers = {"X-User-Id": admin_user["id"]}
        assert client.get("/api/v1/documents", headers=headers).status_code == 403
        headers["Authorization"] = "Bearer wrong-secret"
        assert client.get("/api/v1/documents", headers=headers).status_code == 403


class TestTrustedFrontend:
    """Next.js sends the shared secret and the id of the logged-in user."""

    def _headers(self, user_id):
        return {"Authorization": f"Bearer {TEST_ADMIN_SECRET}", "X-User-Id": user_id}

    def test_acts_with_the_users_own_role(self, client, admin_user, viewer_user):
        url = "/api/v1/documents/missing.pdf"
        assert client.delete(url, headers=self._headers(viewer_user["id"])).status_code == 403
        assert client.delete(url, headers=self._headers(admin_user["id"])).status_code == 404

    def test_secret_alone_is_not_a_user(self, client, admin_headers):
        assert client.get("/api/v1/documents", headers=admin_headers).status_code == 403

    def test_unknown_user_is_refused(self, client):
        assert client.get("/api/v1/documents", headers=self._headers("nope")).status_code == 403

    def test_empty_secret_never_matches(self, client, admin_user, monkeypatch):
        monkeypatch.setenv("INTERNAL_ADMIN_SECRET", "")
        headers = {"Authorization": "Bearer ", "X-User-Id": admin_user["id"]}
        assert client.get("/api/v1/documents", headers=headers).status_code == 403


class TestRoleComesFromTheDatabase:
    def test_token_of_a_deleted_user_stops_working(self, client, member_user):
        headers = auth(member_user)
        assert client.get("/api/v1/documents", headers=headers).status_code == 200
        db.delete_user(member_user["id"])
        assert client.get("/api/v1/documents", headers=headers).status_code == 403

    def test_role_claim_in_the_token_is_not_used(self, client, viewer_user, make_jwt):
        token = make_jwt(viewer_user["id"], "admin")
        resp = client.delete(
            "/api/v1/documents/a.pdf", headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 403


class TestChatLimitCannotBeReset:
    @pytest.fixture()
    def widget_headers(self, member_user):
        key = db.create_api_key(member_user["id"], "site")
        return {"X-Widget-Key": key["raw_key"]}

    def test_new_user_id_on_every_request(self, chat_client, widget_headers):
        """12 of 12 requests used to get through this way."""
        codes = [
            chat_client.post(
                CHAT, json={"question": "Hi", "user_id": f"visitor-{i}"},
                headers=widget_headers,
            ).status_code
            for i in range(12)
        ]
        assert codes == [200] * 5 + [429] * 7

    def test_forged_forwarded_for_is_ignored(self, chat_client, widget_headers):
        codes = [
            chat_client.post(
                CHAT, json={"question": "Hi"},
                headers={**widget_headers, "X-Forwarded-For": f"203.0.113.{i}"},
            ).status_code
            for i in range(6)
        ]
        assert codes[-1] == 429

    def test_behind_a_proxy_only_the_proxys_entry_counts(
        self, chat_client, widget_headers, monkeypatch,
    ):
        import api
        monkeypatch.setattr(api, "TRUSTED_PROXY_COUNT", 1)

        def ask(forged, real):
            headers = {**widget_headers, "X-Forwarded-For": f"{forged}, {real}"}
            return chat_client.post(CHAT, json={"question": "Hi"}, headers=headers).status_code

        codes = [ask(f"203.0.113.{i}", "198.51.100.1") for i in range(6)]
        assert codes == [200] * 5 + [429]
        # Another visitor of the same site still gets an answer.
        assert ask("203.0.113.1", "198.51.100.2") == 200

    def test_total_cap_for_one_key(self, chat_client, widget_headers, monkeypatch):
        import api
        monkeypatch.setattr(api, "TRUSTED_PROXY_COUNT", 1)
        monkeypatch.setattr(api, "WIDGET_KEY_LIMIT_PER_MINUTE", 3)
        codes = [
            chat_client.post(
                CHAT, json={"question": "Hi"},
                headers={**widget_headers, "X-Forwarded-For": f"198.51.100.{i}"},
            ).status_code
            for i in range(4)
        ]
        assert codes == [200, 200, 200, 429]

    def test_oversized_question_is_refused(self, chat_client, widget_headers):
        resp = chat_client.post(CHAT, json={"question": "x" * 4001}, headers=widget_headers)
        assert resp.status_code == 422


class TestUploadFilename:
    @pytest.fixture()
    def upload(self, client, admin_user, tmp_path, monkeypatch):
        import api
        docs = tmp_path / "docs"
        monkeypatch.setattr(api, "DOCS_PATH", docs)
        monkeypatch.setattr(api, "_ingest_pdf", lambda *args: None)

        def _upload(name):
            resp = client.post(
                "/api/v1/upload", headers=auth(admin_user),
                files={"file": (name, b"%PDF-1.4", "application/pdf")},
            )
            return resp.status_code, sorted(p.name for p in tmp_path.rglob("*.pdf"))

        return _upload

    @pytest.mark.parametrize("name", [
        "../escaped.pdf", "/tmp/escaped.pdf", "..\\escaped.pdf", "a/b.pdf", ".hidden.pdf",
    ])
    def test_path_in_the_name_is_refused(self, upload, name):
        assert upload(name) == (400, [])

    def test_ordinary_name_with_spaces_and_umlauts(self, upload):
        assert upload("Käyttöohje 2026 (v2).pdf") == (200, ["Käyttöohje 2026 (v2).pdf"])


class TestRegisterValidation:
    @pytest.mark.parametrize("field, value", [
        ("password", "short"), ("role", "superuser"), ("username", ""),
    ])
    def test_bad_value_is_refused(self, client, admin_headers, field, value):
        body = {"username": "new", "password": "long enough", "name": "New", field: value}
        resp = client.post("/api/v1/auth/register", headers=admin_headers, json=body)
        assert resp.status_code == 422
        assert len(db.list_users()) == 1
