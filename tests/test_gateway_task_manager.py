import sys
import types
import unittest
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from unittest import mock

if "bson" not in sys.modules:
    bson_stub = types.ModuleType("bson")
    bson_stub.ObjectId = lambda value: value
    sys.modules["bson"] = bson_stub

from core.gateway import (
    DeterministicTemplateProvider,
    GatewayOutput,
    GatewayProviderTransientError,
)
from core.task_manager import handle_ready_to_generate, run_task_manager_iteration
from core.task_repository import TaskRepository
from core.story_contract import build_story_context
from tests.test_gateway_contract import make_story_request
from tests.test_task_repository import _FakeCollection


UTC = timezone.utc
NOW = datetime(2026, 11, 8, 12, 0, tzinfo=UTC)


class _InvalidOutputProvider:
    def generate(self, scene_id, story_context, ui=None):
        return GatewayOutput(
            scene={"schema_version": 1, "scene_id": scene_id},
            story_metadata={"schema_version": 999},
        )


class _FailIfCalledProvider:
    def generate(self, scene_id, story_context, ui=None):
        raise AssertionError("provider must not be called for a durable result")


class _ExplodingProvider:
    def generate(self, scene_id, story_context, ui=None):
        raise RuntimeError("provider offline")


class _CountingProvider:
    def __init__(self):
        self.delegate = DeterministicTemplateProvider()
        self.calls = []

    def generate(self, scene_id, story_context, ui=None):
        self.calls.append((scene_id, deepcopy(story_context), deepcopy(ui)))
        return self.delegate.generate(scene_id, story_context, ui=ui)


class _TwoPhaseProvider:
    def __init__(self, *, fail_scene_once=False):
        self.delegate = DeterministicTemplateProvider()
        self.fail_scene_once = fail_scene_once
        self.metadata_calls = []
        self.scene_calls = []

    def generate_metadata_draft(self, story_id, story_request, ui=None):
        self.metadata_calls.append((story_id, deepcopy(story_request), deepcopy(ui)))
        return {
            "title": "Provider title",
            "synopsis": "Provider synopsis",
            "cast": [
                {
                    "character_id": "lead",
                    "display_name": "Provider display name",
                    "asset_id": "akari",
                }
            ],
        }

    def generate_scene(self, scene_id, story_context, ui=None):
        self.scene_calls.append((scene_id, deepcopy(story_context), deepcopy(ui)))
        if self.fail_scene_once:
            self.fail_scene_once = False
            raise GatewayProviderTransientError("temporary scene failure")
        return self.delegate.generate_scene(scene_id, story_context, ui=ui)


class _InvalidMetadataProvider:
    def generate_metadata_draft(self, story_id, story_request, ui=None):
        return {"title": "Missing synopsis and cast"}

    def generate_scene(self, scene_id, story_context, ui=None):
        raise AssertionError("scene generation must not run after invalid metadata")


class _UiOverrideProvider(_TwoPhaseProvider):
    def generate_scene(self, scene_id, story_context, ui=None):
        scene = super().generate_scene(scene_id, story_context, ui=ui)
        scene["ui"] = {"theme_id": "romantic"}
        return scene


class _ClockAdvancingProvider(_TwoPhaseProvider):
    def __init__(self, clock):
        super().__init__()
        self.clock = clock

    def generate_metadata_draft(self, story_id, story_request, ui=None):
        self.clock["now"] += timedelta(seconds=0.04)
        return super().generate_metadata_draft(story_id, story_request, ui=ui)

    def generate_scene(self, scene_id, story_context, ui=None):
        self.clock["now"] += timedelta(seconds=0.04)
        return super().generate_scene(scene_id, story_context, ui=ui)


class GatewayTaskManagerTests(unittest.IsolatedAsyncioTestCase):
    root_id = "0123456789abcdef01234567"

    def root_task(self, **overrides):
        task = {
            "_id": self.root_id,
            "status": "ready_to_generate",
            "created_at": NOW - timedelta(minutes=1),
            "updated_at": None,
            "result": None,
            "error": None,
            "payload": {
                "queue_session_id": "queue-1",
                "previous": None,
                "story_request": make_story_request(),
                "ui": {"theme_id": "literary"},
            },
        }
        task.update(overrides)
        return task

    @staticmethod
    def choice_result(scene_id):
        return {
            "schema_version": 1,
            "scene_id": scene_id,
            "characters": {},
            "dialogue": [
                {
                    "type": "choice",
                    "choice_id": "investigation_route",
                    "options": [
                        {"id": "archives", "text": "Check the archives."},
                        {"id": "station", "text": "Return to the station."},
                    ],
                }
            ],
        }

    @staticmethod
    def choice_resolution(
        scene_id,
        option_id="archives",
        option_text="Check the archives.",
    ):
        return {
            "scene_id": scene_id,
            "choice_id": "investigation_route",
            "option_id": option_id,
            "option_text": option_text,
        }

    async def predecessor_and_successor(self, previous_choice=None, resolution=None):
        root_collection = _FakeCollection([self.root_task()])
        predecessor = await self.claim_and_handle(root_collection)
        predecessor["status"] = "consumed"
        predecessor["result"] = self.choice_result(self.root_id)
        if resolution is not None:
            predecessor["choice_resolution"] = deepcopy(resolution)

        successor_id = "fedcba987654321001234567"
        payload = {
            "queue_session_id": "queue-1",
            "previous": self.root_id,
        }
        if previous_choice is not None:
            payload["previous_choice"] = deepcopy(previous_choice)
        successor = {
            "_id": successor_id,
            "status": "ready_to_generate",
            "created_at": NOW,
            "payload": payload,
        }
        return _FakeCollection([predecessor, successor]), successor_id

    @staticmethod
    def repository(collection, *, token="lease-token"):
        return TaskRepository(
            collection,
            worker_id="worker-a",
            lease_seconds=60,
            token_factory=lambda: token,
        )

    async def claim_and_handle(self, collection, provider=None, *, now=NOW):
        repository = self.repository(collection)
        claimed = repository.claim_next(now=now)
        self.assertIsNotNone(claimed)
        await handle_ready_to_generate(repository, claimed, provider=provider, now=now)
        return collection.by_id(claimed["_id"])

    async def test_root_persists_metadata_context_and_direct_scene_result(self):
        collection = _FakeCollection([self.root_task()])

        final = await self.claim_and_handle(collection)

        self.assertEqual(final["status"], "generated")
        self.assertEqual(final["result"]["scene_id"], self.root_id)
        self.assertEqual(final["story_metadata"]["story_id"], "queue-1")
        self.assertEqual(final["story_context"]["story_id"], "queue-1")
        self.assertNotIn("scene", final["result"])
        progress_write = next(
            call[1]["$set"]
            for call in collection.update_one_calls
            if "story_context" in call[1].get("$set", {})
        )
        self.assertIn("story_metadata", progress_write)
        self.assertIn("story_context", progress_write)

    async def test_two_phase_metadata_is_forced_and_not_repeated_after_scene_retry(self):
        collection = _FakeCollection([self.root_task()])
        provider = _TwoPhaseProvider(fail_scene_once=True)

        first = await self.claim_and_handle(collection, provider)

        self.assertEqual(first["status"], "ready_to_generate")
        self.assertEqual(first["error"]["code"], "provider_failed")
        self.assertEqual(len(provider.metadata_calls), 1)
        self.assertEqual(len(provider.scene_calls), 1)
        self.assertEqual(first["story_metadata"]["story_id"], "queue-1")
        self.assertEqual(first["story_metadata"]["title"], "Provider title")
        self.assertEqual(first["story_metadata"]["ui"], {"theme_id": "literary"})

        final = await self.claim_and_handle(
            collection,
            provider,
            now=NOW + timedelta(seconds=2),
        )

        self.assertEqual(final["status"], "generated")
        self.assertEqual(len(provider.metadata_calls), 1)
        self.assertEqual(len(provider.scene_calls), 2)

    async def test_invalid_metadata_stops_before_scene_generation(self):
        collection = _FakeCollection([self.root_task()])

        final = await self.claim_and_handle(collection, _InvalidMetadataProvider())

        self.assertEqual(final["status"], "error")
        self.assertEqual(final["error"]["code"], "provider_output_invalid")

    async def test_provider_cannot_override_trusted_scene_ui(self):
        collection = _FakeCollection([self.root_task()])

        final = await self.claim_and_handle(collection, _UiOverrideProvider())

        self.assertEqual(final["status"], "error")
        self.assertEqual(final["error"]["code"], "provider_output_invalid")

    async def test_lease_is_renewed_between_two_slow_provider_phases(self):
        collection = _FakeCollection([self.root_task()])
        clock = {"now": NOW}
        repository = TaskRepository(
            collection,
            worker_id="worker-a",
            lease_seconds=0.06,
            token_factory=lambda: "short-lease-token",
        )
        with mock.patch(
            "core.task_repository._utcnow",
            side_effect=lambda: clock["now"],
        ):
            claimed = repository.claim_next()
            handled = await handle_ready_to_generate(
                repository,
                claimed,
                provider=_ClockAdvancingProvider(clock),
            )

        self.assertTrue(handled)
        self.assertEqual(collection.by_id(self.root_id)["status"], "generated")

    async def test_invalid_root_request_sets_structured_terminal_error(self):
        task = self.root_task()
        task["payload"]["story_request"]["future"] = True
        collection = _FakeCollection([task])
        provider = _TwoPhaseProvider()

        final = await self.claim_and_handle(collection, provider)

        self.assertEqual(final["status"], "error")
        self.assertEqual(final["error"]["code"], "story_request_invalid")
        self.assertFalse(final["error"]["retryable"])
        self.assertEqual(provider.metadata_calls, [])

    async def test_story_identity_and_ui_are_validated_before_metadata_provider(self):
        cases = []
        invalid_story_id = self.root_task()
        invalid_story_id["payload"]["queue_session_id"] = "x" * 257
        cases.append(invalid_story_id)
        invalid_ui = self.root_task()
        invalid_ui["payload"]["ui"] = {"theme_id": "Not Valid"}
        cases.append(invalid_ui)

        for task in cases:
            with self.subTest(payload=task["payload"]):
                collection = _FakeCollection([task])
                provider = _TwoPhaseProvider()

                final = await self.claim_and_handle(collection, provider)

                self.assertEqual(final["status"], "error")
                self.assertEqual(final["error"]["code"], "story_context_invalid")
                self.assertEqual(provider.metadata_calls, [])

    async def test_invalid_provider_output_sets_structured_terminal_error(self):
        collection = _FakeCollection([self.root_task()])

        final = await self.claim_and_handle(collection, _InvalidOutputProvider())

        self.assertEqual(final["status"], "error")
        self.assertEqual(final["error"]["code"], "provider_output_invalid")

    async def test_provider_exception_is_structured_transient_retry(self):
        collection = _FakeCollection([self.root_task()])

        final = await self.claim_and_handle(collection, _ExplodingProvider())

        self.assertEqual(final["status"], "ready_to_generate")
        self.assertEqual(final["error"]["code"], "provider_failed")
        self.assertTrue(final["error"]["retryable"])
        retry_delay = (final["retry_at"] - NOW).total_seconds()
        self.assertGreaterEqual(retry_delay, 0.8)
        self.assertLessEqual(retry_delay, 1.2)

    async def test_provider_retry_is_capped_and_becomes_terminal(self):
        for persisted_failures in (4, 999999):
            with self.subTest(persisted_failures=persisted_failures):
                task = self.root_task(provider_failure_count=persisted_failures)
                collection = _FakeCollection([task])

                final = await self.claim_and_handle(collection, _ExplodingProvider())

                self.assertEqual(
                    final["provider_failure_count"],
                    persisted_failures + 1,
                )
                self.assertEqual(final["status"], "error")
                self.assertEqual(final["error"]["code"], "provider_failed")
                self.assertFalse(final["error"]["retryable"])

    async def test_non_provider_claim_attempts_do_not_consume_provider_retry_budget(self):
        task = self.root_task(attempt=999999)
        collection = _FakeCollection([task])

        final = await self.claim_and_handle(collection, _ExplodingProvider())

        self.assertEqual(final["attempt"], 1000000)
        self.assertEqual(final["provider_failure_count"], 1)
        self.assertEqual(final["status"], "ready_to_generate")
        self.assertTrue(final["error"]["retryable"])

    async def test_expired_worker_resumes_saved_context_without_rebuilding_it(self):
        initial = _FakeCollection([self.root_task()])
        first_repository = self.repository(initial, token="old-token")
        first_claim = first_repository.claim_next(now=NOW)
        await handle_ready_to_generate(first_repository, first_claim, now=NOW)
        checkpoint = initial.by_id(self.root_id)
        checkpoint["status"] = "generating"
        checkpoint["lease"] = {
            "owner": "dead-worker",
            "token": "dead-token",
            "until": NOW - timedelta(seconds=1),
        }
        checkpoint.pop("result")
        checkpoint.pop("generated_at", None)
        collection = _FakeCollection([checkpoint])
        provider = _CountingProvider()

        final = await self.claim_and_handle(collection, provider)

        self.assertEqual(final["status"], "generated")
        self.assertEqual(len(provider.calls), 1)
        progress_writes = [
            call for call in collection.update_one_calls
            if "story_context" in call[1].get("$set", {})
        ]
        self.assertEqual(progress_writes, [])

    async def test_saved_valid_result_skips_provider_after_expired_reclaim(self):
        collection = _FakeCollection([self.root_task()])
        repository = self.repository(collection, token="first-token")
        claimed = repository.claim_next(now=NOW)
        await handle_ready_to_generate(repository, claimed, now=NOW)
        saved = collection.by_id(self.root_id)
        saved["status"] = "generating"
        saved["lease"] = {
            "owner": "dead-worker",
            "token": "dead-token",
            "until": NOW - timedelta(seconds=1),
        }
        saved.pop("generated_at", None)
        collection = _FakeCollection([saved])

        final = await self.claim_and_handle(collection, _FailIfCalledProvider())

        self.assertEqual(final["status"], "generated")

    async def test_successor_waits_then_becomes_eligible_when_context_exists(self):
        successor_id = "fedcba987654321001234567"
        successor = {
            "_id": successor_id,
            "status": "ready_to_generate",
            "created_at": NOW,
            "payload": {
                "queue_session_id": "queue-1",
                "previous": self.root_id,
            },
        }
        root_marker = self.root_task(
            status="generating",
            lease={
                "owner": "root-worker",
                "token": "root-token",
                "until": NOW + timedelta(minutes=1),
            },
        )
        collection = _FakeCollection([root_marker, successor])

        waiting = await self.claim_and_handle(collection)

        self.assertEqual(waiting["status"], "ready_to_generate")
        self.assertEqual(waiting["error"]["code"], "story_context_pending")
        self.assertTrue(waiting["error"]["retryable"])

        root_collection = _FakeCollection([self.root_task()])
        root_final = await self.claim_and_handle(root_collection)
        collection.documents[0] = deepcopy(root_final)
        repository = self.repository(collection, token="successor-token")
        claimed = repository.claim_next(now=NOW + timedelta(seconds=1))
        self.assertEqual(claimed["_id"], successor_id)
        await handle_ready_to_generate(
            repository,
            claimed,
            now=NOW + timedelta(seconds=1),
        )

        self.assertEqual(collection.by_id(successor_id)["status"], "generated")

    async def test_successor_provider_receives_canonical_predecessor_choice(self):
        selected = {
            "choice_id": "investigation_route",
            "option_id": "archives",
        }
        collection, successor_id = await self.predecessor_and_successor(
            previous_choice=selected,
            resolution=self.choice_resolution(self.root_id),
        )
        provider = _TwoPhaseProvider()

        final = await self.claim_and_handle(collection, provider)

        self.assertEqual(final["status"], "generated")
        self.assertEqual(len(provider.scene_calls), 1)
        provider_context = provider.scene_calls[0][1]
        self.assertEqual(provider_context["previous_choice"], {
            "scene_id": self.root_id,
            "choice_id": "investigation_route",
            "option_id": "archives",
            "option_text": "Check the archives.",
        })
        self.assertNotIn("previous_choice", final["story_context"])
        self.assertEqual(final["payload"]["previous_choice"], selected)
        self.assertEqual(final["_id"], successor_id)

    async def test_linear_predecessor_omits_previous_choice_from_provider_context(self):
        root_collection = _FakeCollection([self.root_task()])
        predecessor = await self.claim_and_handle(root_collection)
        predecessor["status"] = "done"
        predecessor["result"] = {
            "schema_version": 1,
            "scene_id": self.root_id,
            "characters": {},
            "dialogue": [{"type": "return"}],
        }
        successor_id = "fedcba987654321001234567"
        successor = {
            "_id": successor_id,
            "status": "ready_to_generate",
            "created_at": NOW,
            "payload": {
                "queue_session_id": "queue-1",
                "previous": self.root_id,
            },
        }
        collection = _FakeCollection([predecessor, successor])
        provider = _TwoPhaseProvider()

        final = await self.claim_and_handle(collection, provider)

        self.assertEqual(final["status"], "generated")
        self.assertEqual(len(provider.scene_calls), 1)
        self.assertNotIn("previous_choice", provider.scene_calls[0][1])

    async def test_unknown_previous_choice_is_rejected_before_provider_call(self):
        selection = {
            "choice_id": "investigation_route",
            "option_id": "unknown_option",
        }
        collection, _ = await self.predecessor_and_successor(
            previous_choice=selection,
            resolution=self.choice_resolution(
                self.root_id,
                option_id="unknown_option",
                option_text="Unknown option",
            ),
        )
        provider = _TwoPhaseProvider()

        final = await self.claim_and_handle(collection, provider)

        self.assertEqual(final["status"], "error")
        self.assertFalse(final["error"]["retryable"])
        self.assertEqual(provider.scene_calls, [])

    async def test_conflicting_previous_choice_is_rejected_before_provider_call(self):
        collection, _ = await self.predecessor_and_successor(
            previous_choice={
                "choice_id": "investigation_route",
                "option_id": "archives",
            },
            resolution={
                "scene_id": self.root_id,
                "choice_id": "investigation_route",
                "option_id": "station",
                "option_text": "Return to the station.",
            },
        )
        provider = _TwoPhaseProvider()

        final = await self.claim_and_handle(collection, provider)

        self.assertEqual(final["status"], "error")
        self.assertFalse(final["error"]["retryable"])
        self.assertEqual(provider.scene_calls, [])

    async def test_choice_rejects_cross_story_predecessor_with_cached_context(self):
        selected = {
            "choice_id": "investigation_route",
            "option_id": "archives",
        }
        collection, successor_id = await self.predecessor_and_successor(
            previous_choice=selected,
            resolution=self.choice_resolution(self.root_id),
        )
        predecessor = collection.by_id(self.root_id)
        successor = collection.by_id(successor_id)
        successor["story_context"] = deepcopy(predecessor["story_context"])
        successor["story_metadata"] = deepcopy(predecessor["story_metadata"])
        predecessor["story_context"]["story_id"] = "queue-2"
        predecessor["story_context"]["story_metadata"]["story_id"] = "queue-2"
        predecessor["story_metadata"]["story_id"] = "queue-2"
        provider = _TwoPhaseProvider()

        final = await self.claim_and_handle(collection, provider)

        self.assertEqual(final["status"], "error")
        self.assertEqual(final["error"]["code"], "story_context_invalid")
        self.assertEqual(provider.scene_calls, [])

    async def test_choice_checkpoint_rejects_changed_predecessor_on_retry(self):
        selected = {
            "choice_id": "investigation_route",
            "option_id": "archives",
        }
        collection, successor_id = await self.predecessor_and_successor(
            previous_choice=selected,
            resolution=self.choice_resolution(self.root_id),
        )
        provider = _TwoPhaseProvider(fail_scene_once=True)

        first = await self.claim_and_handle(collection, provider)

        self.assertEqual(first["status"], "ready_to_generate")
        self.assertEqual(
            first["previous_choice_context"],
            self.choice_resolution(self.root_id),
        )
        predecessor = collection.by_id(self.root_id)
        predecessor["result"]["dialogue"][-1]["options"][0]["text"] = "Changed text."
        predecessor["choice_resolution"]["option_text"] = "Changed text."

        final = await self.claim_and_handle(
            collection,
            provider,
            now=NOW + timedelta(seconds=2),
        )

        self.assertEqual(final["_id"], successor_id)
        self.assertEqual(final["status"], "error")
        self.assertEqual(final["error"]["code"], "story_context_invalid")
        self.assertEqual(len(provider.scene_calls), 1)

    async def test_choice_resolution_requires_exact_canonical_snapshot(self):
        canonical = self.choice_resolution(self.root_id)
        malformed = [
            {key: value for key, value in canonical.items() if key != "scene_id"},
            {**canonical, "extra": True},
            {**canonical, "scene_id": "fedcba987654321001234567"},
            {**canonical, "option_text": "Rewritten text."},
        ]
        selected = {
            "choice_id": "investigation_route",
            "option_id": "archives",
        }

        for resolution in malformed:
            with self.subTest(resolution=resolution):
                collection, _ = await self.predecessor_and_successor(
                    previous_choice=selected,
                    resolution=resolution,
                )
                provider = _TwoPhaseProvider()

                final = await self.claim_and_handle(collection, provider)

                self.assertEqual(final["status"], "error")
                self.assertEqual(final["error"]["code"], "story_context_invalid")
                self.assertEqual(provider.scene_calls, [])

    async def test_deterministic_one_cast_successor_depends_on_choice(self):
        context = build_story_context("queue-1", make_story_request())
        archives = deepcopy(context)
        archives["previous_choice"] = self.choice_resolution(self.root_id)
        station = deepcopy(context)
        station["previous_choice"] = self.choice_resolution(
            self.root_id,
            option_id="station",
            option_text="Return to the station.",
        )
        provider = DeterministicTemplateProvider()

        archives_scene = provider.generate_scene("same-scene", archives)
        station_scene = provider.generate_scene("same-scene", station)

        self.assertNotEqual(archives_scene["dialogue"], station_scene["dialogue"])
        self.assertIn("Check the archives.", str(archives_scene["dialogue"]))
        self.assertIn("Return to the station.", str(station_scene["dialogue"]))

    async def test_invalid_previous_becomes_structured_error_not_loop_exception(self):
        task = {
            "_id": "aaaaaaaaaaaaaaaaaaaaaaaa",
            "status": "ready_to_generate",
            "created_at": NOW,
            "payload": {
                "queue_session_id": "queue-1",
                "previous": "not-an-object-id",
            },
        }
        collection = _FakeCollection([task])

        final = await self.claim_and_handle(collection)

        self.assertEqual(final["status"], "error")
        self.assertEqual(final["error"]["code"], "story_context_invalid")

    async def test_legacy_root_with_queue_id_but_no_story_request_stays_legacy(self):
        task = {
            "_id": self.root_id,
            "status": "ready_to_generate",
            "created_at": NOW,
            "updated_at": None,
            "result": None,
            "error": None,
            "payload": {"queue_session_id": "queue-legacy", "previous": None},
        }
        collection = _FakeCollection([task])

        final = await self.claim_and_handle(collection)

        self.assertEqual(final["status"], "generated")
        self.assertNotIn("story_context", final)

    async def test_historical_legacy_successor_chain_does_not_wait_for_context(self):
        root = {
            "_id": self.root_id,
            "status": "ready_to_generate",
            "created_at": NOW - timedelta(minutes=1),
            "result": None,
            "error": None,
            "updated_at": None,
            "payload": {"queue_session_id": "legacy-chain", "previous": None},
        }
        successor_id = "fedcba987654321001234567"
        successor = {
            "_id": successor_id,
            "status": "ready_to_generate",
            "created_at": NOW,
            "result": None,
            "error": None,
            "updated_at": None,
            "payload": {
                "queue_session_id": "legacy-chain",
                "previous": self.root_id,
            },
        }
        collection = _FakeCollection([root, successor])
        repository = self.repository(collection)

        claimed_root = repository.claim_next(now=NOW)
        await handle_ready_to_generate(repository, claimed_root, now=NOW)
        claimed_successor = repository.claim_next(now=NOW)
        await handle_ready_to_generate(repository, claimed_successor, now=NOW)

        final = collection.by_id(successor_id)
        self.assertEqual(final["status"], "generated")
        self.assertNotIn("story_context", final)

    async def test_iteration_promotes_startup_new_and_processes_it(self):
        task = self.root_task(status="new")
        collection = _FakeCollection([task])
        repository = self.repository(collection)

        worked = await run_task_manager_iteration(repository, now=NOW)

        self.assertTrue(worked)
        self.assertEqual(collection.by_id(self.root_id)["status"], "generated")


if __name__ == "__main__":
    unittest.main()
