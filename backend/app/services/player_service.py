"""Player create, update, and deactivate. Ratings are never written here.

Public functions commit on success and roll back on failure. ``_create_player``,
``_update_player``, and ``_deactivate_player`` do the work and flush without
committing, so another service can include a player write in a larger
transaction. See the convention at the top of ``match_service``.
"""

import re
import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import AppError, BusinessRuleError, ConflictError, NotFoundError
from app.db.types import utcnow
from app.models.player import Player
from app.models.player_avatar import PlayerAvatar
from app.schemas.players import PlayerListItem, PlayerListResponse, PlayerProfile
from app.services.audit import write_audit
from app.services.elo import STARTING_RATING
from app.services.monthly_service import get_player_monthly
from app.services.ranking_service import compute_standings, load_player_stats
from app.services.serialize import player_summary
from app.services.transactions import transaction

_UNSET: Any = object()
_MAX_NAME = 50
_MAX_AVATAR = 2048
MAX_AVATAR_BYTES = 262144
_AVATAR_TYPES = ("image/jpeg", "image/png", "image/webp")
_UPLOAD_PATH = re.compile(r"^/api/v1/players/([0-9a-fA-F-]{36})/avatar\?v=[0-9]+$")


def create_player(
    db: Session,
    *,
    display_name: str,
    actor: str,
    avatar_url: str | None = None,
) -> Player:
    """Create a player at the starting rating. Names are unique ignoring case."""
    with transaction(db):
        player = _create_player(
            db,
            display_name=display_name,
            actor=actor,
            avatar_url=avatar_url,
        )
    db.refresh(player)
    return player


def _create_player(
    db: Session,
    *,
    display_name: str,
    actor: str,
    avatar_url: str | None = None,
) -> Player:
    """Insert a player and flush. Does not commit or roll back."""
    actor_id = _require_actor(actor)
    name = _clean_name(display_name)
    avatar = _clean_avatar(avatar_url, None)
    _ensure_name_available(db, name)
    player = Player(
        display_name=name,
        avatar_url=avatar,
        current_rating=STARTING_RATING,
        highest_rating=STARTING_RATING,
        is_active=True,
    )
    db.add(player)
    try:
        db.flush()
    except IntegrityError as exc:
        raise ConflictError("A player with this name already exists") from exc
    write_audit(
        db,
        actor_id=actor_id,
        action="player.create",
        entity_type="player",
        entity_id=player.id,
        before_data=None,
        after_data=_snapshot(player),
    )
    db.flush()
    return player


def update_player(
    db: Session,
    player_id: uuid.UUID,
    *,
    actor: str,
    display_name: Any = _UNSET,
    avatar_url: Any = _UNSET,
    is_active: Any = _UNSET,
) -> Player:
    """Change name, avatar, or active flag. Omitted arguments are left as they are."""
    with transaction(db):
        player = _update_player(
            db,
            player_id,
            actor=actor,
            display_name=display_name,
            avatar_url=avatar_url,
            is_active=is_active,
        )
    db.refresh(player)
    return player


def _update_player(
    db: Session,
    player_id: uuid.UUID,
    *,
    actor: str,
    display_name: Any = _UNSET,
    avatar_url: Any = _UNSET,
    is_active: Any = _UNSET,
) -> Player:
    """Update a player and flush. Does not commit or roll back."""
    actor_id = _require_actor(actor)
    if display_name is _UNSET and avatar_url is _UNSET and is_active is _UNSET:
        raise BusinessRuleError("No player changes were provided")
    player = _get_player(db, player_id)
    before = _snapshot(player)
    if display_name is not _UNSET:
        name = _clean_name(display_name)
        _ensure_name_available(db, name, exclude_id=player.id)
        player.display_name = name
    if avatar_url is not _UNSET:
        new_avatar = _clean_avatar(avatar_url, player.id)
        player.avatar_url = new_avatar
        if not _is_own_upload_path(new_avatar, player.id):
            _delete_avatar_row(db, player.id)
    if is_active is not _UNSET:
        if not isinstance(is_active, bool):
            raise BusinessRuleError("is_active must be true or false")
        player.is_active = is_active
    try:
        db.flush()
    except IntegrityError as exc:
        raise ConflictError("A player with this name already exists") from exc
    write_audit(
        db,
        actor_id=actor_id,
        action="player.update",
        entity_type="player",
        entity_id=player.id,
        before_data=before,
        after_data=_snapshot(player),
    )
    db.flush()
    return player


def deactivate_player(db: Session, player_id: uuid.UUID, *, actor: str) -> Player:
    """Mark a player inactive. History and ratings stay. The row is not deleted."""
    with transaction(db):
        player = _deactivate_player(db, player_id, actor=actor)
    db.refresh(player)
    return player


def _deactivate_player(db: Session, player_id: uuid.UUID, *, actor: str) -> Player:
    """Deactivate a player and flush. Does not commit or roll back."""
    actor_id = _require_actor(actor)
    player = _get_player(db, player_id)
    before = _snapshot(player)
    player.is_active = False
    db.flush()
    write_audit(
        db,
        actor_id=actor_id,
        action="player.deactivate",
        entity_type="player",
        entity_id=player.id,
        before_data=before,
        after_data=_snapshot(player),
    )
    db.flush()
    return player


def list_players(
    db: Session,
    *,
    include_inactive: bool = False,
    search: str | None = None,
) -> PlayerListResponse:
    """Directory ordered by the active-player rank. Inactive players have a null rank."""
    standings = compute_standings(db, include_inactive=False)
    rank_by_id = {row.player.id: row.rank for row in standings}
    players = [row.player for row in standings]
    if include_inactive:
        inactive = list(db.scalars(select(Player).where(Player.is_active.is_(False))).all())
        inactive.sort(key=lambda player: (player.display_name.casefold(), player.display_name))
        players.extend(inactive)
    needle = (search or "").strip().casefold()
    if needle:
        players = [player for player in players if needle in player.display_name.casefold()]

    stats_by_id = load_player_stats(db)
    items: list[PlayerListItem] = []
    for player in players:
        stats = stats_by_id[player.id]
        summary = player_summary(player)
        items.append(
            PlayerListItem(
                **summary.model_dump(),
                highest_rating=player.highest_rating,
                rank=rank_by_id.get(player.id) if player.is_active else None,
                matches_played=stats.matches_played,
                wins=stats.wins,
                losses=stats.losses,
                win_rate=stats.win_rate,
            )
        )
    return PlayerListResponse(items=items)


def get_player_profile(db: Session, player_id: uuid.UUID) -> PlayerProfile:
    player = _get_player(db, player_id)
    rank = None
    if player.is_active:
        for row in compute_standings(db, include_inactive=False):
            if row.player.id == player.id:
                rank = row.rank
                break
    stats = load_player_stats(db)[player.id].as_schema()
    summary = player_summary(player)
    return PlayerProfile(
        **summary.model_dump(),
        highest_rating=player.highest_rating,
        rank=rank,
        stats=stats,
        created_at=player.created_at,
        updated_at=player.updated_at,
    )


def get_player_or_404(db: Session, player_id: uuid.UUID) -> Player:
    return _get_player(db, player_id)


def player_monthly_items(db: Session, player_id: uuid.UUID):
    _get_player(db, player_id)
    return get_player_monthly(db, player_id)


def _get_player(db: Session, player_id: uuid.UUID) -> Player:
    player = db.get(Player, player_id)
    if player is None:
        raise NotFoundError("Player not found")
    return player


def _ensure_name_available(
    db: Session,
    name: str,
    exclude_id: uuid.UUID | None = None,
) -> None:
    statement = select(Player.id).where(func.lower(Player.display_name) == name.casefold())
    if exclude_id is not None:
        statement = statement.where(Player.id != exclude_id)
    if db.scalar(statement.limit(1)) is not None:
        raise ConflictError("A player with this name already exists")


def _clean_name(display_name: str) -> str:
    if not isinstance(display_name, str):
        raise BusinessRuleError("Display name must be a string")
    name = display_name.strip()
    if not 1 <= len(name) <= _MAX_NAME:
        raise BusinessRuleError("Display name must be between 1 and 50 characters")
    return name


def _clean_avatar(avatar_url: str | None, player_id: uuid.UUID | None) -> str | None:
    """Accept null/empty, an http(s) URL, or the player's own upload path."""
    if avatar_url is None:
        return None
    if not isinstance(avatar_url, str):
        raise BusinessRuleError("Avatar URL must be a string")
    cleaned = avatar_url.strip()
    if not cleaned:
        return None
    if len(cleaned) > _MAX_AVATAR:
        raise BusinessRuleError("Avatar URL is too long")
    lowered = cleaned.lower()
    if lowered.startswith(("http://", "https://")):
        return cleaned
    if _is_own_upload_path(cleaned, player_id):
        return cleaned
    raise BusinessRuleError("Avatar URL must start with http:// or https://")


def _is_own_upload_path(avatar_url: str | None, player_id: uuid.UUID | None) -> bool:
    if avatar_url is None or player_id is None:
        return False
    match = _UPLOAD_PATH.match(avatar_url)
    return match is not None and match.group(1).lower() == str(player_id)


def _delete_avatar_row(db: Session, player_id: uuid.UUID) -> bool:
    row = db.get(PlayerAvatar, player_id)
    if row is None:
        return False
    db.delete(row)
    db.flush()
    return True


def _detect_image_type(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(data) >= 12 and data[0:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def check_avatar_declared_length(content_length: str | None) -> None:
    """Reject an oversized upload from its Content-Length header before reading it."""
    if content_length is None:
        return
    try:
        declared = int(content_length)
    except ValueError:
        return
    if declared > MAX_AVATAR_BYTES:
        raise _too_large()


def _too_large() -> AppError:
    return AppError(
        413,
        "payload_too_large",
        f"Avatar must be at most {MAX_AVATAR_BYTES} bytes",
    )


def set_player_avatar(
    db: Session,
    player_id: uuid.UUID,
    *,
    content_type: str | None,
    data: bytes,
    actor: str,
) -> Player:
    """Store or replace the player's uploaded avatar and point avatar_url at it."""
    actor_id = _require_actor(actor)
    declared = (content_type or "").split(";", 1)[0].strip().lower()
    if declared not in _AVATAR_TYPES:
        raise AppError(
            415,
            "unsupported_media_type",
            "Content-Type must be image/jpeg, image/png or image/webp",
        )
    if len(data) > MAX_AVATAR_BYTES:
        raise _too_large()
    if not data:
        raise BusinessRuleError("Avatar body is empty")
    if _detect_image_type(data) != declared:
        raise BusinessRuleError("Image content does not match the declared Content-Type")
    with transaction(db):
        player = _get_player(db, player_id)
        before = _snapshot(player)
        now = utcnow()
        row = db.get(PlayerAvatar, player.id)
        if row is None:
            db.add(
                PlayerAvatar(player_id=player.id, content_type=declared, data=data, updated_at=now)
            )
        else:
            row.content_type = declared
            row.data = data
            row.updated_at = now
        player.avatar_url = f"/api/v1/players/{player.id}/avatar?v={int(now.timestamp())}"
        db.flush()
        write_audit(
            db,
            actor_id=actor_id,
            action="player.avatar_upload",
            entity_type="player",
            entity_id=player.id,
            before_data=before,
            after_data={
                **_snapshot(player),
                "content_type": declared,
                "size": len(data),
            },
        )
        db.flush()
    db.refresh(player)
    return player


def remove_player_avatar(db: Session, player_id: uuid.UUID, *, actor: str) -> Player:
    """Delete the stored avatar (if any) and clear avatar_url. Idempotent."""
    actor_id = _require_actor(actor)
    with transaction(db):
        player = _get_player(db, player_id)
        before = _snapshot(player)
        _delete_avatar_row(db, player.id)
        player.avatar_url = None
        db.flush()
        write_audit(
            db,
            actor_id=actor_id,
            action="player.avatar_remove",
            entity_type="player",
            entity_id=player.id,
            before_data=before,
            after_data=_snapshot(player),
        )
        db.flush()
    db.refresh(player)
    return player


def get_player_avatar(db: Session, player_id: uuid.UUID) -> tuple[str, bytes]:
    """Stored (content_type, bytes) or NotFoundError."""
    row = db.get(PlayerAvatar, player_id)
    if row is None:
        raise NotFoundError("Avatar not found")
    return row.content_type, row.data


def _require_actor(actor: str) -> str:
    if not isinstance(actor, str) or not actor.strip():
        raise BusinessRuleError("Actor is required")
    return actor.strip()


def _snapshot(player: Player) -> dict[str, Any]:
    return {
        "id": player.id,
        "display_name": player.display_name,
        "avatar_url": player.avatar_url,
        "is_active": player.is_active,
        "current_rating": player.current_rating,
        "highest_rating": player.highest_rating,
    }
