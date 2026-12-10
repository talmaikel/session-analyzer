"""Request and response models (validated by pydantic)."""

from typing import Annotated, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Turn(Strict):
    speaker: str = Field(min_length=1, max_length=100)
    start: float = Field(ge=0, description="seconds from the start of the excerpt")
    end: float = Field(ge=0, description="seconds from the start of the excerpt")
    text: str = Field(max_length=20_000)

    @model_validator(mode="after")
    def end_after_start(self) -> "Turn":
        if self.end <= self.start:
            raise ValueError("end must be greater than start")
        return self


class Roles(Strict):
    client: str = Field(min_length=1, max_length=100)
    therapist: str = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def different_speakers(self) -> "Roles":
        if self.client == self.therapist:
            raise ValueError("client and therapist must be different speakers")
        return self


class MediaInput(Strict):
    """An audio or video file, sent as a multipart file part named `file_field`."""

    type: Literal["media"]
    media_kind: Literal["full_video", "clip"] = Field(
        description="full_video: the whole video, cut by the worker; clip: already cut to the excerpt"
    )
    file_field: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_.-]+$")


class TranscriptInput(Strict):
    """A transcript given inline. With roles it goes straight to analysis."""

    type: Literal["transcript"]
    turns: list[Turn] = Field(min_length=1, max_length=10_000)
    roles: Roles | None = None

    @model_validator(mode="after")
    def roles_are_speakers(self) -> "TranscriptInput":
        if self.roles:
            speakers = {t.speaker for t in self.turns}
            missing = {self.roles.client, self.roles.therapist} - speakers
            if missing:
                raise ValueError(f"roles name speakers not in the transcript: {sorted(missing)}")
        return self


class SessionItem(Strict):
    title: str = Field(min_length=1, max_length=200)
    youtube_url: str = Field(max_length=500)
    excerpt_start: float = Field(ge=0, description="seconds from the start of the video")
    excerpt_duration: float = Field(gt=0, le=4 * 3600, description="seconds")
    input: Annotated[MediaInput | TranscriptInput, Field(discriminator="type")]

    @field_validator("youtube_url")
    @classmethod
    def is_youtube(cls, value: str) -> str:
        url = urlparse(value)
        if url.scheme not in ("http", "https") or (url.hostname or "").lower() not in YOUTUBE_HOSTS:
            raise ValueError("must be a YouTube URL")
        return value

    @model_validator(mode="after")
    def turns_inside_excerpt(self) -> "SessionItem":
        if isinstance(self.input, TranscriptInput):
            if any(t.end > self.excerpt_duration for t in self.input.turns):
                raise ValueError("a turn ends after the excerpt duration")
        return self


class ItemResult(BaseModel):
    """Outcome for one item of a batch, in the same order as the request."""

    index: int
    title: str | None = None
    accepted: bool
    job_id: str | None = None
    stage: str | None = None
    status: str | None = None
    # When not accepted:
    error: Literal["needs_attachment", "invalid", "unavailable"] | None = None
    message: str | None = None
    details: list[str] | None = None


class BatchResponse(BaseModel):
    accepted: int
    rejected: int
    items: list[ItemResult]


class SessionOut(BaseModel):
    job_id: str
    title: str
    stage: str | None
    status: str
    error_reason: str | None
    youtube_url: str
    excerpt_start: float
    excerpt_duration: float
    input_type: str
    media_kind: str | None
    roles: Roles | None
    transcript_ready: bool
    transcript_from_cache: bool | None = Field(
        None, description="true when the transcript was reused instead of calling Deepgram again")
    analysis_from_cache: bool | None = Field(
        None, description="true when the analysis was reused instead of calling the model again")
    result_ready: bool
    analysis_queued_at: str | None = None
    analysis_started_at: str | None = None
    analysis_wait_seconds: float | None = Field(
        None, description="seconds between queuing the analysis and the worker starting it")
    trace_id: str | None = Field(None, description="OpenTelemetry trace id of this job (search it in New Relic)")
    created_at: str
    updated_at: str


class StoredTurn(Turn):
    """A turn as workers store it in S3: with its id."""

    id: str = Field(min_length=1, max_length=20)


class TurnOut(BaseModel):
    id: str
    speaker: str
    start: float
    end: float
    text: str
    link: str = Field(description="opens the YouTube video at this turn (excerpt_start + start)")


class TranscriptOut(BaseModel):
    job_id: str
    roles: Roles | None
    turns: list[TurnOut]


class ClipLinkOut(BaseModel):
    url: str
    expires_in_seconds: int


class ReviewIn(Strict):
    """The therapist's mark on one finding or follow-up question."""

    verdict: Literal["agree", "disagree"]
    note: str | None = Field(None, max_length=1000)
