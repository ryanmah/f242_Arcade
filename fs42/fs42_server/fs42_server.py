import asyncio
import logging
import os
import re

import uvicorn
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response

from fs42 import ipc
from fs42 import paths
from fs42.fs42_server.overlay_static import OverlayStaticFiles
from fs42.station_manager import StationManager, StationConfigError
from .api import routers
from . import auth

_shutdown_queue = None
player_command_queue = None

# browsers must check for updated files on every load, or they keep running old UI code after an update
REVALIDATE = {"Cache-Control": "no-cache"}

@asynccontextmanager
async def _lifespan(app):
    async def shutdown_monitor():
        while True:
            await asyncio.sleep(1)
            if _shutdown_queue is not None:
                try:
                    if _shutdown_queue.get_nowait() == "shutdown":
                        os._exit(0)
                except Exception:
                    pass
            # The supervisor runs this process independently of the player, so
            # the shared state bus is the channel that always exists.
            try:
                if ipc.shutdown_requested():
                    os._exit(0)
            except Exception:
                pass

    asyncio.get_event_loop().create_task(shutdown_monitor())
    yield


# Create FastAPI app
fapi = FastAPI(title="FieldStation42 API", lifespan=_lifespan)
fapi.middleware("http")(auth.auth_middleware)


@fapi.exception_handler(StationConfigError)
async def _station_config_error_handler(request: Request, exc: StationConfigError):
    # Configuration problems are the operator's to fix, not a server fault -
    # report them instead of letting them take the request (or the process) down
    logging.getLogger("FS42SERVER").error(f"Station configuration error: {exc}")
    return JSONResponse(status_code=500, content={"detail": str(exc)})


@fapi.get("/")
async def root():
    return FileResponse(str(paths.static_dir() / "index.html"), headers=REVALIDATE)


@fapi.get("/remote")
async def remote():
    return FileResponse(str(paths.static_dir() / "remote.html"), headers=REVALIDATE)

@fapi.get('/favicon.ico', include_in_schema=False)
async def favicon():
    return FileResponse(str(paths.static_dir() / "favicon.ico"))


@fapi.middleware("http")
async def _no_stale_pages(request, call_next):
    """Make browsers re-check the console's pages and scripts.

    Without this a browser that visited an older version keeps using its
    cached common.js - and so never shows menu entries added since (the
    Settings tab, for one).  Revalidation is cheap: unchanged files come
    back as 304.
    """
    path = request.url.path
    if path == "/" or path == "/remote" or path.endswith((".html", "/")):
        # Pages are always sent in full: a 304 would keep an old, unstamped
        # copy in use.  (Stamped pages carry no validators anyway.)
        request.scope["headers"] = [
            (k, v) for k, v in request.scope["headers"]
            if k.lower() not in (b"if-none-match", b"if-modified-since")
        ]
    response = await call_next(request)
    if not (path == "/" or path == "/remote" or path.startswith("/static/")):
        return response
    response.headers["Cache-Control"] = "no-cache"
    if response.status_code != 200 or not response.headers.get("content-type", "").startswith("text/html"):
        return response
    # A page: stamp its scripts and stylesheets with the version, so a page
    # never pairs with a common.js cached by an older install - headers
    # alone cannot reach a copy the browser does not think to re-check.
    body = b"".join([chunk async for chunk in response.body_iterator])
    body = stamp_assets(body, _asset_version())
    headers = {k: v for k, v in response.headers.items() if k.lower() not in ("content-length", "etag", "last-modified")}
    fresh = Response(content=body, status_code=200, headers=headers)
    # The first page after an upgrade also tells the browser to drop what it
    # cached for this site (Chrome and Firefox honour it on localhost), so
    # the other pages come back fresh too.
    if request.cookies.get(_ASSET_COOKIE) != _asset_version():
        fresh.headers["Clear-Site-Data"] = '"cache"'
        fresh.set_cookie(_ASSET_COOKIE, _asset_version(), max_age=10 * 365 * 24 * 3600, samesite="lax")
    return fresh


_ASSET_COOKIE = "fs42_assets"
_LOCAL_ASSET = re.compile(rb'((?:src|href)=")((?:/?static/|)[\w./-]+\.(?:js|css))(")')


def _asset_version() -> str:
    from fs42 import __version__

    return __version__


def stamp_assets(html: bytes, version: str) -> bytes:
    """Add ?v=<version> to the page's own .js/.css references."""
    tag = f"?v={version}".encode()
    return _LOCAL_ASSET.sub(lambda m: m.group(1) + m.group(2) + tag + m.group(3), html)


@fapi.get("/login", include_in_schema=False)
async def login_page(request: Request, next: str = "/", api_key: str = None):
    key = StationManager().api_key()
    if key is None:
        return RedirectResponse(auth.safe_next(next), status_code=302)
    if api_key is not None:
        if auth.login_blocked(request):
            return JSONResponse(status_code=429, content={"detail": "too many failed attempts - try again later"})
        if auth.key_matches(api_key, key):
            auth.clear_login_failures(request)
            response = RedirectResponse(auth.safe_next(next), status_code=302)
            auth.set_session_cookie(response, key)
            return response
        auth.record_login_failure(request)
    return FileResponse(str(paths.static_dir() / "login.html"), headers=REVALIDATE)

@fapi.post("/login", include_in_schema=False)
async def login(request: Request):
    key = StationManager().api_key()
    if key is None:
        return {"status": "ok"}
    if auth.login_blocked(request):
        return JSONResponse(status_code=429, content={"detail": "too many failed attempts - try again later"})
    try:
        body = await request.json()
    except Exception:
        body = {}
    candidate = body.get("api_key") if isinstance(body, dict) else None
    if not isinstance(candidate, str) or not auth.key_matches(candidate, key):
        auth.record_login_failure(request)
        return JSONResponse(status_code=401, content={"detail": "invalid api key"})
    auth.clear_login_failures(request)
    response = JSONResponse(content={"status": "ok"})
    auth.set_session_cookie(response, key)
    return response

@fapi.post("/logout", include_in_schema=False)
async def logout():
    response = JSONResponse(content={"status": "ok"})
    response.delete_cookie(auth.SESSION_COOKIE, path="/")
    return response

# Include routers from the api package
for router in routers:
    fapi.include_router(router)


class PlayerStatusFilter(logging.Filter):
    def filter(self, record):
        message = record.getMessage()
        return '/player/status' not in message and '/manage/status' not in message


def _install_log_filter():
    access_log = logging.getLogger("uvicorn.access")
    access_log.addFilter(PlayerStatusFilter())
    access_log.addFilter(auth.ApiKeyLogFilter())


def _mount_static():
    """Serve bundled assets with user-supplied ones layered on top.

    When frozen, the static tree lives inside a read-only bundle, but users
    legitimately add themes, bump videos and PPV art.  Those live in the data
    directory and shadow bundled files of the same name.
    """
    guide_videos = paths.runtime("guide_videos")
    guide_videos.mkdir(parents=True, exist_ok=True)
    paths.static_overlay().mkdir(parents=True, exist_ok=True)

    fapi.mount(
        "/static",
        OverlayStaticFiles(
            directories=[paths.static_overlay(), paths.static_dir()], html=True
        ),
        name="static",
    )
    fapi.mount(
        "/guide_videos",
        OverlayStaticFiles(directories=[guide_videos]),
        name="guide_videos",
    )


def _serve():
    auth.log_security_status()
    conf = StationManager().server_conf
    # log_config=None: uvicorn's default config builds a colour formatter
    # that probes sys.stdout.isatty(), which the windowed Windows build does
    # not have.  Our own logging setup (cli._configure_logging) applies.
    uvicorn.run(fapi, host=conf["server_host"], port=conf["server_port"], log_config=None)


def run_with_shutdown_queue(shutdown_queue, command_queue):
    """Entry point when the player owns the API as a child process."""
    global player_command_queue, _shutdown_queue
    _install_log_filter()
    player_command_queue = command_queue
    _shutdown_queue = shutdown_queue
    fapi.state.player_command_queue = command_queue
    _mount_static()
    _serve()


def run_standalone():
    """Entry point when the supervisor runs the API as its own process.

    There is no shared multiprocessing queue here; player commands travel over
    the sqlite state bus instead, so the endpoints behave identically.
    """
    _install_log_filter()
    fapi.state.player_command_queue = None
    _mount_static()
    _serve()


def mount_fs42_api():
    """Backwards-compatible name used by station_42.py."""
    run_standalone()


if __name__ == "__main__":
    run_standalone()
