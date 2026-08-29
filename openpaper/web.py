from __future__ import annotations

import sqlite3
from pathlib import Path
from urllib.parse import unquote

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
):
    try:
        from fastapi import FastAPI, HTTPException, Query
        from fastapi.responses import FileResponse, JSONResponse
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

    def favorite_response(paper_id: str, *, favorite: bool):
        try:
            return set_favorite(
                database_path,
                paper_id,
                favorite=favorite,
            )
        except FavoritePaperNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except FavoriteError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except sqlite3.Error as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.get("/api/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/facets")
    def facets():
        try:
            return get_search_facets(database_path)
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
            )
        except SearchError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/favorites")
    def favorites(page: int = 1, page_size: int = 20):
        try:
            return get_favorite_papers(
                database_path,
                page=page,
                page_size=page_size,
            )
        except SearchError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except sqlite3.Error as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.put("/api/favorites/{paper_id}")
    def add_favorite(paper_id: str):
        return favorite_response(paper_id, favorite=True)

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
            return get_system_settings(database_path, config_path)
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
