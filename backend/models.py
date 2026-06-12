"""Pydantic models — the EDL (Edit Decision List) is the contract between
the AI planner and the deterministic FFmpeg renderer."""
from __future__ import annotations

from typing import Literal, Optional
from pydantic import BaseModel, Field


class WordTiming(BaseModel):
    word: str
    start: float  # seconds, relative to final timeline
    end: float


class TimeRange(BaseModel):
    start: float
    end: float


class CaptionStyle(BaseModel):
    font: str = "Anton"             # bundled in assets/fonts
    size: int = 70                  # at 1080p reference
    base_color: str = "FFFFFF"     # &HBBGGRR is handled by the ASS writer
    highlight_color: str = "FF4D00"  # active-word color (hex RGB)
    emphasis_color: str = "FFD400"   # punch-word color (hex RGB)
    outline: int = 4
    margin_v: int = 200             # px from bottom at 1080p
    uppercase: bool = True
    max_words_per_line: int = 3
    # pop = animated word-pop lines; impact = ONE huge centered word at a
    # time; karaoke = classic fill line
    mode: Literal["pop", "impact", "karaoke"] = "pop"


class TextOverlay(BaseModel):
    """A big keyword that slams onto the screen at a key beat."""
    text: str
    at: float
    duration: float = 1.6
    enabled: bool = True
    x: float = 0.5                  # center, fraction of frame
    y: float = 0.36
    size: float = 1.0               # multiplier on the slam font size


class Segment(BaseModel):
    """A piece of A-roll (talking character) placed on the timeline."""
    id: str
    clip: str                       # filename inside the project's media dir
    in_s: float = 0.0
    out_s: float                    # exclusive end, seconds in source clip
    # how this segment ENTERS (transition from the previous segment)
    transition: Literal["cut", "fade", "crossfade", "slideleft",
                        "slideright", "wipeleft", "circleopen"] = "cut"
    transition_dur: float = 0.35
    # punch-in: "punch" = static 1.12x zoom (alternate with none on
    # consecutive same-clip segments for jump-cut rhythm); "slow" = creep-in
    zoom: Literal["none", "punch", "slow"] = "none"


class BrollInsert(BaseModel):
    """B-roll placed over the timeline. Audio of the A-roll continues underneath."""
    clip: str
    at: float                       # timeline seconds where it appears
    duration: float
    in_s: float = 0.0               # offset into the b-roll source
    mode: Literal["fullscreen", "pip"] = "fullscreen"
    enabled: bool = True
    # free transform (fractions of frame, center-anchored); when set these
    # override the mode preset — the editor's drag/scale writes them
    x: Optional[float] = None       # center x 0..1
    y: Optional[float] = None       # center y 0..1
    scale: Optional[float] = None   # width as fraction of frame width


class Music(BaseModel):
    file: str                       # uploaded filename or "library:<mood>.mp3"
    gain_db: float = -10.0
    duck_db: float = -12.0          # additional reduction under speech
    enabled: bool = True
    at: float = 0.0                 # timeline second where the bed enters
    in_s: float = 0.0               # offset into the music source
    fade_in: float = 0.8
    fade_out: float = 1.5


class SfxInsert(BaseModel):
    """A sound effect from the library (assets/sfx), placed on the timeline."""
    name: str                       # stem of a file in assets/sfx
    at: float                       # timeline seconds
    gain_db: float = -8.0
    enabled: bool = True


class EDL(BaseModel):
    version: int = 1
    width: int = 1920
    height: int = 1080
    fps: int = 30
    segments: list[Segment]
    broll: list[BrollInsert] = Field(default_factory=list)
    sfx: list[SfxInsert] = Field(default_factory=list)
    texts: list[TextOverlay] = Field(default_factory=list)
    emphasis_words: list[str] = Field(default_factory=list)
    words: list[WordTiming] = Field(default_factory=list)
    # planner-chosen silence: hide captions in these timeline ranges
    caption_mute: list[TimeRange] = Field(default_factory=list)
    caption_style: CaptionStyle = Field(default_factory=CaptionStyle)
    music: Optional[Music] = None
    grade: Literal["none", "clean", "vibrant", "cinematic", "moody"] = "clean"
    color_match_broll: bool = True  # auto-match b-roll exposure/sat to A-roll
    scrim: bool = True              # bottom gradient for caption legibility
    title: str = ""                 # optional opening hook text (first ~3s)
    notes: str = ""                 # planner's reasoning, for humans


class ClipMeta(BaseModel):
    filename: str
    role: Literal["aroll", "broll", "music", "styleref"]
    prompt: str = ""                # the generation prompt the user supplied
    duration: float = 0.0
    width: int = 0
    height: int = 0
    fps: float = 0.0
    has_audio: bool = False
    perception: dict = Field(default_factory=dict)  # Gemini Flash notes
    words: list[WordTiming] = Field(default_factory=list)  # WhisperX, source-clip time


class StageState(BaseModel):
    name: str
    status: Literal["pending", "running", "done", "skipped", "error"] = "pending"
    detail: str = ""


class Project(BaseModel):
    id: str
    name: str = "Untitled"
    created: str = ""
    script: str = ""
    aspect: Literal["auto", "16:9", "9:16", "1:1"] = "auto"
    style: dict = Field(default_factory=dict)  # extracted style profile
    clips: list[ClipMeta] = Field(default_factory=list)
    stages: list[StageState] = Field(default_factory=lambda: [
        StageState(name="ingest"),
        StageState(name="perceive"),
        StageState(name="plan"),
        StageState(name="render"),
        StageState(name="review"),
    ])
    edl: Optional[EDL] = None
    output: str = ""                # rendered file name when done
    error: str = ""
