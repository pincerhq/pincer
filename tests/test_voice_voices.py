"""Tests for ElevenLabs voice management: list/validate/sample (Sprint 4, T4.4)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from pincer.voice import voices
from pincer.voice.language import ELEVENLABS_DEFAULT_VOICE_ID
from pincer.voice.voices import (
    VoiceLookupError,
    configured_voice_ids,
    get_voice,
    list_voices,
    ulaw_to_wav,
    validate_voices_in_use,
)


@pytest.fixture(autouse=True)
def _clean_cache():
    voices._reset_validation_cache_for_tests()
    yield
    voices._reset_validation_cache_for_tests()


def _fake_client(responses):
    """httpx.Client stand-in: pops one canned response per request."""
    client = MagicMock()
    client.__enter__ = MagicMock(return_value=client)
    client.__exit__ = MagicMock(return_value=False)
    calls = list(responses)

    def _next(*args, **kwargs):
        return calls.pop(0)

    client.get.side_effect = _next
    client.post.side_effect = _next
    return client


def _response(status_code=200, json_body=None, content=b""):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_body or {}
    resp.content = content
    if status_code >= 400:
        import httpx

        resp.raise_for_status.side_effect = httpx.HTTPStatusError("boom", request=MagicMock(), response=resp)
    else:
        resp.raise_for_status.return_value = None
    return resp


VOICE_JSON = {
    "voice_id": "abc123",
    "name": "My Clone",
    "category": "cloned",
    "verified_languages": [{"language": "de", "model_id": "eleven_flash_v2_5"}, {"language": "en"}],
}


class TestListVoices:
    def test_parses_voices(self):
        client = _fake_client([_response(json_body={"voices": [VOICE_JSON], "has_more": False})])
        with patch("httpx.Client", return_value=client):
            result = list_voices("key")
        assert len(result) == 1
        assert result[0].voice_id == "abc123"
        assert result[0].category == "cloned"
        assert result[0].languages == ["de", "en"]

    def test_pagination(self):
        client = _fake_client(
            [
                _response(json_body={"voices": [VOICE_JSON], "has_more": True, "next_page_token": "t2"}),
                _response(json_body={"voices": [dict(VOICE_JSON, voice_id="def456")], "has_more": False}),
            ]
        )
        with patch("httpx.Client", return_value=client):
            result = list_voices("key")
        assert [v.voice_id for v in result] == ["abc123", "def456"]

    def test_api_error_raises_lookup_error(self):
        client = _fake_client([_response(status_code=401)])
        with patch("httpx.Client", return_value=client), pytest.raises(VoiceLookupError):
            list_voices("bad-key")


class TestGetVoice:
    def test_found(self):
        client = _fake_client([_response(json_body=VOICE_JSON)])
        with patch("httpx.Client", return_value=client):
            info = get_voice("key", "abc123")
        assert info is not None and info.name == "My Clone"

    def test_unknown_id_returns_none(self):
        client = _fake_client([_response(status_code=404)])
        with patch("httpx.Client", return_value=client):
            assert get_voice("key", "nope") is None

    def test_network_failure_raises(self):
        import httpx

        client = MagicMock()
        client.__enter__ = MagicMock(return_value=client)
        client.__exit__ = MagicMock(return_value=False)
        client.get.side_effect = httpx.ConnectError("down")
        with patch("httpx.Client", return_value=client), pytest.raises(VoiceLookupError):
            get_voice("key", "abc123")


def _settings(**kwargs):
    api_key = kwargs.pop("api_key", "el-key")
    ns = SimpleNamespace(
        elevenlabs_voice_id=kwargs.pop("elevenlabs_voice_id", ""),
        elevenlabs_voice_id_en=kwargs.pop("elevenlabs_voice_id_en", ""),
        elevenlabs_voice_id_de=kwargs.pop("elevenlabs_voice_id_de", ""),
    )
    ns.elevenlabs_api_key = MagicMock()
    ns.elevenlabs_api_key.get_secret_value.return_value = api_key
    return ns


class TestValidation:
    def test_configured_ids_deduped(self):
        s = _settings(elevenlabs_voice_id="a", elevenlabs_voice_id_en="a", elevenlabs_voice_id_de="b")
        assert configured_voice_ids(s) == {"a", "b"}

    def test_bad_id_marked_invalid(self):
        s = _settings(elevenlabs_voice_id="dead")
        with (
            patch("pincer.voice.voices.get_voice", return_value=None),
            patch("pincer.voice.voices.probe_voice", return_value=False),
        ):
            problems = validate_voices_in_use(s)
        assert "dead" in problems
        assert voices.is_voice_invalid("dead", s)

    def test_library_voice_passes_via_synthesis_probe(self):
        # Public-library/default voices 404 on /v1/voices/{id} but synthesize fine
        s = _settings(elevenlabs_voice_id="lib-voice")
        with (
            patch("pincer.voice.voices.get_voice", return_value=None),
            patch("pincer.voice.voices.probe_voice", return_value=True) as probe,
        ):
            assert validate_voices_in_use(s) == {}
        probe.assert_called_once()
        assert not voices.is_voice_invalid("lib-voice", s)

    def test_probe_network_failure_does_not_condemn(self):
        s = _settings(elevenlabs_voice_id="maybe-lib")
        with (
            patch("pincer.voice.voices.get_voice", return_value=None),
            patch("pincer.voice.voices.probe_voice", side_effect=VoiceLookupError("down")),
        ):
            assert validate_voices_in_use(s) == {}
        assert not voices.is_voice_invalid("maybe-lib", s)

    def test_good_id_cached_and_not_rechecked(self):
        s = _settings(elevenlabs_voice_id="live")
        with patch("pincer.voice.voices.get_voice", return_value=voices.VoiceInfo("live", "V", "premade")) as gv:
            assert validate_voices_in_use(s) == {}
            assert validate_voices_in_use(s) == {}  # second call hits the cache
        assert gv.call_count == 1
        assert not voices.is_voice_invalid("live", s)

    def test_network_failure_does_not_condemn_voice(self):
        s = _settings(elevenlabs_voice_id="maybe")
        with patch("pincer.voice.voices.get_voice", side_effect=VoiceLookupError("down")):
            problems = validate_voices_in_use(s)
        assert problems == {}
        assert not voices.is_voice_invalid("maybe", s)

    def test_no_key_or_no_ids_is_noop(self):
        assert validate_voices_in_use(_settings(api_key="")) == {}
        assert validate_voices_in_use(_settings()) == {}


class TestDefaultVoice:
    """Issue #529: the checks cover the built-in default, not only configured IDs."""

    @staticmethod
    def _settings_for_engine(engine, **kwargs):
        s = _settings(**kwargs)
        s.voice_engine = engine
        s.voice_supported_languages = "en,de,uk"
        s.voice_default_language = "en"
        return s

    def test_default_validated_on_media_streams(self):
        s = self._settings_for_engine("media_streams")
        with (
            patch("pincer.voice.voices.get_voice", return_value=None),
            patch("pincer.voice.voices.probe_voice", return_value=False),
        ):
            assert set(validate_voices_in_use(s)) == {ELEVENLABS_DEFAULT_VOICE_ID}

    def test_default_not_in_use_with_a_configured_voice(self):
        s = self._settings_for_engine("media_streams", elevenlabs_voice_id_en="en-v")
        assert voices.voice_ids_in_use(s) == {"en-v"}
        assert "for de, uk calls" in voices.substitute_voice_warning(s)

    def test_default_not_in_use_on_conversation_relay(self):
        assert voices.voice_ids_in_use(self._settings_for_engine("conversation_relay")) == set()
        partial = self._settings_for_engine("conversation_relay", elevenlabs_voice_id_en="en-v")
        assert voices.substitute_voice_warning(partial) == ""

    def test_no_substitutes_when_nothing_is_configured(self):
        assert voices.substitute_voice_warning(self._settings_for_engine("media_streams")) == ""

    async def test_startup_warns_about_an_unusable_default_but_goes_on(self, capsys):
        from pincer.cli.run import _check_elevenlabs_voices

        with (
            patch("pincer.voice.voices.get_voice", return_value=None),
            patch("pincer.voice.voices.probe_voice", return_value=False),
        ):
            await _check_elevenlabs_voices(self._settings_for_engine("media_streams"))
        output = " ".join(capsys.readouterr().out.split())
        assert "set PINCER_ELEVENLABS_VOICE_ID" in output
        assert "API key, plan and quota" in output

    @pytest.mark.parametrize("status", [401, 429, 503])
    def test_refused_probe_logs_the_http_status(self, status, caplog):
        """A bad key or no quota is not a bad voice ID: the log must tell them apart."""
        resp = _response(status)
        resp.text = "the reason"
        with patch("httpx.Client", return_value=_fake_client([resp])):
            assert voices.probe_voice("el-key", "v1") is False
        assert f"HTTP {status} the reason" in caplog.text

    @pytest.mark.parametrize(
        ("engine", "checked"), [("conversation_relay", True), ("unknown", True), (" Media_Streams ", False)]
    )
    async def test_pairing_is_checked_whenever_calls_run_on_conversation_relay(self, engine, checked):
        """An unrecognized engine value runs ConversationRelay, see `get_voice_engine`."""
        from pincer.cli.run import _check_elevenlabs_voices
        from pincer.security.doctor import SecurityDoctor

        s = self._settings_for_engine(engine, elevenlabs_voice_id="v1")
        s.voice_enabled = True
        with (
            patch("pincer.voice.voices.get_voice", return_value=voices.VoiceInfo("v1", "V", "cloned")),
            patch("pincer.voice.voices.voice_language_mismatches", return_value={}) as pairing,
        ):
            await _check_elevenlabs_voices(s)
            assert pairing.called is checked
            result = SecurityDoctor()._check_voice_language_pairing(s)
        assert result.status.value == ("pass" if checked else "skipped")

    async def test_startup_is_quiet_with_a_usable_default(self, capsys):
        from pincer.cli.run import _check_elevenlabs_voices

        janet = voices.VoiceInfo(ELEVENLABS_DEFAULT_VOICE_ID, "Janet", "professional")
        with patch("pincer.voice.voices.get_voice", return_value=janet) as lookup:
            await _check_elevenlabs_voices(self._settings_for_engine("media_streams"))
        lookup.assert_called_once_with("el-key", ELEVENLABS_DEFAULT_VOICE_ID)
        assert capsys.readouterr().out == ""

    async def test_startup_still_exits_on_a_bad_configured_voice(self):
        import typer

        from pincer.cli.run import _check_elevenlabs_voices

        with (
            patch("pincer.voice.voices.get_voice", return_value=None),
            patch("pincer.voice.voices.probe_voice", return_value=False),
            pytest.raises(typer.Exit),
        ):
            await _check_elevenlabs_voices(self._settings_for_engine("media_streams", elevenlabs_voice_id="dead"))

    async def test_startup_warns_about_languages_without_a_voice(self, capsys):
        from pincer.cli.run import _check_elevenlabs_voices

        with patch("pincer.voice.voices.get_voice", return_value=voices.VoiceInfo("en-v", "V", "cloned")):
            await _check_elevenlabs_voices(self._settings_for_engine("media_streams", elevenlabs_voice_id_en="en-v"))
        assert "No voice configured for de, uk calls" in " ".join(capsys.readouterr().out.split())

    @pytest.mark.parametrize(
        ("usable", "configured", "status", "text"),
        [
            (True, "", "pass", "default ElevenLabs voice is usable"),
            (False, "", "warning", "default voice"),
            (True, "en-v", "warning", "de, uk"),
        ],
    )
    def test_doctor(self, usable, configured, status, text):
        from pincer.security.doctor import SecurityDoctor

        s = self._settings_for_engine("media_streams", elevenlabs_voice_id_en=configured)
        s.voice_enabled = True
        with patch("pincer.voice.voices.voice_usable", return_value=usable):
            result = SecurityDoctor()._check_voice_elevenlabs_voices(s)
        assert result.status.value == status
        assert text in result.message

    def test_doctor_reports_the_model_and_the_voice_problem_together(self):
        """An English-only model must not hide an unusable default voice."""
        from pincer.security.doctor import SecurityDoctor

        s = self._settings_for_engine("media_streams")
        s.voice_enabled = True
        s.elevenlabs_model = "eleven_flash_v2"
        with patch("pincer.voice.voices.voice_usable", return_value=False):
            result = SecurityDoctor()._check_voice_elevenlabs_voices(s)
        assert result.status.value == "warning"
        assert "English-only" in result.message
        assert ELEVENLABS_DEFAULT_VOICE_ID in result.message
        assert "PINCER_ELEVENLABS_MODEL" in result.fix_hint
        assert "PINCER_ELEVENLABS_VOICE_ID" in result.fix_hint

    def test_doctor_lookup_failure_warns(self):
        from pincer.security.doctor import SecurityDoctor

        s = self._settings_for_engine("media_streams")
        s.voice_enabled = True
        with patch("pincer.voice.voices.voice_usable", side_effect=VoiceLookupError("down")):
            result = SecurityDoctor()._check_voice_elevenlabs_voices(s)
        assert result.status.value == "warning"
        assert "Could not verify" in result.message

    @staticmethod
    def _run_voice_test(settings, monkeypatch, tmp_path, *args, **synth):
        from typer.testing import CliRunner

        from pincer.cli.voice import voice_app

        monkeypatch.setenv("HOME", str(tmp_path))
        with (
            patch("pincer.config.get_settings_relaxed", return_value=settings),
            patch("pincer.voice.voices.synthesize_sample", **(synth or {"return_value": b"x"})) as sample,
        ):
            result = CliRunner().invoke(voice_app, ["test", *args])
        return result, " ".join(result.output.split()), sample

    @pytest.mark.parametrize(
        ("engine", "provider", "real_voice"),
        [
            ("media_streams", "", ""),
            ("conversation_relay", "", "default Google voice"),
            ("conversation_relay", "elevenlabs", "default ElevenLabs voice"),
        ],
    )
    def test_voice_test_command_names_the_fallback(self, engine, provider, real_voice, monkeypatch, tmp_path):
        s = self._settings_for_engine(engine)
        s.cr_tts_provider = provider
        result, output, sample = self._run_voice_test(s, monkeypatch, tmp_path)
        assert result.exit_code == 0, output
        assert sample.call_args.args[1] == ELEVENLABS_DEFAULT_VOICE_ID
        assert "No voice configured for en calls" in output
        assert real_voice in output
        assert ("On conversation_relay" in output) is bool(real_voice)

    def test_voice_test_command_for_a_language_without_a_voice(self, monkeypatch, tmp_path):
        s = self._settings_for_engine("media_streams", elevenlabs_voice_id_en="en-v")
        result, output, sample = self._run_voice_test(s, monkeypatch, tmp_path, "--language", "de")
        assert result.exit_code == 0, output
        assert sample.call_args.args[1] == "en-v"
        assert "No voice configured for de calls, using en-v" in output

    def test_voice_test_command_with_an_unusable_default(self, monkeypatch, tmp_path):
        s = self._settings_for_engine("media_streams")
        result, output, _ = self._run_voice_test(s, monkeypatch, tmp_path, side_effect=VoiceLookupError("refused"))
        assert result.exit_code == 1
        assert "No voice configured for en calls" in output
        assert "Synthesis failed: refused" in output


class TestUlawWav:
    def test_header_and_size(self):
        data = b"\x7f" * 160  # 20ms of 8kHz mu-law
        wav = ulaw_to_wav(data)
        assert wav[:4] == b"RIFF"
        assert wav[8:12] == b"WAVE"
        assert b"fmt " in wav and b"fact" in wav and b"data" in wav
        assert wav.endswith(data)
        import struct

        riff_size = struct.unpack("<I", wav[4:8])[0]
        assert riff_size == len(wav) - 8
        fmt_tag = struct.unpack("<H", wav[20:22])[0]
        assert fmt_tag == 7  # WAVE_FORMAT_MULAW


class TestVoiceLanguagePairing:
    """ConversationRelay picks its voice by the CALL language and silently
    substitutes Twilio's own default when the pairing is wrong — no alert, no
    error, just a stranger's voice on the phone. These cover the only check
    that can catch it."""

    @staticmethod
    def _pairing_settings(**voices_by_lang):
        ns = _settings(
            elevenlabs_voice_id=voices_by_lang.pop("fallback", ""),
            elevenlabs_voice_id_en=voices_by_lang.pop("en", ""),
            elevenlabs_voice_id_de=voices_by_lang.pop("de", ""),
        )
        ns.elevenlabs_voice_id_uk = voices_by_lang.pop("uk", "")
        ns.voice_supported_languages = "en,de,uk"
        return ns

    def test_mismatched_voice_is_reported_per_language(self):
        """One German voice used for every language: en and uk are wrong."""
        s = self._pairing_settings(fallback="de-voice")
        info = voices.VoiceInfo(voice_id="de-voice", name="Marc", category="professional", primary_language="de")
        with patch("pincer.voice.voices.get_voice", return_value=info):
            problems = voices.voice_language_mismatches(s)
        assert set(problems) == {"en", "uk"}
        assert "de voice" in problems["en"]

    def test_matching_voices_report_nothing(self):
        s = self._pairing_settings(en="en-v", de="de-v", uk="uk-v")
        by_id = {
            "en-v": voices.VoiceInfo("en-v", "Alexandra", "professional", primary_language="en"),
            "de-v": voices.VoiceInfo("de-v", "Marc", "professional", primary_language="de"),
            "uk-v": voices.VoiceInfo("uk-v", "Nastasia", "professional", primary_language="uk"),
        }
        with patch("pincer.voice.voices.get_voice", side_effect=lambda _k, vid: by_id[vid]):
            assert voices.voice_language_mismatches(s) == {}

    def test_languages_without_a_voice_are_not_looked_up(self):
        s = self._pairing_settings(en="en-v")
        info = voices.VoiceInfo("en-v", "Alexandra", "professional", primary_language="en")
        with patch("pincer.voice.voices.get_voice", return_value=info) as lookup:
            assert voices.voice_language_mismatches(s) == {}
        lookup.assert_called_once()

    def test_unknown_primary_language_is_not_condemned(self):
        """A voice whose metadata carries no language label must not be
        flagged — an unknown pairing is not a proven bad one."""
        s = self._pairing_settings(fallback="mystery")
        info = voices.VoiceInfo("mystery", "?", "cloned", primary_language="")
        with patch("pincer.voice.voices.get_voice", return_value=info):
            assert voices.voice_language_mismatches(s) == {}

    def test_network_failure_does_not_report_a_mismatch(self):
        s = self._pairing_settings(fallback="v")
        with patch("pincer.voice.voices.get_voice", side_effect=VoiceLookupError("down")):
            assert voices.voice_language_mismatches(s) == {}

    def test_primary_language_parsed_from_labels(self):
        info = voices._parse_voice(
            {"voice_id": "v", "name": "n", "category": "professional", "labels": {"language": "DE"}}
        )
        assert info.primary_language == "de"


class TestCredentialRotation:
    """Voice verdicts are facts about an ACCOUNT, not about an ID.

    The cache used to be keyed by voice_id alone, so rotating
    PINCER_ELEVENLABS_API_KEY to a different account without restarting left
    every verdict standing: a voice verified under the old account kept being
    handed to the TwiML builder until it failed mid-call.
    """

    def test_verified_voice_is_rechecked_after_key_rotation(self):
        old_account = _settings(elevenlabs_voice_id="v1", api_key="key-A")
        with patch("pincer.voice.voices.get_voice", return_value=voices.VoiceInfo("v1", "V", "premade")) as gv:
            assert validate_voices_in_use(old_account) == {}
            assert validate_voices_in_use(old_account) == {}  # cached
            assert gv.call_count == 1

            # Same voice ID, different account — the verdict must not carry over.
            new_account = _settings(elevenlabs_voice_id="v1", api_key="key-B")
            assert validate_voices_in_use(new_account) == {}
            assert gv.call_count == 2, "a rotated credential must force a re-check"

    def test_voice_good_on_the_old_account_can_be_bad_on_the_new_one(self):
        old_account = _settings(elevenlabs_voice_id="v1", api_key="key-A")
        with patch("pincer.voice.voices.get_voice", return_value=voices.VoiceInfo("v1", "V", "premade")):
            assert validate_voices_in_use(old_account) == {}

        new_account = _settings(elevenlabs_voice_id="v1", api_key="key-B")
        with (
            patch("pincer.voice.voices.get_voice", return_value=None),
            patch("pincer.voice.voices.probe_voice", return_value=False),
        ):
            assert "v1" in validate_voices_in_use(new_account)
        assert voices.is_voice_invalid("v1", new_account)

    def test_invalid_verdict_does_not_follow_the_key_to_a_new_account(self):
        """The converse: a voice condemned under one account must get a fresh
        chance under another, not stay blacklisted forever."""
        old_account = _settings(elevenlabs_voice_id="v1", api_key="key-A")
        with (
            patch("pincer.voice.voices.get_voice", return_value=None),
            patch("pincer.voice.voices.probe_voice", return_value=False),
        ):
            assert "v1" in validate_voices_in_use(old_account)
        assert voices.is_voice_invalid("v1", old_account)

        new_account = _settings(elevenlabs_voice_id="v1", api_key="key-B")
        assert not voices.is_voice_invalid("v1", new_account)

    def test_runtime_marker_is_scoped_to_the_current_account(self):
        """The live Twilio-64111 path must condemn the voice for the account
        it actually failed on — and only that one."""
        account_a = _settings(elevenlabs_voice_id="v1", api_key="key-A")
        account_b = _settings(elevenlabs_voice_id="v1", api_key="key-B")

        voices.mark_voice_invalid("v1", account_a)
        assert voices.is_voice_invalid("v1", account_a)
        assert not voices.is_voice_invalid("v1", account_b)

        # Marking under B re-keys the cache; A's verdict is gone, not shadowed.
        voices.mark_voice_invalid("v1", account_b)
        assert voices.is_voice_invalid("v1", account_b)
        assert not voices.is_voice_invalid("v1", account_a)

    def test_same_key_keeps_using_the_cache(self):
        """Re-validation must stay a no-op when nothing rotated."""
        s = _settings(elevenlabs_voice_id="v1", api_key="key-A")
        with patch("pincer.voice.voices.get_voice", return_value=voices.VoiceInfo("v1", "V", "premade")) as gv:
            for _ in range(3):
                assert validate_voices_in_use(s) == {}
        assert gv.call_count == 1

    def test_fingerprint_never_exposes_the_key(self):
        s = _settings(api_key="super-secret-key")
        fingerprint = voices._account_fingerprint(s)
        assert fingerprint and "super-secret-key" not in fingerprint
        assert fingerprint == voices._account_fingerprint(_settings(api_key="super-secret-key"))
        assert fingerprint != voices._account_fingerprint(_settings(api_key="other-key"))

    def test_missing_or_empty_key_is_a_stable_empty_fingerprint(self):
        from types import SimpleNamespace

        assert voices._account_fingerprint(_settings(api_key="")) == ""
        assert voices._account_fingerprint(SimpleNamespace()) == ""  # no attribute at all


class TestLookupCache:
    """`list_voices` / `get_voice` go through the sync cached client (issue #404)."""

    @pytest.fixture(autouse=True)
    def _upstream(self, monkeypatch):
        import httpx

        from pincer.core.cache.client import reset_client_storages

        self.calls = []

        def handler(request):
            self.calls.append((request.url.path, request.headers["xi-api-key"]))
            if request.url.path == "/v1/voices/gone":
                return httpx.Response(404)
            if request.url.path.startswith("/v1/voices/"):
                return httpx.Response(200, json=VOICE_JSON)
            return httpx.Response(200, json={"voices": [VOICE_JSON], "has_more": False})

        reset_client_storages()
        monkeypatch.setattr("httpx.HTTPTransport", lambda *a, **k: httpx.MockTransport(handler))
        yield
        reset_client_storages()

    def test_repeated_lookups_are_served_from_cache(self):
        assert [v.voice_id for v in list_voices("key-a")] == ["abc123"]
        assert [v.voice_id for v in list_voices("key-a")] == ["abc123"]
        assert get_voice("key-a", "abc123").name == "My Clone"
        assert get_voice("key-a", "abc123").name == "My Clone"
        assert self.calls == [("/v2/voices", "key-a"), ("/v1/voices/abc123", "key-a")]

    def test_another_api_key_is_asked_itself(self):
        list_voices("key-a")
        list_voices("key-b")
        assert [key for _, key in self.calls] == ["key-a", "key-b"]

    def test_a_missing_voice_is_never_cached(self):
        assert get_voice("key-a", "gone") is None
        assert get_voice("key-a", "gone") is None
        assert len(self.calls) == 2
