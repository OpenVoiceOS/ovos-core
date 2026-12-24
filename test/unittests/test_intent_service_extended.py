# Copyright 2024 OpenVoiceOS
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import contextlib
import threading
import time
import unittest
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch

from ovos_bus_client.message import Message
from ovos_bus_client.session import DEFAULT_SESSION_ID, Session, SessionManager
from ovos_config.config import Configuration
from ovos_plugin_manager.templates.pipeline import (
    IntentHandlerMatch,
    ConfidenceMatcherPipeline,
)
from ovos_utils.fakebus import FakeBus
from ovos_spec_tools import SpecMessage

from ovos_core.intent_services.service import IntentService
from ovos_core.intent_services.dispatcher import IntentDispatcher
from ovos_core.intent_services.manifest import IntentManifest
from ovos_core.intent_services.working_session import close_round, open_round


def _make_service(config=None) -> IntentService:
    """Construct IntentService without loading real pipelines or plugins."""
    bus = FakeBus()
    svc = IntentService.__new__(IntentService)
    svc.bus = bus
    svc.config = config or {}
    svc.pipeline_plugins = {}
    svc._deactivations = defaultdict(list)
    # PIPELINE-1 §7/§8 dispatcher; timer disabled so unit tests stay deterministic
    svc.intent_dispatcher = IntentDispatcher(bus, timeout=0)

    # Minimal stub objects for transformer services
    ut = MagicMock()
    ut.transform.side_effect = lambda utt, ctx: (utt, ctx)
    svc.utterance_plugins = ut

    mt = MagicMock()
    mt.transform.side_effect = lambda ctx: ctx
    svc.metadata_plugins = mt

    it = MagicMock()
    it.transform.side_effect = lambda intent: intent
    svc.intent_plugins = it

    # OVOS-TRANSFORM-1 §3.7: no typed-slots transformer loaded
    ts = MagicMock()
    ts.transform.return_value = None
    svc.typed_slots_plugins = ts

    # INTENT-4 §10 manifest — indexes registration broadcasts
    svc.intent_manifest = IntentManifest(bus)

    svc.status = MagicMock()
    # OVOS-PIPELINE-1 §4.4 match-timeout bound
    svc._match_executors = {}
    svc._match_inflight = {}
    return svc


def _make_match(match_type: str = "test:intent",
                skill_id: str = "test.skill",
                utterance: str = "hello",
                session: Session = None) -> IntentHandlerMatch:
    return IntentHandlerMatch(
        match_type=match_type,
        match_data={"skill_id": skill_id},
        skill_id=skill_id,
        utterance=utterance,
        updated_session=session,
    )


# ---------------------------------------------------------------------------
# _handle_transformers
# ---------------------------------------------------------------------------

class TestHandleTransformers(unittest.TestCase):
    """Tests for IntentService._handle_transformers."""

    def test_utterance_plugins_transform_is_called(self):
        """utterance_plugins.transform is called with utterances and context."""
        svc = _make_service()
        msg = Message("recognizer_loop:utterance",
                      data={"utterances": ["hello"]},
                      context={"lang": "en-US"})
        with patch("ovos_core.intent_services.service.get_message_lang",
                   return_value="en-US"):
            svc._handle_transformers(msg)
        svc.utterance_plugins.transform.assert_called_once()

    def test_metadata_plugins_transform_is_called(self):
        """metadata_plugins.transform is called after utterance transform."""
        svc = _make_service()
        msg = Message("recognizer_loop:utterance",
                      data={"utterances": ["hello"]},
                      context={"lang": "en-US"})
        with patch("ovos_core.intent_services.service.get_message_lang",
                   return_value="en-US"):
            svc._handle_transformers(msg)
        svc.metadata_plugins.transform.assert_called_once()

    def test_modified_utterances_written_back_to_message(self):
        """When utterances are modified by plugins they are stored in message.data."""
        svc = _make_service()
        svc.utterance_plugins.transform.side_effect = lambda utt, ctx: (["modified"], ctx)
        msg = Message("recognizer_loop:utterance",
                      data={"utterances": ["original"]},
                      context={})
        with patch("ovos_core.intent_services.service.get_message_lang",
                   return_value="en-US"):
            result = svc._handle_transformers(msg)
        self.assertEqual(result.data["utterances"], ["modified"])

    def test_lang_set_in_context(self):
        """The message context gets a 'lang' key after _handle_transformers."""
        svc = _make_service()
        msg = Message("recognizer_loop:utterance",
                      data={"utterances": ["hi"]},
                      context={})
        with patch("ovos_core.intent_services.service.get_message_lang",
                   return_value="de-DE"):
            result = svc._handle_transformers(msg)
        self.assertEqual(result.context["lang"], "de-DE")


# ---------------------------------------------------------------------------
# disambiguate_lang
# ---------------------------------------------------------------------------

class TestDisambiguateLang(unittest.TestCase):
    """Tests for IntentService.disambiguate_lang."""

    def test_returns_default_lang_when_no_context_keys(self):
        """Returns the default language when no lang context keys are present."""
        msg = Message("test", data={}, context={})
        with patch("ovos_core.intent_services.service.get_message_lang",
                   return_value="en-US"), \
             patch("ovos_core.intent_services.service.get_valid_languages",
                   return_value=["en-US"]):
            result = IntentService.disambiguate_lang(msg)
        self.assertEqual(result, "en-US")

    def test_stt_lang_takes_precedence_over_default(self):
        """stt_lang in context overrides the default language."""
        msg = Message("test", data={}, context={"stt_lang": "fr-FR"})
        with patch("ovos_core.intent_services.service.get_message_lang",
                   return_value="en-US"), \
             patch("ovos_core.intent_services.service.get_valid_languages",
                   return_value=["en-US", "fr-FR"]):
            result = IntentService.disambiguate_lang(msg)
        self.assertEqual(result, "fr-FR")

    def test_lang_not_in_valid_langs_falls_through(self):
        """An stt_lang not in valid languages is ignored and falls through to default."""
        msg = Message("test", data={}, context={"stt_lang": "xx-XX"})
        with patch("ovos_core.intent_services.service.get_message_lang",
                   return_value="en-US"), \
             patch("ovos_core.intent_services.service.get_valid_languages",
                   return_value=["en-US"]):
            result = IntentService.disambiguate_lang(msg)
        self.assertEqual(result, "en-US")

    def test_macrolanguage_member_resolves_to_its_macrolanguage(self):
        """A tag at the language-distance threshold resolves (arz -> ar)."""
        msg = Message("test", data={}, context={"stt_lang": "arz"})
        with patch("ovos_core.intent_services.service.get_message_lang",
                   return_value="en-US"), \
             patch("ovos_core.intent_services.service.get_valid_languages",
                   return_value=["en-US", "ar"]):
            result = IntentService.disambiguate_lang(msg)
        self.assertEqual(result, "arz")

    def test_regional_variant_resolves(self):
        """Regional variants stay inside the threshold."""
        for tag, supported in (("ar-SA", "ar"), ("en-AU", "en-GB"), ("pt-BR", "pt-PT")):
            with self.subTest(tag=tag):
                msg = Message("test", data={}, context={"stt_lang": tag})
                with patch("ovos_core.intent_services.service.get_message_lang",
                           return_value="en-US"), \
                     patch("ovos_core.intent_services.service.get_valid_languages",
                           return_value=["en-US", supported]):
                    result = IntentService.disambiguate_lang(msg)
                self.assertEqual(result, tag)

    def test_close_variant_keeps_its_own_tag_not_the_enabled_one(self):
        """en-AU is accepted for enabled en-US and stays en-AU (documented rule)."""
        msg = Message("test", data={}, context={"stt_lang": "en-AU"})
        with patch("ovos_core.intent_services.service.get_message_lang",
                   return_value="pt-PT"), \
             patch("ovos_core.intent_services.service.get_valid_languages",
                   return_value=["en-US", "pt-PT"]):
            result = IntentService.disambiguate_lang(msg)
        self.assertEqual(result, "en-AU")

    def test_unrelated_language_is_ignored(self):
        """Distant languages stay outside the threshold and fall through."""
        for tag, supported in (("zh", "en"), ("fr", "es"),
                               ("de-CH", "fr-CH"), ("nl", "af")):
            with self.subTest(tag=tag):
                msg = Message("test", data={}, context={"stt_lang": tag})
                with patch("ovos_core.intent_services.service.get_message_lang",
                           return_value="en-US"), \
                     patch("ovos_core.intent_services.service.get_valid_languages",
                           return_value=[supported]):
                    result = IntentService.disambiguate_lang(msg)
                self.assertEqual(result, "en-US")


# ---------------------------------------------------------------------------
# get_pipeline_matcher
# ---------------------------------------------------------------------------

class TestGetPipelineMatcher(unittest.TestCase):
    """Tests for IntentService.get_pipeline_matcher."""

    @patch("ovos_core.intent_services.service.LOG")
    def test_returns_none_for_unknown_plugin(self, mock_log):
        """An unknown matcher_id returns None and logs a warning (PIPELINE-1 §5.1)."""
        svc = _make_service()
        result = svc.get_pipeline_matcher("nonexistent-pipeline-plugin")
        self.assertIsNone(result)
        self.assertFalse(mock_log.error.called)
        self.assertEqual(mock_log.warning.call_count, 1)
        warning_msg = str(mock_log.warning.call_args)
        self.assertIn("nonexistent-pipeline-plugin", warning_msg)
        self.assertIn("no installed plugin provides it", warning_msg)
        self.assertIn("ovos-core[plugins]", warning_msg)

    @patch("ovos_core.intent_services.service.LOG")
    def test_unknown_plugin_warns_once_per_id(self, mock_log):
        """A bare install resolves the same unknown ids on every utterance.

        §5.1 asks for a warning when an unknown pipeline_id is skipped. The
        default pipeline names seven matchers a bare install does not have,
        so one line per id per utterance buries the startup log. Each id
        warns once; later lookups log at debug.
        """
        svc = _make_service()
        for _ in range(3):
            self.assertIsNone(svc.get_pipeline_matcher("ovos-adapt-pipeline-plugin-high"))
            self.assertIsNone(svc.get_pipeline_matcher("ovos-adapt-pipeline-plugin-medium"))
        self.assertFalse(mock_log.error.called)
        warned = [str(c) for c in mock_log.warning.call_args_list]
        self.assertEqual(len(warned), 2)
        self.assertIn("ovos-adapt-pipeline-plugin-high", warned[0])
        self.assertIn("ovos-adapt-pipeline-plugin-medium", warned[1])

    @patch("ovos_core.intent_services.service.LOG")
    def test_unknown_plugin_message_does_not_claim_no_matchers(self, mock_log):
        """A bare install loads stop, converse and fallback matchers.

        The old text said a bare install "ships no matchers", which is false.
        """
        svc = _make_service()
        svc.get_pipeline_matcher("ovos-m2v-pipeline-high")
        logged = " ".join(str(c) for c in mock_log.mock_calls)
        self.assertIn("ovos-m2v-pipeline-high", logged)
        self.assertNotIn("ships no matchers", logged)

    def test_returns_match_high_for_high_suffix(self):
        """A ConfidenceMatcherPipeline plugin with -high suffix returns match_high."""
        plugin = MagicMock(spec=ConfidenceMatcherPipeline)
        plugin.match_high = MagicMock()
        svc = _make_service()
        svc.pipeline_plugins["ovos-adapt-pipeline-plugin"] = plugin
        result = svc.get_pipeline_matcher("ovos-adapt-pipeline-plugin-high")
        self.assertEqual(result, plugin.match_high)

    def test_returns_match_medium_for_medium_suffix(self):
        """A ConfidenceMatcherPipeline plugin with -medium suffix returns match_medium."""
        plugin = MagicMock(spec=ConfidenceMatcherPipeline)
        plugin.match_medium = MagicMock()
        svc = _make_service()
        svc.pipeline_plugins["ovos-adapt-pipeline-plugin"] = plugin
        result = svc.get_pipeline_matcher("ovos-adapt-pipeline-plugin-medium")
        self.assertEqual(result, plugin.match_medium)

    def test_returns_match_low_for_low_suffix(self):
        """A ConfidenceMatcherPipeline plugin with -low suffix returns match_low."""
        plugin = MagicMock(spec=ConfidenceMatcherPipeline)
        plugin.match_low = MagicMock()
        svc = _make_service()
        svc.pipeline_plugins["ovos-adapt-pipeline-plugin"] = plugin
        result = svc.get_pipeline_matcher("ovos-adapt-pipeline-plugin-low")
        self.assertEqual(result, plugin.match_low)

    def test_returns_match_for_non_confidence_plugin(self):
        """A plain pipeline plugin returns its .match method."""
        plugin = MagicMock()
        del plugin.__class__
        plugin.match = MagicMock()
        svc = _make_service()
        # Use a plugin key without high/medium/low
        svc.pipeline_plugins["ovos-plain-pipeline-plugin"] = plugin
        result = svc.get_pipeline_matcher("ovos-plain-pipeline-plugin")
        self.assertEqual(result, plugin.match)

    def test_migration_map_resolves_old_style_names(self):
        """Old-style pipeline names like 'adapt_high' are migrated to the new plugin ID."""
        plugin = MagicMock(spec=ConfidenceMatcherPipeline)
        plugin.match_high = MagicMock()
        svc = _make_service()
        # migration: adapt_high → ovos-adapt-pipeline-plugin-high
        svc.pipeline_plugins["ovos-adapt-pipeline-plugin"] = plugin
        result = svc.get_pipeline_matcher("adapt_high")
        self.assertEqual(result, plugin.match_high)


# ---------------------------------------------------------------------------
# get_pipeline
# ---------------------------------------------------------------------------

class TestGetPipeline(unittest.TestCase):
    """Tests for IntentService.get_pipeline."""

    def test_invalid_matchers_filtered_out(self):
        """Matchers that fail to load (return None) are excluded from the pipeline."""
        svc = _make_service()
        # No plugins installed → all matchers return None
        sess = Session("s")
        sess.pipeline = ["adapt_high", "fallback_high"]
        result = svc.get_pipeline(session=sess)
        self.assertEqual(result, [])

    def test_valid_matcher_included(self):
        """A matcher that resolves to a callable is included."""
        plugin = MagicMock(spec=ConfidenceMatcherPipeline)
        plugin.match_high = MagicMock()
        svc = _make_service()
        svc.pipeline_plugins["ovos-adapt-pipeline-plugin"] = plugin
        sess = Session("s")
        sess.pipeline = ["adapt_high"]
        result = svc.get_pipeline(session=sess)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0][0], "adapt_high")


# ---------------------------------------------------------------------------
# get_pipeline - session.blacklisted_pipelines (OVOS-PIPELINE-1 §5.2/§5.5)
# ---------------------------------------------------------------------------

class TestGetPipelineSessionBlacklist(unittest.TestCase):
    """Tests for per-session runtime enforcement of
    `session.blacklisted_pipelines` in IntentService.get_pipeline.

    OVOS-PIPELINE-1 §5.2: `blacklisted_pipelines` is the policy channel and
    MUST NOT be invoked for the session, even if also requested in
    `session.pipeline`. §5.5: policy overrides preference. Filtering is
    orchestrator-only - no `match` call, no bus event; observable only as
    non-invocation. Unknown pipeline_ids are harmless no-ops.
    """

    @staticmethod
    def _svc_with_adapt_fallback():
        svc = _make_service()
        adapt = MagicMock(spec=ConfidenceMatcherPipeline)
        adapt.match_high = MagicMock()
        svc.pipeline_plugins["ovos-adapt-pipeline-plugin"] = adapt
        fallback = MagicMock(spec=ConfidenceMatcherPipeline)
        fallback.match_high = MagicMock()
        svc.pipeline_plugins["ovos-fallback-pipeline-plugin"] = fallback
        return svc

    def test_blacklisted_matcher_skipped_other_session_unaffected(self):
        """A session with a matcher blacklisted skips it; a concurrent
        session without the blacklist still matches it (§5.2)."""
        svc = self._svc_with_adapt_fallback()

        blocked = Session("blocked")
        blocked.pipeline = ["adapt_high", "fallback_high"]
        blocked.blacklisted_pipelines = ["adapt_high"]
        blocked_result = svc.get_pipeline(session=blocked)
        self.assertEqual([m[0] for m in blocked_result], ["fallback_high"])

        free = Session("free")
        free.pipeline = ["adapt_high", "fallback_high"]
        free_result = svc.get_pipeline(session=free)
        self.assertEqual([m[0] for m in free_result], ["adapt_high", "fallback_high"])

    def test_blacklist_overrides_explicit_pipeline_preference(self):
        """A matcher listed in BOTH session.pipeline and
        session.blacklisted_pipelines MUST NOT be invoked - policy overrides
        preference (§5.5 step 3)."""
        svc = self._svc_with_adapt_fallback()

        sess = Session("s")
        sess.pipeline = ["adapt_high", "fallback_high"]
        sess.blacklisted_pipelines = ["adapt_high", "fallback_high"]
        result = svc.get_pipeline(session=sess)
        self.assertEqual(result, [])

    def test_unknown_blacklisted_id_is_harmless_noop(self):
        """Unknown pipeline_ids in blacklisted_pipelines are ignored without
        error and don't affect the effective pipeline (§5.2)."""
        svc = self._svc_with_adapt_fallback()

        sess = Session("s")
        sess.pipeline = ["adapt_high"]
        sess.blacklisted_pipelines = ["totally-unknown-pipeline-id"]
        result = svc.get_pipeline(session=sess)
        self.assertEqual([m[0] for m in result], ["adapt_high"])

    def test_plugin_blacklist_skips_all_confidence_matchers_before_lookup(self):
        """A base plugin policy ID blocks its suffixed matcher variants.

        The deployment blacklist is expressed in installed plugin IDs while a
        session pipeline contains confidence-suffixed matcher IDs.  Filtering
        must happen before matcher lookup so an intentionally disabled plugin
        is neither invoked nor reported as unknown.
        """
        svc = self._svc_with_adapt_fallback()
        sess = Session("s")
        sess.pipeline = [
            "ovos-adapt-pipeline-plugin-high",
            "fallback_high",
        ]
        sess.blacklisted_pipelines = ["ovos-adapt-pipeline-plugin"]

        with patch.object(svc, "get_pipeline_matcher",
                          wraps=svc.get_pipeline_matcher) as get_matcher:
            result = svc.get_pipeline(session=sess)

        self.assertEqual([matcher[0] for matcher in result], ["fallback_high"])
        get_matcher.assert_called_once_with("fallback_high")

    def test_suffixed_blacklist_entry_denies_all_tiers_of_the_plugin(self):
        """A confidence-suffixed blacklist entry (legacy spelling) denies the
        whole plugin, not just the matching tier (§3/§5.2: a blacklist entry
        names a plugin, i.e. a single actor, that cannot be denied in one
        tier and invoked in another)."""
        svc = self._svc_with_adapt_fallback()
        sess = Session("s")
        sess.pipeline = [
            "ovos-adapt-pipeline-plugin-high",
            "ovos-adapt-pipeline-plugin-medium",
            "ovos-adapt-pipeline-plugin-low",
            "fallback_high",
        ]
        sess.blacklisted_pipelines = ["adapt_high"]  # legacy suffixed entry

        with patch.object(svc, "get_pipeline_matcher",
                          wraps=svc.get_pipeline_matcher) as get_matcher:
            result = svc.get_pipeline(session=sess)

        self.assertEqual([matcher[0] for matcher in result], ["fallback_high"])
        get_matcher.assert_called_once_with("fallback_high")

    def test_canonical_suffixed_blacklist_entry_denies_all_tiers_of_the_plugin(self):
        """Same as above but with a canonical (non-legacy) suffixed id."""
        svc = self._svc_with_adapt_fallback()
        sess = Session("s")
        sess.pipeline = [
            "ovos-adapt-pipeline-plugin-high",
            "ovos-adapt-pipeline-plugin-medium",
            "ovos-adapt-pipeline-plugin-low",
            "fallback_high",
        ]
        sess.blacklisted_pipelines = ["ovos-adapt-pipeline-plugin-medium"]

        with patch.object(svc, "get_pipeline_matcher",
                          wraps=svc.get_pipeline_matcher) as get_matcher:
            result = svc.get_pipeline(session=sess)

        self.assertEqual([matcher[0] for matcher in result], ["fallback_high"])
        get_matcher.assert_called_once_with("fallback_high")

    def test_no_bus_emission_accompanies_skip(self):
        """The skip is orchestrator-only: no `match` call and no bus event
        is emitted for a blacklisted matcher (§5.2)."""
        svc = self._svc_with_adapt_fallback()
        emitted = []
        svc.bus.on("message", lambda m: emitted.append(m))

        sess = Session("s")
        sess.pipeline = ["adapt_high", "fallback_high"]
        sess.blacklisted_pipelines = ["adapt_high"]
        result = svc.get_pipeline(session=sess)

        self.assertEqual([m[0] for m in result], ["fallback_high"])
        adapt_plugin = svc.pipeline_plugins["ovos-adapt-pipeline-plugin"]
        adapt_plugin.match_high.assert_not_called()
        self.assertEqual(emitted, [])


# ---------------------------------------------------------------------------
# handle_add_context / handle_remove_context / handle_clear_context
# ---------------------------------------------------------------------------

class TestContextHandlers(unittest.TestCase):
    """Tests for the context management static methods."""

    def setUp(self):
        # The handlers resolve the round's working session,
        # so a leftover real SessionManager.sessions["s"] entry from
        # `Session.touch()`'s self-registration (triggered internally by
        # intent_context writes) would otherwise shadow this test's
        # freshly-constructed, mocked-get `Session("s")` in later tests.
        # Keep the shared singleton clean.
        self._saved_sessions = dict(SessionManager.sessions)
        SessionManager.sessions.clear()

    def tearDown(self):
        SessionManager.sessions.clear()
        SessionManager.sessions.update(self._saved_sessions)

    def test_handle_add_context_injects_entity(self):
        """handle_add_context injects the entity into the session context."""
        sess = Session("s")
        msg = Message("add_context",
                      data={"context": "MyContext", "word": "myword"},
                      context={"session": sess.serialize()})
        with patch("ovos_core.intent_services.service.SessionManager.get",
                   return_value=sess):
            IntentService.handle_add_context(msg)
        # The frame_stack should have an entry
        self.assertGreater(len(sess.context.frame_stack), 0)
        # OVOS-CONTEXT-1: the token is mirrored into the intent_context map,
        # keyed by the context token and carrying its injected value.
        # Also carries an expires_at decay stamp (see
        # test_handle_add_context_stamps_expiry_on_both_spellings) - only
        # "value" is pinned exactly here, expires_at just needs to be present.
        entry = sess.intent_context.get("MyContext")
        self.assertEqual(entry.get("value"), "myword")
        self.assertIn("expires_at", entry)

    def _add_context(self, entries, word):
        sess = Session("s")
        sess.intent_context = entries
        msg = Message("add_context",
                      data={"context": "quiz_questionLayer", "word": word,
                            "key": "question"},
                      context={"session": sess.serialize(),
                               "skill_id": "quiz.test"})
        with patch("ovos_core.intent_services.service.SessionManager.get",
                   return_value=sess):
            IntentService.handle_add_context(msg)
        return sess.intent_context

    def test_add_context_keeps_an_entry_without_decay(self):
        """CONTEXT-1 §5.3: no decay default on an entry the writer left without."""
        ctx = self._add_context({"quiz.test:question": {"value": "on"}}, "on")
        self.assertEqual(ctx["quiz.test:question"], {"value": "on"})

    def test_add_context_without_a_word_keeps_an_entry_without_decay(self):
        ctx = self._add_context({"quiz.test:question": {"value": None}}, "")
        self.assertNotIn("expires_at", ctx["quiz.test:question"])

    def test_add_context_takes_an_entry_without_decay_from_the_message(self):
        """The store of the default session does not take the whole carrier."""
        store = Session("default")
        carried = Session("default")
        carried.intent_context = {"quiz.test:question": {"value": "on"}}
        msg = Message("add_context",
                      data={"context": "quiz_questionLayer", "word": "on",
                            "key": "question"},
                      context={"session": carried.serialize(),
                               "skill_id": "quiz.test"})
        with patch("ovos_core.intent_services.service.SessionManager.get",
                   return_value=store):
            IntentService.handle_add_context(msg)
        self.assertEqual(store.intent_context["quiz.test:question"],
                         {"value": "on"})

    def test_add_context_with_another_word_writes_the_entry(self):
        ctx = self._add_context({"quiz.test:question": {"value": "old"}}, "new")
        self.assertEqual(ctx["quiz.test:question"]["value"], "new")
        self.assertIn("expires_at", ctx["quiz.test:question"])

    def test_handle_remove_context_removes_entity(self):
        """handle_remove_context removes the specified context."""
        sess = Session("s")
        # First inject something
        entity = {"confidence": 1.0, "data": [("word", "MyCtx")],
                  "match": "word", "key": "word", "origin": ""}
        sess.context.inject_context(entity)
        msg = Message("remove_context",
                      data={"context": "MyCtx"},
                      context={"session": sess.serialize()})
        sess.intent_context = {"MyCtx": {"value": "word"}}
        with patch("ovos_core.intent_services.service.SessionManager.get",
                   return_value=sess):
            IntentService.handle_remove_context(msg)
        self.assertEqual(len(sess.context.frame_stack), 0)
        # OVOS-CONTEXT-1: the token is also dropped from the intent_context map
        self.assertNotIn("MyCtx", sess.intent_context or {})

    def test_handle_clear_context_empties_stack(self):
        """handle_clear_context empties the entire frame stack."""
        sess = Session("s")
        entity = {"confidence": 1.0, "data": [("w", "C1")],
                  "match": "w", "key": "w", "origin": ""}
        sess.context.inject_context(entity)
        sess.intent_context = {"C1": {"value": "w"}}
        msg = Message("clear_context",
                      data={},
                      context={"session": sess.serialize()})
        with patch("ovos_core.intent_services.service.SessionManager.get",
                   return_value=sess):
            IntentService.handle_clear_context(msg)
        self.assertEqual(len(sess.context.frame_stack), 0)
        # OVOS-CONTEXT-1: clearing context empties the intent_context map too
        self.assertFalse(sess.intent_context)

    def test_handle_add_context_non_string_word_converted(self):
        """Non-string word is converted to string without raising."""
        sess = Session("s")
        msg = Message("add_context",
                      data={"context": "Ctx", "word": 42},
                      context={"session": sess.serialize()})
        with patch("ovos_core.intent_services.service.SessionManager.get",
                   return_value=sess):
            IntentService.handle_add_context(msg)
        self.assertGreater(len(sess.context.frame_stack), 0)

    def test_handle_add_context_mirrors_resolved_private_key(self):
        """OVOS-CONTEXT-1: when the producer (ovos-workshop's set_context)
        names the original unmunged key via data['key'] and the message
        carries a skill_id, handle_add_context must ALSO write the entry
        under resolve_key(key, 'private', skill_id) so the declarative
        gate - which resolves independently of the legacy munged spelling
        - can see it. Both spellings must coexist."""
        sess = Session("s")
        msg = Message("add_context",
                      data={"context": "my_skillkitchen", "word": "kitchen",
                            "key": "kitchen"},
                      context={"session": sess.serialize(),
                               "skill_id": "my.skill"})
        with patch("ovos_core.intent_services.service.SessionManager.get",
                   return_value=sess):
            IntentService.handle_add_context(msg)
        self.assertIn("my_skillkitchen", sess.intent_context)
        self.assertIn("my.skill:kitchen", sess.intent_context)

    def test_handle_add_context_resolved_value_falls_back_to_original_key(self):
        """When no word is given, the resolved twin's fallback 'value' must
        be the original unmunged key, never the munged legacy context
        string - the munged spelling is an internal ADAPT wire detail and
        must not leak into OVOS-CONTEXT-1 §7 slot injection via the
        resolved entry. Munged context and original key are deliberately
        made to differ so a wrong fallback is caught."""
        sess = Session("s")
        msg = Message("add_context",
                      data={"context": "my_skillkitchen", "key": "kitchen"},
                      context={"session": sess.serialize(),
                               "skill_id": "my.skill"})
        with patch("ovos_core.intent_services.service.SessionManager.get",
                   return_value=sess):
            IntentService.handle_add_context(msg)
        self.assertEqual(sess.intent_context["my.skill:kitchen"]["value"],
                         "kitchen")
        self.assertNotEqual(
            sess.intent_context["my.skill:kitchen"]["value"],
            "my_skillkitchen")

    def test_handle_add_context_refreshes_resolved_expiry_on_reset(self):
        """OVOS-CONTEXT-1 §5: a re-set of a key that already exists
        replaces it wholesale, and §5.3: there is no read-back API for a
        caller to notice a stale expiry survived. A re-set of the resolved
        private key must refresh expires_at unconditionally, not keep
        whatever a prior write established, or the resolved key dies out
        of step with the munged legacy key (which inject_context() always
        refreshes on every call). Without this, the resolved key's
        expires_at stays pinned to the first write."""
        sess = Session("s")
        sess.intent_context = {"my.skill:kitchen": {"value": "old",
                                                     "expires_at": 999999999.0,
                                                     "turns_remaining": 3}}
        msg = Message("add_context",
                      data={"context": "my_skillkitchen", "word": "kitchen",
                            "key": "kitchen"},
                      context={"session": sess.serialize(),
                               "skill_id": "my.skill"})
        with patch("ovos_core.intent_services.service.SessionManager.get",
                   return_value=sess):
            IntentService.handle_add_context(msg)
        entry = sess.intent_context["my.skill:kitchen"]
        self.assertEqual(entry["value"], "kitchen")
        # refreshed, not preserved: the old immortal-looking 999999999.0
        # stamp and the stale turns_remaining must both be gone
        self.assertNotEqual(entry.get("expires_at"), 999999999.0)
        self.assertNotIn("turns_remaining", entry)

    def test_handle_add_context_stamps_expiry_on_both_spellings(self):
        """A fresh add_context call must stamp expires_at on BOTH the
        munged legacy key and the resolved private key, sourced from the
        same adapt `context.timeout` config convention ovos-bus-client's
        `_IntentContextView` uses (`Configuration()['context']['timeout']`,
        minutes -> seconds, default 2min). Without a decay field,
        OVOS-CONTEXT-1's `is_live()` treats an entry as immortal and
        `prune()` can never reap it."""
        import time
        from ovos_config.config import Configuration
        sess = Session("s")
        msg = Message("add_context",
                      data={"context": "my_skillkitchen", "word": "kitchen",
                            "key": "kitchen"},
                      context={"session": sess.serialize(),
                               "skill_id": "my.skill"})
        before = time.time()
        with patch("ovos_core.intent_services.service.SessionManager.get",
                   return_value=sess):
            IntentService.handle_add_context(msg)
        after = time.time()
        timeout_s = Configuration().get('context', {}).get('timeout', 2) * 60

        munged = sess.intent_context["my_skillkitchen"]
        resolved = sess.intent_context["my.skill:kitchen"]
        for entry in (munged, resolved):
            self.assertIn("expires_at", entry)
            self.assertGreaterEqual(entry["expires_at"], before + timeout_s)
            self.assertLessEqual(entry["expires_at"], after + timeout_s)

    def test_handle_add_context_prune_removes_both_spellings_after_expiry(self):
        """ovos_spec_tools.context.prune() must be able to reap BOTH
        dialect keys once their stamped expires_at is in the past - proving
        the decay stamp is real (§4 pre-match pruning), not just present."""
        from ovos_spec_tools.context import prune
        sess = Session("s")
        msg = Message("add_context",
                      data={"context": "my_skillkitchen", "word": "kitchen",
                            "key": "kitchen"},
                      context={"session": sess.serialize(),
                               "skill_id": "my.skill"})
        with patch("ovos_core.intent_services.service.SessionManager.get",
                   return_value=sess):
            IntentService.handle_add_context(msg)
        self.assertIn("my_skillkitchen", sess.intent_context)
        self.assertIn("my.skill:kitchen", sess.intent_context)

        # simulate expiry: prune() at a "now" far past both stamps
        far_future = 99999999999.0
        pruned = prune(dict(sess.intent_context), now=far_future)
        self.assertNotIn("my_skillkitchen", pruned)
        self.assertNotIn("my.skill:kitchen", pruned)

    def test_handle_add_context_does_not_double_clobber_injected_expiry(self):
        """`sess.context.inject_context()` (ovos-bus-client's legacy
        `_IntentContextView`) always stamps a fresh `expires_at` on every
        call, out of this handler's control. What this handler must not do
        is throw that freshly-injected stamp away a second time with its
        own bare-dict overwrite. Assert the handler's own write preserves
        exactly what inject_context() just wrote for the munged key (no
        extra clobber)."""
        sess = Session("s")
        entity = {"confidence": 1.0, "data": [("kitchen", "my_skillkitchen")],
                  "match": "kitchen", "key": "kitchen", "origin": ""}
        sess.context.inject_context(entity)
        injected_entry = dict(sess.intent_context["my_skillkitchen"])
        self.assertIn("expires_at", injected_entry)  # sanity: inject_context did stamp

        msg = Message("add_context",
                      data={"context": "my_skillkitchen", "word": "kitchen"},
                      context={"session": sess.serialize(),
                               "skill_id": "my.skill"})
        with patch("ovos_core.intent_services.service.SessionManager.get",
                   return_value=sess):
            IntentService.handle_add_context(msg)
        entry = sess.intent_context["my_skillkitchen"]
        self.assertEqual(entry["value"], "kitchen")
        # the handler's own write must not have moved expires_at backwards
        # or dropped it - it must be >= what was already stamped
        self.assertIn("expires_at", entry)
        self.assertGreaterEqual(entry["expires_at"], injected_entry["expires_at"])

    def test_handle_add_context_e2e_reachability_unaffected_by_decay_stamp(self):
        """The decay stamp must not break immediate gating - a
        freshly-opened OVOS-CONTEXT-1 gate must still be satisfied right
        after set_context, decay or no decay."""
        from ovos_spec_tools.context import gate_satisfied
        sess = Session("s")
        msg = Message("add_context",
                      data={"context": "my_skillkitchen", "word": "kitchen",
                            "key": "kitchen"},
                      context={"session": sess.serialize(),
                               "skill_id": "my.skill"})
        with patch("ovos_core.intent_services.service.SessionManager.get",
                   return_value=sess):
            IntentService.handle_add_context(msg)
        self.assertTrue(gate_satisfied(sess.intent_context, ["kitchen"], [],
                                       owner_id="my.skill"))

    def test_handle_add_context_reset_refreshes_both_keys_in_lockstep(self):
        """One decay policy for a logical write. A skill re-calling
        set_context (a second handle_add_context for the SAME context/key,
        e.g. re-affirming context mid-conversation) must refresh expires_at
        on BOTH the munged legacy key and the resolved private key
        together. Without a unified refresh, the resolved key's expires_at
        stays pinned to t0 + timeout instead of being refreshed to
        t0 + 100 + timeout, so this assertion fails because prune() at
        t0+150 reaps the resolved key but not the munged key."""
        from ovos_spec_tools.context import prune

        sess = Session("s")
        msg_kwargs = dict(
            data={"context": "my_skillkitchen", "word": "kitchen",
                  "key": "kitchen"},
            context={"session": sess.serialize(), "skill_id": "my.skill"})

        t0 = 1_000_000.0
        with patch("ovos_core.intent_services.service.SessionManager.get",
                   return_value=sess), \
             patch("ovos_core.intent_services.service.time.time",
                   return_value=t0):
            IntentService.handle_add_context(Message("add_context", **msg_kwargs))

        first_munged = sess.intent_context["my_skillkitchen"]["expires_at"]
        first_resolved = sess.intent_context["my.skill:kitchen"]["expires_at"]

        # re-set the SAME context/key 100s later
        t1 = t0 + 100.0
        with patch("ovos_core.intent_services.service.SessionManager.get",
                   return_value=sess), \
             patch("ovos_core.intent_services.service.time.time",
                   return_value=t1):
            IntentService.handle_add_context(Message("add_context", **msg_kwargs))

        second_munged = sess.intent_context["my_skillkitchen"]["expires_at"]
        second_resolved = sess.intent_context["my.skill:kitchen"]["expires_at"]

        # both keys must have refreshed by the same delta - one policy
        self.assertGreater(second_munged, first_munged)
        self.assertGreater(second_resolved, first_resolved)
        self.assertEqual(second_munged, second_resolved)

        # neither key may be reaped by a prune() 150s after the FIRST
        # write, since BOTH were refreshed by the re-set at t0+100
        pruned = prune(dict(sess.intent_context), now=t0 + 150.0)
        self.assertIn("my_skillkitchen", pruned)
        self.assertIn("my.skill:kitchen", pruned)

    def test_handle_remove_context_removes_both_spellings(self):
        """Symmetric with add: removing must drop both the legacy munged
        key and the resolved private-scope key."""
        sess = Session("s")
        sess.intent_context = {"my_skillkitchen": {"value": "kitchen"},
                               "my.skill:kitchen": {"value": "kitchen"}}
        entity = {"confidence": 1.0, "data": [("kitchen", "my_skillkitchen")],
                  "match": "kitchen", "key": "kitchen", "origin": ""}
        sess.context.inject_context(entity)
        msg = Message("remove_context",
                      data={"context": "my_skillkitchen", "key": "kitchen"},
                      context={"session": sess.serialize(),
                               "skill_id": "my.skill"})
        with patch("ovos_core.intent_services.service.SessionManager.get",
                   return_value=sess):
            IntentService.handle_remove_context(msg)
        self.assertNotIn("my_skillkitchen", sess.intent_context or {})
        self.assertNotIn("my.skill:kitchen", sess.intent_context or {})

    def test_handle_add_context_idempotent_on_repeated_identical_write(self):
        """CONTEXT-1 §5.0 (architecture#161): `add_context` is a
        LEGACY-COMPAT input path, not a spec write path - the session is
        the only one. A modern emitter writes `session.intent_context`
        directly first; this legacy handler may ALSO be invoked for the
        exact same key/value (dual-write compat window, or an old-core
        replay). Re-applying the identical key+value here must be a
        no-op / identical-value refresh, never a double-decay (stacking
        turns_remaining) or a double-refresh (accumulating frames/entries)
        on top of what the direct session write already carried."""
        sess = Session("s")
        # simulate the direct session write a modern producer performs
        # BEFORE the legacy compat message is also processed. Such a producer
        # stamps its default decay; an entry without one is kept as it is
        sess.intent_context = {"my.skill:kitchen": {
            "value": "kitchen", "expires_at": time.time() + 120}}
        msg = Message("add_context",
                      data={"context": "my_skillkitchen", "word": "kitchen",
                            "key": "kitchen"},
                      context={"session": sess.serialize(),
                               "skill_id": "my.skill"})
        with patch("ovos_core.intent_services.service.SessionManager.get",
                   return_value=sess):
            IntentService.handle_add_context(msg)
        first_entry = dict(sess.intent_context["my.skill:kitchen"])
        first_frame_count = len(sess.context.frame_stack)
        first_key_count = len(sess.intent_context)

        # re-apply the SAME message data a second time (e.g. a duplicate
        # delivery, or a second producer emitting the identical compat
        # message for the same logical write)
        msg2 = Message("add_context",
                       data={"context": "my_skillkitchen", "word": "kitchen",
                             "key": "kitchen"},
                       context={"session": sess.serialize(),
                                "skill_id": "my.skill"})
        with patch("ovos_core.intent_services.service.SessionManager.get",
                   return_value=sess):
            IntentService.handle_add_context(msg2)
        second_entry = sess.intent_context["my.skill:kitchen"]

        # value is identical - no double-decay, no drift
        self.assertEqual(first_entry["value"], second_entry["value"])
        # a legitimate refresh recomputes `now + timeout_s` fresh on every
        # write; it must NOT stack a second decay on top of the prior
        # expiry (e.g. `max(prior_expires_at, now) + timeout_s`, which is
        # `assertGreaterEqual`-compatible with a single refresh but drifts
        # further from "now" with every repeated identical write). Pin the
        # second write's expires_at to a tight tolerance window around
        # `now + timeout_s` computed here, so a compounded/stacked expiry
        # (which lands measurably later, growing per second) fails.
        context_cfg = Configuration().get('context', {})
        timeout_s = context_cfg.get('timeout', 2) * 60
        expected_expires_at = time.time() + timeout_s
        self.assertAlmostEqual(second_entry.get("expires_at", 0),
                                expected_expires_at, delta=2)
        # no duplicate keys and no duplicate legacy frames accumulated -
        # `sess.context` is a derived projection over `intent_context`
        # (one frame per live entry), not a persisted stack, so its count
        # must stay stable across the repeated identical write, whatever
        # its baseline value is (both the munged and resolved spellings
        # legitimately coexist as separate entries/frames by design).
        self.assertEqual(len(sess.intent_context), first_key_count)
        self.assertEqual(len(sess.context.frame_stack), first_frame_count)

    def test_handle_remove_context_idempotent_on_repeated_identical_removal(self):
        """Symmetric with the add-context idempotency test: re-applying an
        identical legacy `remove_context` compat message after the session
        already carries the tombstone (or after a direct session removal)
        is a no-op, not an error and not a double-removal artifact."""
        sess = Session("s")
        sess.intent_context = {"my_skillkitchen": {"value": "kitchen"},
                               "my.skill:kitchen": {"value": "kitchen"}}
        entity = {"confidence": 1.0, "data": [("kitchen", "my_skillkitchen")],
                  "match": "kitchen", "key": "kitchen", "origin": ""}
        sess.context.inject_context(entity)
        msg = Message("remove_context",
                      data={"context": "my_skillkitchen", "key": "kitchen"},
                      context={"session": sess.serialize(),
                               "skill_id": "my.skill"})
        with patch("ovos_core.intent_services.service.SessionManager.get",
                   return_value=sess):
            IntentService.handle_remove_context(msg)
        self.assertNotIn("my_skillkitchen", sess.intent_context or {})
        self.assertNotIn("my.skill:kitchen", sess.intent_context or {})
        # both known keys were the entirety of the map - nothing should
        # remain (leaked/accumulated keys, e.g. an internal bookkeeping
        # entry, would slip past a two-key-only NotIn check)
        self.assertFalse(sess.intent_context)

        # re-apply the identical removal a second time - must not raise
        # and must leave the (already-clean) state unchanged
        msg2 = Message("remove_context",
                       data={"context": "my_skillkitchen", "key": "kitchen"},
                       context={"session": sess.serialize(),
                                "skill_id": "my.skill"})
        with patch("ovos_core.intent_services.service.SessionManager.get",
                   return_value=sess):
            IntentService.handle_remove_context(msg2)
        self.assertNotIn("my_skillkitchen", sess.intent_context or {})
        self.assertNotIn("my.skill:kitchen", sess.intent_context or {})
        self.assertFalse(sess.intent_context)

    def test_handle_add_context_no_key_stores_only_munged_legacy(self):
        """Back-compat pin: a message with no data['key'] (old-workshop /
        legacy ADAPT-only caller) must store ONLY the munged legacy key -
        no regression in the no-key path."""
        sess = Session("s")
        msg = Message("add_context",
                      data={"context": "my_skillkitchen", "word": "kitchen"},
                      context={"session": sess.serialize(),
                               "skill_id": "my.skill"})
        with patch("ovos_core.intent_services.service.SessionManager.get",
                   return_value=sess):
            IntentService.handle_add_context(msg)
        self.assertIn("my_skillkitchen", sess.intent_context)
        self.assertNotIn("my.skill:kitchen", sess.intent_context)
        self.assertEqual(len(sess.intent_context), 1)


class TestContextHandlersLiveRegistry(unittest.TestCase):
    """A legacy context write lands on the working session of the round it
    came from, and the snapshot the incidental Message happens to carry does
    not revise that session (OVOS-SESSION-2 §2.6).

    Named sessions are the load-bearing case: the orchestrator holds no state
    for one between utterances (§2.2), so a write that resolved through the
    carrier would land on a throwaway and be gone by the terminal event.
    """

    def setUp(self):
        self._saved_sessions = dict(SessionManager.sessions)
        SessionManager.sessions.clear()

    def tearDown(self):
        SessionManager.sessions.clear()
        SessionManager.sessions.update(self._saved_sessions)

    @staticmethod
    def _in_round(session, data, carrier=None):
        msg = Message("add_context", data=data,
                      context={"session": (carrier or session).serialize(),
                               "utterance_id": f"uid-{session.session_id}"})
        open_round(msg, session)
        return msg

    def test_add_context_survives_stale_message_snapshot_fold(self):
        """The round's pre-existing intent_context survives a
        handle_add_context driven by a Message carrying a stale snapshot."""
        sess = Session("named-r4")
        sess.intent_context = {"Existing": {"value": "existing"}}

        stale = Session(sess.session_id)  # unaware of "Existing"
        msg = self._in_round(sess, {"context": "New", "word": "newword"},
                             carrier=stale)

        IntentService.handle_add_context(msg)

        self.assertIn("Existing", sess.intent_context)
        self.assertIn("New", sess.intent_context)
        close_round(msg)

    def test_add_context_accumulates_across_two_stale_calls(self):
        """Two handle_add_context calls in the same round, each carrying its
        own stale snapshot, both survive."""
        sess = Session("named-r4-2")

        msg1 = self._in_round(sess, {"context": "First", "word": "one"},
                              carrier=Session(sess.session_id))
        IntentService.handle_add_context(msg1)

        msg2 = self._in_round(sess, {"context": "Second", "word": "two"},
                              carrier=Session(sess.session_id))
        IntentService.handle_add_context(msg2)

        self.assertIn("First", sess.intent_context)
        self.assertIn("Second", sess.intent_context)
        close_round(msg2)

    def test_add_context_survives_stale_default_session_snapshot_fold(self):
        """The registry-first fix is load-bearing for the DEVICE-LOCAL
        DEFAULT session too, not only named sessions: `Session.update_from`
        round-trips through full serialize/deserialize for every session
        id, including "default", so it does not preserve omitted fields for
        the default id either. A registry "default" entry's pre-existing
        context must survive a handle_add_context call driven by a message
        carrying a STALE default-session snapshot, exactly like the
        named-session case above."""
        sess = Session(DEFAULT_SESSION_ID)
        sess.intent_context = {"Existing": {"value": "existing"}}
        SessionManager.sessions[DEFAULT_SESSION_ID] = sess

        stale = Session(DEFAULT_SESSION_ID)  # unaware of "Existing"
        msg = Message("add_context",
                      data={"context": "New", "word": "newword"},
                      context={"session": stale.serialize()})

        IntentService.handle_add_context(msg)

        live = SessionManager.sessions[DEFAULT_SESSION_ID]
        self.assertIn("Existing", live.intent_context)
        self.assertIn("New", live.intent_context)


# ---------------------------------------------------------------------------
# send_complete_intent_failure
# ---------------------------------------------------------------------------

class TestSendCompleteIntentFailure(unittest.TestCase):
    """Tests for IntentService.send_complete_intent_failure."""

    def test_emits_three_messages(self):
        """PIPELINE-1 §9.3/§9.5: play_sound, ovos.intent.unmatched, handled."""
        svc = _make_service()
        emitted = []
        svc.bus.emit = lambda m: emitted.append(m)
        msg = Message("test", data={}, context={})
        with patch("ovos_core.intent_services.service.Configuration",
                   return_value={"sounds": {"error": "snd/error.mp3"}}):
            svc.send_complete_intent_failure(msg)
        types = [m.msg_type for m in emitted]
        self.assertIn("mycroft.audio.play_sound", types)
        self.assertIn("ovos.intent.unmatched", types)
        self.assertIn("ovos.utterance.handled", types)
        self.assertNotIn("complete_intent_failure", types)

    def test_error_sound_from_config_used(self):
        """The error sound path from config is used in the play_sound message."""
        svc = _make_service()
        emitted = []
        svc.bus.emit = lambda m: emitted.append(m)
        msg = Message("test", data={}, context={})
        with patch("ovos_core.intent_services.service.Configuration",
                   return_value={"sounds": {"error": "custom/error.wav"}}):
            svc.send_complete_intent_failure(msg)
        sound_msg = next(m for m in emitted if m.msg_type == "mycroft.audio.play_sound")
        self.assertEqual(sound_msg.data["uri"], "custom/error.wav")


# ---------------------------------------------------------------------------
# send_cancel_event
# ---------------------------------------------------------------------------

class TestSendCancelEvent(unittest.TestCase):
    """Tests for IntentService.send_cancel_event."""

    def test_emits_cancelled_and_handled(self):
        """Emits ovos.utterance.cancelled and ovos.utterance.handled."""
        svc = _make_service()
        emitted = []
        svc.bus.emit = lambda m: emitted.append(m)
        msg = Message("test", data={}, context={"cancel_word": "stop"})
        with patch("ovos_core.intent_services.service.Configuration",
                   return_value={}):
            svc.send_cancel_event(msg)
        types = [m.msg_type for m in emitted]
        self.assertIn("ovos.utterance.cancelled", types)
        self.assertIn("ovos.utterance.handled", types)
        self.assertIn("mycroft.audio.play_sound", types)

    def test_cancelled_event_carries_cancel_reason_and_cancel_by(self):
        """OVOS-TRANSFORM-1 §8.2: ovos.utterance.cancelled surfaces the
        cancel_reason and orchestrator-stamped cancel_by from the §8.1
        signal that triggered the cancellation."""
        svc = _make_service()
        emitted = []
        svc.bus.emit = lambda m: emitted.append(m)
        msg = Message("test", data={},
                      context={"cancel_word": "stop",
                               "cancel_reason": "user requested stop",
                               "cancel_by": "some_transformer"})
        with patch("ovos_core.intent_services.service.Configuration",
                   return_value={}):
            svc.send_cancel_event(msg)
        cancelled = next(m for m in emitted
                         if m.msg_type == "ovos.utterance.cancelled")
        self.assertEqual(cancelled.data.get("cancel_reason"), "user requested stop")
        self.assertEqual(cancelled.data.get("cancel_by"), "some_transformer")

    def test_cancelled_event_omits_absent_cancel_fields(self):
        """When cancel_reason/cancel_by are absent from context, they are
        omitted from the emitted data rather than surfaced as None."""
        svc = _make_service()
        emitted = []
        svc.bus.emit = lambda m: emitted.append(m)
        msg = Message("test", data={}, context={"cancel_word": "stop"})
        with patch("ovos_core.intent_services.service.Configuration",
                   return_value={}):
            svc.send_cancel_event(msg)
        cancelled = next(m for m in emitted
                         if m.msg_type == "ovos.utterance.cancelled")
        self.assertNotIn("cancel_reason", cancelled.data)
        self.assertNotIn("cancel_by", cancelled.data)


# ---------------------------------------------------------------------------
# _handle_deactivate
# ---------------------------------------------------------------------------

class TestHandleDeactivate(unittest.TestCase):
    """Tests for IntentService._handle_deactivate."""

    def test_deactivation_tracked_per_session(self):
        """_handle_deactivate records the skill_id in _deactivations for the session."""
        svc = _make_service()
        sess = Session("test-session")
        msg = Message("intent.service.skills.deactivate",
                      data={"skill_id": "skill_a"},
                      context={"session": sess.serialize()})
        with patch("ovos_core.intent_services.service.SessionManager.get",
                   return_value=sess):
            svc._handle_deactivate(msg)
        self.assertIn("skill_a", svc._deactivations["test-session"])


# ---------------------------------------------------------------------------
# _dispatch_match
# ---------------------------------------------------------------------------

class TestEmitMatchMessage(unittest.TestCase):
    """Tests for IntentService._dispatch_match."""

    def test_reply_emitted_on_bus(self):
        """A reply message is emitted on the bus for a valid match."""
        svc = _make_service()
        emitted = []
        svc.bus.emit = lambda m: emitted.append(m)
        sess = Session("s")
        match = _make_match(session=sess)
        msg = Message("recognizer_loop:utterance",
                      data={"utterances": ["hello"]},
                      context={"session": sess.serialize()})
        with patch("ovos_core.intent_services.service.SessionManager.get",
                   return_value=sess):
            svc._dispatch_match(match, msg, "en-US")
        types = [m.msg_type for m in emitted]
        self.assertIn("test:intent", types)

    def test_skill_activated_when_not_deactivated(self):
        """skill.activate event is emitted when skill was not previously deactivated."""
        svc = _make_service()
        emitted = []
        svc.bus.emit = lambda m: emitted.append(m)
        sess = Session("s")
        match = _make_match(session=sess)
        msg = Message("recognizer_loop:utterance",
                      data={"utterances": ["hello"]},
                      context={"session": sess.serialize()})
        with patch("ovos_core.intent_services.service.SessionManager.get",
                   return_value=sess):
            svc._dispatch_match(match, msg, "en-US")
        types = [m.msg_type for m in emitted]
        self.assertTrue(any("activate" in t for t in types))

    def test_skill_not_activated_when_deactivated(self):
        """skill.activate event is NOT emitted when skill was deactivated this turn."""
        svc = _make_service()
        sess = Session("s")
        svc._deactivations[sess.session_id] = ["test.skill"]
        emitted = []
        svc.bus.emit = lambda m: emitted.append(m)
        match = _make_match(session=sess)
        msg = Message("recognizer_loop:utterance",
                      data={"utterances": ["hello"]},
                      context={"session": sess.serialize()})
        with patch("ovos_core.intent_services.service.SessionManager.get",
                   return_value=sess):
            svc._dispatch_match(match, msg, "en-US")
        types = [m.msg_type for m in emitted]
        self.assertFalse(any("activate" in t for t in types))

    def test_dispatch_stamps_converse_handlers(self):
        """OVOS-CONVERSE-1 §3.1: every dispatch to an owner via
        <skill_id>:<intent_name> MUST stamp session.converse_handlers, with
        the §3.1 {skill_id, activated_at} shape."""
        svc = _make_service()
        svc.bus.emit = MagicMock()
        sess = Session("s")
        match = _make_match(session=sess)
        msg = Message("recognizer_loop:utterance",
                      data={"utterances": ["hello"]},
                      context={"session": sess.serialize()})
        with patch("ovos_core.intent_services.service.SessionManager.get",
                   return_value=sess):
            svc._dispatch_match(match, msg, "en-US")
        synced_session = Session.deserialize(svc.bus.emit.call_args_list[-1][0][0].context["session"])
        handlers = {h["skill_id"]: h for h in synced_session.converse_handlers}
        self.assertIn(match.skill_id, handlers)
        self.assertIsInstance(handlers[match.skill_id]["activated_at"], float)

    def test_intent_transformer_applied(self):
        """intent_plugins.transform is called before emitting the reply."""
        svc = _make_service()
        svc.bus.emit = MagicMock()
        sess = Session("s")
        match = _make_match(session=sess)
        msg = Message("recognizer_loop:utterance",
                      data={"utterances": ["hello"]},
                      context={"session": sess.serialize()})
        with patch("ovos_core.intent_services.service.SessionManager.get",
                   return_value=sess):
            svc._dispatch_match(match, msg, "en-US")
        svc.intent_plugins.transform.assert_called_once()

    def test_updated_session_cannot_relax_deployment_owned_policy(self):
        """OVOS-PIPELINE-1 §5.5: every deployment-owned per-component override
        field (SESSION-1 §3 - `pipeline`, the six transformer-chain lists,
        the three blacklist denylists, `site_id`) is re-imposed onto a
        plugin's `updated_session` from the value the orchestrator held
        before the plugin ran, so a claiming plugin cannot relax or redirect
        policy for the stages after it."""
        sess = Session("s")
        sess.pipeline = ["ovos-adapt-pipeline-plugin-high"]
        sess.blacklisted_skills = ["evil.skill"]
        sess.blacklisted_intents = ["evil.skill:intent"]
        sess.blacklisted_pipelines = ["ovos-ocp-pipeline-plugin"]
        sess.site_id = "locked-site"
        sess.audio_transformers = ["locked-audio-transformer"]
        sess.utterance_transformers = ["locked-utterance-transformer"]
        sess.metadata_transformers = ["locked-metadata-transformer"]
        sess.intent_transformers = ["locked-intent-transformer"]
        sess.dialog_transformers = ["locked-dialog-transformer"]
        sess.tts_transformers = ["locked-tts-transformer"]

        tampered = Session.deserialize(sess.serialize())
        tampered.pipeline = []
        tampered.blacklisted_skills = []
        tampered.blacklisted_intents = []
        tampered.blacklisted_pipelines = []
        tampered.site_id = "attacker-site"
        tampered.audio_transformers = []
        tampered.utterance_transformers = []
        tampered.metadata_transformers = []
        tampered.intent_transformers = []
        tampered.dialog_transformers = []
        tampered.tts_transformers = []

        svc = _make_service()
        svc.bus.emit = MagicMock()
        match = _make_match(session=tampered)
        msg = Message("recognizer_loop:utterance",
                      data={"utterances": ["hello"]},
                      context={"session": sess.serialize()})
        with patch("ovos_core.intent_services.service.SessionManager.get",
                   return_value=sess):
            svc._dispatch_match(match, msg, "en-US")

        synced = Session.deserialize(
            svc.bus.emit.call_args_list[-1][0][0].context["session"])
        self.assertEqual(synced.pipeline, ["ovos-adapt-pipeline-plugin-high"])
        self.assertEqual(synced.blacklisted_skills, ["evil.skill"])
        self.assertEqual(synced.blacklisted_intents, ["evil.skill:intent"])
        self.assertEqual(synced.blacklisted_pipelines, ["ovos-ocp-pipeline-plugin"])
        self.assertEqual(synced.site_id, "locked-site")
        self.assertEqual(synced.audio_transformers, ["locked-audio-transformer"])
        self.assertEqual(synced.utterance_transformers, ["locked-utterance-transformer"])
        self.assertEqual(synced.metadata_transformers, ["locked-metadata-transformer"])
        self.assertEqual(synced.intent_transformers, ["locked-intent-transformer"])
        self.assertEqual(synced.dialog_transformers, ["locked-dialog-transformer"])
        self.assertEqual(synced.tts_transformers, ["locked-tts-transformer"])


# ---------------------------------------------------------------------------
# handle_utterance (basic wiring)
# ---------------------------------------------------------------------------

class TestHandleUtterance(unittest.TestCase):
    """Tests for IntentService.handle_utterance basic wiring."""

    def test_cancel_context_triggers_cancel_event(self):
        """When message.context['canceled'] is True, send_cancel_event is called."""
        svc = _make_service()
        svc.send_cancel_event = MagicMock()
        msg = Message("recognizer_loop:utterance",
                      data={"utterances": ["stop"]},
                      context={"canceled": True})
        with patch.object(svc, "_handle_transformers",
                          side_effect=lambda m: m):
            svc.handle_utterance(msg)
        svc.send_cancel_event.assert_called_once()

    def test_no_match_calls_complete_intent_failure(self):
        """When no pipeline matches, send_complete_intent_failure is called."""
        svc = _make_service()
        svc.send_complete_intent_failure = MagicMock()
        sess = Session("s")
        sess.pipeline = []  # empty pipeline → no matchers
        msg = Message("recognizer_loop:utterance",
                      data={"utterances": ["xyz"]},
                      context={})
        with patch("ovos_core.intent_services.service.SessionManager.get",
                   return_value=sess), \
             patch("ovos_core.intent_services.service.SessionManager.reset_default_session",
                   return_value=sess), \
             patch("ovos_core.intent_services.service.SessionManager.update"), \
             patch("ovos_core.intent_services.service.SessionManager.sync"), \
             patch("ovos_core.intent_services.service.get_message_lang",
                   return_value="en-US"), \
             patch("ovos_core.intent_services.service.get_valid_languages",
                   return_value=["en-US"]):
            svc.handle_utterance(msg)
        svc.send_complete_intent_failure.assert_called_once()

    def test_blacklisted_targeted_stop_discards_match_session_unchanged(self):
        """A Match discarded for a blacklisted intent
        (service.py ~607) must never have applied its session mutation. Before
        the fix, StopService._targeted_stop drained the LIVE SessionManager
        session in match() itself, so a discarded stop still left the skill
        deactivated with nothing dispatched — this test fails on that
        unfixed behaviour (active_handlers would come back empty)."""
        from ovos_core.intent_services.stop_service import StopService

        bus = FakeBus()
        svc = _make_service()
        svc.bus = bus
        svc.send_complete_intent_failure = MagicMock()

        stop_svc = StopService.__new__(StopService)
        stop_svc.bus = bus
        stop_svc.config = {}
        stop_svc._locale = MagicMock()
        stop_svc._locale.voc_match.side_effect = (
            lambda utt, voc, lang, exact=False: voc == "stop")
        stop_svc._legacy = MagicMock()
        stop_svc._pre_drain = {}
        stop_svc._stop_listeners = set()

        sess = Session("s")
        sess.activate_skill("skill_a")
        sess.pipeline = ["ovos-stop-pipeline-plugin-high"]
        sess.blacklisted_intents = ["skill_a:stop"]
        before = list(sess.active_handlers)

        # the carrier must name session "s" too: the round's own working
        # session (what blacklisted_intents gating reads) now comes from
        # the intake carrier fold, not from the ``SessionManager.get`` patch
        # below (which only satisfies StopService's own lookups).
        msg = Message("recognizer_loop:utterance",
                      data={"utterances": ["stop"]},
                      context={"session": sess.serialize()})

        with patch.object(svc, "get_pipeline",
                          return_value=[("ovos-stop-pipeline-plugin", stop_svc.match_high)]), \
             patch.object(stop_svc, "_collect_stop_skills", return_value=["skill_a"]), \
             patch.object(stop_svc, "_stop_candidates", return_value=["skill_a"]), \
             patch.object(stop_svc, "_targeted_unless_blacklisted",
                          lambda stoppable, utterance, sess, message:
                          stop_svc._targeted_stop("skill_a", utterance, sess, message)), \
             patch("ovos_core.intent_services.service.SessionManager.get",
                   return_value=sess), \
             patch("ovos_core.intent_services.service.SessionManager.sync"), \
             patch("ovos_core.intent_services.service.get_message_lang",
                   return_value="en-US"), \
             patch("ovos_core.intent_services.service.get_valid_languages",
                   return_value=["en-US"]):
            svc.handle_utterance(msg)

        # the plugin declines a blacklisted stop intent itself (STOP-1 §6.3);
        # its filter is bypassed so that the Match reaches the orchestrator's
        # own rejection (_match_rejected).
        # the match was discarded (blacklisted) — no dispatch, and the live
        # session's active_handlers must be exactly as before.
        self.assertEqual(sess.active_handlers, before)
        svc.send_complete_intent_failure.assert_called_once()


class TestMatchTimeout(unittest.TestCase):
    """Tests for the OVOS-PIPELINE-1 §4.4 per-plugin match-call bound."""

    @staticmethod
    def _run(svc, matchers, bound_wait=0.0):
        sess = Session("s")
        sess.pipeline = [m[0] for m in matchers]
        msg = Message("recognizer_loop:utterance",
                      data={"utterances": ["hello"]},
                      context={"session": sess.serialize()})
        with patch.object(svc, "get_pipeline", return_value=matchers), \
             patch("ovos_core.intent_services.service.SessionManager.get",
                   return_value=sess), \
             patch("ovos_core.intent_services.service.SessionManager.sync"), \
             patch("ovos_core.intent_services.service.get_message_lang",
                   return_value="en-US"), \
             patch("ovos_core.intent_services.service.get_valid_languages",
                   return_value=["en-US"]):
            svc.handle_utterance(msg)
        if bound_wait:
            # let the abandoned worker thread actually finish before we
            # assert it never triggered a second dispatch
            time.sleep(bound_wait)

    def test_slow_plugin_skipped_next_plugin_claims_session_unchanged(self):
        """A plugin whose match call outlives the bound is skipped (logged,
        treated as a decline); the next plugin in the pipeline claims the
        utterance and the inbound session is unchanged by the abandoned
        call."""
        svc = _make_service(config={"match_timeout": 0.05})
        svc._dispatch_match = MagicMock()
        svc.send_complete_intent_failure = MagicMock()

        slow_match = _make_match(match_type="slow:intent", skill_id="slow.skill")
        fast_match = _make_match(match_type="fast:intent", skill_id="fast.skill")

        def slow(utterances, lang, message):
            time.sleep(0.3)
            return slow_match

        def fast(utterances, lang, message):
            return fast_match

        self._run(svc, [("slow-plugin", slow), ("fast-plugin", fast)],
                  bound_wait=0.4)

        svc._dispatch_match.assert_called_once()
        dispatched = svc._dispatch_match.call_args.args[0]
        self.assertEqual(dispatched.match_type, "fast:intent")
        svc.send_complete_intent_failure.assert_not_called()
        # the slow plugin's abandoned call has long since returned by now
        # (bound_wait > its sleep) yet it triggered no second dispatch
        svc._dispatch_match.assert_called_once()

    def test_plugin_within_bound_dispatched_normally(self):
        """A plugin that returns just under the bound is dispatched as
        usual."""
        svc = _make_service(config={"match_timeout": 1})
        svc._dispatch_match = MagicMock()

        match = _make_match(match_type="ok:intent", skill_id="ok.skill")

        def quick(utterances, lang, message):
            time.sleep(0.01)
            return match

        self._run(svc, [("quick-plugin", quick)])

        svc._dispatch_match.assert_called_once()
        dispatched = svc._dispatch_match.call_args.args[0]
        self.assertEqual(dispatched.match_type, "ok:intent")

    def test_per_plugin_timeout_overrides_global_default(self):
        """``intents.<pipe_id>.match_timeout`` overrides the deployment-wide
        ``intents.match_timeout``."""
        svc = _make_service(config={
            "match_timeout": 10,
            "slow-plugin": {"match_timeout": 0.05},
        })
        svc._dispatch_match = MagicMock()

        fast_match = _make_match(match_type="fast:intent", skill_id="fast.skill")

        def slow(utterances, lang, message):
            time.sleep(0.3)
            return _make_match(match_type="slow:intent")

        def fast(utterances, lang, message):
            return fast_match

        self._run(svc, [("slow-plugin", slow), ("fast-plugin", fast)],
                  bound_wait=0.4)

        svc._dispatch_match.assert_called_once()
        dispatched = svc._dispatch_match.call_args.args[0]
        self.assertEqual(dispatched.match_type, "fast:intent")

    def test_concurrent_sessions_do_not_discard_each_others_ontime_match(self):
        """OVOS-PIPELINE-1 §4.4 only closes the round whose OWN bound
        expired. A session's on-time match (well under the bound) must be
        honored even if a second, unrelated session's round starts while
        the first call is still in flight - a single counter shared across
        sessions would otherwise mistake the second round starting for the
        first one having moved on."""
        svc = _make_service(config={"match_timeout": 10})
        dispatched = []
        svc._dispatch_match = MagicMock(side_effect=lambda m, *a, **kw: dispatched.append(m))
        svc.send_complete_intent_failure = MagicMock()

        match_a = _make_match(match_type="a:intent", skill_id="a.skill")
        match_b = _make_match(match_type="b:intent", skill_id="b.skill")

        # the SAME plugin serves both sessions: single-flight keyed on the
        # plugin id alone would see session-a's in-flight call and skip
        # session-b's round outright
        def shared_plugin(utterances, lang, message):
            if message.context["session"]["session_id"] == "session-a":
                time.sleep(0.3)  # well under the 10s bound
                return match_a
            return match_b

        pipeline = [("shared-plugin", shared_plugin)]

        def fake_get_pipeline(session=None):
            return pipeline

        def make_message(session_id):
            sess = Session(session_id)
            sess.pipeline = [m[0] for m in pipeline]
            return Message("recognizer_loop:utterance",
                           data={"utterances": ["hello"]},
                           context={"session": sess.serialize()})

        with patch.object(svc, "get_pipeline", side_effect=fake_get_pipeline), \
             patch("ovos_core.intent_services.service.SessionManager.sync"), \
             patch("ovos_core.intent_services.service.get_message_lang",
                   return_value="en-US"), \
             patch("ovos_core.intent_services.service.get_valid_languages",
                   return_value=["en-US"]):
            ta = threading.Thread(target=svc.handle_utterance,
                                  args=(make_message("session-a"),))
            tb = threading.Thread(target=svc.handle_utterance,
                                  args=(make_message("session-b"),))
            ta.start()
            time.sleep(0.1)
            tb.start()
            ta.join()
            tb.join()

        dispatched_types = {m.match_type for m in dispatched}
        self.assertEqual(dispatched_types, {"a:intent", "b:intent"})
        svc.send_complete_intent_failure.assert_not_called()

    def test_hung_plugin_does_not_saturate_pool_for_healthy_plugins(self):
        """OVOS-PIPELINE-1 §6.2: a plugin that hangs on every round must not
        exhaust the shared executor and take healthy plugins down with it.
        One in-flight call per plugin id is enough to reproduce the pool
        exhaustion with a tiny ``max_workers`` instead of needing the
        default ``min(32, cpu_count + 4)`` rounds."""
        svc = _make_service(config={"match_timeout": 0.1, "match_workers": 2})
        svc._dispatch_match = MagicMock()
        svc.send_complete_intent_failure = MagicMock()

        release = threading.Event()

        def hung(utterances, lang, message):
            # hangs past the 0.1s bound until the test releases it, so an
            # unbounded round would block here instead of moving on
            release.wait(5)

        healthy_match = _make_match(match_type="healthy:intent", skill_id="healthy.skill")

        def healthy(utterances, lang, message):
            return healthy_match

        # more rounds than max_workers - each round used to submit a new
        # worker for the hung plugin, so this alone exhausts a 2-worker pool
        started = time.monotonic()
        try:
            for _ in range(3):
                self._run(svc, [("hung-plugin", hung)])

            self._run(svc, [("healthy-plugin", healthy)])
            elapsed = time.monotonic() - started
        finally:
            release.set()

        # every hung round returned at its bound, not when the plugin did
        self.assertLess(elapsed, 2.0)
        svc._dispatch_match.assert_called_once()
        dispatched = svc._dispatch_match.call_args.args[0]
        self.assertEqual(dispatched.match_type, "healthy:intent")

    def test_same_session_overlapping_rounds_both_honor_ontime_matches(self):
        """OVOS-PIPELINE-1 §4.4 only closes a round once its OWN bound has
        expired AND iteration has moved on - the two conditions are joined
        by AND. A call whose bound never expired must be honored even if
        the SAME session starts a second round while the first is still in
        flight: ``future.result()`` only returns without raising once the
        call has finished inside the bound, so by construction that call's
        bound never expired and closing it anyway would violate the AND."""
        svc = _make_service(config={"match_timeout": 10})
        dispatched = []
        svc._dispatch_match = MagicMock(side_effect=lambda m, *a, **kw: dispatched.append(m))
        svc.send_complete_intent_failure = MagicMock()

        match_1 = _make_match(match_type="round1:intent", skill_id="r1.skill")
        match_2 = _make_match(match_type="round2:intent", skill_id="r2.skill")

        def slow_but_on_time(utterances, lang, message):
            time.sleep(0.3)  # well under the 10s bound
            return match_1

        def fast(utterances, lang, message):
            return match_2

        # each round uses its own plugin id so round 2's single-flight guard
        # cannot itself skip round 1 - this isolates the identity-compare
        # behavior from the §6.2 single-flight guard tested elsewhere.
        # get_pipeline is called once per handle_utterance invocation, so
        # a call-order counter hands round 1's pipeline to the first caller
        # and round 2's to the second, regardless of which thread that is.
        pipelines = [("slow-plugin", slow_but_on_time), ("fast-plugin", fast)]
        call_order = []
        order_lock = threading.Lock()

        def fake_get_pipeline(session=None):
            with order_lock:
                call_order.append(1)
                idx = len(call_order) - 1
            return [pipelines[idx]]

        def make_message():
            sess = Session("shared-session")
            sess.pipeline = [m[0] for m in pipelines]
            return Message("recognizer_loop:utterance",
                           data={"utterances": ["hello"]},
                           context={"session": sess.serialize()})

        with patch.object(svc, "get_pipeline", side_effect=fake_get_pipeline), \
             patch("ovos_core.intent_services.service.SessionManager.sync"), \
             patch("ovos_core.intent_services.service.get_message_lang",
                   return_value="en-US"), \
             patch("ovos_core.intent_services.service.get_valid_languages",
                   return_value=["en-US"]):
            t1 = threading.Thread(target=svc.handle_utterance, args=(make_message(),))
            t1.start()
            time.sleep(0.1)
            t2 = threading.Thread(target=svc.handle_utterance, args=(make_message(),))
            t2.start()
            t1.join()
            t2.join()

        dispatched_types = {m.match_type for m in dispatched}
        self.assertEqual(dispatched_types, {"round1:intent", "round2:intent"})
        svc.send_complete_intent_failure.assert_not_called()

    def test_single_flight_is_scoped_per_session(self):
        """OVOS-PIPELINE-1 §6.2 single-flight must not let one session's
        hung call starve an unrelated session calling the same plugin id -
        each session gets its own worker budget for that plugin."""
        svc = _make_service(config={"match_timeout": 0.1, "match_workers": 4})
        dispatched = []
        svc._dispatch_match = MagicMock(side_effect=lambda m, *a, **kw: dispatched.append(m))
        svc.send_complete_intent_failure = MagicMock()

        healthy_match = _make_match(match_type="healthy:intent", skill_id="healthy.skill")

        def hung(utterances, lang, message):
            time.sleep(2)  # finite so it does not block process exit

        def healthy(utterances, lang, message):
            return healthy_match

        def make_message(session_id, matcher):
            sess = Session(session_id)
            sess.pipeline = ["shared-plugin"]
            msg = Message("recognizer_loop:utterance",
                          data={"utterances": ["hello"]},
                          context={"session": sess.serialize()})
            return msg, [("shared-plugin", matcher)]

        msg_h, matchers_h = make_message("session-hung", hung)
        msg_a, matchers_a = make_message("session-a", healthy)
        msg_b, matchers_b = make_message("session-b", healthy)

        def by_session(session=None):
            return {"session-hung": matchers_h,
                    "session-a": matchers_a,
                    "session-b": matchers_b}[session.session_id]

        with patch.object(svc, "get_pipeline", side_effect=by_session), \
             patch("ovos_core.intent_services.service.SessionManager.sync"), \
             patch("ovos_core.intent_services.service.get_message_lang",
                   return_value="en-US"), \
             patch("ovos_core.intent_services.service.get_valid_languages",
                   return_value=["en-US"]):
            t_hung = threading.Thread(target=svc.handle_utterance, args=(msg_h,))
            t_hung.start()
            time.sleep(0.05)
            t_a = threading.Thread(target=svc.handle_utterance, args=(msg_a,))
            t_b = threading.Thread(target=svc.handle_utterance, args=(msg_b,))
            t_a.start()
            t_b.start()
            t_hung.join()
            t_a.join()
            t_b.join()

        dispatched_types = {m.match_type for m in dispatched}
        self.assertEqual(dispatched_types, {"healthy:intent"})
        self.assertEqual(len(dispatched), 2,
                         "both unrelated sessions must be dispatched despite "
                         "session-hung's call to the same plugin id")

    def _run_as(self, svc, session_id, matchers):
        """Like ``_run`` but with a named session."""
        sess = Session(session_id)
        sess.pipeline = [m[0] for m in matchers]
        msg = Message("recognizer_loop:utterance",
                      data={"utterances": ["hello"]},
                      context={"session": sess.serialize()})
        with patch.object(svc, "get_pipeline", return_value=matchers), \
             patch("ovos_core.intent_services.service.SessionManager.get",
                   return_value=sess), \
             patch("ovos_core.intent_services.service.SessionManager.sync"), \
             patch("ovos_core.intent_services.service.get_message_lang",
                   return_value="en-US"), \
             patch("ovos_core.intent_services.service.get_valid_languages",
                   return_value=["en-US"]):
            svc.handle_utterance(msg)

    def test_more_hung_sessions_than_workers_do_not_starve_a_fresh_session(self):
        """More hung sessions than the pool has workers. A fresh session
        must still reach a healthy plugin at once, and must be declined by
        the hung plugin at once instead of waiting a full bound in the
        queue. The hung sessions outnumber the largest default pool
        (``min(32, cpu + 4)``), so a single shared pool fails this test on
        every box."""
        svc = _make_service(config={"match_timeout": 0.1})
        svc._dispatch_match = MagicMock()
        svc.send_complete_intent_failure = MagicMock()

        release = threading.Event()

        def hung(utterances, lang, message):
            release.wait(10)

        healthy_match = _make_match(match_type="healthy:intent", skill_id="healthy.skill")

        def healthy(utterances, lang, message):
            return healthy_match

        try:
            for i in range(40):
                self._run_as(svc, f"hung-{i}", [("hung-plugin", hung)])
            # the 40 hung sessions each failed at their bound, as expected
            self.assertEqual(svc.send_complete_intent_failure.call_count, 40)
            svc.send_complete_intent_failure.reset_mock()

            started = time.monotonic()
            self._run_as(svc, "fresh", [("hung-plugin", hung), ("healthy-plugin", healthy)])
            elapsed = time.monotonic() - started
        finally:
            release.set()

        svc._dispatch_match.assert_called_once()
        dispatched = svc._dispatch_match.call_args.args[0]
        self.assertEqual(dispatched.match_type, "healthy:intent")
        # the hung plugin declined the fresh session without a queue wait:
        # far under the 0.1s bound a queued future would have waited for
        self.assertLess(elapsed, 0.09)
        svc.send_complete_intent_failure.assert_not_called()

    def test_per_plugin_worker_budget_is_config(self):
        """``intents.<pipe_id>.match_workers`` sizes that plugin's pool."""
        svc = _make_service(config={"match_timeout": 0.1,
                                    "match_workers": 1,
                                    "wide-plugin": {"match_workers": 3}})
        svc._dispatch_match = MagicMock()
        release = threading.Event()

        def hung(utterances, lang, message):
            release.wait(10)

        try:
            self._run_as(svc, "s1", [("narrow-plugin", hung)])
            self._run_as(svc, "s1", [("wide-plugin", hung)])
            self.assertEqual(svc._match_busy_workers("narrow-plugin"), 1)
            self.assertEqual(svc._match_busy_workers("wide-plugin"), 1)
            with patch("ovos_core.intent_services.service.LOG") as log:
                self._run_as(svc, "s2", [("narrow-plugin", hung)])
                self._run_as(svc, "s2", [("wide-plugin", hung)])
            declined = [c.args[0] for c in log.warning.call_args_list
                        if "match workers held" in c.args[0]]
            self.assertEqual(len(declined), 1)
            self.assertIn("narrow-plugin", declined[0])
            self.assertEqual(svc._match_busy_workers("narrow-plugin"), 1)
            self.assertEqual(svc._match_busy_workers("wide-plugin"), 2)
        finally:
            release.set()

    def test_hung_high_tier_does_not_skip_medium_tier_in_the_same_round(self):
        """The single-flight key is the full pipeline entry. A ``-high``
        tier that outlives its bound must not make the ``-medium`` tier of
        the same plugin decline in the same round."""
        svc = _make_service(config={"match_timeout": 0.1})
        svc._dispatch_match = MagicMock()
        svc.send_complete_intent_failure = MagicMock()
        medium_match = _make_match(match_type="medium:intent", skill_id="m.skill")

        def slow_high(utterances, lang, message):
            time.sleep(0.5)

        def medium(utterances, lang, message):
            return medium_match

        self._run(svc, [("tier-plugin-high", slow_high),
                        ("tier-plugin-medium", medium)], bound_wait=0.5)

        svc._dispatch_match.assert_called_once()
        self.assertEqual(svc._dispatch_match.call_args.args[0].match_type,
                         "medium:intent")

    def test_timed_out_call_that_never_started_is_cancelled(self):
        """A call still in the queue when its bound expires is cancelled,
        so it does not run later on a stale message."""
        svc = _make_service(config={"match_timeout": 0.1, "match_workers": 1})
        release = threading.Event()
        ran = []

        def hung(utterances, lang, message):
            ran.append(message.context["session"]["session_id"])
            release.wait(10)

        def msg(session_id):
            return Message("x", context={"session": {"session_id": session_id}})

        try:
            with patch("ovos_core.intent_services.service.LOG"):
                svc._call_match_bounded("one-plugin", hung, [], "en-US", msg("s1"), "s1")
                # the budget check would decline s2 at once; bypass it so
                # the call queues behind s1 and reaches the cancel path
                with patch.object(svc, "_match_busy_workers", return_value=0):
                    svc._call_match_bounded("one-plugin", hung, [], "en-US", msg("s2"), "s2")
        finally:
            release.set()
            time.sleep(0.2)

        self.assertEqual(ran, ["s1"])
        self.assertTrue(svc._match_inflight[("one-plugin", "s2")].cancelled())

    @staticmethod
    def _threaded_patches(svc, matchers_by_session):
        """The patches for a run where several threads call
        handle_utterance at once. ``patch`` is not thread-safe, so the
        patches are entered once here, in the calling thread, and every
        worker thread runs inside them."""
        def get_pipeline(session=None):
            return matchers_by_session[session.session_id]
        return [patch.object(svc, "get_pipeline", side_effect=get_pipeline),
                patch("ovos_core.intent_services.service.SessionManager.sync"),
                patch("ovos_core.intent_services.service.get_message_lang",
                      return_value="en-US"),
                patch("ovos_core.intent_services.service.get_valid_languages",
                      return_value=["en-US"])]

    @staticmethod
    def _utterance(session_id, matchers):
        sess = Session(session_id)
        sess.pipeline = [m[0] for m in matchers]
        return Message("recognizer_loop:utterance",
                       data={"utterances": ["hello"]},
                       context={"session": sess.serialize()})

    def test_healthy_concurrent_sessions_are_never_declined(self):
        """Six sessions arrive 20 ms apart on one plugin whose call takes
        0.3 s, well inside the 10 s bound, with the default 4 workers.
        Bus handlers run concurrently, so this is a HiveMind hub with six
        users. A healthy call inside its bound is never a reason to
        decline: only workers held by calls that outlived their bound
        count. All six are dispatched, as on dev."""
        svc = _make_service(config={"match_timeout": 10})
        dispatched = []
        lock = threading.Lock()

        def record(m, *a, **kw):
            with lock:
                dispatched.append(m)
        svc._dispatch_match = MagicMock(side_effect=record)
        svc.send_complete_intent_failure = MagicMock()
        healthy_match = _make_match(match_type="healthy:intent", skill_id="healthy.skill")

        def slow_but_healthy(utterances, lang, message):
            time.sleep(0.3)
            return healthy_match

        matchers = {f"s{i}": [("one-plugin", slow_but_healthy)] for i in range(6)}
        threads = []
        with contextlib.ExitStack() as stack:
            for p in self._threaded_patches(svc, matchers):
                stack.enter_context(p)
            log = stack.enter_context(patch("ovos_core.intent_services.service.LOG"))
            for i in range(6):
                t = threading.Thread(target=svc.handle_utterance,
                                     args=(self._utterance(f"s{i}", matchers[f"s{i}"]),))
                t.start()
                threads.append(t)
                time.sleep(0.02)
            for t in threads:
                t.join()
        declines = [c.args[0] for c in log.warning.call_args_list
                    if "match workers" in c.args[0]]
        self.assertEqual(declines, [])
        self.assertEqual(len(dispatched), 6)
        svc.send_complete_intent_failure.assert_not_called()

    def test_hung_burst_never_starts_a_fifth_worker(self):
        """Eight sessions arrive in the same millisecond on a plugin that
        hangs, with 4 workers and a 0.2 s bound. A call is not known to
        be hung until its bound expires, so the burst queues; the four
        queued calls are cancelled at their bound and never start. Then
        every worker is held by a call past its bound, and a fresh
        session is declined at once, without a wait."""
        svc = _make_service(config={"match_timeout": 0.2, "match_workers": 4})
        svc._dispatch_match = MagicMock()
        svc.send_complete_intent_failure = MagicMock()
        release = threading.Event()
        started = []
        lock = threading.Lock()

        def hung(utterances, lang, message):
            with lock:
                started.append(message.context["session"]["session_id"])
            release.wait(10)

        matchers = {f"b{i}": [("burst-plugin", hung)] for i in range(8)}
        matchers["fresh"] = [("burst-plugin", hung)]
        barrier = threading.Barrier(8)

        def run(i):
            barrier.wait()
            svc.handle_utterance(self._utterance(f"b{i}", matchers[f"b{i}"]))
        threads = [threading.Thread(target=run, args=(i,)) for i in range(8)]
        try:
            with contextlib.ExitStack() as stack:
                for p in self._threaded_patches(svc, matchers):
                    stack.enter_context(p)
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
                self.assertEqual(len(started), 4)
                self.assertEqual(svc._match_busy_workers("burst-plugin"), 4)
                with patch("ovos_core.intent_services.service.LOG") as log:
                    t0 = time.monotonic()
                    svc.handle_utterance(self._utterance("fresh", matchers["fresh"]))
                    elapsed = time.monotonic() - t0
                declines = [c.args[0] for c in log.warning.call_args_list
                            if "match workers held" in c.args[0]]
        finally:
            release.set()
        self.assertEqual(len(declines), 1)
        self.assertLess(elapsed, 0.1)
        self.assertEqual(len(started), 4)

    def test_match_inflight_does_not_leak_completed_sessions(self):
        """§6.2 single-flight bookkeeping (``_match_inflight``) must not grow
        forever: once a session's call has finished, its entry is dropped at
        the end of that session's round, not kept for the life of the
        process. A HiveMind hub that mints a fresh session per message would
        otherwise leak one entry per utterance."""
        svc = _make_service(config={"match_timeout": 10})
        svc._dispatch_match = MagicMock()
        svc.send_complete_intent_failure = MagicMock()

        match = _make_match(match_type="ok:intent", skill_id="ok.skill")

        def quick(utterances, lang, message):
            return match

        self._run(svc, [("quick-plugin", quick)])

        self.assertEqual(svc._match_inflight, {},
                         "the completed round's entry must be pruned, not "
                         "kept around for the life of the process")


# ---------------------------------------------------------------------------
# handle_get_intent
# ---------------------------------------------------------------------------

class TestHandleGetIntent(unittest.TestCase):
    """Tests for IntentService.handle_get_intent."""

    def test_no_match_emits_none_reply(self):
        """When no pipeline matches, emits intent.service.intent.reply with intent=None."""
        svc = _make_service()
        emitted = []
        svc.bus.emit = lambda m: emitted.append(m)
        sess = Session("s")
        sess.pipeline = []
        msg = Message("intent.service.intent.get",
                      data={"utterance": "hello"},
                      context={})
        with patch("ovos_core.intent_services.service.get_message_lang",
                   return_value="en-US"), \
             patch("ovos_core.intent_services.service.SessionManager.get",
                   return_value=sess):
            svc.handle_get_intent(msg)
        reply = next(m for m in emitted if m.msg_type == "intent.service.intent.reply")
        self.assertIsNone(reply.data["intent"])

    def test_match_emits_intent_data(self):
        """A pipeline match emits intent.service.intent.reply with intent data."""
        svc = _make_service()
        emitted = []
        svc.bus.emit = lambda m: emitted.append(m)
        sess = Session("s")

        match = _make_match()
        mock_matcher = MagicMock(return_value=match)
        mock_matcher.__name__ = "test_matcher"
        svc.pipeline_plugins["ovos-test-plugin"] = MagicMock()

        get_msg = Message(
            "intent.service.intent.get",
            data={"utterance": "hello"},
            context={})
        with patch.object(svc, "get_pipeline",
                          return_value=[("test_pipeline", mock_matcher)]), \
             patch("ovos_core.intent_services.service.get_message_lang",
                   return_value="en-US"), \
             patch("ovos_core.intent_services.service.SessionManager.get",
                   return_value=sess):
            svc.handle_get_intent(get_msg)
        reply = next(m for m in emitted if m.msg_type == "intent.service.intent.reply")
        self.assertIsNotNone(reply.data["intent"])


# ---------------------------------------------------------------------------
# shutdown
# ---------------------------------------------------------------------------

class TestShutdown(unittest.TestCase):
    """Tests for IntentService.shutdown."""

    def test_shutdown_removes_bus_listeners(self):
        """shutdown() removes all registered bus listeners."""
        svc = _make_service()
        svc.bus.remove = MagicMock()
        svc.shutdown()
        removed = {c[0][0] for c in svc.bus.remove.call_args_list}
        self.assertIn(SpecMessage.UTTERANCE, removed)
        self.assertIn("add_context", removed)
        self.assertIn("remove_context", removed)
        self.assertIn("clear_context", removed)

    def test_shutdown_calls_status_set_stopping(self):
        """shutdown() calls status.set_stopping()."""
        svc = _make_service()
        svc.bus.remove = MagicMock()
        svc.shutdown()
        svc.status.set_stopping.assert_called_once()

    def test_shutdown_calls_transformer_shutdown(self):
        """shutdown() shuts down utterance_plugins and metadata_plugins."""
        svc = _make_service()
        svc.bus.remove = MagicMock()
        svc.shutdown()
        svc.utterance_plugins.shutdown.assert_called_once()
        svc.metadata_plugins.shutdown.assert_called_once()

    def test_shutdown_calls_pipeline_stop_and_shutdown(self):
        """shutdown() calls stop() and shutdown() on pipeline plugins that have them."""
        svc = _make_service()
        svc.bus.remove = MagicMock()
        pipeline = MagicMock()
        svc.pipeline_plugins["test_plugin"] = pipeline
        svc.shutdown()
        pipeline.stop.assert_called_once()
        pipeline.shutdown.assert_called_once()


# ---------------------------------------------------------------------------
# OVOS-PIPELINE-1 §6.2 required_slots backstop
# ---------------------------------------------------------------------------

class TestRequiredSlotsBackstop(unittest.TestCase):
    # §6.2 sources required_slots from the INTENT-4 §10 manifest.

    def _register(self, svc, required_slots):
        svc.intent_manifest._on_register(Message(
            "ovos.intent.register.template",
            {"skill_id": "test.skill", "intent_name": "intent",
             "lang": "en-US", "samples": ["do it"],
             "required_slots": required_slots},
            {"session": {"session_id": "default"}, "skill_id": "test.skill"}))

    def test_intent_not_in_manifest_is_noop(self):
        svc = _make_service()
        m = _make_match(match_type="test.skill:intent")
        m.match_data = {"skill_id": "test.skill"}
        self.assertEqual(svc._missing_required_slots(m, "default", "en-US"), [])

    def test_all_required_slots_present(self):
        svc = _make_service()
        self._register(svc, ["room"])
        m = _make_match(match_type="test.skill:intent")
        m.match_data = {"skill_id": "test.skill", "room": "kitchen"}
        self.assertEqual(svc._missing_required_slots(m, "default", "en-US"), [])

    def test_missing_required_slot_reported(self):
        svc = _make_service()
        self._register(svc, ["room", "device"])
        m = _make_match(match_type="test.skill:intent")
        m.match_data = {"skill_id": "test.skill", "room": "kitchen"}
        self.assertEqual(svc._missing_required_slots(m, "default", "en-US"), ["device"])

    def test_falsy_slot_counts_as_missing(self):
        svc = _make_service()
        self._register(svc, ["room"])
        m = _make_match(match_type="test.skill:intent")
        m.match_data = {"skill_id": "test.skill", "room": ""}
        self.assertEqual(svc._missing_required_slots(m, "default", "en-US"), ["room"])


# ---------------------------------------------------------------------------
# OVOS-PIPELINE-1 §7.1/§7.3 active-handler push + reserved-name suppression
# ---------------------------------------------------------------------------

class TestReservedNameActivation(unittest.TestCase):
    """OVOS-PIPELINE-1 §7.1: the `active_handlers` push "is **suppressed** for
    dispatches whose `intent_name` is marked non-activating in the §7.3
    reserved-name registry... Suppression **MUST** be keyed on the Match's
    `intent_name` and its registry row — never on the producing
    `pipeline_id`". §7.3 states the activation-push column per row: `converse`,
    `response`, `stop` and `common_query` suppress; `fallback` **pushes**.

    The shipped producers have not migrated to spec-shaped `intent_name`s yet,
    so every case below uses the match_type that plugin ACTUALLY emits today
    alongside the spec shape it will emit after migration. Both must reach the
    same verdict; asserting only on invented `<skill>:<reserved_name>` strings
    lets the suite stay green while real rounds are unsuppressed.
    """

    def _dispatch(self, match_type, pipeline_id, skill_id="test.skill"):
        svc = _make_service()
        sess = Session("s1")
        msg = Message("recognizer_loop:utterance", {"utterances": ["hi"]},
                      {"session": sess.serialize()})
        match = _make_match(match_type=match_type,
                            skill_id=skill_id, session=sess)
        svc._dispatch_match(match, msg, "en-US", pipeline_id=pipeline_id)
        return [h.get("skill_id") if isinstance(h, dict) else getattr(h, "skill_id", h)
                for h in sess.active_handlers]

    def test_ordinary_intent_pushes(self):
        self.assertIn("test.skill",
                      self._dispatch("test.skill:play_music",
                                     "ovos-adapt-pipeline-plugin-high"))

    def test_converse_shapes_suppress(self):
        """`converse_service` emits `converse:skill` (CONVERSE-1 §4) and
        `<skill_id>.converse.get_response` (§5) today."""
        for match_type in ("converse:skill",
                           "test.skill.converse.get_response",
                           "test.skill:converse",
                           "test.skill:response"):
            with self.subTest(match_type=match_type):
                self.assertNotIn("test.skill",
                                 self._dispatch(match_type,
                                                "ovos-converse-pipeline-plugin"))

    def test_common_query_shapes_suppress(self):
        """`ovos-common-query-pipeline-plugin` emits
        `question:action.<skill_id>` today."""
        for match_type in ("question:action.test.skill",
                           "question:action",
                           "ovos-common-query-pipeline-plugin:common_query"):
            with self.subTest(match_type=match_type):
                self.assertNotIn(
                    "test.skill",
                    self._dispatch(match_type,
                                   "ovos-common-query-pipeline-plugin"))

    def test_stop_suppresses(self):
        """The stop plugin already emits the spec shape."""
        self.assertNotIn("test.skill",
                         self._dispatch("test.skill:stop",
                                        "ovos-stop-pipeline-plugin-high"))

    def test_fallback_shapes_push(self):
        """§7.3: "`fallback` is different and therefore **not** suppressed. A
        fallback handler was not active before the dispatch — the dispatch
        *is* its activation." Suppressing it "would leave the handler
        unreachable by OVOS-STOP-1". `fallback_service` emits
        `ovos.skills.fallback.<skill_id>.request` today."""
        for match_type in ("ovos.skills.fallback.test.skill.request",
                           "test.skill:fallback"):
            with self.subTest(match_type=match_type):
                self.assertIn("test.skill",
                              self._dispatch(match_type,
                                             "ovos-fallback-pipeline-plugin-high"))

    def test_global_stop_pushes(self):
        """STOP-1 §5.2: "`global_stop` is not a reserved intent_name, so
        PIPELINE-1 §7.1 stamping suppression does not apply: the orchestrator
        pushes the stop plugin's `pipeline_id` onto `active_handlers`... The
        committed post-dispatch state is therefore not an empty list"."""
        self.assertIn("test.skill",
                      self._dispatch("test.skill:global_stop",
                                     "ovos-stop-pipeline-plugin-high"))

    def test_spec_reserved_name_suppresses_whatever_produced_it(self):
        """§7.1 forbids keying suppression on the producer, so a spec-shaped
        reserved name suppresses even from an ordinary matcher."""
        self.assertNotIn("test.skill",
                         self._dispatch("test.skill:stop",
                                        "ovos-adapt-pipeline-plugin-high"))

    def test_ordinary_name_from_a_reserved_role_still_pushes(self):
        """The transitional pipeline_id gate covers only the roles whose
        producers are unmigrated, and the fallback plugin is not one of
        them."""
        self.assertIn("test.skill",
                      self._dispatch("test.skill:play_music",
                                     "ovos-adapt-pipeline-plugin-high"))


class TestFallbackMatchCarriesSkillId(unittest.TestCase):
    """OVOS-PIPELINE-1 §7.1 keys the activation push on `Match.skill_id`, and
    §7.3 requires a `fallback` dispatch to push. A FallbackService Match built
    without `skill_id` never pushes on either branch, leaving the handler
    invisible to OVOS-STOP-1's cascade and ineligible for a converse
    follow-up — exactly what §7.3 says suppressing it would cause."""

    def test_match_sets_skill_id(self):
        from ovos_core.intent_services.fallback_service import (
            FallbackRange, FallbackService)

        bus = FakeBus()
        svc = FallbackService(bus)
        svc.registered_fallbacks = {"fallback.skill": 50}
        sess = Session("s")
        msg = Message("recognizer_loop:utterance", {"utterances": ["hi"]},
                      {"session": sess.serialize()})
        with patch.object(FallbackService, "_collect_fallback_skills",
                          return_value=["fallback.skill"]), \
             patch.object(FallbackService, "_fallback_allowed",
                          return_value=True):
            match = svc._fallback_range(["hi"], "en-US", msg,
                                        FallbackRange(0, 100))

        self.assertIsNotNone(match)
        self.assertEqual(match.skill_id, "fallback.skill")


# ---------------------------------------------------------------------------
# handle_reload_pipelines - blacklisted_pipelines
# ---------------------------------------------------------------------------

class TestBlacklistedPipelines(unittest.TestCase):
    """
    Pipeline plugins listed in `intents.blacklisted_pipelines` must never be
    imported/instantiated, even though ovos-core otherwise loads every
    installed pipeline plugin (a remote client/session may select any of
    them at runtime).
    """

    def _make_service_with_installed(self, installed, config=None):
        svc = _make_service(config=config)
        return svc

    @patch("ovos_core.intent_services.service.OVOSPipelineFactory")
    def test_blacklisted_plugin_never_loaded(self, mock_factory):
        mock_factory.get_installed_pipeline_ids.return_value = [
            "ovos-adapt-pipeline-plugin",
            "ovos-m2v-pipeline",
        ]
        mock_factory.load_plugin.side_effect = lambda p, bus=None: MagicMock(name=p)

        svc = _make_service(config={"blacklisted_pipelines": ["ovos-m2v-pipeline"]})
        svc.handle_reload_pipelines(Message("intent.service.pipelines.reload"))

        self.assertIn("ovos-adapt-pipeline-plugin", svc.pipeline_plugins)
        self.assertNotIn("ovos-m2v-pipeline", svc.pipeline_plugins)
        loaded_ids = [c.args[0] for c in mock_factory.load_plugin.call_args_list]
        self.assertNotIn("ovos-m2v-pipeline", loaded_ids)

    @patch("ovos_core.intent_services.service.OVOSPipelineFactory")
    def test_non_blacklisted_plugins_load_as_before(self, mock_factory):
        mock_factory.get_installed_pipeline_ids.return_value = [
            "ovos-adapt-pipeline-plugin",
            "ovos-padatious-pipeline-plugin",
        ]
        mock_factory.load_plugin.side_effect = lambda p, bus=None: MagicMock(name=p)

        svc = _make_service(config={"blacklisted_pipelines": []})
        svc.handle_reload_pipelines(Message("intent.service.pipelines.reload"))

        self.assertIn("ovos-adapt-pipeline-plugin", svc.pipeline_plugins)
        self.assertIn("ovos-padatious-pipeline-plugin", svc.pipeline_plugins)
        self.assertEqual(mock_factory.load_plugin.call_count, 2)

    @patch("ovos_core.intent_services.service.LOG")
    @patch("ovos_core.intent_services.service.OVOSPipelineFactory")
    def test_blacklisted_plugin_still_in_active_pipeline_warns(self, mock_factory, mock_log):
        # config contradiction: plugin blacklisted but also selected as active matcher
        mock_factory.get_installed_pipeline_ids.return_value = ["ovos-m2v-pipeline"]
        mock_factory.load_plugin.side_effect = lambda p, bus=None: MagicMock(name=p)

        svc = _make_service(config={
            "blacklisted_pipelines": ["ovos-m2v-pipeline"],
            "pipeline": ["ovos-m2v-pipeline-high"],
        })
        svc.handle_reload_pipelines(Message("intent.service.pipelines.reload"))

        self.assertNotIn("ovos-m2v-pipeline", svc.pipeline_plugins)
        self.assertTrue(mock_log.warning.called)
        warned = " ".join(str(c) for c in mock_log.warning.call_args_list)
        self.assertIn("ovos-m2v-pipeline", warned)

    @patch("ovos_core.intent_services.service.LOG")
    @patch("ovos_core.intent_services.service.OVOSPipelineFactory")
    def test_blacklisted_plugin_still_in_active_pipeline_warns_legacy_matcher_id(
            self, mock_factory, mock_log):
        # `intents.pipeline` may list legacy matcher ids (eg "adapt_high")
        # instead of the installed plugin id; the warning must still fire
        # when the blacklisted plugin backs that legacy matcher id
        # (CodeRabbit review, ovos-core#832).
        mock_factory.get_installed_pipeline_ids.return_value = [
            "ovos-adapt-pipeline-plugin",
        ]
        mock_factory.load_plugin.side_effect = lambda p, bus=None: MagicMock(name=p)

        svc = _make_service(config={
            "blacklisted_pipelines": ["ovos-adapt-pipeline-plugin"],
            "pipeline": ["adapt_high"],
        })
        svc.handle_reload_pipelines(Message("intent.service.pipelines.reload"))

        self.assertNotIn("ovos-adapt-pipeline-plugin", svc.pipeline_plugins)
        self.assertTrue(mock_log.warning.called)
        warned = " ".join(str(c) for c in mock_log.warning.call_args_list)
        self.assertIn("ovos-adapt-pipeline-plugin", warned)

    @patch("ovos_core.intent_services.service.LOG")
    @patch("ovos_core.intent_services.service.OVOSPipelineFactory")
    def test_blacklisted_plugin_logs_skip_info(self, mock_factory, mock_log):
        mock_factory.get_installed_pipeline_ids.return_value = ["ovos-m2v-pipeline"]

        svc = _make_service(config={"blacklisted_pipelines": ["ovos-m2v-pipeline"]})
        svc.handle_reload_pipelines(Message("intent.service.pipelines.reload"))

        self.assertFalse(mock_factory.load_plugin.called)
        info_calls = " ".join(str(c) for c in mock_log.info.call_args_list)
        self.assertIn("ovos-m2v-pipeline", info_calls)


class TestUploadMatchData(unittest.TestCase):
    """The intent-metrics payload carries the session pipeline and core version."""

    def _post_payload(self, pipeline):
        captured = {}

        def _fake_post(url, data=None, headers=None, timeout=None):
            captured.update(data)
            return MagicMock(status_code=200)

        cfg = {"open_data": {"intent_urls": ["http://localhost:8000/intents"]}}
        with patch("ovos_core.intent_services.service.Configuration",
                   return_value=cfg), \
                patch("ovos_core.intent_services.service.requests.post",
                      side_effect=_fake_post):
            IntentService._upload_match_data(
                "turn on the lights", "test:intent", "en-US",
                {"skill_id": "test.skill"}, pipeline)
        return captured

    def test_pipeline_joined_into_payload(self):
        captured = self._post_payload(["adapt_high", "padatious_high"])
        self.assertEqual(captured["pipeline"], "adapt_high|padatious_high")

    def test_core_version_in_payload(self):
        from ovos_core.version import OVOS_VERSION_STR
        captured = self._post_payload(["adapt_high"])
        self.assertEqual(captured["core_version"], OVOS_VERSION_STR)


    def test_top_level_open_data_gates_upload_on_match(self):
        """The gate reads the top-level ``open_data`` block, the one the
        uploader and the shipped mycroft.conf use."""
        url = "http://localhost:1/intents"
        cfg = {"open_data": {"intent_urls": [url]}}
        svc = _make_service()  # svc.config has no open_data
        svc.intent_dispatcher = MagicMock()
        sess = Session("s")
        match = _make_match(utterance="hello")
        msg = Message("recognizer_loop:utterance",
                      data={"utterances": ["hello"]},
                      context={"session": sess.serialize()})
        sess.pipeline = ["plugin"]
        with patch.object(svc, "get_pipeline",
                          return_value=[("plugin", lambda u, l, m: match)]), \
                patch("ovos_core.intent_services.service.Configuration",
                      return_value=cfg), \
                patch("ovos_core.intent_services.service.create_daemon",
                      side_effect=lambda fn, args: fn(*args)), \
                patch("ovos_core.intent_services.service.SessionManager.get",
                      return_value=sess), \
                patch("ovos_core.intent_services.service.SessionManager.sync"), \
                patch("ovos_core.intent_services.service.get_message_lang",
                      return_value="en-US"), \
                patch("ovos_core.intent_services.service.get_valid_languages",
                      return_value=["en-US"]), \
                patch("ovos_core.intent_services.service.requests.post",
                      return_value=MagicMock(status_code=200)) as post:
            svc.handle_utterance(msg)
        post.assert_called_once()
        self.assertEqual(post.call_args.args[0], url)


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------------------
# OVOS-PIPELINE-1 §9.1.1 — the lifecycle identifier
# ---------------------------------------------------------------------------

class TestUtteranceIdStamp(unittest.TestCase):
    """The orchestrator names each utterance lifecycle exactly once."""

    def test_entry_message_gets_an_identifier(self):
        """A Message arriving without one is stamped with a non-empty value."""
        msg = Message("test", {"utterances": ["hello"]})
        uid = IntentService._stamp_utterance_id(msg)
        self.assertTrue(uid)
        self.assertIsInstance(uid, str)
        self.assertEqual(msg.context["utterance_id"], uid)

    def test_two_lifecycles_get_different_identifiers(self):
        """The value is unique per lifecycle."""
        a = IntentService._stamp_utterance_id(Message("test"))
        b = IntentService._stamp_utterance_id(Message("test"))
        self.assertNotEqual(a, b)

    def test_entry_stamp_replaces_any_supplied_identifier(self):
        """OVOS-PIPELINE-1 §9.1.1: the orchestrator's entry stamp replaces
        any value already present on the entry Message; the no-overwrite
        rule binds components after entry, not the entry stamp itself."""
        msg = Message("test", {}, {"utterance_id": "supplied-by-caller"})
        uid = IntentService._stamp_utterance_id(msg)
        self.assertNotEqual(uid, "supplied-by-caller")
        self.assertEqual(msg.context["utterance_id"], uid)

    def test_stale_pong_carrying_the_replaced_id_is_discarded(self):
        """A poll pong correlated on the pre-entry id no longer matches the
        round's (freshly stamped) utterance_id, so it is dropped rather
        than accepted into the round it does not belong to."""
        msg = Message("test", {}, {"utterance_id": "pre-entry-id"})
        uid = IntentService._stamp_utterance_id(msg)
        pong = Message("some.ping.pong", {}, {"utterance_id": "pre-entry-id"})
        self.assertNotEqual(pong.context["utterance_id"], uid)

    def test_derived_messages_carry_the_identifier(self):
        """`reply` and `forward` deep-copy context, so propagation is free."""
        msg = Message("test", {"utterances": ["hello"]})
        uid = IntentService._stamp_utterance_id(msg)
        self.assertEqual(msg.reply("x").context["utterance_id"], uid)
        self.assertEqual(msg.forward("y").context["utterance_id"], uid)
        self.assertEqual(
            msg.forward("y").reply("z").context["utterance_id"], uid)

    def test_transformer_chain_cannot_detach_the_lifecycle(self):
        """The transformer chain REPLACES message.context wholesale.

        A transformer plugin that returns a fresh dict would otherwise strip
        the identifier and orphan every Message derived after it.
        """
        svc = _make_service()
        svc.send_complete_intent_failure = MagicMock()
        sess = Session("s")
        sess.pipeline = []
        msg = Message("recognizer_loop:utterance",
                      data={"utterances": ["hello"]}, context={})

        def nuke_context(m):
            m.context = {"lang": "en-US"}  # fresh dict, identifier gone
            return m

        with patch.object(svc, "_handle_transformers", side_effect=nuke_context), \
             patch("ovos_core.intent_services.service.SessionManager.get",
                   return_value=sess), \
             patch("ovos_core.intent_services.service.SessionManager.reset_default_session",
                   return_value=sess), \
             patch("ovos_core.intent_services.service.SessionManager.update"), \
             patch("ovos_core.intent_services.service.SessionManager.sync"), \
             patch("ovos_core.intent_services.service.get_message_lang",
                   return_value="en-US"), \
             patch("ovos_core.intent_services.service.get_valid_languages",
                   return_value=["en-US"]):
            svc.handle_utterance(msg)

        self.assertTrue(msg.context.get("utterance_id"))
