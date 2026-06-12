"""The Brain: Gemini API client (REST, no SDK dependency).

Two roles:
  - Flash  -> per-clip perception (watch the clip, rate the take, flag issues)
  - Pro    -> edit planning (emit the EDL JSON)

The key is read from .env / environment. Until the user supplies it, the
pipeline runs in deterministic fallback mode so the whole machine is testable.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"

BASE = "https://generativelanguage.googleapis.com"
# Model ids are config, not code — swap when Google renames things.
FLASH_MODEL = os.environ.get("GEMINI_FLASH_MODEL", "gemini-2.5-flash")
PRO_MODEL = os.environ.get("GEMINI_PRO_MODEL", "gemini-2.5-pro")


def get_key() -> str:
    key = os.environ.get("GEMINI_API_KEY", "")
    if not key and ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            if line.startswith("GEMINI_API_KEY="):
                key = line.split("=", 1)[1].strip()
    return key


def set_key(key: str) -> None:
    lines = []
    if ENV_FILE.exists():
        lines = [l for l in ENV_FILE.read_text(encoding="utf-8").splitlines()
                 if not l.startswith("GEMINI_API_KEY=")]
    lines.append(f"GEMINI_API_KEY={key.strip()}")
    ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")


def has_key() -> bool:
    return bool(get_key())


# ----------------------------------------------------------------- file API --

def upload_video(path: Path, key: str) -> str:
    """Upload a clip via the Files API; returns the file URI once ACTIVE."""
    size = path.stat().st_size
    with httpx.Client(timeout=300) as client:
        start = client.post(
            f"{BASE}/upload/v1beta/files?key={key}",
            headers={
                "X-Goog-Upload-Protocol": "resumable",
                "X-Goog-Upload-Command": "start",
                "X-Goog-Upload-Header-Content-Length": str(size),
                "X-Goog-Upload-Header-Content-Type": "video/mp4",
                "Content-Type": "application/json",
            },
            json={"file": {"display_name": path.name}})
        start.raise_for_status()
        upload_url = start.headers["X-Goog-Upload-URL"]
        up = client.post(
            upload_url,
            headers={"X-Goog-Upload-Command": "upload, finalize",
                     "X-Goog-Upload-Offset": "0"},
            content=path.read_bytes())
        up.raise_for_status()
        info = up.json()["file"]
        # poll until processed
        for _ in range(120):
            if info.get("state") == "ACTIVE":
                return info["uri"]
            if info.get("state") == "FAILED":
                raise RuntimeError(f"file {path.name} processing FAILED")
            time.sleep(2)
            r = client.get(f"{BASE}/v1beta/{info['name']}?key={key}")
            if r.status_code >= 500:   # transient API hiccup — keep polling
                continue
            r.raise_for_status()
            info = r.json()
        raise RuntimeError(f"file {path.name} never became ACTIVE")


def _video_task(path: Path, key: str, prompt: str, model: str) -> dict:
    """Upload + analyze with one full retry — the Files API is flaky."""
    last_err: Exception | None = None
    for attempt in range(2):
        try:
            uri = upload_video(path, key)
            text = generate(model, [
                {"file_data": {"mime_type": "video/mp4", "file_uri": uri}},
                {"text": prompt},
            ], key, json_mode=True)
            return json.loads(text)
        except Exception as e:
            last_err = e
            print(f"[gemini] video task {path.name} attempt {attempt + 1}/2 "
                  f"failed: {str(e)[:160]}", flush=True)
            time.sleep(8)
    raise RuntimeError(f"video analysis of {path.name} failed: {last_err}")


def generate(model: str, parts: list[dict], key: str,
             json_mode: bool = False, thinking_budget: int | None = None,
             timeout: int = 240, attempts: int = 4) -> str:
    body: dict = {"contents": [{"parts": parts}],
                  "generationConfig": {"maxOutputTokens": 16384}}
    if json_mode:
        body["generationConfig"]["responseMimeType"] = "application/json"
    if thinking_budget is not None:
        body["generationConfig"]["thinkingConfig"] = {
            "thinkingBudget": thinking_budget}
    last_err: Exception | None = None
    for attempt in range(attempts):
        try:
            with httpx.Client(timeout=timeout) as client:
                r = client.post(
                    f"{BASE}/v1beta/models/{model}:generateContent?key={key}",
                    json=body)
                r.raise_for_status()
                data = r.json()
            return data["candidates"][0]["content"]["parts"][0]["text"]
        except Exception as e:  # timeout, 503 overloaded, malformed response
            last_err = e
            print(f"[gemini] {model} attempt {attempt + 1}/{attempts} failed: "
                  f"{str(e)[:200]}", flush=True)
            time.sleep(min(60, 5 * 2 ** attempt))  # 5s, 10s, 20s, 40s
    raise RuntimeError(f"Gemini {model} failed after retries: {last_err}")


# ---------------------------------------------------------------- perceive --

PERCEIVE_PROMPT = """You are the perception module of an autonomous video editor.
Watch this AI-generated talking-character clip. The prompt used to generate it was:
"{prompt}"

Return STRICT JSON with keys:
  "transcript_guess": what is said (string),
  "delivery": notes on energy/emotion/gesture with MM:SS timestamps (string),
  "artifacts": AI artifacts, lip-sync problems, dead air, with timestamps (string),
  "best_range": {{"start_s": float, "end_s": float}} the strongest continuous take,
  "rating": 1-10 (int)"""


def perceive_clip(path: Path, prompt: str, key: str) -> dict:
    return _video_task(
        path, key,
        PERCEIVE_PROMPT.format(prompt=prompt or "(not provided)"),
        FLASH_MODEL)


# -------------------------------------------------------------------- plan --

PLAN_PROMPT = """You are an elite short-form video editor (think top-tier
Instagram/TikTok documentary style). Produce an Edit Decision List.

SCRIPT:
{script}

A-ROLL CLIPS (talking character) — filename, duration, generation prompt,
perception notes, and word-level transcript as word@seconds (source-clip time):
{aroll}

B-ROLL CLIPS available — filename, duration, generation prompt, perception:
{broll}

{style_block}EDITING RULES:
- Follow the script's order. Choose the takes whose transcripts actually
  contain the lines; prefer higher-rated takes.
- CUT TIGHT. Use the word@time transcripts to place in_s just before the first
  needed word (~0.15s padding) and out_s just after the last word (~0.25s).
  Kill dead air, false starts, and flagged artifacts mercilessly.
- NEVER cut mid-word: every in_s and out_s must sit in the gap BETWEEN two
  transcript word timings, not inside a word — mid-word cuts sound amateur.
- PACE WITH SPLITS: to create rhythm, SPLIT long continuous takes into
  multiple consecutive segments of the SAME clip (contiguous in_s/out_s,
  split at sentence/phrase boundaries from the transcript) and ALTERNATE
  zoom "none" / "punch" between them — this is the jump-cut rhythm every
  fast-paced editor uses. Aim for a visual change every 3-6 seconds.
- zoom "slow" = subtle creep-in for dramatic/emotional lines.
- TRANSITIONS: "cut" for rhythm; "crossfade" for smooth topic flow;
  "slideleft"/"wipeleft" for location/topic jumps; "fade" only for major
  chapter breaks; "circleopen" as a playful reveal. Don't repeat the same
  non-cut transition twice in a row.
- "title": a 3-6 word opening hook shown over the first 3 seconds
  (e.g. the headline of the story). Empty string if it wouldn't help.
- TEXT IS A WEAPON. Use it aggressively:
  * "caption_mode": "pop" (animated word-pop lines, default), "impact"
    (ONE huge centered word at a time — maximum aggression, great for
    high-energy content), or "karaoke" (calm fill line).
  * "texts": 2-5 big keyword overlays that SLAM onto the screen at key
    stats or turning points (e.g. {{"text": "100MM IN 2 HOURS", "at": 12.0,
    "duration": 1.8}}). Short, punchy, ALL CAPS facts only.
  * "emphasis_words": 5-12 single words from the script that deserve color
    emphasis in the captions (numbers, names, power words).
- SFX names available (professional library): {sfx_list}.
  whoosh* fits b-roll entrances/transitions, impact* dramatic beats,
  riser* tension builds, pop* quick facts. Vary them — don't reuse one.
- CAPTIONS ARE SELECTIVE: word-sync is automatic, but YOU decide where
  captions should disappear via "caption_mute" ranges — hide them where a
  text slam already carries the message, during the cold-open hook if the
  visual should breathe, or in a dramatic pause. Don't over-mute.
- "caption_font": pick the personality — "Anton" (bold news), "Archivo Black"
  (clean modern), "Bangers" (comic energy), "Bebas Neue" (tall minimal),
  "Luckiest Guy" (playful).
- MUSIC IS A CREATIVE DECISION, not background wallpaper. The "music" object:
  "file" is {music_options}. Choose WHEN it enters ("at" — 0 for instant
  energy, or right after the spoken hook lands for a beat-drop feel),
  "in_s" to skip a weak intro in the track, "gain_db" (-14 quiet bed to -8
  present), "fade_in"/"fade_out" seconds. Use null only if silence serves
  the story.
- Cover slow stretches with b-roll. Never two b-roll inserts back-to-back.
- B-roll must reinforce the exact words being spoken at that moment;
  "fullscreen" replaces the visual (voice continues), "pip" overlays a small
  window — use pip when the speaker's delivery matters.
- B-roll inserts must fit within the b-roll clip's duration.
- SFX are REQUIRED: "whoosh" on b-roll entrances, "impact" on dramatic words,
  "riser" building into a key line, "pop" on quick facts. 3-6 total for a
  60-90s video, never two within 3 seconds.
- GRADE: pick one look for the whole video — "vibrant" (social/news energy),
  "cinematic" (teal-orange drama), "moody" (serious/somber), "clean" (neutral).
  Match it to the script's tone.
- Use transition "fade" on segments that open a new chapter or mood shift
  (sparingly — most cuts stay "cut").
- Timeline times are cumulative across the chosen A-roll segments.

Return STRICT JSON matching this schema (no extra keys):
{schema}"""

EDL_SCHEMA_HINT = json.dumps({
    "segments": [{"id": "s1", "clip": "file.mp4", "in_s": 0.0, "out_s": 4.2,
                  "transition": "cut | crossfade | slideleft | slideright | "
                                "wipeleft | circleopen | fade",
                  "zoom": "none | punch | slow"}],
    "broll": [{"clip": "broll1.mp4", "at": 4.0, "duration": 3.0,
               "in_s": 0.0, "mode": "fullscreen"}],
    "sfx": [{"name": "whoosh", "at": 4.0}],
    "texts": [{"text": "100MM IN 2 HOURS", "at": 12.0, "duration": 1.8}],
    "emphasis_words": ["standstill", "100", "monsoon"],
    "caption_mode": "pop | impact | karaoke",
    "caption_font": "Anton | Archivo Black | Bangers | Bebas Neue | Luckiest Guy",
    "caption_mute": [{"start": 12.0, "end": 14.0}],
    "music": {"file": "library:upbeat | user", "at": 0.0, "in_s": 0.0,
              "gain_db": -10, "fade_in": 0.8, "fade_out": 1.5},
    "grade": "vibrant | clean | cinematic | moody",
    "title": "3-6 WORD OPENING HOOK or empty string",
    "notes": "reasoning"
}, indent=2)


STYLE_PROMPT = """You are a film-editing analyst. Watch this reference video and
extract its EDITING STYLE as a reusable profile. Ignore the subject matter
completely — analyze only HOW it is edited, as numbers and patterns another
editor could follow.

Return STRICT JSON:
{
 "pacing": {"avg_shot_seconds": 0.0, "opening": "how the first 3s hook works",
            "rhythm": "how pace evolves over the video"},
 "broll": {"inserts_per_minute": 0.0, "typical_duration_s": 0.0,
           "mode": "fullscreen|pip|mixed", "usage": "when/why cutaways happen"},
 "captions": {"style": "word-pop|phrase|none", "max_words_visible": 0,
              "uppercase": true, "position": "bottom|center",
              "color_scheme": "description"},
 "sfx": {"density": "none|sparse|moderate|heavy", "types": ["whoosh"]},
 "music": {"present": true, "energy": "description", "ducking": "description"},
 "transitions": {"dominant": "cut|fade|mixed", "notes": "specifics"},
 "grade": {"closest_preset": "vibrant|cinematic|moody|clean",
           "description": "the color look in words"},
 "tone": "one line on this editor's personality"
}"""


def analyze_style(path: Path, key: str) -> dict:
    return _video_task(path, key, STYLE_PROMPT, FLASH_MODEL)


REVIEW_PROMPT = """You are the quality-control editor reviewing a video that an
autonomous editing system just rendered. Watch it critically.

THE SCRIPT it should deliver:
{script}

THE EDIT DECISION LIST that produced it:
{edl}

Check for: pacing problems (dead air, rushed cuts, shots overstaying),
b-roll that mismatches what is being said, caption legibility, audio issues
(music drowning the voice, jarring SFX), visual artifacts at cut points.

Return STRICT JSON:
{{"approve": true/false,
  "issues": ["specific, timestamped issues"],
  "revised_edl": null OR a full corrected EDL using the same schema as above
   (same clip filenames; only change what fixes the issues — keep good
   decisions intact)}}"""


def review_render(video_path: Path, script: str, edl_json: str, key: str) -> dict:
    uri = upload_video(video_path, key)
    text = generate(FLASH_MODEL, [
        {"file_data": {"mime_type": "video/mp4", "file_uri": uri}},
        {"text": REVIEW_PROMPT.format(script=script, edl=edl_json)},
    ], key, json_mode=True, timeout=300, attempts=2)
    return json.loads(text)


REPAIR_PROMPT = """You are revising your own Edit Decision List. A compliance
check found these violations of the required style:
{issues}

Your current EDL:
{edl}

Return the FULL corrected EDL (exact same JSON schema). Fix ONLY the
violations; preserve every other decision. Segments must keep referencing the
same clip files with valid in_s/out_s times."""


def repair_plan(edl_json: str, issues: list[str], key: str) -> dict:
    text = generate(PRO_MODEL, [{"text": REPAIR_PROMPT.format(
        issues="\n".join(f"- {i}" for i in issues), edl=edl_json)}],
        key, json_mode=True, thinking_budget=2048, timeout=240, attempts=1)
    return json.loads(text)


def plan_edit(script: str, aroll: list[dict], broll: list[dict], key: str,
              style: dict | None = None, model: str | None = None,
              sfx_list: list[str] | None = None,
              directives: list[str] | None = None,
              music_options: str = '"library:upbeat"') -> dict:
    style_block = ""
    if style:
        style_block = (
            "STYLE PROFILE extracted from the user's reference video — "
            "EMULATE THIS EDITING STYLE with the footage above. Where it "
            "conflicts with the default rules below, the profile wins:\n"
            + json.dumps(style, indent=1) + "\n")
    if directives:
        style_block += ("\nNON-NEGOTIABLE STYLE COMPLIANCE (your EDL is "
                        "REJECTED if it misses these):\n- "
                        + "\n- ".join(directives) + "\n\n")
    elif style:
        style_block += "\n"
    text = generate(model or PRO_MODEL, [{"text": PLAN_PROMPT.format(
        script=script,
        aroll=json.dumps(aroll, indent=1),
        broll=json.dumps(broll, indent=1) or "(none)",
        style_block=style_block,
        sfx_list=", ".join(sfx_list or ["whoosh", "impact", "riser", "pop"]),
        music_options=music_options,
        schema=EDL_SCHEMA_HINT,
    )}], key, json_mode=True, thinking_budget=4096,
        timeout=300, attempts=2)
    return json.loads(text)
