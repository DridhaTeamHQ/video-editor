# CUTROOM — Auto AI Video Editor

The edit cuts itself. You bring AI-generated character clips (Veo / Sora /
Kling), b-roll, the script, and the prompts used to generate each clip.
CUTROOM aligns, cuts, overlays b-roll, captions, mixes music and SFX, grades,
renders — and then **watches its own output and fixes it**. A built-in
NLE-style editor gives you full manual control over the result.

## Quick start

```
pip install -r requirements.txt
pip install whisperx
winget install Gyan.FFmpeg
serve_loop.bat        # or: python -m uvicorn backend.main:app --port 8765
```

Open http://127.0.0.1:8765 — add your Gemini API key via the key chip in the
header (stored locally in `.env`).

## What it does

| Stage | What happens | Engine |
|---|---|---|
| INGEST | probe clips, WhisperX word alignment (±50ms), script-snap word correction | local, free |
| PERCEIVE | Gemini watches every clip: rates takes, flags artifacts; extracts a style profile from an optional reference video | Gemini Flash |
| PLAN | full Edit Decision List: cuts on word boundaries, jump-cut splits with punch zooms, b-roll on meaning, captions (mode/font/mute ranges), slam texts, SFX, music entry/fades, grade — then a self-correction pass against the style targets | Gemini Pro (Flash backup) |
| RENDER | EDL → FFmpeg: xfade transitions, color grade + b-roll color match, ASS caption engine (pop/impact/karaoke), caption scrim, music ducking, per-cut audio polish, −14 LUFS | local, free |
| REVIEW | Gemini watches the render, critiques it, optionally revises the EDL and re-renders | Gemini Flash |

## The editor

`/editor.html?p=<project-id>` — multi-track timeline (captions, texts,
b-roll, A-roll, voice, music, SFX) with thumbnails, live canvas compositor
preview, drag/trim/split/reorder, transforms by dragging in the monitor,
per-clip inspector, caption style panel (5 fonts), undo/redo, autosave with
automatic caption re-sync, render-only button.

## Style transfer

Drop a reference video in the STYLE REF slot — its pacing, caption style,
b-roll cadence, SFX density and grade are extracted as a numeric profile and
enforced on your edit through hard compliance targets + a repair loop.

## Assets

`assets/fonts/` ships OFL-licensed caption fonts. SFX and music beds are
fetched from Mixkit (free license, but not redistributable) — drop any
`.wav` into `assets/sfx/` and any `.mp3` into `assets/music/`; filenames
become the planner's vocabulary automatically.

## Layout

```
backend/
  main.py       FastAPI server (API + static frontend)
  models.py     pydantic models — the EDL is the AI↔renderer contract
  pipeline.py   stage orchestrator + compliance self-correction
  gemini.py     Gemini REST client (perception / planning / review / repair)
  renderer.py   EDL compiler → FFmpeg
  align.py      WhisperX alignment + script-snap correction
frontend/       studio + NLE editor (vanilla JS, no build step)
projects/       runtime data (gitignored)
```

Model ids default to `gemini-2.5-flash` / `gemini-2.5-pro`; override with
`GEMINI_FLASH_MODEL` / `GEMINI_PRO_MODEL`. Whisper model via `WHISPER_MODEL`
(default `small`).
