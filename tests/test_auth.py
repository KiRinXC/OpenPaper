import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from openpaper.auth import clear_failures, issue_session, read_session
from openpaper.web import create_app


ROOT = Path(__file__).resolve().parents[1]


def _app(tmp_path: Path, password: str = "correct-password"):
    clear_failures()
    database_path = tmp_path / "openpaper.sqlite3"
    connection = sqlite3.connect(database_path)
    connection.executescript(
        """
        CREATE TABLE papers (
            dblp_key TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            venue TEXT NOT NULL,
            venue_name TEXT NOT NULL,
            area TEXT NOT NULL,
            tier TEXT NOT NULL,
            year INTEGER NOT NULL,
            publication_year INTEGER NOT NULL,
            event_year INTEGER,
            doi TEXT,
            dblp_url TEXT NOT NULL,
            toc_url TEXT,
            document_url TEXT,
            abstract TEXT,
            abstract_source TEXT,
            metadata_source TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            abstract_status TEXT NOT NULL DEFAULT 'pending',
            authors_json TEXT,
            author_names TEXT
        );
        """
    )
    connection.close()
    return create_app(
        database_path=database_path,
        frontend_path=tmp_path / "frontend",
        config_path=ROOT / "config" / "venues.json",
        auth_user="openpaper",
        auth_password=password,
        auth_secret="test-secret",
    )


def test_session_token_rejects_tampering() -> None:
    token = issue_session("openpaper", "test-secret", now=1_000)
    assert read_session(token, "test-secret", now=1_000) == "openpaper"
    assert read_session(token + "x", "test-secret", now=1_000) is None
    assert read_session(token, "other-secret", now=1_000) is None


def test_login_is_required_before_the_library(tmp_path: Path) -> None:
    client = TestClient(_app(tmp_path))

    assert client.get("/api/health").status_code == 200
    session = client.get("/api/auth/session")
    assert session.status_code == 200
    assert session.json() == {"enabled": True, "authenticated": False}
    assert client.get("/api/search").status_code == 401
    assert client.get("/api/favorites").status_code == 401

    rejected = client.post(
        "/api/auth/login",
        json={"username": "openpaper", "password": "wrong-password"},
    )
    assert rejected.status_code == 401
    assert client.get("/api/search").status_code == 401

    accepted = client.post(
        "/api/auth/login",
        json={"username": "openpaper", "password": "correct-password"},
    )
    assert accepted.status_code == 200
    assert accepted.json()["authenticated"] is True
    assert client.get("/api/auth/session").json()["authenticated"] is True
    assert client.get("/api/search").status_code != 401

    logged_out = client.post("/api/auth/logout")
    assert logged_out.status_code == 200
    assert client.get("/api/search").status_code == 401


def test_browser_form_login_redirects_with_cookie(tmp_path: Path) -> None:
    client = TestClient(_app(tmp_path))

    rejected = client.post(
        "/api/auth/login",
        data={"username": "openpaper", "password": "wrong-password"},
        follow_redirects=False,
    )
    assert rejected.status_code == 303
    assert rejected.headers["location"] == "/?login_error=credentials"

    accepted = client.post(
        "/api/auth/login",
        data={"username": "openpaper", "password": "correct-password"},
        follow_redirects=False,
    )
    assert accepted.status_code == 303
    assert accepted.headers["location"] == "/"
    assert "openpaper_session=" in accepted.headers["set-cookie"]
    assert client.get("/api/search").status_code != 401


def test_auth_stays_open_when_password_is_not_configured(tmp_path: Path) -> None:
    app = _app(tmp_path, password="")
    client = TestClient(app)
    session = client.get("/api/auth/session")
    assert session.json()["enabled"] is False
    assert client.get("/api/search").status_code != 401
