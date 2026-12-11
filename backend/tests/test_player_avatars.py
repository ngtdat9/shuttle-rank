"""Player avatar upload, serving, removal, and avatar_url validation."""

import os
import uuid
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import settings
from app.db.session import make_engine
from app.models.audit_log import AuditLog
from app.models.player_avatar import PlayerAvatar

JPEG = b"\xff\xd8\xff\xe0" + b"j" * 50
PNG = b"\x89PNG\r\n\x1a\n" + b"p" * 50
WEBP = b"RIFF\x10\x00\x00\x00WEBPVP8 " + b"w" * 50
Client = tuple[TestClient, sessionmaker[Session]]


def _h(**extra: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {settings.DEV_ADMIN_TOKEN}", **extra}


def _player(client: TestClient, name: str = "Amy") -> str:
    res = client.post("/api/v1/admin/players", json={"display_name": name}, headers=_h())
    assert res.status_code == 201
    return res.json()["id"]


def _put(client: TestClient, pid: str, data: bytes, ctype: str = "image/png", **kw):
    return client.put(
        f"/api/v1/admin/players/{pid}/avatar",
        content=data,
        headers=_h(**{"Content-Type": ctype}),
        **kw,
    )


@pytest.mark.parametrize(
    ("ctype", "data"),
    [("image/jpeg", JPEG), ("image/png", PNG), ("image/webp", WEBP)],
)
def test_upload_and_public_get(api_client: Client, ctype: str, data: bytes) -> None:
    client, _ = api_client
    pid = _player(client)
    res = _put(client, pid, data, ctype)
    assert res.status_code == 200
    url = res.json()["avatar_url"]
    assert url.startswith(f"/api/v1/players/{pid}/avatar?v=")
    got = client.get(url)
    assert got.status_code == 200
    assert got.content == data
    assert got.headers["content-type"] == ctype
    assert got.headers["x-content-type-options"] == "nosniff"
    assert got.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert got.headers["content-security-policy"] == "default-src 'none'"
    assert client.get(f"/api/v1/players/{pid}").json()["avatar_url"] == url


def test_replace_upserts(api_client: Client) -> None:
    client, factory = api_client
    pid = _player(client)
    assert _put(client, pid, PNG).status_code == 200
    assert _put(client, pid, JPEG, "image/jpeg").status_code == 200
    with factory() as db:
        rows = db.scalars(select(PlayerAvatar)).all()
        assert len(rows) == 1
        assert rows[0].content_type == "image/jpeg"
    assert client.get(f"/api/v1/players/{pid}/avatar").content == JPEG


def test_auth_required(api_client: Client) -> None:
    client, _ = api_client
    pid = _player(client)
    url = f"/api/v1/admin/players/{pid}/avatar"
    assert client.put(url, content=PNG, headers={"Content-Type": "image/png"}).status_code == 401
    assert client.delete(url).status_code == 401
    bad = {"Authorization": "Bearer wrong", "Content-Type": "image/png"}
    assert client.put(url, content=PNG, headers=bad).status_code in (401, 403)
    assert client.get(f"/api/v1/players/{pid}/avatar").status_code == 404


def test_too_large_by_header_and_body(api_client: Client) -> None:
    client, _ = api_client
    pid = _player(client)
    big = PNG + b"x" * 262144
    res = _put(client, pid, big)
    assert res.status_code == 413
    assert res.json()["error"]["code"] == "payload_too_large"
    exact = PNG + b"x" * (262144 - len(PNG))
    assert _put(client, pid, exact).status_code == 200


def test_body_check_without_header(api_client: Client) -> None:
    from app.services.player_service import set_player_avatar

    client, factory = api_client
    pid = _player(client)
    with factory() as db:
        from app.core.errors import AppError

        with pytest.raises(AppError) as exc:
            set_player_avatar(
                db, uuid.UUID(pid), content_type="image/png", data=PNG + b"x" * 262144, actor="a"
            )
        assert exc.value.status_code == 413


def test_header_check_runs_before_body(api_client: Client) -> None:
    from app.core.errors import AppError
    from app.services.player_service import check_avatar_declared_length

    with pytest.raises(AppError) as exc:
        check_avatar_declared_length("262145")
    assert exc.value.status_code == 413
    check_avatar_declared_length("262144")
    check_avatar_declared_length(None)
    check_avatar_declared_length("abc")


def test_validation_errors(api_client: Client) -> None:
    client, _ = api_client
    pid = _player(client)
    empty = _put(client, pid, b"")
    assert empty.status_code == 422
    assert empty.json()["error"]["code"] == "business_rule_violation"
    assert _put(client, pid, PNG, "image/jpeg").status_code == 422
    assert _put(client, pid, JPEG, "image/png").status_code == 422
    assert _put(client, pid, b"RIFF\x00\x00\x00\x00WAVEdata", "image/webp").status_code == 422
    wrong = _put(client, pid, PNG, "image/gif")
    assert wrong.status_code == 415
    assert wrong.json()["error"]["code"] == "unsupported_media_type"
    assert _put(client, pid, PNG, "application/json").status_code == 415
    assert client.get(f"/api/v1/players/{pid}/avatar").status_code == 404


def test_unknown_player(api_client: Client) -> None:
    client, _ = api_client
    missing = str(uuid.uuid4())
    res = _put(client, missing, PNG)
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "not_found"
    assert client.delete(f"/api/v1/admin/players/{missing}/avatar", headers=_h()).status_code == 404
    got = client.get(f"/api/v1/players/{missing}/avatar")
    assert got.status_code == 404
    assert got.json()["error"]["code"] == "not_found"


def test_inactive_player_can_have_avatar(api_client: Client) -> None:
    client, _ = api_client
    pid = _player(client)
    client.delete(f"/api/v1/admin/players/{pid}", headers=_h())
    assert _put(client, pid, PNG).status_code == 200


def test_delete_clears_and_is_idempotent(api_client: Client) -> None:
    client, factory = api_client
    pid = _player(client)
    url = f"/api/v1/admin/players/{pid}/avatar"
    _put(client, pid, PNG)
    res = client.delete(url, headers=_h())
    assert res.status_code == 200
    assert res.json()["avatar_url"] is None
    assert client.get(f"/api/v1/players/{pid}/avatar").status_code == 404
    again = client.delete(url, headers=_h())
    assert again.status_code == 200
    with factory() as db:
        actions = [a.action for a in db.scalars(select(AuditLog).order_by(AuditLog.created_at))]
    assert actions.count("player.avatar_remove") == 2


def test_audit_entries(api_client: Client) -> None:
    client, factory = api_client
    pid = _player(client)
    _put(client, pid, PNG)
    with factory() as db:
        row = db.scalars(select(AuditLog).where(AuditLog.action == "player.avatar_upload")).one()
        assert row.entity_id == pid
        assert row.actor_id == "dev-admin"
        assert row.after_data["content_type"] == "image/png"
        assert row.after_data["size"] == len(PNG)
        assert "data" not in row.after_data


def test_patch_external_url_or_null_removes_blob(api_client: Client) -> None:
    client, factory = api_client
    pid = _player(client)
    _put(client, pid, PNG)
    res = client.patch(
        f"/api/v1/admin/players/{pid}",
        json={"avatar_url": "https://example.com/a.png"},
        headers=_h(),
    )
    assert res.status_code == 200
    assert client.get(f"/api/v1/players/{pid}/avatar").status_code == 404
    _put(client, pid, PNG)
    client.patch(f"/api/v1/admin/players/{pid}", json={"avatar_url": None}, headers=_h())
    with factory() as db:
        assert db.scalars(select(PlayerAvatar)).first() is None


def test_patch_other_fields_or_own_path_keeps_blob(api_client: Client) -> None:
    client, _ = api_client
    pid = _player(client)
    url = _put(client, pid, PNG).json()["avatar_url"]
    client.patch(f"/api/v1/admin/players/{pid}", json={"display_name": "Amy2"}, headers=_h())
    assert client.get(f"/api/v1/players/{pid}/avatar").status_code == 200
    res = client.patch(f"/api/v1/admin/players/{pid}", json={"avatar_url": url}, headers=_h())
    assert res.status_code == 200
    assert client.get(f"/api/v1/players/{pid}/avatar").status_code == 200


@pytest.mark.parametrize(
    "bad",
    [
        "javascript:alert(1)",
        "data:image/png;base64,AAAA",
        "ftp://example.com/a.png",
        "/etc/passwd",
        "/api/v1/players/not-a-uuid/avatar?v=1",
        f"/api/v1/players/{uuid.uuid4()}/avatar?v=1",
        "//evil.com/a.png",
    ],
)
def test_avatar_url_validation_rejects(api_client: Client, bad: str) -> None:
    client, _ = api_client
    pid = _player(client)
    res = client.patch(f"/api/v1/admin/players/{pid}", json={"avatar_url": bad}, headers=_h())
    assert res.status_code == 422
    created = client.post(
        "/api/v1/admin/players", json={"display_name": "Zed", "avatar_url": bad}, headers=_h()
    )
    assert created.status_code == 422


def test_own_upload_path_rejected_on_create_accepted_on_patch(api_client: Client) -> None:
    client, _ = api_client
    pid = _player(client)
    own = f"/api/v1/players/{pid}/avatar?v=123"
    assert (
        client.patch(
            f"/api/v1/admin/players/{pid}", json={"avatar_url": own}, headers=_h()
        ).status_code
        == 200
    )
    created = client.post(
        "/api/v1/admin/players", json={"display_name": "Zed", "avatar_url": own}, headers=_h()
    )
    assert created.status_code == 422
    blank = client.patch(f"/api/v1/admin/players/{pid}", json={"avatar_url": "  "}, headers=_h())
    assert blank.json()["avatar_url"] is None


def test_migration_creates_and_drops_table(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backend = Path(__file__).resolve().parents[1]
    url = f"sqlite:///{tmp_path / 'm.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    config = Config(str(backend / "alembic.ini"))
    config.set_main_option("script_location", str(backend / "migrations"))
    config.set_main_option("sqlalchemy.url", url)
    command.upgrade(config, "head")
    engine = make_engine(url)
    try:
        cols = {c["name"] for c in inspect(engine).get_columns("player_avatars")}
        assert cols == {"player_id", "content_type", "data", "updated_at"}
    finally:
        engine.dispose()
    command.downgrade(config, "f333d470133c")
    engine = make_engine(url)
    try:
        assert "player_avatars" not in inspect(engine).get_table_names()
    finally:
        engine.dispose()
    assert os.path.exists(tmp_path / "m.db")
