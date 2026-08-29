from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from openpaper.publications import ensure_publication_schema


class FavoriteError(RuntimeError):
    """Raised when a favorite mutation is invalid."""


class FavoritePaperNotFound(FavoriteError):
    """Raised when a favorite references an unknown paper."""


def ensure_favorite_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS favorites (
            paper_id TEXT PRIMARY KEY,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_favorites_created
        ON favorites (created_at DESC, paper_id);
        """
    )


def set_favorite(
    database_path: Path,
    paper_id: str,
    *,
    favorite: bool,
) -> dict[str, Any]:
    normalized = paper_id.strip()
    if not normalized:
        raise FavoriteError("paper_id must not be empty")
    connection = sqlite3.connect(database_path, timeout=30)
    try:
        with connection:
            ensure_publication_schema(connection)
            ensure_favorite_schema(connection)
            exists = connection.execute(
                "SELECT 1 FROM papers WHERE paper_id = ?",
                (normalized,),
            ).fetchone()
            if exists is None:
                raise FavoritePaperNotFound(
                    f"paper not found: {normalized}"
                )
            if favorite:
                connection.execute(
                    """
                    INSERT OR IGNORE INTO favorites (paper_id, created_at)
                    VALUES (?, ?)
                    """,
                    (
                        normalized,
                        datetime.now(timezone.utc).isoformat(),
                    ),
                )
            else:
                connection.execute(
                    "DELETE FROM favorites WHERE paper_id = ?",
                    (normalized,),
                )
        return {"paper_id": normalized, "is_favorite": favorite}
    finally:
        connection.close()
