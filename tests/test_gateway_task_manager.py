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
