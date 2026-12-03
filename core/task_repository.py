"""Atomic MongoDB task claims and lease-owned state transitions.

This module deliberately contains no task execution logic.  It is the narrow
storage boundary that prevents duplicate workers and expired/stale attempts
from publishing generation results.
"""

from datetime import datetime, timedelta, timezone
import secrets

DEFAULT_LEASE_SECONDS = 120
ASCENDING = 1
RETURN_DOCUMENT_AFTER = True


def _utcnow():
    return datetime.now(timezone.utc)


class TaskRepository:
    """Compare-and-set operations for generation task ownership."""

    def __init__(
        self,
        collection,
        *,
        worker_id,
        lease_seconds=DEFAULT_LEASE_SECONDS,
        token_factory=None,
    ):
        if not isinstance(worker_id, str) or not worker_id.strip():
            raise ValueError("worker_id must be a non-empty string")
        if not isinstance(lease_seconds, (int, float)) or isinstance(lease_seconds, bool):
            raise ValueError("lease_seconds must be a positive number")
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be a positive number")

        self.collection = collection
        self.worker_id = worker_id
        self.lease_seconds = lease_seconds
        self._token_factory = token_factory or (lambda: secrets.token_urlsafe(32))

    def ensure_indexes(self):
        """Create the uniqueness and scheduling indexes used by this boundary."""
        self.collection.create_index(
            [("idempotency_key", ASCENDING)],
            name="uq_tasks_idempotency_key",
            unique=True,
            sparse=True,
        )
        self.collection.create_index(
            [
                ("status", ASCENDING),
                ("retry_at", ASCENDING),
                ("lease.until", ASCENDING),
                ("created_at", ASCENDING),
            ],
            name="ix_tasks_claim_schedule",
        )
        self.collection.create_index(
            [
                ("payload.queue_session_id", ASCENDING),
                ("payload.previous", ASCENDING),
            ],
            name="ix_tasks_queue_predecessor",
        )

    def claim_next(self, *, now=None):
        """Atomically claim one ready task or reclaim one expired generation.

        Existing phase outputs such as ``story_metadata`` and ``result`` are
        intentionally retained so a recovered worker can resume instead of
        repeating already durable provider work.
        """
        now = now or _utcnow()
        token = self._new_token()
        lease_until = now + timedelta(seconds=self.lease_seconds)
        query = {
            "$and": [
                {
                    "$or": [
                        {"status": "ready_to_generate"},
                        {
                            "status": "generating",
                            "$or": [
                                {"lease.until": {"$exists": False}},
                                {"lease.until": {"$lte": now}},
                            ],
                        },
                    ]
                },
                {
                    "$or": [
                        {"retry_at": {"$exists": False}},
                        {"retry_at": None},
                        {"retry_at": {"$lte": now}},
                    ]
                },
            ]
        }
        update = {
            "$set": {
                "status": "generating",
                "lease.owner": self.worker_id,
                "lease.token": token,
                "lease.until": lease_until,
                "claimed_at": now,
                "updated_at": now,
            },
            "$inc": {"attempt": 1},
            "$unset": {"retry_at": "", "error": ""},
        }
        return self.collection.find_one_and_update(
            query,
            update,
            sort=[("created_at", ASCENDING), ("_id", ASCENDING)],
            # PyMongo's ReturnDocument.AFTER is the boolean value True.  Keep
            # this storage boundary importable in dependency-free unit tests.
            return_document=RETURN_DOCUMENT_AFTER,
        )

    def promote_next_new(self, *, now=None):
        """Move one newly inserted task into the generation schedule."""
        return self._promote_one("new", "ready_to_generate", now=now)

    def promote_next_generated(self, *, now=None):
        """Move one generated task into the compile schedule."""
        return self._promote_one("generated", "ready_to_compile", now=now)

    def claim_next_compile(self, *, now=None):
        """Atomically claim a compile job or reclaim an expired compile lease."""
        now = now or _utcnow()
        token = self._new_token()
        query = self._claimable_filter("ready_to_compile", "compiling", now)
        update = {
            "$set": {
                "status": "compiling",
                "lease.owner": self.worker_id,
                "lease.token": token,
                "lease.until": now + timedelta(seconds=self.lease_seconds),
                "compile_claimed_at": now,
                "updated_at": now,
            },
            "$inc": {"compile_attempt": 1},
            "$unset": {"retry_at": "", "error": ""},
        }
        return self.collection.find_one_and_update(
            query,
            update,
            sort=[("created_at", ASCENDING), ("_id", ASCENDING)],
            return_document=RETURN_DOCUMENT_AFTER,
        )

    def renew(self, task_id, lease_token, *, now=None):
        """Extend an unexpired lease owned by this repository's worker."""
        now = now or _utcnow()
        result = self.collection.update_one(
            self._owned_filter(task_id, lease_token, now),
            {
                "$set": {
                    "lease.until": now + timedelta(seconds=self.lease_seconds),
                    "updated_at": now,
                }
            },
        )
        return self._matched(result)

    def save_story_metadata(self, task_id, lease_token, story_metadata, *, now=None):
        """Durably save validated story metadata without releasing the lease."""
        now = now or _utcnow()
        result = self.collection.update_one(
            self._owned_filter(task_id, lease_token, now),
            {
                "$set": {
                    "story_metadata": story_metadata,
                    "updated_at": now,
                }
            },
        )
        return self._matched(result)

    def save_story_progress(
        self,
        task_id,
        lease_token,
        story_metadata,
        story_context,
        *,
        now=None,
    ):
        """Save the complete metadata-first checkpoint under the current lease."""
        now = now or _utcnow()
        result = self.collection.update_one(
            self._owned_filter(task_id, lease_token, now),
            {
                "$set": {
                    "story_metadata": story_metadata,
                    "story_context": story_context,
                    "updated_at": now,
                }
            },
        )
        return self._matched(result)

    def save_generation_result(self, task_id, lease_token, result_document, *, now=None):
        """Save a validated scene before the final generation status transition."""
        now = now or _utcnow()
        result = self.collection.update_one(
            self._owned_filter(task_id, lease_token, now),
            {"$set": {"result": result_document, "updated_at": now}},
        )
        return self._matched(result)

    def save_previous_choice_context(
        self,
        task_id,
        lease_token,
        previous_choice_context,
        *,
        now=None,
    ):
        """Checkpoint the canonical predecessor branch under the current lease."""
        now = now or _utcnow()
        result = self.collection.update_one(
            self._owned_filter(task_id, lease_token, now),
            {
                "$set": {
                    "previous_choice_context": previous_choice_context,
                    "updated_at": now,
                }
            },
        )
        return self._matched(result)

    def finalize_generation(self, task_id, lease_token, result_document, *, now=None):
        """Publish a generated result only for the current lease owner."""
        now = now or _utcnow()
        result = self.collection.update_one(
            self._owned_filter(task_id, lease_token, now),
            {
                "$set": {
                    "status": "generated",
                    "result": result_document,
                    "generated_at": now,
                    "updated_at": now,
                },
                "$unset": {
                    "lease": "",
                    "retry_at": "",
                    "error": "",
                },
            },
        )
        return self._matched(result)

    def fail(
        self,
        task_id,
        lease_token,
        *,
        code,
        message,
        transient,
        retry_delay_seconds=0,
        increment_provider_failure=False,
        now=None,
    ):
        """Release an owned task to retry, or move it to terminal ``error``."""
        now = now or _utcnow()
        if not isinstance(transient, bool):
            raise ValueError("transient must be boolean")
        if not isinstance(increment_provider_failure, bool):
            raise ValueError("increment_provider_failure must be boolean")
        if (
            not isinstance(retry_delay_seconds, (int, float))
            or isinstance(retry_delay_seconds, bool)
            or retry_delay_seconds < 0
        ):
            raise ValueError("retry_delay_seconds must be a non-negative number")

        error = {
            "code": str(code),
            "message": str(message),
            "retryable": transient,
            "at": now,
        }
        set_fields = {
            "status": "ready_to_generate" if transient else "error",
            "error": error,
            "updated_at": now,
        }
        unset_fields = {"lease": ""}
        if transient:
            set_fields["retry_at"] = now + timedelta(seconds=retry_delay_seconds)
            unset_fields["finished_at"] = ""
        else:
            set_fields["finished_at"] = now
            unset_fields["retry_at"] = ""

        update = {"$set": set_fields, "$unset": unset_fields}
        if increment_provider_failure:
            update["$inc"] = {"provider_failure_count": 1}
        result = self.collection.update_one(
            self._owned_filter(task_id, lease_token, now),
            update,
        )
        return self._matched(result)

    def renew_compile(self, task_id, lease_token, *, now=None):
        now = now or _utcnow()
        result = self.collection.update_one(
            self._owned_filter(task_id, lease_token, now, status="compiling"),
            {
                "$set": {
                    "lease.until": now + timedelta(seconds=self.lease_seconds),
                    "updated_at": now,
                }
            },
        )
        return self._matched(result)

    def complete_compile(self, task_id, lease_token, *, now=None):
        now = now or _utcnow()
        result = self.collection.update_one(
            self._owned_filter(task_id, lease_token, now, status="compiling"),
            {
                "$set": {
                    "status": "done",
                    "compiled_at": now,
                    "updated_at": now,
                },
                "$unset": {"lease": "", "retry_at": "", "error": ""},
            },
        )
        return self._matched(result)

    def fail_compile(
        self,
        task_id,
        lease_token,
        *,
        code,
        message,
        transient,
        retry_delay_seconds=0,
        now=None,
    ):
        return self._fail_owned(
            task_id,
            lease_token,
            active_status="compiling",
            retry_status="ready_to_compile",
            code=code,
            message=message,
            transient=transient,
            retry_delay_seconds=retry_delay_seconds,
            now=now,
        )

    def _owned_filter(self, task_id, lease_token, now, status="generating"):
        return {
            "_id": task_id,
            "status": status,
            "lease.owner": self.worker_id,
            "lease.token": lease_token,
            "lease.until": {"$gt": now},
        }

    def _promote_one(self, expected_status, new_status, *, now=None):
        now = now or _utcnow()
        return self.collection.find_one_and_update(
            {"status": expected_status},
            {"$set": {"status": new_status, "updated_at": now}},
            sort=[("created_at", ASCENDING), ("_id", ASCENDING)],
            return_document=RETURN_DOCUMENT_AFTER,
        )

    @staticmethod
    def _claimable_filter(ready_status, active_status, now):
        return {
            "$and": [
                {
                    "$or": [
                        {"status": ready_status},
                        {
                            "status": active_status,
                            "$or": [
                                {"lease.until": {"$exists": False}},
                                {"lease.until": {"$lte": now}},
                            ],
                        },
                    ]
                },
                {
                    "$or": [
                        {"retry_at": {"$exists": False}},
                        {"retry_at": None},
                        {"retry_at": {"$lte": now}},
                    ]
                },
            ]
        }

    def _fail_owned(
        self,
        task_id,
        lease_token,
        *,
        active_status,
        retry_status,
        code,
        message,
        transient,
        retry_delay_seconds,
        now,
    ):
        now = now or _utcnow()
        if not isinstance(transient, bool):
            raise ValueError("transient must be boolean")
        if (
            not isinstance(retry_delay_seconds, (int, float))
            or isinstance(retry_delay_seconds, bool)
            or retry_delay_seconds < 0
        ):
            raise ValueError("retry_delay_seconds must be a non-negative number")
        error = {
            "code": str(code),
            "message": str(message),
            "retryable": transient,
            "at": now,
        }
        set_fields = {
            "status": retry_status if transient else "error",
            "error": error,
            "updated_at": now,
        }
        unset_fields = {"lease": ""}
        if transient:
            set_fields["retry_at"] = now + timedelta(seconds=retry_delay_seconds)
            unset_fields["finished_at"] = ""
        else:
            set_fields["finished_at"] = now
            unset_fields["retry_at"] = ""
        result = self.collection.update_one(
            self._owned_filter(task_id, lease_token, now, status=active_status),
            {"$set": set_fields, "$unset": unset_fields},
        )
        return self._matched(result)

    def _new_token(self):
        token = self._token_factory()
        if not isinstance(token, str) or not token:
            raise ValueError("token_factory must return a non-empty string")
        return token

    @staticmethod
    def _matched(result):
        return getattr(result, "matched_count", 0) == 1
