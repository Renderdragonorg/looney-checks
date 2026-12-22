"""Tests for the default OpenKodo backend chain and social-media guards."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from music_copyright_checker import OpenKodoClient, OpenKodoError, OpenKodoResearcher, Pipeline
from music_copyright_checker.ai_researcher import parse_research_response
from music_copyright_checker.models import (
    CopyrightCheckResult,
    LookupRequest,
    ResearchResult,
    TrackCredits,
    TrackMetadata,
    UsageAssessment,
)
from music_copyright_checker.pipeline import (
    _guard_known_strict_labels,
    _guard_social_media_result,
    _guard_subscription_library_result,
)


def _result(usage, label=None):
    return CopyrightCheckResult(
        request=LookupRequest(
            source="file",
            input_ref="x",
            track=TrackMetadata(name="Song", artists=["Artist"], label=label),
            credits=TrackCredits(),
        ),
        research=ResearchResult(
            status="complete",
            summary="s",
            usage_assessment=UsageAssessment(**usage),
        ),
    )


class TestOpenKodoBackend(unittest.TestCase):
    def test_default_chain(self):
        pipeline = Pipeline(cache_enabled=False)
        self.assertEqual(pipeline._ai_backend, "openkodo")
        self.assertEqual(pipeline._ai_model, "deepseek-v4.1-flash-1214")
        self.assertEqual(
            [type(r).__name__ for r in pipeline._ai.researchers],
            ["OpenKodoResearcher", "_LazyResearcher", "OpenRouterResearcher"],
        )
        self.assertEqual(
            [r.mode for r in pipeline._ai.researchers],
            ["openkodo", "process", "openrouter"],
        )
        self.assertFalse(pipeline._ai.researchers[1].initialized)

    def test_opencode_fallback_construction_is_lazy(self):
        from music_copyright_checker.errors import AIResearchError
        from music_copyright_checker.models import LookupRequest, TrackCredits, TrackMetadata

        pipeline = Pipeline(cache_enabled=False)
        opencode = pipeline._ai.researchers[1]
        request = LookupRequest(
            source="file",
            input_ref="x",
            track=TrackMetadata(name="Song", artists=["Artist"]),
            credits=TrackCredits(),
        )
        with patch(
            "music_copyright_checker.pipeline.AIResearcher",
            side_effect=AIResearchError("opencode binary not found"),
        ):
            with self.assertRaises(AIResearchError):
                opencode.research(request)
        self.assertFalse(opencode.initialized)

    def test_explicit_chain_override(self):
        pipeline = Pipeline(
            ai_backend="openkodo",
            ai_fallback_backends=[],
            cache_enabled=False,
        )
        self.assertIsInstance(pipeline._ai, OpenKodoResearcher)

    @patch.dict(os.environ, {}, clear=False)
    def test_config_file_key_and_base_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.json"
            config.write_text(json.dumps({"api_key": "ok_test", "base_url": "https://api.openkodo.ai"}))
            os.environ["OPENKODO_CONFIG_PATH"] = str(config)
            os.environ.pop("OPENKODO_API_KEY", None)
            os.environ.pop("OPENKODO_BASE_URL", None)
            try:
                client = OpenKodoClient()
                self.assertEqual(client.mode, "openkodo")
                self.assertEqual(client._base_url, "https://api.openkodo.ai/v1")
                self.assertEqual(client._resolve_key(), "ok_test")
            finally:
                os.environ.pop("OPENKODO_CONFIG_PATH", None)

    def test_missing_key_mentions_config_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["OPENKODO_CONFIG_PATH"] = str(Path(tmp) / "missing.json")
            os.environ.pop("OPENKODO_API_KEY", None)
            try:
                with self.assertRaises(OpenKodoError) as ctx:
                    OpenKodoClient()._resolve_key()
                self.assertIn("OPENKODO_API_KEY", str(ctx.exception))
                self.assertIn("missing.json", str(ctx.exception))
            finally:
                os.environ.pop("OPENKODO_CONFIG_PATH", None)


class TestSocialMediaGuards(unittest.TestCase):
    def test_sync_master_requirements_downgrade_free_social_verdict(self):
        result = _result({
            "social_media_verdict": "free_to_use",
            "social_media_commercial_verdict": "free_to_use",
            "social_media_risk": "low",
            "sync_license_required": True,
            "master_license_required": True,
        })
        _guard_social_media_result(result)
        a = result.research.usage_assessment
        self.assertEqual(a.social_media_verdict, "clearance_required")
        self.assertEqual(a.social_media_commercial_verdict, "clearance_required")
        self.assertEqual(a.social_media_risk, "high")
        self.assertEqual(set(a.social_media_platforms), {"youtube", "tiktok", "instagram", "facebook"})
        for platform in a.social_media_platforms.values():
            self.assertEqual(platform.verdict, "clearance_required")
            self.assertEqual(platform.enforcement_risk, "high")

    def test_major_label_without_evidence_is_conservative(self):
        result = _result({
            "social_media_verdict": "free_to_use",
            "social_media_commercial_verdict": "free_to_use",
            "social_media_risk": "low",
        }, label="Universal Music Group")
        _guard_social_media_result(result)
        _guard_known_strict_labels(result)
        a = result.research.usage_assessment
        self.assertEqual(a.social_media_verdict, "clearance_required")
        self.assertEqual(a.social_media_commercial_verdict, "clearance_required")
        self.assertEqual(a.social_media_risk, "high")

    def test_subscription_library_is_not_free_to_use(self):
        result = _result({
            "video_verdict": "free_to_use",
            "social_media_verdict": "free_to_use",
            "social_media_commercial_verdict": "free_to_use",
            "reality_tv_verdict": "free_to_use",
            "social_media_risk": "low",
        }, label="Epidemic Sound")
        _guard_subscription_library_result(result)
        a = result.research.usage_assessment
        self.assertEqual(a.social_media_verdict, "clearance_required")
        self.assertEqual(a.social_media_commercial_verdict, "clearance_required")
        self.assertEqual(a.social_media_risk, "high")

    def test_new_fields_roundtrip_parsing(self):
        parsed = parse_research_response(json.dumps({
            "status": "complete",
            "summary": "s",
            "matches": [],
            "sources": [],
            "usage_assessment": {
                "social_media_risk": "medium",
                "social_media_commercial_verdict": "clearance_required",
                "social_media_platforms": {
                    "youtube": {
                        "verdict": "permitted_with_conditions",
                        "enforcement_risk": "medium",
                        "notes": "Credit the artist.",
                    }
                },
                "social_media_requirements": ["Credit the artist"],
            },
            "official_licensing_contacts": [],
            "warnings": [],
        }))
        a = parsed.usage_assessment
        self.assertEqual(a.social_media_risk, "medium")
        self.assertEqual(a.social_media_commercial_verdict, "clearance_required")
        self.assertEqual(a.social_media_platforms["youtube"].verdict, "permitted_with_conditions")
        self.assertEqual(a.social_media_requirements, ["Credit the artist"])


if __name__ == "__main__":
    unittest.main()
