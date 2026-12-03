import json
import os
import unittest
from urllib import error as urlerror
from unittest import mock

from core.gateway import (
    DeterministicTemplateProvider,
    GatewayProviderOutputError,
    GatewayProviderPermanentError,
    GatewayProviderTransientError,
)
from core.openai_provider import OpenAICompatibleJsonProvider
from core.provider_factory import build_gateway_provider
from core.story_contract import build_story_context
from tests.test_gateway_contract import make_story_request


def _envelope(document):
    return json.dumps(
        {
            "choices": [
                {"message": {"content": json.dumps(document, ensure_ascii=False)}}
            ]
        },
        ensure_ascii=False,
    ).encode("utf-8")


class _RecordingTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, url, body, headers, timeout_seconds, max_response_bytes):
        self.calls.append(
            {
                "url": url,
                "body": json.loads(body.decode("utf-8")),
                "headers": dict(headers),
                "timeout": timeout_seconds,
                "limit": max_response_bytes,
            }
        )
        return self.responses.pop(0)


class OpenAICompatibleProviderTests(unittest.TestCase):
    def provider(self, transport, **overrides):
        options = {
            "base_url": "http://localhost:1234/v1/",
            "model": "local-test-model",
            "api_key": "secret-token",
            "timeout_seconds": 30,
            "transport": transport,
        }
        options.update(overrides)
        return OpenAICompatibleJsonProvider(**options)

    def test_two_phase_requests_are_json_only_bounded_and_idempotent(self):
        metadata = {
            "title": "Salt Memory",
            "synopsis": "A quiet investigation.",
            "cast": [
                {
                    "character_id": "akari",
                    "display_name": "Akari",
                    "asset_id": "akari",
                }
            ],
        }
        scene = {
            "schema_version": 1,
            "scene_id": "task-1",
            "characters": {"akari": "Akari"},
            "dialogue": [{"type": "return"}],
        }
        transport = _RecordingTransport([_envelope(metadata), _envelope(scene)])
        provider = self.provider(transport)
        request = make_story_request()

        self.assertEqual(
            provider.generate_metadata_draft(
                "queue-1", request, ui={"theme_id": "literary"}
            ),
            metadata,
        )
        context = build_story_context(
            "queue-1",
            request,
            {"theme_id": "literary"},
            metadata_draft=metadata,
        )
        self.assertEqual(
            provider.generate_scene(
                "task-1", context, ui={"theme_id": "literary"}
            ),
            scene,
        )

        metadata_call, scene_call = transport.calls
        self.assertEqual(metadata_call["url"], "http://localhost:1234/v1/chat/completions")
        self.assertEqual(
            metadata_call["headers"]["Idempotency-Key"],
            "queue-1:metadata:story-metadata-v1",
        )
        self.assertEqual(
            scene_call["headers"]["Idempotency-Key"],
            "task-1:scene:scene-v2",
        )
        self.assertEqual(metadata_call["headers"]["Authorization"], "Bearer secret-token")
        self.assertEqual(metadata_call["body"]["response_format"], {"type": "json_object"})
        user_payload = json.loads(metadata_call["body"]["messages"][1]["content"])
        self.assertEqual(
            user_payload["untrusted_input"]["story_request"]["version"], 1
        )
        self.assertNotIn("secret-token", json.dumps(metadata_call["body"]))

    def test_scene_prompt_describes_choice_and_previous_choice(self):
        scene = {
            "schema_version": 1,
            "scene_id": "task-choice",
            "characters": {},
            "dialogue": [{"type": "return"}],
        }
        transport = _RecordingTransport([_envelope(scene)])
        provider = self.provider(transport)
        context = build_story_context("queue-1", make_story_request())
        context["previous_choice"] = {
            "scene_id": "previous-task",
            "choice_id": "investigation_route",
            "option_id": "archives",
            "option_text": "Check the archives.",
        }

        provider.generate_scene("task-choice", context)

        call = transport.calls[0]
        system_prompt = call["body"]["messages"][0]["content"].lower()
        self.assertIn("choice", system_prompt)
        self.assertIn("previous_choice", system_prompt)
        self.assertIn("lowercase snake/kebab", system_prompt)
        self.assertIn("at most 64", system_prompt)
        self.assertIn("2 to 6 options", system_prompt)
        self.assertIn("at most 500", system_prompt)
        self.assertIn("exactly id and nonblank text", system_prompt)
        user_payload = json.loads(call["body"]["messages"][1]["content"])
        self.assertEqual(
            user_payload["untrusted_input"]["story_context"]["previous_choice"],
            context["previous_choice"],
        )

    def test_rejects_duplicate_or_oversized_provider_json(self):
        duplicate_content = (
            b'{"choices":[{"message":{"content":"'
            b'{\\"title\\":\\"A\\",\\"title\\":\\"B\\"}'
            b'"}}]}'
        )
        provider = self.provider(_RecordingTransport([duplicate_content]))
        with self.assertRaises(GatewayProviderOutputError):
            provider.generate_metadata_draft("queue-1", make_story_request())

        oversized = b"x" * 2049
        provider = self.provider(
            _RecordingTransport([oversized]),
            max_response_bytes=2048,
        )
        with self.assertRaises(GatewayProviderOutputError):
            provider.generate_metadata_draft("queue-1", make_story_request())

    def test_factory_defaults_offline_and_remote_requires_config(self):
        with mock.patch.dict(os.environ, {"AI_PROVIDER": "deterministic"}, clear=False):
            self.assertIsInstance(build_gateway_provider(), DeterministicTemplateProvider)

        with mock.patch.dict(
            os.environ,
            {"AI_PROVIDER": "openai_compatible", "AI_BASE_URL": "", "AI_MODEL": ""},
            clear=False,
        ):
            with self.assertRaises(ValueError):
                build_gateway_provider()

        with mock.patch.dict(
            os.environ,
            {
                "AI_PROVIDER": "openai_compatible",
                "AI_BASE_URL": "http://localhost:1234/v1",
                "AI_MODEL": "local-model",
                "AI_TIMEOUT_SECONDS": "45",
            },
            clear=False,
        ):
            configured = build_gateway_provider()
            self.assertIsInstance(configured, OpenAICompatibleJsonProvider)
            self.assertEqual(configured.timeout_seconds, 45.0)

    def test_http_statuses_distinguish_permanent_from_retryable_failures(self):
        provider = self.provider(None)

        for status in (400, 401, 403, 404, 422):
            error = urlerror.HTTPError(
                "http://localhost:1234/v1/chat/completions",
                status,
                "rejected",
                None,
                None,
            )
            with self.subTest(status=status), mock.patch(
                "core.openai_provider._open_without_redirects",
                side_effect=error,
            ):
                with self.assertRaises(GatewayProviderPermanentError):
                    provider.generate_metadata_draft("queue-1", make_story_request())
            error.close()

        for status in (408, 425, 429, 500, 503):
            error = urlerror.HTTPError(
                "http://localhost:1234/v1/chat/completions",
                status,
                "retry later",
                None,
                None,
            )
            with self.subTest(status=status), mock.patch(
                "core.openai_provider._open_without_redirects",
                side_effect=error,
            ):
                with self.assertRaises(GatewayProviderTransientError):
                    provider.generate_metadata_draft("queue-1", make_story_request())
            error.close()

    def test_base_url_is_bounded_and_redirects_are_disabled(self):
        for value in (
            "file:///tmp/provider",
            "ftp://example.com/v1",
            "https://user:secret@example.com/v1",
            "https://example.com/v1?target=other",
            "https://example.com/v1#fragment",
            "not-a-url",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.provider(None, base_url=value)

        from core.openai_provider import _NoRedirectHandler

        handler = _NoRedirectHandler()
        self.assertIsNone(
            handler.redirect_request(
                object(), None, 302, "redirect", {}, "https://attacker.invalid"
            )
        )


if __name__ == "__main__":
    unittest.main()
