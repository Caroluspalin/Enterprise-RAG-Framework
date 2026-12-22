"""Tests for authentication endpoints (POST /api/auth/login, /api/auth/register)."""

import db


class TestLogin:
    def test_login_seeded_admin(self, client, admin_password):
        resp = client.post("/api/v1/auth/login", json={
            "username": "admin",
            "password": admin_password,
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["username"] == "admin"
        assert data["role"] == "admin"
        assert "password_hash" not in data

    def test_login_wrong_password(self, client):
        resp = client.post("/api/v1/auth/login", json={
            "username": "admin",
            "password": "wrong",
        })
        assert resp.status_code == 401

    def test_login_nonexistent_user(self, client):
        resp = client.post("/api/v1/auth/login", json={
            "username": "ghost",
            "password": "anything",
        })
        assert resp.status_code == 401


class TestRegister:
    def test_register_new_user(self, client, admin_headers):
        resp = client.post("/api/v1/auth/register", headers=admin_headers, json={
            "username": "newuser",
            "password": "securepass",
            "name": "New User",
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["username"] == "newuser"
        assert data["role"] == "member"

    def test_register_duplicate_username(self, client, admin_headers):
        resp = client.post("/api/v1/auth/register", headers=admin_headers, json={
            "username": "admin",
            "password": "whatever",
            "name": "Duplicate",
        })
        assert resp.status_code == 409

    def test_register_without_secret_creates_nobody(self, client):
        resp = client.post("/api/v1/auth/register", json={
            "username": "intruder",
            "password": "securepass",
            "name": "Intruder",
            "role": "admin",
        })
        assert resp.status_code == 401
        assert db.get_user_by_username("intruder") is None

    def test_register_with_wrong_secret_creates_nobody(self, client):
        resp = client.post(
            "/api/v1/auth/register",
            headers={"Authorization": "Bearer wrong-secret"},
            json={"username": "intruder", "password": "securepass", "name": "Intruder"},
        )
        assert resp.status_code == 401
        assert db.get_user_by_username("intruder") is None

    def test_register_admin_with_secret(self, client, admin_headers):
        resp = client.post("/api/v1/auth/register", headers=admin_headers, json={
            "username": "second-admin",
            "password": "securepass",
            "name": "Second Admin",
            "role": "admin",
        })
        assert resp.status_code == 200
        assert db.get_user_by_username("second-admin")["role"] == "admin"


class TestAnalyticsAuth:
    def test_analytics_without_secret_is_rejected(self, client):
        session = db.create_session("someone")
        db.add_message(session["id"], "user", "a private question")
        resp = client.get("/api/v1/analytics")
        assert resp.status_code == 401
        assert "a private question" not in resp.text

    def test_analytics_with_secret(self, client, admin_headers):
        session = db.create_session("someone")
        db.add_message(session["id"], "user", "a private question")
        resp = client.get("/api/v1/analytics", headers=admin_headers)
        assert resp.status_code == 200
        assert resp.json()["recent_questions"][0]["question"] == "a private question"
