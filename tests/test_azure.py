"""Tests for the Azure Speech engine: the key's safety, requests, voices."""

import io
import json
import os
import tempfile
import unittest
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from unittest import mock

import app
import azure_engine
from tests.test_http import EVIL, HTTPTestBase

KEY = "0123456789abcdefABCDEF0123456789"
LISTED = [
    {"ShortName": "sv-SE-SofieNeural", "DisplayName": "Sofie", "Gender": "Female", "Locale": "sv-SE"},
    {"ShortName": "en-US-JennyNeural", "DisplayName": "Jenny", "Gender": "Female", "Locale": "en-US",
     "StyleList": ["newscast", "whispering", "shouting"]},
    {"ShortName": "en-US-Ava:DragonHDLatestNeural", "DisplayName": "Ava HD", "Gender": "Female",
     "Locale": "en-US"},
    "not a voice",
]


class AzureCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"TWITCHTTS_CONFIG_DIR": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(azure_engine.forget_voices)
        azure_engine.forget_voices()

    def answer(self, *replies):
        """Let the service give these answers (bytes or an exception)."""
        opened = mock.patch.object(
            azure_engine._opener, "open",
            side_effect=[r if isinstance(r, Exception) else io.BytesIO(r) for r in replies],
        )
        self.addCleanup(opened.stop)
        return opened.start()



def http_error(code):
    return urllib.error.HTTPError("https://example.invalid", code, "x", {}, io.BytesIO(b""))


class AccountTests(AzureCase):
    def test_saves_a_key_that_azure_accepts(self):
        opened = self.answer(json.dumps(LISTED).encode())
        self.assertEqual(azure_engine.save_account(f" {KEY}\n", "Sweden Central"), 2)
        request = opened.call_args.args[0]
        self.assertEqual(
            request.full_url,
            "https://swedencentral.tts.speech.microsoft.com/cognitiveservices/voices/list",
        )
        self.assertEqual(request.get_header("Ocp-apim-subscription-key"), KEY)
        self.assertEqual(azure_engine.status(), {"key_set": True, "region": "swedencentral"})
        if os.name == "posix":
            self.assertEqual(azure_engine.account_path().stat().st_mode & 0o777, 0o600)

    def test_a_refused_key_is_not_saved(self):
        self.answer(http_error(401))
        with self.assertRaisesRegex(azure_engine.AzureError, "refused the key") as caught:
            azure_engine.save_account(KEY, "swedencentral")
        self.assertNotIn(KEY, str(caught.exception))
        self.assertFalse(azure_engine.configured())

    def test_region_and_key_cannot_change_the_host(self):
        opened = self.answer()
        for key, region in ((KEY, "evil.example/"), (KEY, "a@evil"), (KEY, ""), ("bad\r\nX: y" * 5, "westus")):
            with self.subTest(region=region), self.assertRaises(azure_engine.AzureError):
                azure_engine.save_account(key, region)
        opened.assert_not_called()

    def test_empty_key_keeps_the_saved_one(self):
        self.answer(json.dumps(LISTED).encode(), json.dumps(LISTED).encode())
        azure_engine.save_account(KEY, "swedencentral")
        azure_engine.save_account("", "westeurope")
        self.assertEqual(azure_engine._account(), (KEY, "westeurope"))

    def test_remove(self):
        self.answer(json.dumps(LISTED).encode())
        azure_engine.save_account(KEY, "swedencentral")
        azure_engine.clear_account()
        self.assertFalse(azure_engine.configured())
        self.assertEqual(azure_engine.list_voices(), [])
        azure_engine.clear_account()  # nothing to remove is fine

    def test_redirects_are_not_followed(self):
        handler = azure_engine._NoRedirect()
        request = urllib.request.Request("https://swedencentral.tts.speech.microsoft.com/")
        self.assertIsNone(handler.redirect_request(request, None, 302, "", {}, "https://evil.example/"))


class VoiceTests(AzureCase):
    def test_list_has_styles_english_first_and_no_hd_voices(self):
        names = [v["name"] for v in azure_engine._voice_entries(LISTED)]
        self.assertEqual(names, [
            "en-US-JennyNeural", "en-US-JennyNeural#whispering", "en-US-JennyNeural#shouting",
            "sv-SE-SofieNeural",
        ])

    def test_list_is_fetched_once(self):
        opened = self.answer(json.dumps(LISTED).encode())
        azure_engine.save_account(KEY, "swedencentral")
        azure_engine.list_voices()
        azure_engine.list_voices()
        self.assertEqual(opened.call_count, 1)


class SpeechTests(AzureCase):
    def test_text_cannot_add_markup(self):
        text = '</voice><audio src="x"/> R&D <3 \x07'
        root = ET.fromstring(azure_engine.build_ssml(text, "en-US-JennyNeural#whispering"))
        self.assertEqual(len(list(root.iter())), 3)  # speak, voice, express-as
        style = root[0][0]
        self.assertEqual(style.get("style"), "whispering")
        self.assertEqual(style.text, text.replace("\x07", " "))

    def test_other_engines_voices_are_refused(self):
        for voice in ("en_US-joe-medium", "", 'en-US-JennyNeural"/>', "en-US-JennyNeural#a b"):
            with self.subTest(voice=voice), self.assertRaises(azure_engine.AzureError):
                azure_engine.build_ssml("hi", voice)

    def test_speaks_and_explains_an_empty_quota(self):
        opened = self.answer(json.dumps(LISTED).encode(), b"ID3 audio", http_error(429))
        azure_engine.save_account(KEY, "swedencentral")
        self.assertEqual(azure_engine.synthesize("hi", "en-US-JennyNeural"), b"ID3 audio")
        self.assertTrue(opened.call_args.args[0].full_url.endswith("/cognitiveservices/v1"))
        with self.assertRaisesRegex(azure_engine.AzureError, "free characters"):
            azure_engine.synthesize("hi", "en-US-JennyNeural")

    def test_without_a_key(self):
        with self.assertRaisesRegex(azure_engine.AzureError, "no Azure key"):
            azure_engine.synthesize("hi", "en-US-JennyNeural")


class ApiTests(HTTPTestBase, AzureCase):
    def post(self, body, **headers):
        status, _headers, reply = self.request(
            "POST", "/api/azure", json.dumps(body), {"Content-Type": "application/json", **headers})
        return status, reply

    def test_the_key_never_comes_back(self):
        self.answer(json.dumps(LISTED).encode())
        with mock.patch.object(app, "app_log") as log:
            status, reply = self.post({"action": "save", "key": KEY, "region": "swedencentral"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(reply), {"key_set": True, "region": "swedencentral", "voices": 2})
        config = self.request("GET", "/api/config")[2]
        self.assertEqual(json.loads(config)["azure"], {"key_set": True, "region": "swedencentral"})
        for seen in (reply, config, str(log.call_args_list).encode()):
            self.assertNotIn(KEY.encode(), seen)

    def test_a_refusal_is_explained(self):
        self.answer(http_error(401))
        reply = json.loads(self.post({"action": "save", "key": KEY, "region": "swedencentral"})[1])
        self.assertFalse(reply["key_set"])
        self.assertIn("refused", reply["error"])

    def test_web_pages_cannot_change_the_key(self):
        self.answer(json.dumps(LISTED).encode())
        azure_engine.save_account(KEY, "swedencentral")
        self.assertEqual(self.post({"action": "remove"}, Origin=EVIL)[0], 403)
        self.assertTrue(azure_engine.configured())
        self.assertFalse(json.loads(self.post({"action": "remove"})[1])["key_set"])
        self.assertEqual(self.post({"action": "other"})[0], 400)


class EngineChainTests(AzureCase):
    def test_needs_a_key_to_be_picked(self):
        self.assertIn("needs a key", app.mode_unsupported("azure"))
        with mock.patch.object(azure_engine, "configured", return_value=True):
            self.assertIsNone(app.mode_unsupported("azure"))

    def test_new_engines_are_never_a_fallback(self):
        with mock.patch.object(app, "mode_unsupported", return_value=None), \
                mock.patch.object(app, "TTS_FALLBACK", True):
            for mode in ("edge", "azure", "kitten"):
                with mock.patch.object(app, "TTS_MODE", mode):
                    chain = app.engine_chain()
                    self.assertEqual(chain[0], mode)
                    self.assertFalse({"azure", "kitten", "pocket"} & set(chain[1:]))


if __name__ == "__main__":
    unittest.main()
