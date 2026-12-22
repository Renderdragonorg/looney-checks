"""Direct OpenKodo chat-completions client.

OpenKodo exposes an OpenAI-compatible Chat Completions API at
``https://api.openkodo.ai/v1``. This client reuses
:class:`~music_copyright_checker.openrouter_client.OpenRouterClient` and only
changes the provider-specific details:

* auth comes from an explicit ``api_key=``, ``OPENKODO_API_KEY``, or the local
  OpenKodo config file (``~/.config/openkodo/config.json``);
* the base URL can be overridden with ``OPENKODO_BASE_URL`` or the config
  file's ``base_url`` (normalized to include ``/v1``);
* OpenKodo does not implement OpenRouter's ``openrouter:web_search`` server
  tool, so live web research uses the client-side Exa function tool
  (``EXA_API_KEY``) when web search is enabled.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, Optional

from .env import load_env_file
from .errors import OpenKodoError
from .openrouter_client import OpenRouterClient

# Load OPENKODO_API_KEY (etc.) into os.environ without overriding real env.
load_env_file()

DEFAULT_OPENKODO_MODEL = "deepseek-v4.1-flash-1214"
DEFAULT_OPENKODO_BASE_URL = "https://api.openkodo.ai/v1"
DEFAULT_OPENKODO_TIMEOUT = 300.0
DEFAULT_OPENKODO_USER_AGENT = "music-copyright-checker/0.5.0"
DEFAULT_OPENKODO_MAX_TOKENS = 8_000
OPENKODO_API_KEY_ENV = "OPENKODO_API_KEY"
OPENKODO_BASE_URL_ENV = "OPENKODO_BASE_URL"
OPENKODO_MODEL_ENV = "OPENKODO_MODEL"
OPENKODO_CONFIG_PATH_ENV = "OPENKODO_CONFIG_PATH"
DEFAULT_OPENKODO_CONFIG_PATH = "~/.config/openkodo/config.json"


def openkodo_config_path() -> Path:
    """Return the configured OpenKodo config file path."""
    raw = os.environ.get(OPENKODO_CONFIG_PATH_ENV) or DEFAULT_OPENKODO_CONFIG_PATH
    return Path(raw).expanduser()


def load_openkodo_config() -> Dict[str, Any]:
    """Read the local OpenKodo config file, tolerating missing/malformed files."""
    path = openkodo_config_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _normalize_base_url(value: str) -> str:
    """Ensure the OpenKodo base URL points at the ``/v1`` API root."""
    url = value.strip().rstrip("/")
    if not url:
        return DEFAULT_OPENKODO_BASE_URL
    if not url.endswith("/v1"):
        url = f"{url}/v1"
    return url


class OpenKodoClient(OpenRouterClient):
    """OpenKodo chat-completions client used by the researcher."""

    provider_label = "OpenKodo"
    error_class = OpenKodoError
    api_key_env = OPENKODO_API_KEY_ENV
    default_model = DEFAULT_OPENKODO_MODEL
    # OpenKodo is OpenAI-compatible but does not implement OpenRouter's
    # server-side search tool; use the client-side Exa tool instead.
    supports_server_web_search = False

    def __init__(
        self,
        *,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        timeout: float = DEFAULT_OPENKODO_TIMEOUT,
        user_agent: Optional[str] = DEFAULT_OPENKODO_USER_AGENT,
        max_tokens: Optional[int] = DEFAULT_OPENKODO_MAX_TOKENS,
        search_backend: Optional[str] = None,
        exa_api_key: Optional[str] = None,
        exa_base_url: Optional[str] = None,
        exa_timeout: Optional[float] = None,
    ) -> None:
        config = load_openkodo_config()
        resolved_base_url = (
            base_url
            or os.environ.get(OPENKODO_BASE_URL_ENV)
            or (config.get("base_url") if isinstance(config.get("base_url"), str) else None)
            or DEFAULT_OPENKODO_BASE_URL
        )
        super().__init__(
            api_key=api_key,
            base_url=_normalize_base_url(resolved_base_url),
            timeout=timeout,
            search_backend=search_backend,
            exa_api_key=exa_api_key,
            **({} if exa_base_url is None else {"exa_base_url": exa_base_url}),
            exa_timeout=exa_timeout,
        )
        self._user_agent = user_agent
        self._max_tokens = max_tokens
        # Allow OPENKODO_MODEL to override the default when no explicit model
        # is passed to the client/researcher.
        self.default_model = os.environ.get(OPENKODO_MODEL_ENV) or DEFAULT_OPENKODO_MODEL

    @property
    def mode(self) -> str:
        return "openkodo"

    def _resolve_key(self) -> str:
        key = (self._api_key or os.environ.get(self.api_key_env) or "").strip()
        if not key:
            config = load_openkodo_config()
            config_key = config.get("api_key")
            if isinstance(config_key, str):
                key = config_key.strip()
        if not key:
            raise self.error_class(
                f"{self.provider_label} API key is not configured. Set {self.api_key_env}, "
                f"add \"api_key\" to {openkodo_config_path()}, or pass an explicit api_key=... "
                "to Pipeline."
            )
        return key

    def _extra_body(self) -> Dict[str, Any]:
        body: Dict[str, Any] = {}
        if self._max_tokens:
            body["max_tokens"] = self._max_tokens
        return body

    def _extra_headers(self) -> Dict[str, str]:
        headers: Dict[str, str] = {}
        if self._user_agent:
            headers["User-Agent"] = self._user_agent
        return headers
