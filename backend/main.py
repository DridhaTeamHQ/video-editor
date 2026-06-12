"""CUTROOM — Auto AI Video Editor. FastAPI server: API + static frontend."""
from __future__ import annotations

import datetime
import shutil
import uuid
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import gemini, pipeline
from .models import EDL, ClipMeta, Project

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"
pipeline.PROJECTS.mkdir(exist_ok=True)

app = FastAPI(title="CUTROOM")

ALLOWED_MEDIA = {".mp4", ".mov", ".webm", ".mkv", ".m4v",
                 ".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}


# --------------------------------------------------------------------- api --

@app.post("/api/projects")
def create_project(name: str = Form("Untitled")):
    pid = uuid.uuid4().hex[:10]
    p = Project(id=pid, name=name,
                created=datetime.datetime.now().isoformat(timespec="seconds"))
    pipeline.save_project(p)
    (pipeline.project_dir(pid) / "media").mkdir(parents=True, exist_ok=True)
    return p


@app.get("/api/projects")
def list_projects():
    out = []
    for d in sorted(pipeline.PROJECTS.iterdir(), reverse=True):
        if (d / "project.json").exists():
            out.append(pipeline.load_project(d.name))
    return out


@app.get("/api/projects/{pid}")
def get_project(pid: str):
    try:
        return pipeline.load_project(pid)
    except FileNotFoundError:
        raise HTTPException(404, "project not found")


@app.post("/api/projects/{pid}/clips")
def upload_clip(pid: str, role: str = Form(...), prompt: str = Form(""),
                file: UploadFile = File(...)):
    p = pipeline.load_project(pid)
    if role not in ("aroll", "broll", "music", "styleref"):
        raise HTTPException(400, "role must be aroll | broll | music | styleref")
    suffix = Path(file.filename or "clip.mp4").suffix.lower()
    if suffix not in ALLOWED_MEDIA:
        raise HTTPException(400, f"unsupported file type {suffix}")
    safe = f"{role}_{len([c for c in p.clips if c.role == role]):02d}{suffix}"
    dest = pipeline.project_dir(pid) / "media" / safe
    with dest.open("wb") as f:
        shutil.copyfileobj(file.file, f)
    p.clips.append(ClipMeta(filename=safe, role=role, prompt=prompt))
    pipeline.save_project(p)
    return p


@app.delete("/api/projects/{pid}/clips/{filename}")
def delete_clip(pid: str, filename: str):
    p = pipeline.load_project(pid)
    p.clips = [c for c in p.clips if c.filename != filename]
    target = pipeline.project_dir(pid) / "media" / Path(filename).name
    if target.exists():
        target.unlink()
    pipeline.save_project(p)
    return p


class SettingsBody(BaseModel):
    aspect: str = "auto"
    name: str | None = None


@app.post("/api/projects/{pid}/settings")
def set_settings(pid: str, body: SettingsBody):
    p = pipeline.load_project(pid)
    if body.aspect in ("auto", "16:9", "9:16", "1:1"):
        p.aspect = body.aspect
    if body.name:
        p.name = body.name
    pipeline.save_project(p)
    return p


class ScriptBody(BaseModel):
    script: str


@app.post("/api/projects/{pid}/script")
def set_script(pid: str, body: ScriptBody):
    p = pipeline.load_project(pid)
    p.script = body.script
    pipeline.save_project(p)
    return p


class PromptBody(BaseModel):
    filename: str
    prompt: str


@app.post("/api/projects/{pid}/prompt")
def set_prompt(pid: str, body: PromptBody):
    p = pipeline.load_project(pid)
    for c in p.clips:
        if c.filename == body.filename:
            c.prompt = body.prompt
    pipeline.save_project(p)
    return p


RUNNING: set[str] = set()


def _run_guarded(pid: str) -> None:
    try:
        pipeline.run_pipeline(pid)
    finally:
        RUNNING.discard(pid)


@app.post("/api/projects/{pid}/run")
def run(pid: str, tasks: BackgroundTasks):
    p = pipeline.load_project(pid)
    if not any(c.role == "aroll" for c in p.clips):
        raise HTTPException(400, "upload at least one A-roll clip first")
    if pid in RUNNING:
        raise HTTPException(409, "this project is already being edited")
    RUNNING.add(pid)
    tasks.add_task(_run_guarded, pid)
    return {"status": "started"}


@app.get("/api/projects/{pid}/output")
def output(pid: str):
    p = pipeline.load_project(pid)
    if not p.output:
        raise HTTPException(404, "no output yet")
    path = pipeline.project_dir(pid) / "out" / p.output
    return FileResponse(path, media_type="video/mp4", filename=f"{p.name}.mp4")


@app.get("/api/projects/{pid}/media/{filename}")
def media(pid: str, filename: str):
    path = pipeline.project_dir(pid) / "media" / Path(filename).name
    if not path.exists():
        raise HTTPException(404)
    return FileResponse(path)


@app.put("/api/projects/{pid}/edl")
def put_edl(pid: str, body: dict):
    """Editor saves: replace the plan AND rebuild caption word timings —
    after trims/splits/reorders the old word timeline no longer matches
    the audio, which is exactly the 'captions out of sync' bug."""
    p = pipeline.load_project(pid)
    try:
        edl = EDL.model_validate(body)
    except Exception as e:
        raise HTTPException(422, f"invalid edl: {str(e)[:200]}")
    edl = pipeline._sanitize_edl(edl, p, auto_sfx=False)
    rebuilt = pipeline._timeline_words(p, edl)
    if rebuilt:
        edl.words = rebuilt
    p.edl = edl
    pipeline.save_project(p)
    return {"ok": True, "words": [w.model_dump() for w in edl.words]}


def _render_guarded(pid: str) -> None:
    try:
        pipeline.run_render(pid)
    finally:
        RUNNING.discard(pid)


@app.post("/api/projects/{pid}/render")
def render_only(pid: str, tasks: BackgroundTasks):
    p = pipeline.load_project(pid)
    if not p.edl:
        raise HTTPException(400, "nothing to render — run the pipeline first")
    if pid in RUNNING:
        raise HTTPException(409, "a job is already running on this project")
    RUNNING.add(pid)
    tasks.add_task(_render_guarded, pid)
    return {"status": "rendering"}


@app.get("/api/projects/{pid}/thumb/{filename}")
def thumb(pid: str, filename: str, t: float = 0.0):
    """Cached poster frame for timeline clip blocks."""
    import subprocess
    from .renderer import FFMPEG
    src = pipeline.project_dir(pid) / "media" / Path(filename).name
    if not src.exists():
        raise HTTPException(404)
    cache_dir = pipeline.project_dir(pid) / "work" / "thumbs"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache = cache_dir / f"{Path(filename).stem}_{t:.1f}.jpg"
    if not cache.exists():
        subprocess.run(
            [FFMPEG, "-y", "-ss", f"{max(0.0, t):.2f}", "-i", str(src),
             "-frames:v", "1", "-vf", "scale=200:-2", "-q:v", "6",
             str(cache)], capture_output=True)
    if not cache.exists():
        raise HTTPException(404, "could not extract frame")
    return FileResponse(cache, media_type="image/jpeg")


@app.get("/api/sfx")
def list_sfx():
    return {"names": pipeline.sfx_names(), "music": pipeline.music_moods()}


class KeyBody(BaseModel):
    key: str


@app.post("/api/key")
def set_key(body: KeyBody):
    gemini.set_key(body.key)
    return {"has_key": gemini.has_key()}


@app.get("/api/status")
def status():
    ffmpeg_ok = True
    try:
        from .renderer import FFMPEG
        import subprocess
        subprocess.run([FFMPEG, "-version"], capture_output=True)
    except Exception:
        ffmpeg_ok = False
    return {"has_key": gemini.has_key(), "ffmpeg": ffmpeg_ok}


# ------------------------------------------------------------------ static --

app.mount("/assets", StaticFiles(directory=ROOT / "assets"), name="assets")
app.mount("/", StaticFiles(directory=FRONTEND, html=True), name="frontend")
