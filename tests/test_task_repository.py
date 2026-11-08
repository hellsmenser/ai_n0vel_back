import copy
import unittest
from datetime import datetime, timedelta, timezone

from core.task_repository import TaskRepository


UTC = timezone.utc


def _get_path(document, dotted_path):
    value = document
    for part in dotted_path.split("."):
        if not isinstance(value, dict) or part not in value:
            return False, None
        value = value[part]
    return True, value


def _matches(document, query):
    for key, expected in query.items():
        if key == "$and":
            if not all(_matches(document, item) for item in expected):
                return False
            continue
        if key == "$or":
            if not any(_matches(document, item) for item in expected):
                return False
            continue

        exists, actual = _get_path(document, key)
        if isinstance(expected, dict):
            for operator, operand in expected.items():
                if operator == "$exists":
                    if exists is not bool(operand):
                        return False
                elif operator == "$lte":
                    if not exists or actual > operand:
                        return False
                elif operator == "$gt":
                    if not exists or actual <= operand:
                        return False
                else:
                    raise AssertionError("unsupported fake query operator: " + operator)
        elif not exists or actual != expected:
            return False
    return True


def _set_path(document, dotted_path, value):
    target = document
    parts = dotted_path.split(".")
    for part in parts[:-1]:
        target = target.setdefault(part, {})
    target[parts[-1]] = copy.deepcopy(value)


def _unset_path(document, dotted_path):
    target = document
    parts = dotted_path.split(".")
    for part in parts[:-1]:
        if not isinstance(target, dict) or part not in target:
            return
        target = target[part]
    if isinstance(target, dict):
        target.pop(parts[-1], None)


class _UpdateResult:
    def __init__(self, matched_count):
        self.matched_count = matched_count
        self.modified_count = matched_count


class _FakeCollection:
    def __init__(self, documents=None):
        self.documents = [copy.deepcopy(document) for document in (documents or [])]
        self.indexes = []
        self.find_one_and_update_calls = []
        self.update_one_calls = []

    def create_index(self, keys, **options):
        record = (list(keys), dict(options))
        self.indexes.append(record)
        return options.get("name")

    def find_one_and_update(self, query, update, sort=None, return_document=None):
        self.find_one_and_update_calls.append(
            (copy.deepcopy(query), copy.deepcopy(update), list(sort or []), return_document)
        )
        candidates = [document for document in self.documents if _matches(document, query)]
        if sort:
            candidates.sort(key=lambda document: tuple(_get_path(document, key)[1] for key, _ in sort))
        if not candidates:
            return None
        document = candidates[0]
        self._apply_update(document, update)
        return copy.deepcopy(document)

    def update_one(self, query, update):
        self.update_one_calls.append((copy.deepcopy(query), copy.deepcopy(update)))
        for document in self.documents:
            if _matches(document, query):
                self._apply_update(document, update)
                return _UpdateResult(1)
        return _UpdateResult(0)

    def find_one(self, query):
        for document in self.documents:
            if _matches(document, query):
                return copy.deepcopy(document)
        return None

    @staticmethod
    def _apply_update(document, update):
        for path, value in update.get("$set", {}).items():
            _set_path(document, path, value)
        for path in update.get("$unset", {}):
            _unset_path(document, path)
        for path, amount in update.get("$inc", {}).items():
            exists, current = _get_path(document, path)
            _set_path(document, path, (current if exists else 0) + amount)

    def by_id(self, task_id):
        return next(document for document in self.documents if document["_id"] == task_id)


class TaskRepositoryClaimTests(unittest.TestCase):
    now = datetime(2026, 11, 8, 10, 0, tzinfo=UTC)

    def test_atomic_claim_has_one_winner_and_increments_attempt(self):
        collection = _FakeCollection([
            {
                "_id": "task-1",
                "status": "ready_to_generate",
                "created_at": self.now - timedelta(minutes=1),
                "attempt": 0,
            }
        ])
        first = TaskRepository(
            collection,
            worker_id="worker-a",
            lease_seconds=60,
            token_factory=lambda: "token-a",
        )
        second = TaskRepository(
            collection,
            worker_id="worker-b",
            lease_seconds=60,
            token_factory=lambda: "token-b",
        )

        claimed = first.claim_next(now=self.now)
        lost_race = second.claim_next(now=self.now)

        self.assertEqual(claimed["status"], "generating")
        self.assertEqual(claimed["attempt"], 1)
        self.assertEqual(
            claimed["lease"],
            {
                "owner": "worker-a",
                "token": "token-a",
                "until": self.now + timedelta(seconds=60),
            },
        )
        self.assertIsNone(lost_race)
        self.assertEqual(len(collection.find_one_and_update_calls), 2)

    def test_future_retry_is_not_eligible_but_due_retry_is(self):
        collection = _FakeCollection([
            {
                "_id": "future",
                "status": "ready_to_generate",
                "retry_at": self.now + timedelta(seconds=1),
                "created_at": self.now - timedelta(minutes=2),
            },
            {
                "_id": "due",
                "status": "ready_to_generate",
                "retry_at": self.now,
                "created_at": self.now - timedelta(minutes=1),
            },
        ])
        repository = TaskRepository(
            collection,
            worker_id="worker-a",
            token_factory=lambda: "token-a",
        )

        claimed = repository.claim_next(now=self.now)

        self.assertEqual(claimed["_id"], "due")
        self.assertNotIn("retry_at", claimed)

    def test_expired_generating_task_is_reclaimed_without_losing_saved_metadata(self):
        metadata = {"schema_version": 1, "story_id": "story-1"}
        collection = _FakeCollection([
            {
                "_id": "task-1",
                "status": "generating",
                "attempt": 1,
                "created_at": self.now - timedelta(minutes=2),
                "story_metadata": metadata,
                "lease": {
                    "owner": "dead-worker",
                    "token": "dead-token",
                    "until": self.now - timedelta(seconds=1),
                },
            }
        ])
        repository = TaskRepository(
            collection,
            worker_id="worker-b",
            lease_seconds=45,
            token_factory=lambda: "fresh-token",
        )
        expired_owner = TaskRepository(collection, worker_id="dead-worker")

        claimed = repository.claim_next(now=self.now)

        self.assertEqual(claimed["attempt"], 2)
        self.assertEqual(claimed["story_metadata"], metadata)
        self.assertEqual(claimed["lease"]["owner"], "worker-b")
        self.assertEqual(claimed["lease"]["token"], "fresh-token")
        self.assertFalse(
            expired_owner.save_story_metadata(
                "task-1",
                "dead-token",
                {"schema_version": 1, "story_id": "stale-write"},
                now=self.now,
            )
        )
        self.assertEqual(collection.by_id("task-1")["story_metadata"], metadata)


class TaskRepositoryOwnershipTests(unittest.TestCase):
    now = datetime(2026, 11, 8, 12, 0, tzinfo=UTC)

    def setUp(self):
        self.collection = _FakeCollection([
            {
                "_id": "task-1",
                "status": "generating",
                "attempt": 2,
                "lease": {
                    "owner": "worker-a",
                    "token": "active-token",
                    "until": self.now + timedelta(seconds=30),
                },
            }
        ])
        self.repository = TaskRepository(
            self.collection,
            worker_id="worker-a",
            lease_seconds=60,
        )

    def test_stale_token_cannot_renew_save_finalize_or_fail(self):
        self.assertFalse(self.repository.renew("task-1", "stale-token", now=self.now))
        self.assertFalse(
            self.repository.save_story_metadata(
                "task-1", "stale-token", {"story_id": "wrong"}, now=self.now
            )
        )
        self.assertFalse(
            self.repository.finalize_generation(
                "task-1", "stale-token", {"scene_id": "wrong"}, now=self.now
            )
        )
        self.assertFalse(
            self.repository.fail(
                "task-1",
                "stale-token",
                code="provider_timeout",
                message="timed out",
                transient=True,
                now=self.now,
            )
        )
        task = self.collection.by_id("task-1")
        self.assertEqual(task["status"], "generating")
        self.assertNotIn("story_metadata", task)
        self.assertNotIn("result", task)

    def test_active_owner_can_save_metadata_renew_and_finalize(self):
        metadata = {"schema_version": 1, "story_id": "story-1"}
        result = {"schema_version": 1, "scene_id": "task-1"}

        self.assertTrue(
            self.repository.save_story_metadata(
                "task-1", "active-token", metadata, now=self.now
            )
        )
        self.assertTrue(self.repository.renew("task-1", "active-token", now=self.now))
        self.assertTrue(
            self.repository.finalize_generation(
                "task-1", "active-token", result, now=self.now
            )
        )

        task = self.collection.by_id("task-1")
        self.assertEqual(task["status"], "generated")
        self.assertEqual(task["story_metadata"], metadata)
        self.assertEqual(task["result"], result)
        self.assertNotIn("lease", task)
        self.assertNotIn("retry_at", task)

    def test_transient_failure_schedules_retry_and_permanent_failure_is_terminal(self):
        self.assertTrue(
            self.repository.fail(
                "task-1",
                "active-token",
                code="provider_timeout",
                message="timed out",
                transient=True,
                retry_delay_seconds=20,
                now=self.now,
            )
        )
        task = self.collection.by_id("task-1")
        self.assertEqual(task["status"], "ready_to_generate")
        self.assertEqual(task["retry_at"], self.now + timedelta(seconds=20))
        self.assertTrue(task["error"]["retryable"])
        self.assertNotIn("lease", task)

        task["status"] = "generating"
        task["lease"] = {
            "owner": "worker-a",
            "token": "next-token",
            "until": self.now + timedelta(seconds=30),
        }
        self.assertTrue(
            self.repository.fail(
                "task-1",
                "next-token",
                code="request_invalid",
                message="invalid request",
                transient=False,
                now=self.now,
            )
        )
        self.assertEqual(task["status"], "error")
        self.assertFalse(task["error"]["retryable"])
        self.assertNotIn("retry_at", task)
        self.assertNotIn("lease", task)


class TaskRepositoryIndexTests(unittest.TestCase):
    def test_expected_indexes_are_declared(self):
        collection = _FakeCollection()
        repository = TaskRepository(collection, worker_id="worker-a")

        repository.ensure_indexes()

        self.assertEqual(
            collection.indexes,
            [
                (
                    [("idempotency_key", 1)],
                    {
                        "name": "uq_tasks_idempotency_key",
                        "unique": True,
                        "sparse": True,
                    },
                ),
                (
                    [
                        ("status", 1),
                        ("retry_at", 1),
                        ("lease.until", 1),
                        ("created_at", 1),
                    ],
                    {"name": "ix_tasks_claim_schedule"},
                ),
                (
                    [("payload.queue_session_id", 1), ("payload.previous", 1)],
                    {"name": "ix_tasks_queue_predecessor"},
                ),
            ],
        )


class TaskRepositoryCompileAndSweepTests(unittest.TestCase):
    now = datetime(2026, 11, 8, 14, 0, tzinfo=UTC)

    def test_startup_promotions_are_compare_and_set_updates(self):
        collection = _FakeCollection([
            {
                "_id": "new-task",
                "status": "new",
                "created_at": self.now - timedelta(minutes=2),
            },
            {
                "_id": "generated-task",
                "status": "generated",
                "created_at": self.now - timedelta(minutes=1),
            },
        ])
        repository = TaskRepository(collection, worker_id="worker-a")

        promoted_new = repository.promote_next_new(now=self.now)
        promoted_generated = repository.promote_next_generated(now=self.now)

        self.assertEqual(promoted_new["status"], "ready_to_generate")
        self.assertEqual(promoted_generated["status"], "ready_to_compile")

    def test_compile_claim_is_single_winner_and_expired_claim_is_recoverable(self):
        collection = _FakeCollection([
            {
                "_id": "compile-task",
                "status": "ready_to_compile",
                "created_at": self.now - timedelta(minutes=1),
            }
        ])
        first = TaskRepository(
            collection,
            worker_id="compiler-a",
            lease_seconds=30,
            token_factory=lambda: "compile-a",
        )
        second = TaskRepository(
            collection,
            worker_id="compiler-b",
            lease_seconds=30,
            token_factory=lambda: "compile-b",
        )

        claimed = first.claim_next_compile(now=self.now)
        self.assertEqual(claimed["status"], "compiling")
        self.assertEqual(claimed["compile_attempt"], 1)
        self.assertIsNone(second.claim_next_compile(now=self.now))

        reclaimed = second.claim_next_compile(now=self.now + timedelta(seconds=31))
        self.assertEqual(reclaimed["compile_attempt"], 2)
        self.assertEqual(reclaimed["lease"]["token"], "compile-b")
        self.assertFalse(
            first.complete_compile(
                "compile-task",
                "compile-a",
                now=self.now + timedelta(seconds=31),
            )
        )
        self.assertTrue(
            second.complete_compile(
                "compile-task",
                "compile-b",
                now=self.now + timedelta(seconds=31),
            )
        )
        self.assertEqual(collection.by_id("compile-task")["status"], "done")

    def test_story_progress_and_result_are_saved_only_by_current_generation_token(self):
        collection = _FakeCollection([
            {
                "_id": "task-1",
                "status": "generating",
                "created_at": self.now,
                "lease": {
                    "owner": "worker-a",
                    "token": "active",
                    "until": self.now + timedelta(seconds=30),
                },
            }
        ])
        repository = TaskRepository(collection, worker_id="worker-a")
        metadata = {"schema_version": 1, "story_id": "story-1"}
        context = {"story_id": "story-1", "story_metadata": metadata}
        result = {"schema_version": 1, "scene_id": "task-1"}

        self.assertTrue(
            repository.save_story_progress(
                "task-1", "active", metadata, context, now=self.now
            )
        )
        self.assertTrue(
            repository.save_generation_result(
                "task-1", "active", result, now=self.now
            )
        )
        self.assertFalse(
            repository.save_generation_result(
                "task-1", "stale", {"scene_id": "wrong"}, now=self.now
            )
        )
        task = collection.by_id("task-1")
        self.assertEqual(task["story_context"], context)
        self.assertEqual(task["result"], result)


if __name__ == "__main__":
    unittest.main()
