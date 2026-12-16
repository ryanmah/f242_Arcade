import os
import re
import mimetypes
import logging
from fastapi import APIRouter, HTTPException, status
from fastapi.responses import FileResponse

from fs42 import paths

router = APIRouter(prefix="/media", tags=["media"])
logger = logging.getLogger("media_api")

AUDIO_EXTENSIONS = {'.mp3', '.ogg', '.wav', '.flac', '.aac', '.m4a', '.opus'}
VIDEO_EXTENSIONS = {'.mp4', '.mov', '.webm', '.avi', '.mkv', '.m4v'}

GUIDE_VIDEOS_DIR = str(paths.runtime('guide_videos'))

# Upstream resolves relative paths against the checkout; here that is the
# data folder (confs/, catalog/, runtime/ live there).
PROJECT_ROOT = os.path.realpath(str(paths.data()))


def _contained_by(candidate, root):
    """True when candidate is root or lives beneath it.

    Upstream compared with str.startswith, which lets "/opt/fs42-evil" pass a
    check rooted at "/opt/fs42".  commonpath compares whole path components,
    and normcase makes it case-insensitive on Windows.
    """
    candidate = os.path.normcase(str(candidate))
    root = os.path.normcase(str(root))
    try:
        return os.path.commonpath([candidate, root]) == root
    except ValueError:
        # Different drives on Windows, or mixed absolute/relative.
        return False


def safe_resolve(relative_path):
    """Resolve a client-supplied path, refusing anything outside our roots.

    Media legitimately lives outside the app directory (a station's
    content_dir can point anywhere), so the allowed set is the data tree plus
    the directories named by station configs - not a single prefix.
    """
    raw = str(relative_path or '')

    # A drive-qualified Windows path survives lstrip('/\\') and would be
    # treated as absolute by os.path.join, so reject absolutes explicitly and
    # let them through only if they are inside a sandbox root.
    if os.path.isabs(raw) or re.match(r'^[A-Za-z]:', raw):
        resolved = os.path.realpath(raw)
    else:
        clean = raw.lstrip('/').lstrip('\\')
        resolved = os.path.realpath(os.path.join(PROJECT_ROOT, clean))

    for root in [os.path.realpath(PROJECT_ROOT), *paths.sandbox_roots()]:
        if _contained_by(resolved, root):
            return resolved

    logger.warning("Rejected out-of-sandbox media path: %s", raw)
    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="invalid path")


@router.get("/list")
async def list_media(path: str, type: str = "audio"):
    resolved = safe_resolve(path)

    if not os.path.exists(resolved):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"path not found: {path}")
    if not os.path.isdir(resolved):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="path is not a directory")

    if type == "video":
        allowed = VIDEO_EXTENSIONS
    elif type == "any":
        allowed = AUDIO_EXTENSIONS | VIDEO_EXTENSIONS
    else:
        allowed = AUDIO_EXTENSIONS

    try:
        files = sorted(
            f for f in os.listdir(resolved)
            if os.path.isfile(os.path.join(resolved, f))
            and os.path.splitext(f)[1].lower() in allowed
        )
    except PermissionError:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="permission denied")

    base = path.rstrip('/').rstrip('\\')
    urls = [f"/media/file?path={base}/{f}" for f in files]
    return {"path": path, "files": urls}


def lexical_resolve(path):
    if os.path.isabs(path):
        return os.path.normpath(path)
    joined = os.path.normpath(os.path.join(PROJECT_ROOT, path))
    if not _contained_by(joined, PROJECT_ROOT):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="invalid path")
    return joined


@router.get("/folders")
async def list_folders(path: str):
    resolved = lexical_resolve(path)

    if not os.path.isdir(resolved):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"directory not found: {path}")

    try:
        folders = sorted(
            entry for entry in os.listdir(resolved)
            if os.path.isdir(os.path.join(resolved, entry)) and not entry.startswith('.')
        )
    except PermissionError:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="permission denied")

    return {"path": path, "folders": folders}


@router.get("/file")
async def serve_file(path: str):
    resolved = safe_resolve(path)

    if not os.path.exists(resolved):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="file not found")
    if not os.path.isfile(resolved):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="path is not a file")

    ext = os.path.splitext(resolved)[1].lower()
    if ext not in AUDIO_EXTENSIONS and ext not in VIDEO_EXTENSIONS:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="unsupported file type")

    media_type, _ = mimetypes.guess_type(resolved)
    return FileResponse(resolved, media_type=media_type or "application/octet-stream")


@router.get("/json")
async def serve_json(path: str):
    resolved = safe_resolve(path)

    if not os.path.exists(resolved):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="file not found")
    if not os.path.isfile(resolved):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="path is not a file")

    if os.path.splitext(resolved)[1].lower() != '.json':
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="unsupported file type")

    # holds the api key and other secrets
    secrets = {os.path.normcase(os.path.realpath(str(paths.confs('main_config.json')))),
               os.path.normcase(os.path.realpath(os.path.join(PROJECT_ROOT, 'confs', 'main_config.json')))}
    if os.path.normcase(os.path.realpath(resolved)) in secrets:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="main_config.json is not served")

    return FileResponse(resolved, media_type="application/json")


@router.get("/list_videos")
async def list_videos():
    if not os.path.isdir(GUIDE_VIDEOS_DIR):
        return {"files": []}
    try:
        files = sorted(
            f for f in os.listdir(GUIDE_VIDEOS_DIR)
            if os.path.isfile(os.path.join(GUIDE_VIDEOS_DIR, f))
            and os.path.splitext(f)[1].lower() in VIDEO_EXTENSIONS
        )
    except PermissionError:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="permission denied")
    return {"files": [f"/guide_videos/{f}" for f in files]}