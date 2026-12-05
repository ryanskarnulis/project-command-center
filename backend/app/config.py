from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # env_ignore_empty: an empty env var (e.g. a blank optional value in a
    # compose .env) is treated as unset and falls back to the default, rather
    # than being parsed as "" — which would crash a typed-optional field.
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", env_ignore_empty=True
    )

    app_env: str = "development"
    database_url: str = "sqlite:///../data/app.db"

    # Host the API binds to. Constitution default is loopback-only; set to
    # "0.0.0.0" in .env to expose the API on the LAN.
    api_host: str = "127.0.0.1"

    # Port the dev API binds to (`python -m app.main`). 8101 sits in PCC's
    # 8100-8199 workspace block (8100 is the docker-published dashboard);
    # 8000 now belongs to the chess app. The docker image binds its own
    # container-internal 8000 in the Dockerfile CMD, independent of this.
    # Must be a real TCP port: 0 silently binds an ephemeral one (the API then
    # listens somewhere nobody is looking) and out-of-range values only blow up
    # later at socket bind — bad config must fail at startup.
    api_port: int = Field(default=8101, ge=1, le=65535)

    # Reverse-proxy trust list for the per-IP rate limiter.
    # Comma-separated IPs/CIDRs (e.g. "172.28.0.0/16"). Empty (default) = trust
    # nothing: the direct TCP peer is always the client, exactly as a direct bind.
    # Set this only to a proxy you control (the nginx container).
    trusted_proxy_ips: str = ""

    # OpenAI-compatible base URL of the shared llama-swap runtime
    # (../llama-swap/, the workspace-level owner of the GPU — see
    # docs/agent-design.md "Runtime"). Dev default reaches it on the host
    # loopback; the docker deployment overrides this with host.docker.internal
    # (see docker-compose.yml's extra_hosts stanza).
    llamacpp_base_url: str = "http://127.0.0.1:8200/v1"
    llamacpp_model: str = "qwen4-35b-a3b"
    # Per-request read timeout. Unset (the default) is no limit: a call takes as
    # long as the model needs (2026-12-04, no time limit on a model anywhere).
    # A value set must be positive and finite: it is handed straight to
    # httpx.Timeout, which accepts 0, negatives, inf and nan without complaint.
    llamacpp_timeout_seconds: float | None = Field(default=None, gt=0, allow_inf_nan=False)

    # Shared workspace speech service (../speech/: Speaches STT on 8400,
    # Kokoro-FastAPI TTS on 8410). Env var names are the fleet voice
    # contract's (../agent-standard/voice.md). Unset speech_base_url = voice
    # off: /api/voice endpoints answer 503, everything else untouched.
    speech_base_url: str | None = None
    # TTS on its own server (the house-voice Kokoro container); unset means
    # speech_base_url serves both STT and TTS.
    tts_base_url: str | None = None
    stt_model: str = "Systran/faster-whisper-small"
    tts_model: str = "speaches-ai/Kokoro-82M-v1.0-ONNX"
    tts_voice: str = "af_heart"

    # Shared workspace embeddings service (../embeddings/: EmbeddingGemma 2 on
    # 8600, OpenAI /v1/embeddings). The agent's pre-run gather (#415,
    # app/ai/gather.py) ranks tasks by meaning as well as keywords with it.
    # Unset = keywords alone; a stopped or slow service falls back the same way.
    embeddings_base_url: str | None = None
    # The service's llama.cpp build (its docker-compose image tag). It isn't
    # exposed over HTTP, and a new build can change the vectors, so the cache
    # is keyed on it beside the model name the server reports.
    embeddings_build: str = "b11541"
    # Where the task vectors persist between restarts (one JSON file, rebuilt
    # from scratch when deleted). Unset = in memory only, re-embedded at start.
    embeddings_cache_path: Path | None = None

    # Per-IP cap on the /voice endpoints, rate-limited like the agent surface.
    # STT/TTS round-trips are cheap CPU work but proxy to a shared service;
    # 30/min covers a lively hands-free conversation with headroom.
    # Must be positive: zero or negative is invalid configuration, not a way to
    # disable the limiter (the guarded endpoints depend on it).
    voice_requests_per_min: int = Field(default=30, gt=0)

    # Per-IP cap on POST /agent/conversations/{id}/messages — the one endpoint
    # that runs the model. A loop run takes seconds-to-minutes on the local
    # GPU, so 10/min is generous for a person and a brake on runaway clients.
    # Must be positive, for the same reason as voice_requests_per_min.
    agent_messages_per_min: int = Field(default=10, gt=0)

    # Whole-run wall clock for an agent message, covering the wait for the
    # conversation lock and the run. Unset (the default) is no limit: the run
    # and the wait take as long as they take (2026-12-04, accuracy over speed;
    # nginx and the frontend wait too). A value set must be positive and finite
    # (it is passed to a lock timeout, where 0 and negatives mean something else).
    agent_run_budget_seconds: float | None = Field(default=None, gt=0, allow_inf_nan=False)

    # Agent run trace (#400): when set, every agent run appends one JSONL
    # record to this file (app/ai/trace.py, docs/agent-tracing.md). Off by
    # default. A relative path resolves against the backend's working
    # directory; in the docker deployment put it under /data (the mounted
    # ./data) so it outlives the container. A failed write is logged and never
    # costs the run.
    pcc_trace_path: Path | None = None

    # Agent context capture (#401): when set, every model call appends one
    # JSONL line to this file — the request and response bodies byte for byte
    # and the prompt the server's chat template rendered from them
    # (app/ai/context_capture.py, docs/agent-context-capture.md). Off by
    # default and heavy (every call kept twice); turn it on to look into a
    # session, then off. Path rules as for pcc_trace_path. A failed capture is
    # logged and never costs the run.
    pcc_context_path: Path | None = None

    # Trash retention (issue #321): a trashed project or standalone task whose
    # ``deleted_at`` is older than this many days is permanently deleted by the
    # in-process retention job (app/jobs/trash_retention.py), along with
    # everything a manual purge of that row would take. 0 disables retention —
    # trash is kept forever and the UI drops its countdown copy. Must not be
    # negative: a negative window would read as "everything already expired".
    trash_retention_days: int = Field(default=30, ge=0)

    # Explicit CORS allow-list (the local Vite dev server).
    cors_origins: list[str] = [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ]
    # Also allow the Vite dev server when loaded from a private-LAN address
    # (host IP may change via DHCP, so match the range rather than a fixed IP).
    cors_origin_regex: str | None = (
        r"http://(localhost|127\.0\.0\.1"
        r"|10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
        r"|192\.168\.\d{1,3}\.\d{1,3}"
        r"|172\.(1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}):5173"
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()
