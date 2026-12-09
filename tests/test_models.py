"""Registry changes affect validation and discovery, not historical data."""
import os
import unittest
from unittest.mock import patch

from scribeflow.models import MODELS, OPENAI_MODEL, GEMINI_MODEL, capabilities, configured_model, model_spec
from scribeflow.cloud_run import normalize_transcription_model, normalize_transcription_detail, transcription_variant
from scribeflow.provenance import model_upgrade_recommended


class ModelRegistryTests(unittest.TestCase):
    def test_reviewed_limits_and_variants(self):
        self.assertEqual(model_spec(OPENAI_MODEL).plain.max_bytes, 25_000_000)
        self.assertEqual(model_spec(GEMINI_MODEL).plain.max_seconds, 1500)
        self.assertEqual(model_spec(GEMINI_MODEL).limits("speakers").max_seconds, 125)
        self.assertEqual(transcription_variant(OPENAI_MODEL), "")
        self.assertEqual(transcription_variant(GEMINI_MODEL, "speakers"), f" ({GEMINI_MODEL}, speakers)")
        self.assertTrue(model_upgrade_recommended({"provider": "OpenAI", "model_id": "whisper-1"}, OPENAI_MODEL))
        self.assertFalse(model_upgrade_recommended({"provider": "Google", "model_id": "whisper-1"}, OPENAI_MODEL))

    def test_only_registered_models_and_features_are_accepted(self):
        with patch.dict(os.environ, {"SCRIBEFLOW_TRANSCRIPTION_MODEL": GEMINI_MODEL}, clear=True):
            self.assertEqual(configured_model(), GEMINI_MODEL)
            self.assertEqual(normalize_transcription_detail("", "speakers"), "speakers")
            with self.assertRaises(ValueError):
                normalize_transcription_model("", "context")
        for bad in ("arbitrary-model", "whisper-1", None):
            with self.assertRaises(ValueError):
                model_spec(bad)

    def test_registry_can_drop_either_provider_without_fallback(self):
        for selected, removed in ((OPENAI_MODEL, GEMINI_MODEL), (GEMINI_MODEL, OPENAI_MODEL)):
            with patch.dict(MODELS, {selected: MODELS[selected]}, clear=True), patch.dict(os.environ, {}, clear=True):
                self.assertEqual(configured_model(), selected)
                self.assertEqual([m["model"] for m in capabilities(selected)["models"]], [selected])
                with self.assertRaises(ValueError):
                    normalize_transcription_model(removed)
                with patch.dict(os.environ, {"SCRIBEFLOW_TRANSCRIPTION_MODEL": removed}):
                    with self.assertRaises(ValueError):
                        configured_model()
