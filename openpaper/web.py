from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from urllib.parse import parse_qs, unquote

try:
    from fastapi import Request
except ImportError:  # create_app reports a friendly install error later
    Request = None  # type: ignore[misc, assignment]

from openpaper.auth import (
    SESSION_COOKIE,
    SESSION_TTL_SECONDS,
    auth_settings,
    clear_failures,
    client_address,
    is_limited,
    issue_session,
    read_session,
    register_failure,
    values_match,
)

from openpaper.search import (
    SearchError,
    get_favorite_papers,
    get_paper,
    get_random_paper,
    get_search_facets,
    search_papers,
)
from openpaper.favorites import (
    FavoriteError,
    FavoritePaperNotFound,
    create_favorite_folder,
    delete_favorite_folder,
    get_favorite_folders,
    rename_favorite_folder,
    set_favorite,
)
from openpaper.settings import (
    SettingsError,
    ensure_system_schema,
    get_daily_update_digest,
    get_job_status,
    get_system_settings,
    request_job,
    update_system_settings,
)


DEFAULT_DATABASE_PATH = Path("data/papers/openpaper.sqlite3")
DEFAULT_FRONTEND_PATH = Path("frontend/dist")
DEFAULT_CONFIG_PATH = Path("config/venues.json")


def create_app(
    *,
    database_path: Path = DEFAULT_DATABASE_PATH,
    frontend_path: Path = DEFAULT_FRONTEND_PATH,
    config_path: Path = DEFAULT_CONFIG_PATH,
    auth_user: str | None = None,
    auth_password: str | None = None,
    auth_secret: str | None = None,
):
    try:
        from fastapi import FastAPI, HTTPException, Query, Request
        from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
        from fastapi.staticfiles import StaticFiles
    except ImportError as exc:
        raise RuntimeError(
            "FastAPI is not installed; run "
            "`python -m pip install -r requirements.txt`"
        ) from exc

    app = FastAPI(
        title="OpenPaper",
        description="Local API for the OpenPaper research library.",
        version="0.2.0",
    )
    ensure_system_schema(database_path, config_path)
    resolved_user, resolved_password, resolved_secret, auth_enabled = auth_settings(
        auth_user,
        auth_password,
        auth_secret,
    )
    public_api = {
        "/api/health",
        "/api/auth/login",
        "/api/auth/session",
        "/api/auth/logout",
    }

    @app.middleware("http")
    async def require_login(request: Request, call_next):
        path = request.url.path
        if auth_enabled and path.startswith("/api/") and path not in public_api:
            username = read_session(
                request.cookies.get(SESSION_COOKIE, ""),
                resolved_secret,
            )
            if username is None:
                return JSONResponse(
                    status_code=401,
                    content={"detail": "需要登录"},
                )
        return await call_next(request)

    def request_address(request: Request) -> str:
        fallback = request.client.host if request.client is not None else "unknown"
        return client_address(request.headers.get("x-forwarded-for"), fallback)

    def cookie_is_secure(request: Request) -> bool:
        forwarded = request.headers.get("x-forwarded-proto", "")
        scheme = forwarded.split(",")[0].strip() if forwarded else request.url.scheme
        return scheme.lower() == "https"

    def favorite_response(
        paper_id: str,
        *,
        favorite: bool,
        folder_id: str | None = None,
    ):
        try:
            return set_favorite(
                database_path,
                paper_id,
                favorite=favorite,
                folder_id=folder_id,
            )
        except FavoritePaperNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except FavoriteError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except sqlite3.Error as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.get("/api/health")
    def health() -> dict[str, str]:
        try:
            with closing(sqlite3.connect(
                f"{database_path.resolve().as_uri()}?mode=ro",
                uri=True,
                timeout=2,
            )) as connection:
                connection.execute("SELECT dblp_key FROM papers LIMIT 1").fetchone()
                row = connection.execute(
                    "SELECT settings_id FROM system_settings WHERE settings_id = 1"
                ).fetchone()
                if row is None:
                    raise sqlite3.DatabaseError("system settings are missing")
        except sqlite3.Error:
            return JSONResponse(
                status_code=503,
                content={"status": "unavailable"},
                headers={"Cache-Control": "no-store"},
            )
        return {"status": "ok"}

    @app.get("/api/auth/session")
    def auth_session(request: Request):
        if not auth_enabled:
            return {"enabled": False, "authenticated": True}
        username = read_session(
            request.cookies.get(SESSION_COOKIE, ""),
            resolved_secret,
        )
        if username is None:
            return {"enabled": True, "authenticated": False}
        return {
            "enabled": True,
            "authenticated": True,
            "username": username,
        }

    @app.post("/api/auth/login")
    async def auth_login(request: Request):
        content_type = request.headers.get("content-type", "")
        browser_form = "application/json" not in content_type
        if browser_form:
            parsed = parse_qs(
                (await request.body()).decode("utf-8", errors="replace"),
                keep_blank_values=True,
            )
            username = str((parsed.get("username") or [""])[0]).strip()
            password = str((parsed.get("password") or [""])[0])
        else:
            try:
                payload = await request.json()
            except (UnicodeError, ValueError):
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            username = str(payload.get("username") or "").strip()
            password = str(payload.get("password") or "")

        def login_response(*, ok: bool, status_code: int, detail: str, code: str):
            if not ok and browser_form:
                return RedirectResponse(
                    f"/?login_error={code}",
                    status_code=303,
                )
            if not ok:
                raise HTTPException(status_code=status_code, detail=detail)
            if browser_form:
                response = RedirectResponse("/", status_code=303)
            elif not auth_enabled:
                return {"enabled": False, "authenticated": True}
            else:
                response = JSONResponse(
                    {
                        "enabled": True,
                        "authenticated": True,
                        "username": resolved_user,
                    }
                )
            response.set_cookie(
                SESSION_COOKIE,
                issue_session(resolved_user, resolved_secret),
                max_age=SESSION_TTL_SECONDS,
                httponly=True,
                samesite="lax",
                secure=cookie_is_secure(request),
                path="/",
            )
            return response

        if not auth_enabled:
            return login_response(ok=True, status_code=200, detail="", code="")
        address = request_address(request)
        if is_limited(address):
            return login_response(
                ok=False,
                status_code=429,
                detail="尝试次数过多，请稍后再试",
                code="locked",
            )
        if not (
            values_match(username, resolved_user)
            and values_match(password, resolved_password)
        ):
            register_failure(address)
            return login_response(
                ok=False,
                status_code=401,
                detail="用户名或密码不正确",
                code="credentials",
            )
        clear_failures(address)
        return login_response(ok=True, status_code=200, detail="", code="")

    @app.post("/api/auth/logout")
    def auth_logout():
        response = JSONResponse({"enabled": auth_enabled, "authenticated": False})
        response.delete_cookie(SESSION_COOKIE, path="/")
        return response

    @app.get("/api/facets")
    def facets(content_type: str = "default"):
        if content_type not in {"default", "all", "research", "position"}:
            raise HTTPException(status_code=400, detail="本库仅收录所选会议的正式论文")
        try:
            return get_search_facets(database_path, content_type=content_type)
        except SearchError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.get("/api/papers/random")
    def random_paper():
        try:
            result = get_random_paper(database_path)
        except SearchError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        if result is None:
            raise HTTPException(
                status_code=404,
                detail="no paper matches the recommendation settings",
            )
        return JSONResponse(
            content=result,
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/search")
    def search(
        q: str = "",
        mode: str = "keyword",
        year: int | None = None,
        venue: list[str] | None = Query(default=None),
        page: int = 1,
        page_size: int = 20,
        content_type: str = "default",
        year_basis: str = "catalog",
        sort: str = "auto",
    ):
        try:
            return search_papers(
                database_path,
                query=q,
                mode=mode,
                year=year,
                venues=venue or (),
                page=page,
                page_size=page_size,
                content_type=content_type,
                year_basis=year_basis,
                sort=sort,
            )
        except SearchError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/favorite-folders")
    def favorite_folders():
        try:
            return get_favorite_folders(database_path)
        except (FavoriteError, sqlite3.Error) as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.post("/api/favorite-folders", status_code=201)
    def add_favorite_folder(payload: dict):
        try:
            return create_favorite_folder(
                database_path,
                str(payload.get("name") or ""),
            )
        except FavoriteError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except sqlite3.Error as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.patch("/api/favorite-folders/{folder_id}")
    def edit_favorite_folder(folder_id: str, payload: dict):
        try:
            return rename_favorite_folder(
                database_path,
                folder_id,
                str(payload.get("name") or ""),
            )
        except FavoriteError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except sqlite3.Error as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.delete("/api/favorite-folders/{folder_id}")
    def remove_favorite_folder(folder_id: str):
        try:
            return delete_favorite_folder(database_path, folder_id)
        except FavoriteError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except sqlite3.Error as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.get("/api/favorites")
    def favorites(
        page: int = 1,
        page_size: int = 20,
        folder_id: str | None = None,
    ):
        try:
            return get_favorite_papers(
                database_path,
                page=page,
                page_size=page_size,
                folder_id=folder_id,
            )
        except SearchError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except sqlite3.Error as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.put("/api/favorites/{paper_id}")
    def add_favorite(paper_id: str, payload: dict | None = None):
        return favorite_response(
            paper_id,
            favorite=True,
            folder_id=(payload or {}).get("folder_id"),
        )

    @app.delete("/api/favorites/{paper_id}")
    def remove_favorite(paper_id: str):
        return favorite_response(paper_id, favorite=False)

    @app.get("/api/papers/{dblp_key:path}")
    def paper(dblp_key: str):
        try:
            result = get_paper(database_path, unquote(dblp_key))
        except SearchError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        if result is None:
            raise HTTPException(status_code=404, detail="paper not found")
        return result

    @app.get("/api/settings")
    def settings():
        try:
            return get_system_settings(
                database_path, config_path, initialize=False
            )
        except SettingsError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.put("/api/settings")
    def save_settings(payload: dict):
        try:
            return update_system_settings(
                database_path,
                config_path,
                payload,
            )
        except SettingsError as exc:
            status = 409 if "another request" in str(exc) else 400
            raise HTTPException(status_code=status, detail=str(exc)) from exc

    @app.get("/api/jobs")
    def jobs():
        try:
            return get_job_status(database_path)
        except sqlite3.Error as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.get("/api/daily-update")
    def daily_update():
        try:
            result = get_daily_update_digest(
                database_path,
                config_path,
                initialize=False,
            )
        except (SettingsError, sqlite3.Error) as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return JSONResponse(
            content=result,
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/jobs/{job_type}")
    def enqueue_job(job_type: str):
        try:
            return request_job(database_path, job_type)
        except SettingsError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    assets_path = frontend_path / "assets"
    if assets_path.is_dir():
        app.mount(
            "/assets",
            StaticFiles(directory=assets_path),
            name="frontend-assets",
        )

    index_path = frontend_path / "index.html"
    if index_path.is_file():
        frontend_root = frontend_path.resolve()

        @app.get("/{path:path}", include_in_schema=False)
        def frontend(path: str):
            candidate: Path | None = None
            if path:
                try:
                    resolved = (frontend_root / path).resolve()
                    resolved.relative_to(frontend_root)
                    candidate = resolved
                except (OSError, RuntimeError, ValueError):
                    pass
            if candidate is not None and candidate.is_file():
                return FileResponse(candidate)
            return FileResponse(index_path)

    return app
