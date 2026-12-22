"""Runs the licensing research step through the OpenKodo REST API.

Mirrors :class:`~music_copyright_checker.openrouter_researcher.OpenRouterResearcher`
(same ``research(request) -> (ResearchResult, meta)`` contract) but calls the
OpenKodo OpenAI-compatible endpoint with its default model.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from .openkodo_client import (
    DEFAULT_OPENKODO_MODEL,
    DEFAULT_OPENKODO_TIMEOUT,
    OpenKodoClient,
)
from .openrouter_researcher import OpenRouterResearcher


class OpenKodoResearcher(OpenRouterResearcher):
    """Wraps :class:`OpenKodoClient` to run the licensing-research prompt."""

    provider_label = "OpenKodo"

    def __init__(
        self,
        *,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        model: Optional[str] = None,
        timeout: float = DEFAULT_OPENKODO_TIMEOUT,
        web_search: bool = True,
        search_backend: Optional[str] = None,
        exa_api_key: Optional[str] = None,
        exa_base_url: Optional[str] = None,
        exa_timeout: Optional[float] = None,
        client: Optional[OpenKodoClient] = None,
    ) -> None:
        if client is None:
            client_kwargs: Dict[str, Any] = {
                "api_key": api_key,
                "timeout": timeout,
                "search_backend": search_backend,
                "exa_api_key": exa_api_key,
            }
            if base_url is not None:
                client_kwargs["base_url"] = base_url
            if exa_base_url is not None:
                client_kwargs["exa_base_url"] = exa_base_url
            if exa_timeout is not None:
                client_kwargs["exa_timeout"] = exa_timeout
            client = OpenKodoClient(**client_kwargs)
        super().__init__(
            model=model,
            timeout=timeout,
            web_search=web_search,
            client=client,
        )
