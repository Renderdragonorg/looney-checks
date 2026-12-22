# v0.5.0 — Social-media copyright standards + OpenKodo primary chain

Minor release. Hardens social-media licensing assessments for YouTube,
TikTok, Instagram, and Facebook, and makes OpenKodo the default primary AI
backend with opencode and OpenRouter as fallbacks.

- Release: <https://github.com/Renderdragonorg/looney-checks/releases/tag/v0.5.0>
- Previous version: `0.4.2`
- Compare: <https://github.com/Renderdragonorg/looney-checks/compare/v0.4.2...v0.5.0>

---

## 1. Why

Music rights holders enforce very differently on social platforms. Some
labels and studios allow fan/UGC use or tolerate short clips; others issue
Content ID claims, mutes, strikes, or takedowns aggressively, and policies can
change without notice. A single "social media" verdict hid that platform and
usage-context difference, and a `free_to_use` result could appear even when
sync/master licences were still required.

Separately, the default research backend was OpenRouter. OpenKodo is now the
default primary, with `opencode` as the first fallback and OpenRouter as the
second.

## 2. What changed

### 2.1 Social-media research and result shape

`prompts.py` (`RESEARCH_PROMPT_VERSION` `7 → 8`) now requires the AI to
assess social-media use per platform — YouTube/Shorts, TikTok, Instagram, and
Facebook — and to distinguish personal/non-commercial creator use from
business, brand, sponsored, or monetized use. It also accounts for platform
music libraries (YouTube Audio Library / Creator Music, TikTok Commercial
Music Library, Meta Sound Collection), Content ID claim/mute/takedown behavior,
strike risk, and label/studio fan-content or UGC policies. A platform library
entry, Content ID claim behavior, or another creator's usage is never treated
as general permission.

`usage_assessment` gains these fields (parsed by `ai_researcher.py` and
round-tripped by `models.py`):

- `social_media_commercial_verdict`
- `social_media_risk` (`low`, `medium`, `high`, or `unknown`)
- `social_media_platforms` — `youtube`, `tiktok`, `instagram`, `facebook`, each
  with `verdict`, `enforcement_risk`, and `notes`
- `social_media_requirements` — practical conditions to avoid claims/strikes

### 2.2 Deterministic social-media guards

`pipeline.py` runs guards after every check, including cached results:

- always fills stable per-platform entries for all four platforms;
- downgrades contradictory `free_to_use` social/commercial verdicts and raises
  risk when sync/master licences are still required;
- extends subscription-library handling to social/commercial verdicts and
  platform risk (Epidemic Sound, Artlist, etc.);
- conservatively treats major-label catalogues without explicit permission
  evidence as `clearance_required` with high enforcement risk;
- YouTube creator-declared licence detection (`youtube_source.py`) now also
  recognizes phrases such as "free to use on social media", "UGC allowed",
  and "social media use permitted".

### 2.3 AI backend chain: OpenKodo → opencode → OpenRouter

New files `openkodo_client.py` and `openkodo_researcher.py` implement the
OpenKodo OpenAI-compatible Chat Completions backend:

- default base URL `https://api.openkodo.ai/v1`; default model
  `deepseek-v4.1-flash-1214`; default timeout 300s
- auth from `openkodo_api_key`, `OPENKODO_API_KEY`, or
  `~/.config/openkodo/config.json` (`OPENKODO_CONFIG_PATH` overrides the path)
- base URL/model overrides via `OPENKODO_BASE_URL` / `OPENKODO_MODEL` or config
- OpenKodo does not implement OpenRouter's `openrouter:web_search` server
  tool, so live research uses the client-side Exa search tool (`EXA_API_KEY`);
  without it OpenKodo fails fast and the chain falls back to `opencode`
- errors surface as `OpenKodoError`
- the opencode fallback is constructed lazily, so machines without the
  `opencode` binary can still build the default chain and fail over to
  OpenRouter; CLI/server auto-install only runs if the fallback is reached

The default backend chain is now `["openkodo", "opencode", "openrouter"]`
across `Pipeline`, the CLI, and the server. `--ai-backend` defaults to
`openkodo`, and explicit `--fallback-ai-backend` flags override the default
fallbacks. CLI/server docs payloads, README, and backend guides are updated.

## 3. Impact

- `usage_assessment` has new keys; existing keys keep their meaning.
- Social-media verdicts are more conservative and platform-specific; results
  cached under prompt version `7` are invalidated and re-researched once.
- **Default backend changed.** Users who only configured `OPENROUTER_API_KEY`
  will now try OpenKodo first (see upgrade notes).
- Existing tests updated for the new default chain; new `tests/test_openkodo.py`
  covers the chain, OpenKodo config resolution, and the social-media guards.

## 4. Verifying

```bash
python -m pytest -q
# or: python -m unittest discover -s tests -q
```

## 5. Upgrade notes

- Version bumped `0.4.2 → 0.5.0` (`pyproject.toml`, `__version__`).
- To use OpenKodo research, configure `OPENKODO_API_KEY` (or
  `~/.config/openkodo/config.json`) and `EXA_API_KEY` for live web search.
  OpenRouter and opencode remain automatic fallbacks.
- To keep the previous behavior (OpenRouter only), pass
  `--ai-backend openrouter` / `Pipeline(ai_backend="openrouter")`.
- If you do not want binaries to auto-download `opencode` when the fallback is
  reached, pass `--no-auto-install` and configure OpenRouter.
- `spotapi` is now constrained to `>=0.1.0,<2`; spotapi 2.x removed the
  `Song` import the Spotify source uses, which broke fresh installs and CI.
- This remains research assistance, not legal advice.
