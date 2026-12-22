"""End-to-end orchestration: source -> normalized metadata -> AI research -> result.

This is the package's main entry point. It intentionally has zero UI
dependencies - it's meant to be imported by a Tauri backend (via a Python
sidecar/RPC layer), a CLI, a test suite, or anything else.

Typical usage::

    from music_copyright_checker import Pipeline

    # Default chain is OpenKodo (primary) -> opencode (fallback) ->
    # OpenRouter (fallback). OpenKodo reads OPENKODO_API_KEY or
    # ~/.config/openkodo/config.json; pass ai_backend="..."/model overrides to change it.
    pipeline = Pipeline()

    result = pipeline.check_spotify_url("https://open.spotify.com/track/....")
    print(result.to_dict())

    result_yt = pipeline.check_youtube_url("https://www.youtube.com/watch?v=...")
    print(result_yt.to_dict())

    result2 = pipeline.check_file("/path/to/song.mp3")
    print(result2.to_dict())
"""

from __future__ import annotations

import os
import re
from typing import Any, Callable, Dict, Mapping, Optional, Sequence

from .ai_researcher import AIResearcher, DEFAULT_OPENCODE_MODEL, DEFAULT_OPENCODE_TIMEOUT
from .exa_search import DEFAULT_EXA_BASE_URL
from .fallback_researcher import FallbackResearcher
from .openrouter_client import (
    DEFAULT_OPENROUTER_BASE_URL,
    DEFAULT_OPENROUTER_MODEL,
    DEFAULT_OPENROUTER_TIMEOUT,
)
from .openrouter_researcher import OpenRouterResearcher
from .openkodo_client import (
    DEFAULT_OPENKODO_MODEL,
    DEFAULT_OPENKODO_TIMEOUT,
)
from .openkodo_researcher import OpenKodoResearcher
from .opencode_go_client import (
    DEFAULT_OPENCODE_GO_BASE_URL,
    DEFAULT_OPENCODE_GO_MODEL,
    DEFAULT_OPENCODE_GO_TIMEOUT,
)
from .opencode_go_researcher import OpenCodeGoResearcher
from .openai_compatible_client import DEFAULT_OPENAI_COMPAT_TIMEOUT
from .openai_compatible_researcher import OpenAICompatibleResearcher
from .cache import (
    DEFAULT_FILE_METADATA_TTL_SECONDS,
    DEFAULT_METADATA_TTL_SECONDS,
    DEFAULT_NOT_FOUND_RESEARCH_TTL_SECONDS,
    DEFAULT_PARTIAL_RESEARCH_TTL_SECONDS,
    DEFAULT_RESEARCH_TTL_SECONDS,
    CacheStore,
    InFlight,
    file_metadata_value,
    hash_file,
    metadata_cache_key,
    research_cache_key,
)
from .errors import InvalidYouTubeURLError, MusicCheckerError, YouTubeLookupError
from .file_source import FileSource
from .renderdragon_source import (
    RenderDragonSource,
    parse_music_link,
    renderdragon_identity,
)
from .models import (
    Credit,
    CopyrightCheckResult,
    LookupRequest,
    PlatformAssessment,
    TrackCredits,
    TrackMetadata,
    file_metadata_from_dict,
    research_result_from_dict,
    track_credits_from_dict,
    track_metadata_from_dict,
)
from .prompts import RESEARCH_PROMPT_VERSION
from .spotify_source import SpotifySource, parse_track_id
from .youtube_source import YouTubeSource, parse_video_id


def _query_identity(query: str) -> str:
    """Normalize a free-text search query for the query->video-id cache."""
    return re.sub(r"\s+", " ", (query or "").strip().casefold())


# Subscription-only production-music catalogs. They market themselves as
# "royalty-free", but the licence exists only for creators with an active paid
# subscription, so their tracks must never surface as `free_to_use`.
_SUBSCRIPTION_LIBRARY_RE = re.compile(
    r"\b(epidemic\s?sound|artlist|artgrid|musicbed|soundstripe|uppbeat|premiumbeat)\b",
    re.IGNORECASE,
)
_SUBSCRIPTION_LIBRARY_DISPLAY = {
    "premiumbeat": "PremiumBeat",
}


def _subscription_libraries_in(texts: Sequence[Optional[str]]) -> list[str]:
    """Return display-ready names of subscription libraries mentioned in `texts`."""
    names: List[str] = []
    for text in texts:
        if not text:
            continue
        match = _SUBSCRIPTION_LIBRARY_RE.search(text)
        if not match:
            continue
        name = _SUBSCRIPTION_LIBRARY_DISPLAY.get(
            match.group(1).lower(), match.group(1).title()
        )
        if name.lower() not in {n.lower() for n in names}:
            names.append(name)
    return names


def _guard_subscription_library_result(result: "CopyrightCheckResult") -> None:
    """Correct over-permissive verdicts for subscription-library tracks.

    The AI researcher can read the library's own "royalty-free" marketing and
    report a paid-subscription catalog track as `free_to_use`. When the track's
    label or a research match names such a library, any `free_to_use` verdict
    is downgraded to `clearance_required` with an explanatory caveat. Runs on
    cached results too, so stale AI output is corrected without waiting for the
    research cache to expire.
    """
    assessment = result.research.usage_assessment
    if "free_to_use" not in (
        assessment.video_verdict,
        assessment.social_media_verdict,
        assessment.reality_tv_verdict,
    ):
        return
    texts = [result.request.track.label or ""]
    for match in result.research.matches:
        texts.extend([match.label, match.publisher, match.rights_holder, match.license_type])
    libraries = _subscription_libraries_in(texts)
    if not libraries:
        return
    library = ", ".join(libraries)
    for attr in ("video_verdict", "social_media_verdict", "reality_tv_verdict"):
        if getattr(assessment, attr) == "free_to_use":
            setattr(assessment, attr, "clearance_required")
    if assessment.social_media_commercial_verdict == "free_to_use":
        assessment.social_media_commercial_verdict = "clearance_required"
    for platform in assessment.social_media_platforms.values():
        if platform.verdict == "free_to_use":
            platform.verdict = "clearance_required"
        if platform.enforcement_risk == "low":
            platform.enforcement_risk = "high"
    if assessment.social_media_risk in {"low", "unknown"}:
        assessment.social_media_risk = "high"
    caveat = (
        f"{library} is a paid subscription library: its catalog is only cleared "
        "for creators with an active subscription, so this track is not free to use."
    )
    if caveat not in assessment.caveats:
        assessment.caveats.append(caveat)


_SOCIAL_PLATFORM_NAMES = ("youtube", "tiktok", "instagram", "facebook")
_RISK_ORDER = {"unknown": 0, "low": 1, "medium": 2, "high": 3}


def _raise_risk(current: str, floor: str) -> str:
    if _RISK_ORDER.get(current, 0) < _RISK_ORDER.get(floor, 0):
        return floor
    return current


def _guard_social_media_result(result: "CopyrightCheckResult") -> None:
    """Normalize and tighten social-media assessments against over-permissive output.

    Platform enforcement is stricter than general permission: a track that still
    needs a sync or master licence cannot be `free_to_use`, business/brand use is
    at least as strict as personal use, and a clearance-required / restricted
    verdict cannot carry low enforcement risk. Also fills in missing per-platform
    entries from the overall social-media verdict so UIs always receive a stable
    YouTube/TikTok/Instagram/Facebook shape.
    """
    assessment = result.research.usage_assessment
    overall = assessment.social_media_verdict

    # Fill in missing platform entries with the overall verdict/risk.
    for name in _SOCIAL_PLATFORM_NAMES:
        if name not in assessment.social_media_platforms:
            assessment.social_media_platforms[name] = PlatformAssessment(
                verdict=overall,
                enforcement_risk=assessment.social_media_risk,
            )

    needs_clearance = (
        assessment.sync_license_required is True
        or assessment.master_license_required is True
    )
    if needs_clearance:
        if overall == "free_to_use":
            assessment.social_media_verdict = "clearance_required"
            overall = "clearance_required"
        if assessment.social_media_commercial_verdict == "free_to_use":
            assessment.social_media_commercial_verdict = "clearance_required"
        for platform in assessment.social_media_platforms.values():
            if platform.verdict == "free_to_use":
                platform.verdict = "clearance_required"
        caveat = (
            "A sync and/or master licence is still required, so this track is not "
            "free to use on social media."
        )
        if caveat not in assessment.caveats and len(assessment.caveats) < 5:
            assessment.caveats.append(caveat)

    # Commercial/brand use is stricter than general/personal social use.
    if (
        overall != "free_to_use"
        and assessment.social_media_commercial_verdict == "free_to_use"
    ):
        assessment.social_media_commercial_verdict = "clearance_required"
        caveat = (
            "Commercial/brand or monetized social-media use needs separate clearance."
        )
        if caveat not in assessment.caveats and len(assessment.caveats) < 5:
            assessment.caveats.append(caveat)

    # When general social-media use needs clearance, no platform can remain
    # unconditionally free (a platform library is not free_to_use).
    if overall in {"clearance_required", "likely_not_permitted_without_permission"}:
        for platform in assessment.social_media_platforms.values():
            if platform.verdict == "free_to_use":
                platform.verdict = "clearance_required"

    # Restrictive verdicts cannot claim low risk of claims/strikes.
    restrictive = {"clearance_required", "likely_not_permitted_without_permission"}
    if overall in restrictive or assessment.social_media_commercial_verdict in restrictive:
        assessment.social_media_risk = _raise_risk(assessment.social_media_risk, "high")
    for platform in assessment.social_media_platforms.values():
        if platform.verdict in restrictive:
            platform.enforcement_risk = _raise_risk(platform.enforcement_risk, "high")
        if platform.verdict == "free_to_use" and platform.enforcement_risk == "high":
            # A high-risk platform should not be presented as unconditionally free.
            platform.verdict = "clearance_required"


def _guard_known_strict_labels(result: "CopyrightCheckResult") -> None:
    """Raise social-media risk for well-known strict major-label catalogues.

    Major labels generally allow some UGC/fan use but enforce claims aggressively
    and require clearance for commercial/brand use. This does not override an
    explicit verified creator declaration; it only prevents a `free_to_use`
    social verdict when the track is clearly on a major label without one.
    """
    if result.research.usage_assessment.creator_declared_license:
        return
    assessment = result.research.usage_assessment
    texts = [result.request.track.label or ""]
    for match in result.research.matches:
        texts.extend([match.label, match.publisher, match.rights_holder])
        evidence = f"{match.license_type or ''} {match.notes or ''}".lower()
        if re.search(
            r"free to use|royalty[\s-]?free|public domain|creative commons|"
            r"permitted|allowed|fan content|ugc|social media (?:use|policy|licen[cs]e)",
            evidence,
        ):
            return
    strict = False
    for text in texts:
        lowered = (text or "").lower()
        if re.search(
            r"\b(universal music|umg|sony music|warner music|wmg|emi|atlantic records|"
            r"columbia records|interscope|capitol records|republic records|rca records)\b",
            lowered,
        ):
            strict = True
            break
    if not strict:
        return
    assessment.social_media_risk = _raise_risk(assessment.social_media_risk, "high")
    if assessment.social_media_commercial_verdict == "free_to_use":
        assessment.social_media_commercial_verdict = "clearance_required"
    if assessment.social_media_verdict == "free_to_use":
        assessment.social_media_verdict = "clearance_required"
        caveat = (
            "Major-label catalogue without explicit permission evidence: expect "
            "Content ID claims or takedowns, so clearance is required."
        )
        if caveat not in assessment.caveats and len(assessment.caveats) < 5:
            assessment.caveats.append(caveat)
    for platform in assessment.social_media_platforms.values():
        if platform.verdict == "free_to_use":
            platform.verdict = "clearance_required"
            platform.enforcement_risk = _raise_risk(platform.enforcement_risk, "high")
            if not platform.notes:
                platform.notes = "Major-label catalogue: expect Content ID claims; keep proof of any licence."
        else:
            platform.enforcement_risk = _raise_risk(platform.enforcement_risk, "high")



class _LazyResearcher:
    """Defer constructing a fallback backend until the chain reaches it."""

    def __init__(self, *, provider_label: str, mode: str, factory: Callable[[], Any]) -> None:
        self.provider_label = provider_label
        self._mode = mode
        self._factory = factory
        self._researcher: Optional[Any] = None

    @property
    def mode(self) -> str:
        if self._researcher is not None:
            try:
                return self._researcher.mode
            except Exception:  # pragma: no cover - defensive
                pass
        return self._mode

    @property
    def initialized(self) -> bool:
        return self._researcher is not None

    def research(self, request: LookupRequest) -> tuple[ResearchResult, Dict[str, Any]]:
        if self._researcher is None:
            self._researcher = self._factory()
        return self._researcher.research(request)


class Pipeline:
    """Wires together the Spotify/YouTube/file sources and the AI researcher."""

    def __init__(
        self,
        *,
        # Spotify
        spotify_language: str = "en",
        # YouTube Data API v3
        youtube_api_key: Optional[str] = None,
        # AI backend selection
        ai_backend: str = "openkodo",  # primary backend (see _VALID_AI_BACKENDS)
        ai_fallback_backends: Optional[Sequence[str]] = None,  # tried in order if primary fails;
        # defaults to ["opencode", "openrouter"] for the default OpenKodo primary
        ai_model: Optional[str] = None,  # override the primary backend's default model
        ai_models: Optional[Mapping[str, str]] = None,  # per-backend model overrides
        # Web search
        web_search_backend: str = "auto",  # "auto" | "server" | "exa" | "none"
        exa_api_key: Optional[str] = None,
        exa_base_url: str = DEFAULT_EXA_BASE_URL,
        exa_timeout: Optional[float] = None,
        # AI / OpenKodo direct REST (default primary backend)
        openkodo_api_key: Optional[str] = None,
        openkodo_base_url: Optional[str] = None,
        openkodo_web_search: bool = True,
        openkodo_timeout: float = DEFAULT_OPENKODO_TIMEOUT,
        # AI / OpenRouter direct REST (fallback backend)
        openrouter_api_key: Optional[str] = None,
        openrouter_base_url: str = DEFAULT_OPENROUTER_BASE_URL,
        openrouter_web_search: bool = True,
        openrouter_timeout: float = DEFAULT_OPENROUTER_TIMEOUT,
        # AI / OpenCode Go direct REST (optional backend)
        opencode_go_api_key: Optional[str] = None,
        opencode_go_base_url: str = DEFAULT_OPENCODE_GO_BASE_URL,
        opencode_go_web_search: bool = True,
        opencode_go_timeout: float = DEFAULT_OPENCODE_GO_TIMEOUT,
        # AI / generic OpenAI-compatible direct REST (optional backend)
        openai_compatible_api_key: Optional[str] = None,
        openai_compatible_base_url: Optional[str] = None,
        openai_compatible_model: Optional[str] = None,
        openai_compatible_api_key_env: Optional[str] = None,
        openai_compatible_web_search: bool = True,
        openai_compatible_timeout: Optional[float] = None,
        # AI / opencode-harness (optional legacy backend)
        opencode_server: Optional[str] = None,
        opencode_binary: str = "opencode",
        opencode_model: Optional[str] = DEFAULT_OPENCODE_MODEL,
        opencode_auto_approve: bool = True,
        opencode_timeout: float = DEFAULT_OPENCODE_TIMEOUT,
        opencode_username: Optional[str] = None,
        opencode_password: Optional[str] = None,
        opencode_auto_install: bool = False,
        run_ai_research: bool = True,
        cache_enabled: bool = True,
        cache_path: Optional[str] = None,
        cache_store: Optional[CacheStore] = None,
        metadata_ttl_seconds: float = DEFAULT_METADATA_TTL_SECONDS,
        file_metadata_ttl_seconds: float = DEFAULT_FILE_METADATA_TTL_SECONDS,
        research_ttl_seconds: float = DEFAULT_RESEARCH_TTL_SECONDS,
    ) -> None:
        self._spotify = SpotifySource(language=spotify_language)
        self._youtube = YouTubeSource(api_key=youtube_api_key)
        self._renderdragon = RenderDragonSource()
        self._file = FileSource()
        self._run_ai_research = run_ai_research
        self._ai_backend = ai_backend
        self._ai_model_override = ai_model
        self._ai_models: Dict[str, str] = {str(k): str(v) for k, v in (ai_models or {}).items()}
        if ai_fallback_backends is None:
            fallback_backends = (
                ["opencode", "openrouter"] if ai_backend == "openkodo" else []
            )
        else:
            fallback_backends = [str(backend) for backend in ai_fallback_backends]
        self._ai_backends = [ai_backend, *fallback_backends]
        invalid = [backend for backend in self._ai_backends if backend not in self._VALID_AI_BACKENDS]
        if invalid:
            allowed = ", ".join(sorted(self._VALID_AI_BACKENDS))
            raise ValueError(f"ai_backend/ai_fallback_backends must be one of: {allowed}.")
        # De-duplicate while preserving order so a fallback never repeats the primary.
        deduped: list[str] = []
        for backend in self._ai_backends:
            if backend not in deduped:
                deduped.append(backend)
        self._ai_backends = deduped

        # Web search config shared by every REST backend.
        self._web_search_backend = web_search_backend
        self._exa_api_key = exa_api_key
        self._exa_base_url = exa_base_url
        self._exa_timeout = exa_timeout

        # Per-backend connection settings.
        self._openkodo_api_key = openkodo_api_key
        self._openkodo_base_url = openkodo_base_url
        self._openkodo_web_search = openkodo_web_search
        self._openkodo_timeout = openkodo_timeout
        self._openrouter_api_key = openrouter_api_key
        self._openrouter_base_url = openrouter_base_url
        self._openrouter_web_search = openrouter_web_search
        self._openrouter_timeout = openrouter_timeout
        self._opencode_go_api_key = opencode_go_api_key
        self._opencode_go_base_url = opencode_go_base_url
        self._opencode_go_web_search = opencode_go_web_search
        self._opencode_go_timeout = opencode_go_timeout
        self._openai_compatible_api_key = openai_compatible_api_key
        self._openai_compatible_base_url = openai_compatible_base_url
        self._openai_compatible_model = openai_compatible_model
        self._openai_compatible_api_key_env = openai_compatible_api_key_env
        self._openai_compatible_web_search = openai_compatible_web_search
        self._openai_compatible_timeout = (
            openai_compatible_timeout if openai_compatible_timeout is not None else DEFAULT_OPENAI_COMPAT_TIMEOUT
        )
        self._opencode_server = opencode_server
        self._opencode_binary = opencode_binary
        self._opencode_model = opencode_model
        self._opencode_auto_approve = opencode_auto_approve
        self._opencode_timeout = opencode_timeout
        self._opencode_username = opencode_username
        self._opencode_password = opencode_password
        self._opencode_auto_install = opencode_auto_install

        self._ai_model = self._model_for(ai_backend) or self._default_model_for(ai_backend)
        # Cache identity covers the whole chain so a fallback result is never
        # served as if the primary backend produced it.
        self._ai_cache_identity = "|".join(
            f"{backend}:{self._model_for(backend) or self._default_model_for(backend)}"
            for backend in self._ai_backends
        )

        self._metadata_ttl_seconds = metadata_ttl_seconds
        self._file_metadata_ttl_seconds = file_metadata_ttl_seconds
        self._research_ttl_seconds = research_ttl_seconds
        self._cache = (cache_store or CacheStore(cache_path)) if cache_enabled else None
        self._in_flight = InFlight()
        self._ai: Optional[Any] = None
        if run_ai_research:
            researchers = [self._build_researcher(backend) for backend in self._ai_backends]
            self._ai = researchers[0] if len(researchers) == 1 else FallbackResearcher(researchers)

    # -- AI backend construction ---------------------------------------

    _VALID_AI_BACKENDS = {"openkodo", "openrouter", "opencode-go", "openai-compatible", "opencode"}

    def _default_model_for(self, backend: str) -> str:
        if backend == "openkodo":
            return os.environ.get("OPENKODO_MODEL") or DEFAULT_OPENKODO_MODEL
        if backend == "openrouter":
            return DEFAULT_OPENROUTER_MODEL
        if backend == "opencode-go":
            return DEFAULT_OPENCODE_GO_MODEL
        if backend == "openai-compatible":
            return self._openai_compatible_model or os.environ.get("OPENAI_COMPAT_MODEL") or ""
        return self._opencode_model or DEFAULT_OPENCODE_MODEL

    def _model_for(self, backend: str) -> str:
        if backend == self._ai_backend and self._ai_model_override:
            return self._ai_model_override
        override = self._ai_models.get(backend)
        if override:
            return override
        return self._default_model_for(backend)

    def _build_researcher(self, backend: str) -> Any:
        model = self._model_for(backend)
        shared = {
            "search_backend": self._web_search_backend,
            "exa_api_key": self._exa_api_key,
            "exa_base_url": self._exa_base_url,
            "exa_timeout": self._exa_timeout,
        }
        if backend == "openkodo":
            return OpenKodoResearcher(
                api_key=self._openkodo_api_key,
                base_url=self._openkodo_base_url,
                model=model or DEFAULT_OPENKODO_MODEL,
                timeout=self._openkodo_timeout,
                web_search=self._openkodo_web_search,
                **shared,
            )
        if backend == "openrouter":
            return OpenRouterResearcher(
                api_key=self._openrouter_api_key,
                base_url=self._openrouter_base_url,
                model=model or DEFAULT_OPENROUTER_MODEL,
                timeout=self._openrouter_timeout,
                web_search=self._openrouter_web_search,
                **shared,
            )
        if backend == "opencode-go":
            return OpenCodeGoResearcher(
                api_key=self._opencode_go_api_key,
                base_url=self._opencode_go_base_url,
                model=model or DEFAULT_OPENCODE_GO_MODEL,
                timeout=self._opencode_go_timeout,
                web_search=self._opencode_go_web_search,
                **shared,
            )
        if backend == "openai-compatible":
            return OpenAICompatibleResearcher(
                api_key=self._openai_compatible_api_key,
                base_url=self._openai_compatible_base_url,
                model=model or None,
                timeout=self._openai_compatible_timeout,
                api_key_env=self._openai_compatible_api_key_env,
                web_search=self._openai_compatible_web_search,
                **shared,
            )
        # Build the opencode fallback lazily so a machine without the
        # opencode CLI can still construct the default chain and fail over to
        # OpenRouter. This also avoids auto-installing opencode until the
        # fallback is actually needed.
        return _LazyResearcher(
            provider_label="OpenCode",
            mode="process",
            factory=lambda: self._build_opencode_researcher(model or DEFAULT_OPENCODE_MODEL),
        )

    def _build_opencode_researcher(self, model: str) -> Any:
        if self._opencode_auto_install and self._opencode_server is None:
            from .bootstrap import ensure_opencode

            self._opencode_binary = ensure_opencode(self._opencode_binary, auto_install=True)
        return AIResearcher(
            server=self._opencode_server,
            binary=self._opencode_binary,
            model=model,
            auto_approve=self._opencode_auto_approve,
            timeout=self._opencode_timeout,
            username=self._opencode_username,
            password=self._opencode_password,
        )

    # -- public API ---------------------------------------------------

    def check_spotify_url(
        self,
        url_or_uri: str,
        *,
        progress: Optional[Callable[[str, str], None]] = None,
        refresh: bool = False,
    ) -> CopyrightCheckResult:
        """Look up a Spotify track URL/URI, then run AI licensing research on it."""
        track_id = parse_track_id(url_or_uri)
        metadata_cache_hit = False
        track: TrackMetadata
        credits_: TrackCredits
        cache_key = metadata_cache_key("spotify", track_id)
        if progress:
            progress("identifying_track", "Fetching Spotify metadata and credits.")
        cached = None if refresh or self._cache is None else self._cache.get(cache_key)
        if cached is not None:
            try:
                track = track_metadata_from_dict(cached.value["track"])
                credits_ = track_credits_from_dict(cached.value["credits"])
                metadata_cache_hit = True
            except (AttributeError, KeyError, TypeError, ValueError):
                cached = None
        if cached is None:
            track, credits_ = self._spotify.fetch(url_or_uri)
            if self._cache is not None:
                self._cache.set(
                    cache_key,
                    {"track": track.to_dict(), "credits": credits_.to_dict()},
                    self._metadata_ttl_seconds,
                )
        request = LookupRequest(
            source="spotify",
            input_ref=url_or_uri,
            track=track,
            credits=credits_,
        )
        return self._run(
            request,
            progress=progress,
            refresh=refresh,
            metadata_cache_hit=metadata_cache_hit,
        )

    def check_youtube_url(
        self,
        url_or_query: str,
        *,
        progress: Optional[Callable[[str, str], None]] = None,
        refresh: bool = False,
    ) -> CopyrightCheckResult:
        """Look up a YouTube video (URL, id, or search query), then run AI licensing research.

        Mirrors :meth:`check_spotify_url`: metadata/credits are cached by video
        id, then the normalized request is handed to the AI researcher. A
        free-text query is resolved through ``search.list`` first, and that
        query -> video-id mapping is cached to conserve API quota.
        """
        if progress:
            progress("identifying_track", "Resolving the YouTube video and fetching metadata.")
        video_id = self._resolve_youtube_video_id(url_or_query, refresh=refresh)
        metadata_cache_hit = False
        track: TrackMetadata
        credits_: TrackCredits
        cache_key = metadata_cache_key("youtube", video_id)
        cached = None if refresh or self._cache is None else self._cache.get(cache_key)
        if cached is not None:
            try:
                track = track_metadata_from_dict(cached.value["track"])
                credits_ = track_credits_from_dict(cached.value["credits"])
                metadata_cache_hit = True
            except (AttributeError, KeyError, TypeError, ValueError):
                cached = None
        if cached is None:
            track, credits_ = self._youtube.fetch_video(video_id)
            if self._cache is not None:
                self._cache.set(
                    cache_key,
                    {"track": track.to_dict(), "credits": credits_.to_dict()},
                    self._metadata_ttl_seconds,
                )
        request = LookupRequest(
            source="youtube",
            input_ref=url_or_query,
            track=track,
            credits=credits_,
        )
        return self._run(
            request,
            progress=progress,
            refresh=refresh,
            metadata_cache_hit=metadata_cache_hit,
        )

    def search_youtube(self, query: str, *, limit: int = 5) -> list[Dict[str, Any]]:
        """Search YouTube for candidates (with thumbnails) instead of auto-picking.

        Lets a controller show the top matches and choose one; pass the chosen
        ``video_id``/``url`` to :meth:`check_youtube_url` to run the actual
        copyright check. Free-text queries to :meth:`check_youtube_url` still
        auto-select the best match.
        """
        query = (query or "").strip()
        if not query:
            raise YouTubeLookupError("A non-empty search query is required.")
        return self._youtube.search_videos(query, limit=limit)

    def _resolve_youtube_video_id(self, url_or_query: str, *, refresh: bool = False) -> str:
        try:
            return parse_video_id(url_or_query)
        except InvalidYouTubeURLError:
            pass
        query_key = metadata_cache_key("youtube-query", _query_identity(url_or_query))
        if not refresh and self._cache is not None:
            cached = self._cache.get(query_key)
            if cached is not None and cached.value.get("video_id"):
                return str(cached.value["video_id"])
        video_id = self._youtube.search_video(url_or_query)
        if self._cache is not None:
            self._cache.set(query_key, {"video_id": video_id}, self._metadata_ttl_seconds)
        return video_id

    def check_renderdragon_url(
        self,
        link: str,
        *,
        progress: Optional[Callable[[str, str], None]] = None,
        refresh: bool = False,
    ) -> CopyrightCheckResult:
        """Resolve a renderdragon.org music link, then run AI licensing research on it.

        Mirrors :meth:`check_youtube_url`: the resolved metadata/credits are
        cached by RenderDragon resource id (falling back to the raw audio URL),
        then the normalized request is handed to the AI researcher.
        """
        if progress:
            progress("identifying_track", "Resolving the RenderDragon music link.")
        params = parse_music_link(link)
        identity = renderdragon_identity(params)
        metadata_cache_hit = False
        track: TrackMetadata
        credits_: TrackCredits
        cache_key = metadata_cache_key("renderdragon", identity)
        cached = None if refresh or self._cache is None else self._cache.get(cache_key)
        if cached is not None:
            try:
                track = track_metadata_from_dict(cached.value["track"])
                credits_ = track_credits_from_dict(cached.value["credits"])
                metadata_cache_hit = True
            except (AttributeError, KeyError, TypeError, ValueError):
                cached = None
        if cached is None:
            track, credits_ = self._renderdragon.fetch_params(params)
            if self._cache is not None:
                self._cache.set(
                    cache_key,
                    {"track": track.to_dict(), "credits": credits_.to_dict()},
                    self._metadata_ttl_seconds,
                )
        request = LookupRequest(
            source="renderdragon",
            input_ref=link,
            track=track,
            credits=credits_,
        )
        return self._run(
            request,
            progress=progress,
            refresh=refresh,
            metadata_cache_hit=metadata_cache_hit,
        )

    def check_file(
        self,
        path: str,
        *,
        progress: Optional[Callable[[str, str], None]] = None,
        fallback_title: Optional[str] = None,
        refresh: bool = False,
    ) -> CopyrightCheckResult:
        """Read tags off a local audio file, then run AI licensing research on it."""
        if progress:
            progress("extracting_metadata", "Reading audio tags and technical metadata.")
        file_hash = None
        if os.path.isfile(path):
            try:
                file_hash = hash_file(path)
            except OSError:
                # Let FileSource produce the normal user-facing metadata error.
                file_hash = None
        metadata_cache_hit = False
        file_cache_key = metadata_cache_key("file-sha256", file_hash) if file_hash else None
        cached = (
            None
            if refresh or self._cache is None or file_cache_key is None
            else self._cache.get(file_cache_key)
        )
        if cached is not None:
            try:
                file_meta = file_metadata_from_dict(cached.value, path=path)
                metadata_cache_hit = True
            except (AttributeError, TypeError, ValueError):
                cached = None
        if cached is None:
            file_meta = self._file.fetch(path, fallback_title=fallback_title)
            if self._cache is not None and file_cache_key is not None:
                self._cache.set(
                    file_cache_key,
                    file_metadata_value(file_meta),
                    self._file_metadata_ttl_seconds,
                )
        track = TrackMetadata(
            name=file_meta.title,
            artists=file_meta.artists,
            album=file_meta.album,
            album_artists=[file_meta.album_artist] if file_meta.album_artist else [],
            release_date=file_meta.date,
            isrc=file_meta.isrc,
            duration_ms=int(file_meta.duration_seconds * 1000) if file_meta.duration_seconds else None,
        )
        credits_ = TrackCredits(
            available=bool(file_meta.artists),
            source_note=(
                "derived from local file tags only" if file_meta.artists else "no artist tag present in file"
            ),
            performers=[Credit(name=a, role="Performer") for a in file_meta.artists],
        )
        request = LookupRequest(
            source="file",
            input_ref=path,
            track=track,
            credits=credits_,
            file_metadata=file_meta,
        )
        return self._run(
            request,
            progress=progress,
            refresh=refresh,
            metadata_cache_hit=metadata_cache_hit,
            fallback_identity=f"file-sha256:{file_hash}" if file_hash else None,
        )

    def build_request_json(self, request: LookupRequest) -> Dict[str, Any]:
        """Expose the normalized JSON payload without running AI research (for UI previews)."""
        return request.to_dict()

    # -- internals ------------------------------------------------------

    def _run(
        self,
        request: LookupRequest,
        *,
        progress: Optional[Callable[[str, str], None]] = None,
        refresh: bool = False,
        metadata_cache_hit: bool = False,
        fallback_identity: Optional[str] = None,
    ) -> CopyrightCheckResult:
        if not self._run_ai_research or self._ai is None:
            from .models import ResearchResult

            result = CopyrightCheckResult(
                request=request,
                research=ResearchResult(summary="AI research step was disabled for this run."),
                ai_meta={"metadata_cache_hit": metadata_cache_hit},
            )
            if progress:
                progress("complete", "Metadata extraction finished; AI research was disabled.")
            return result

        cache_key = research_cache_key(
            request,
            model=getattr(self, "_ai_cache_identity", None) or self._ai_model,
            prompt_version=RESEARCH_PROMPT_VERSION,
            fallback_identity=fallback_identity,
        )
        cached = None if refresh or self._cache is None else self._cache.get(cache_key)
        if cached is not None:
            try:
                research_result = research_result_from_dict(cached.value["research"])
                ai_meta = dict(cached.value.get("ai_meta") or {})
                ai_meta["cost"] = 0.0
                ai_meta["tokens"] = {}
                ai_meta["cache_hit"] = True
                ai_meta["cache_age_seconds"] = round(cached.age_seconds, 3)
                ai_meta["cached_at"] = cached.created_at
            except (AttributeError, KeyError, TypeError, ValueError):
                cached = None
        if cached is None:
            if progress:
                progress("researching", "Searching rights, licensing, and usage sources with AI.")
            lock = self._in_flight.lock_for(cache_key)
            with lock:
                cached = None if refresh or self._cache is None else self._cache.get(cache_key)
                if cached is not None:
                    try:
                        research_result = research_result_from_dict(cached.value["research"])
                        ai_meta = dict(cached.value.get("ai_meta") or {})
                        ai_meta["cost"] = 0.0
                        ai_meta["tokens"] = {}
                        ai_meta["cache_hit"] = True
                        ai_meta["cache_age_seconds"] = round(cached.age_seconds, 3)
                        ai_meta["cached_at"] = cached.created_at
                    except (AttributeError, KeyError, TypeError, ValueError):
                        cached = None
                if cached is None:
                    research_result, ai_meta = self._ai.research(request)
                    ai_meta = dict(ai_meta)
                    ai_meta["cache_hit"] = False
                    if self._cache is not None:
                        research_ttl = self._research_ttl_seconds
                        if research_result.status == "partial":
                            research_ttl = min(
                                research_ttl, DEFAULT_PARTIAL_RESEARCH_TTL_SECONDS
                            )
                        elif research_result.status == "not_found":
                            research_ttl = min(
                                research_ttl, DEFAULT_NOT_FOUND_RESEARCH_TTL_SECONDS
                            )
                        self._cache.set(
                            cache_key,
                            {
                                "research": research_result.to_dict(),
                                "ai_meta": ai_meta,
                            },
                            research_ttl,
                        )
        ai_meta["metadata_cache_hit"] = metadata_cache_hit
        result = CopyrightCheckResult(request=request, research=research_result, ai_meta=ai_meta)
        _guard_subscription_library_result(result)
        _guard_social_media_result(result)
        _guard_known_strict_labels(result)
        if progress:
            progress("complete", "Copyright and licensing research finished.")
        return result
