from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from openpaper.publications import ensure_publication_schema


class FavoriteError(RuntimeError):
    """Raised when a favorite mutation is invalid."""


class FavoritePaperNotFound(FavoriteError):
    """Raised when a favorite references an unknown paper."""


DEFAULT_FOLDER_ID = "default"
DEFAULT_FOLDER_NAME = "默认收藏夹"
MAX_FOLDER_NAME_LENGTH = 80


def ensure_favorite_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS favorite_folders (
            folder_id TEXT PRIMARY KEY,
            name TEXT NOT NULL UNIQUE,
            is_default INTEGER NOT NULL DEFAULT 0
                CHECK (is_default IN (0, 1)),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS favorites (
            paper_id TEXT PRIMARY KEY,
            created_at TEXT NOT NULL,
            folder_id TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_favorites_created
        ON favorites (created_at DESC, paper_id);
        """
    )
    columns = {
        row[1]
        for row in connection.execute("PRAGMA table_info(favorites)")
    }
    if "folder_id" not in columns:
        connection.execute("ALTER TABLE favorites ADD COLUMN folder_id TEXT")
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_favorites_folder_created
        ON favorites (folder_id, created_at DESC, paper_id)
        """
    )
    now = datetime.now(timezone.utc).isoformat()
    connection.execute(
        """
        INSERT OR IGNORE INTO favorite_folders
            (folder_id, name, is_default, created_at, updated_at)
        VALUES (?, ?, 1, ?, ?)
        """,
        (DEFAULT_FOLDER_ID, DEFAULT_FOLDER_NAME, now, now),
    )
    connection.execute(
        "UPDATE favorites SET folder_id = ? WHERE folder_id IS NULL",
        (DEFAULT_FOLDER_ID,),
    )


def get_favorite_folders(database_path: Path) -> list[dict[str, Any]]:
    connection = sqlite3.connect(database_path, timeout=30)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            ensure_publication_schema(connection)
            ensure_favorite_schema(connection)
        rows = connection.execute(
            """
            SELECT f.folder_id, f.name, f.is_default,
                   f.created_at, f.updated_at, COUNT(v.paper_id) AS paper_count
            FROM favorite_folders AS f
            LEFT JOIN favorites AS v ON v.folder_id = f.folder_id
            GROUP BY f.folder_id, f.name, f.is_default,
                     f.created_at, f.updated_at
            ORDER BY f.is_default DESC, f.created_at, f.folder_id
            """
        ).fetchall()
        return [_serialize_folder(row) for row in rows]
    finally:
        connection.close()


def create_favorite_folder(database_path: Path, name: str) -> dict[str, Any]:
    normalized = _normalize_folder_name(name)
    folder_id = f"folder_{uuid4().hex}"
    now = datetime.now(timezone.utc).isoformat()
    connection = sqlite3.connect(database_path, timeout=30)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            ensure_publication_schema(connection)
            ensure_favorite_schema(connection)
            try:
                connection.execute(
                    """
                    INSERT INTO favorite_folders
                        (folder_id, name, is_default, created_at, updated_at)
                    VALUES (?, ?, 0, ?, ?)
                    """,
                    (folder_id, normalized, now, now),
                )
            except sqlite3.IntegrityError as exc:
                raise FavoriteError("favorite folder name already exists") from exc
        row = connection.execute(
            "SELECT *, 0 AS paper_count FROM favorite_folders WHERE folder_id = ?",
            (folder_id,),
        ).fetchone()
        assert row is not None
        return _serialize_folder(row)
    finally:
        connection.close()


def rename_favorite_folder(
    database_path: Path,
    folder_id: str,
    name: str,
) -> dict[str, Any]:
    normalized = _normalize_folder_name(name)
    connection = sqlite3.connect(database_path, timeout=30)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            ensure_publication_schema(connection)
            ensure_favorite_schema(connection)
            row = _folder_row(connection, folder_id)
            if row is None:
                raise FavoriteError("favorite folder not found")
            if int(row["is_default"]):
                raise FavoriteError("the default favorite folder cannot be renamed")
            try:
                connection.execute(
                    "UPDATE favorite_folders SET name = ?, updated_at = ? WHERE folder_id = ?",
                    (normalized, datetime.now(timezone.utc).isoformat(), folder_id),
                )
            except sqlite3.IntegrityError as exc:
                raise FavoriteError("favorite folder name already exists") from exc
        row = connection.execute(
            """
            SELECT f.*, COUNT(v.paper_id) AS paper_count
            FROM favorite_folders AS f
            LEFT JOIN favorites AS v ON v.folder_id = f.folder_id
            WHERE f.folder_id = ?
            GROUP BY f.folder_id
            """,
            (folder_id,),
        ).fetchone()
        assert row is not None
        return _serialize_folder(row)
    finally:
        connection.close()


def delete_favorite_folder(database_path: Path, folder_id: str) -> dict[str, Any]:
    connection = sqlite3.connect(database_path, timeout=30)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            ensure_publication_schema(connection)
            ensure_favorite_schema(connection)
            row = _folder_row(connection, folder_id)
            if row is None:
                raise FavoriteError("favorite folder not found")
            if int(row["is_default"]):
                raise FavoriteError("the default favorite folder cannot be deleted")
            moved = connection.execute(
                "UPDATE favorites SET folder_id = ? WHERE folder_id = ?",
                (DEFAULT_FOLDER_ID, folder_id),
            ).rowcount
            connection.execute(
                "DELETE FROM favorite_folders WHERE folder_id = ?",
                (folder_id,),
            )
        return {
            "folder_id": folder_id,
            "moved_to_folder_id": DEFAULT_FOLDER_ID,
            "moved_count": moved,
        }
    finally:
        connection.close()


def set_favorite(
    database_path: Path,
    paper_id: str,
    *,
    favorite: bool,
    folder_id: str | None = None,
) -> dict[str, Any]:
    normalized = paper_id.strip()
    if not normalized:
        raise FavoriteError("paper_id must not be empty")
    connection = sqlite3.connect(database_path, timeout=30)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            ensure_publication_schema(connection)
            ensure_favorite_schema(connection)
            from openpaper.catalog import resolve_paper_id
            normalized = resolve_paper_id(connection, normalized) or normalized
            exists = connection.execute(
                "SELECT 1 FROM papers WHERE paper_id = ? AND is_in_scope=1 AND record_type IN ('research','position')",
                (normalized,),
            ).fetchone()
            if exists is None:
                raise FavoritePaperNotFound(
                    f"paper not found: {normalized}"
                )
            if favorite:
                selected_folder = folder_id or DEFAULT_FOLDER_ID
                folder = _folder_row(connection, selected_folder)
                if folder is None:
                    raise FavoriteError("favorite folder not found")
                connection.execute(
                    """
                    INSERT INTO favorites (paper_id, created_at, folder_id)
                    VALUES (?, ?, ?)
                    ON CONFLICT(paper_id) DO UPDATE SET folder_id = excluded.folder_id
                    """,
                    (
                        normalized,
                        datetime.now(timezone.utc).isoformat(),
                        selected_folder,
                    ),
                )
            else:
                connection.execute(
                    "DELETE FROM favorites WHERE paper_id = ?",
                    (normalized,),
                )
        return {
            "paper_id": normalized,
            "is_favorite": favorite,
            "favorite_folder_id": (
                selected_folder if favorite else None
            ),
            "favorite_folder_name": (
                str(folder["name"]) if favorite else None
            ),
        }
    finally:
        connection.close()


def _normalize_folder_name(name: str) -> str:
    normalized = " ".join(str(name).split())
    if not normalized:
        raise FavoriteError("favorite folder name must not be empty")
    if len(normalized) > MAX_FOLDER_NAME_LENGTH:
        raise FavoriteError(
            f"favorite folder name must be at most {MAX_FOLDER_NAME_LENGTH} characters"
        )
    if normalized == DEFAULT_FOLDER_NAME:
        raise FavoriteError("favorite folder name is reserved")
    return normalized


def _folder_row(
    connection: sqlite3.Connection,
    folder_id: str,
) -> sqlite3.Row | None:
    return connection.execute(
        "SELECT * FROM favorite_folders WHERE folder_id = ?",
        (str(folder_id).strip(),),
    ).fetchone()


def _serialize_folder(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "folder_id": row["folder_id"],
        "name": row["name"],
        "is_default": bool(row["is_default"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "paper_count": int(row["paper_count"] or 0),
    }
