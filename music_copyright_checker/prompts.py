"""Builds the prompt sent to the AI (opencode) for the licensing research step."""

from __future__ import annotations

import json
from typing import Any, Dict

RESULT_SCHEMA_HINT = """{
  "status": "complete | partial | not_found",
  "summary": "max 600 characters; concise final finding",
  "matches": [
    {
      "source_name": "source name",
      "source_url": "exact URL supporting this match",
      "confidence": "high | medium | low",
      "rights_holder": "string or null",
      "publisher": "string or null",
      "label": "string or null",
      "license_type": "string or null",
      "territory": "string or null",
      "notes": "max 240 characters or null"
    }
  ],
  "sources": [
    {
      "name": "source name",
      "url": "exact URL visited",
      "source_type": "official | PRO | database | label | publisher | other",
      "supports": "short claim supported, max 240 characters"
    }
  ],
  "usage_assessment": {
    "video_verdict": "free_to_use | permitted_with_conditions | clearance_required | potentially_usable_with_platform_license | likely_not_permitted_without_permission | unknown",
    "social_media_verdict": "free_to_use | permitted_with_conditions | clearance_required | potentially_usable_with_platform_license | likely_not_permitted_without_permission | unknown",
    "social_media_commercial_verdict": "same verdict values; business/brand/paid-ads/monetized-account use on social platforms",
    "social_media_risk": "low | medium | high | unknown; risk of a claim, takedown, mute, or copyright strike on social platforms",
    "social_media_platforms": {
      "youtube": {"verdict": "same verdict values", "enforcement_risk": "low | medium | high | unknown", "notes": "max 200 characters or null"},
      "tiktok": {"verdict": "same verdict values", "enforcement_risk": "low | medium | high | unknown", "notes": "max 200 characters or null"},
      "instagram": {"verdict": "same verdict values", "enforcement_risk": "low | medium | high | unknown", "notes": "max 200 characters or null"},
      "facebook": {"verdict": "same verdict values", "enforcement_risk": "low | medium | high | unknown", "notes": "max 200 characters or null"}
    },
    "social_media_requirements": ["short practical conditions to avoid trouble, max 5"],
    "reality_tv_verdict": "free_to_use | permitted_with_conditions | clearance_required | potentially_usable_with_platform_license | likely_not_permitted_without_permission | unknown",
    "sync_license_required": true,
    "master_license_required": true,
    "creator_declared_license": "the creator/rights-holder's own stated terms (e.g. 'royalty-free, credit appreciated'), or null",
    "platform_exception": "short explanation of platform/library/claim distinctions or null",
    "caveats": ["short practical caveats, max 5"]
  },
  "official_licensing_contacts": [
    "license-request URLs only"
  ],
  "warnings": [
    "short warnings, max 3"
  ]
}"""

# Bump this whenever the research instructions or output policy changes.
RESEARCH_PROMPT_VERSION = "8"

MAX_DESCRIPTION_IN_PROMPT = 4000


def _source_license_block(request_payload: Dict[str, Any]) -> str:
    """Surface the source description and any detected licence terms for the AI.

    The full video description is included (not only regex-matched lines) so the
    model always reads it for permissions the creator stated in prose, while the
    detected statements call out the free-use terms explicitly.
    """
    track = request_payload.get("track")
    if not isinstance(track, dict):
        return ""
    description = track.get("description")
    description = description.strip() if isinstance(description, str) else ""
    statements = [s for s in (track.get("license_statements") or []) if isinstance(s, str) and s.strip()]
    if not description and not statements:
        return ""

    parts = [
        "\nSource text to check for usage terms. Read the video description and the",
        "creator/rights-holder comments for any licence or permission they state, and",
        "reflect it in the usage assessment. Do not ignore it:",
    ]
    if description:
        parts.append(f"\nDescription:\n{description[:MAX_DESCRIPTION_IN_PROMPT]}")
    if statements:
        lines = "\n".join(f"- {statement}" for statement in statements[:5])
        parts.append(f"\nDetected licence statements:\n{lines}")
    parts.append("")
    return "\n".join(parts)


def build_research_prompt(request_payload: Dict[str, Any]) -> str:
    """Compose the natural-language instructions + JSON payload for the AI agent."""
    payload_json = json.dumps(request_payload, indent=2, ensure_ascii=False)
    declared_block = _source_license_block(request_payload)

    return f"""You are a backend music-rights research worker. Search the web privately, then
return one compact machine-readable result. Do not narrate your process, quote pages, explain
your reasoning, or produce markdown.

Research task:
1. Identify the track from the supplied metadata.
   If the source is a YouTube video, the title and channel/uploader are noisy:
   strip marketing/format text such as "(Official Music Video)", "(Lyrics)",
   "[HD]", remaster/live/cover markers, and extract the underlying song title
   and artists. Corroborate them with the channel, description, tags, duration,
   or authoritative sources before identifying the track. Treat the channel as
   the uploader, which may be a label or a "- Topic" auto-generated channel
   rather than the performing artist.
   If the source is a local file and the title is derived from its filename,
   use that filename title as a search hint. It is not verified metadata: corroborate
   it with artist, album, ISRC, duration, or authoritative sources before identifying the track.
2. Visit up to 5 relevant authoritative sources, prioritizing official label/publisher/artist
   pages, PRO databases, and MusicBrainz. Use secondary sources only for corroboration.
   For social-media questions, also look specifically for the label's/studio's own
   social-media, fan-content, UGC, or creator-licensing policy, and for the track's
   availability in platform music libraries (YouTube Audio Library/Creator Music,
   TikTok Commercial Music Library, Meta/Instagram/Facebook Sound Collection).
3. Check for a creator/rights-holder usage licence before assuming clearance is required.
   Look at the supplied description, `license_statements`, and `top_comments` (the uploader's
   pinned/top comment often states terms such as "royalty free", "free to use in your videos,
   reactions, or streams", "free for social media", "free with credit", or a Creative Commons
   licence). A declaration by the uploader/rights holder is a licensing signal: record its
   terms in `creator_declared_license`, corroborate it against the artist's own pages when
   possible, and reflect it in the verdicts. If the declaration covers personal/creator video
   and social-media use but not broadcast, commercial, or TV use, say so. Do NOT treat
   `licensed_content: true` (Content ID registration) as proof that reuse is restricted:
   rights holders can register a recording with Content ID and still grant free-use terms.
   If this video is a track from an album (the description usually names it), also check
   the album's own full-album video, Bandcamp, or artist page for a blanket creator
   licence covering the whole album; if a clear rights-holder declaration is found there,
   apply it to this track and cite that source.
4. After identification, assess practical use in an online video, on social-media platforms
   (YouTube including Shorts, TikTok, Instagram Reels/Stories, Facebook videos/Reels), and
   in a reality-TV episode. Social-media standards are stricter and more granular than
   public availability:
   - Separate composition/sync rights from the sound-recording/master rights. Both are
     normally required for social-media use unless a real licence or platform-library
     exception covers them. For a known copyrighted recording, assume both require
     clearance unless a reliable source proves a specific licence or exception.
   - Treat each platform separately in `social_media_platforms` with its own verdict and
     `enforcement_risk` (risk of Content ID claims, muting, takedowns, or copyright strikes).
     A track can be legally permitted yet still get claimed, or claimed without a strike.
     Platform availability, other creators using the sound, or "no copyright infringement
     intended" disclaimers are NOT permission.
   - Distinguish personal/non-commercial creator use from business, brand, sponsored,
     paid-ads, or monetized-account use. Set `social_media_commercial_verdict` for that
     stricter commercial case, and require explicit commercial/brand clearance when the
     licence only covers personal UGC.
   - Platform music libraries are limited licences, not general permission. YouTube Audio
     Library/Creator Music, TikTok Commercial Music Library, and Meta/Instagram/Facebook
     Sound Collection normally cover only that platform, specific account types (e.g.
     business accounts), territories, and uses; they do not cover cross-posting or all
     platforms. If the only permission comes from a platform library, use
     `potentially_usable_with_platform_license` (not `free_to_use`) and explain the
     platform/account limits in `platform_exception` and notes.
   - Labels and studios vary: some explicitly allow fan/UGC/social videos (sometimes only
     non-commercial, with credit, without monetization, or without edits), while others
     actively enforce claims/takedowns. Look for the rights holder's stated social-media or
     fan-content policy and reflect it. If the label has no such policy and normally enforces,
     prefer `clearance_required` or `likely_not_permitted_without_permission` as appropriate,
     and record high enforcement risk. If a clear policy permits a narrower use, use
     `permitted_with_conditions` and list the exact conditions in `social_media_requirements`.
   - If the uploader/creator explicitly allows social-media use, record the scope (platforms,
     commercial vs personal, credit, edits, monetization) and cite the source. If only
     personal/creator use is allowed, say in the platform notes or requirements that
     brand/ads/monetized commercial use still needs clearance.
5. Verdicts: use `free_to_use` when the rights holder grants free use with no payment;
   `permitted_with_conditions` when reuse is allowed but conditioned (attribution,
   noncommercial, cover/remix only, no Content ID registration, platform-limited,
   personal-only, etc.); `clearance_required` when permission is needed;
   `potentially_usable_with_platform_license` when only a platform/account/territory
   library licence applies; and keep `likely_not_permitted_without_permission` for a known
   restricted recording. Subscription production-music libraries (for example Epidemic
   Sound, Artlist, Musicbed, Soundstripe, Uppbeat, PremiumBeat) market their catalogs as
   "royalty-free", but that clearance exists only for creators with an active paid
   subscription. An active subscription is a payment, so a track whose rights holder,
   label, or publisher is such a library is NOT `free_to_use`: use `clearance_required`,
   unless the track itself is genuinely public domain or the library verifiably grants a
   free tier and you cite that source.
6. Distinguish legal permission from platform behavior: Content ID claims, monetization
   sharing, a platform music-library license, short incidental use, or a video remaining
   online do not by themselves grant general permission. Platform-library permissions may
   be limited to one platform, account type, territory, duration, or noncommercial use.
   Reality TV normally needs broader negotiated rights for the episode, territory, term,
   edits, trailers/promos, broadcasters, and cue sheets.
   Set `social_media_risk` from the practical risk of trouble (claim/mute/takedown/strike):
   low for clear broad permission or public domain; medium for conditional/personal-only or
   platform-library use; high for no permission on an actively enforced commercial recording
   or known restricted recordings. If uncertain, use `unknown` and add a warning.
   `social_media_requirements` must list short practical steps that reduce risk (for example
   "Get written permission from publisher", "Credit required", "Personal/non-commercial use
   only", "Do not use in ads or brand accounts", "Use platform library track only").
7. Report only claims you actually verified. Never invent URLs, rights holders, contacts, or
   licensing terms. If uncertain, use null and a short warning. When a creator declaration is
   the only evidence, cite its source (the video page) and note that it is creator-stated.
8. Every source used must appear in "sources" with its exact URL and the claim it supports.

Output rules:
- Return ONLY one valid JSON object. No prose, markdown fences, or trailing text.
- Use the exact keys below; do not add keys.
- Keep summary under 600 characters, notes/supports under 240 characters, and warnings to 3.
- Keep usage caveats and social_media_platforms notes short and practical; do not provide
  legal advice or long explanations.
- Return at most 5 matches and 10 sources.
- Use [] for no results and null for unknown scalar values.

{RESULT_SCHEMA_HINT}

Track metadata to research:
{declared_block}
{payload_json}
"""
