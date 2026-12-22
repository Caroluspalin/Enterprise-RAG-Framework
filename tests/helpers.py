"""Small helpers shared by the test modules."""


def auth(user: dict | str) -> dict[str, str]:
    """Return headers that prove the request comes from this user."""
    import db
    from jwt_auth import make_access_token

    if isinstance(user, str):
        user = db.get_user_by_id(user)
    token = make_access_token(user["id"], user["role"])
    return {"Authorization": f"Bearer {token}"}
