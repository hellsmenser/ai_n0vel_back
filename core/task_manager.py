import asyncio
from copy import deepcopy
import hashlib
import json
import os
import re
import socket
import tempfile
import uuid

from bson import ObjectId

from core import logger
from core.gateway import (
    DeterministicTemplateProvider,
    GatewayOutput,
    GatewayProviderOutputError,
    GatewayProviderPermanentError,
    GatewayProviderTransientError,
)
from core.scene_contract import SceneContractError, serialize_scene_v1, validate_scene_v1
from core.scene_generator import generate_scene
from core.story_contract import (
    StoryContextError,
    StoryMetadataError,
    StoryRequestError,
    build_story_context,
    build_deterministic_metadata_draft,
    validate_story_id,
    validate_story_request_v1,
    validate_story_ui,
    validate_story_context,
    validate_story_metadata_v1,
)
from core.task_repository import TaskRepository


log = logger.get_logger(__name__)
DEFAULT_POLL_INTERVAL_SECONDS = 0.5
DEFAULT_RETRY_DELAY_SECONDS = 1.0
MAX_PROVIDER_ATTEMPTS = 5
MAX_PROVIDER_RETRY_DELAY_SECONDS = 60.0
_CHECKPOINT_UNSET = object()


def _payload_ui(task):
    payload = task.get("payload")
    if isinstance(payload, dict) and "ui" in payload:
        return payload["ui"]
    return task.get("ui")


def _has_story_signal(task):
    payload = task.get("payload")
    return (
        isinstance(payload, dict) and "story_request" in payload
    ) or "story_context" in task or "story_metadata" in task


def _is_gateway_task(task, collection):
    payload = task.get("payload")
    if not isinstance(payload, dict):
        return False
    # Historical demo queue roots already carried queue_session_id but no
    # story_request. Keep those on the legacy generator path.
    if _has_story_signal(task):
        return True
    previous = payload.get("previous")
    queue_session_id = payload.get("queue_session_id")
    if previous is None or not isinstance(queue_session_id, str):
        return False
    # Malformed predecessor identities belong to the structured Gateway error
    # path instead of escaping the polling loop or being silently generated.
    if not isinstance(previous, str) or re.fullmatch(r"[0-9a-fA-F]{24}", previous) is None:
        return True
    root = collection.find_one(
        {
            "payload.queue_session_id": queue_session_id,
            "payload.previous": None,
        }
    )
    if isinstance(root, dict) and _has_story_signal(root):
        return True
    predecessor = collection.find_one({"_id": _previous_object_id(previous)})
    return isinstance(predecessor, dict) and _has_story_signal(predecessor)


def _previous_object_id(previous):
    if not isinstance(previous, str) or not previous:
        raise StoryContextError("payload.previous must be a non-empty task id string")
    if re.fullmatch(r"[0-9a-fA-F]{24}", previous) is None:
        raise StoryContextError("payload.previous is not a valid task id")
    try:
        return ObjectId(previous)
    except Exception as error:
        raise StoryContextError("payload.previous is not a valid task id") from error


def generate_legacy_scene_for_task(task):
    """Keep the original demo generator available for non-story tasks."""
    task_id = str(task["_id"])
    payload = task.get("payload")
    if isinstance(payload, dict) and "ui" in payload:
        return generate_scene(task_id, ui=payload["ui"])
    if "ui" in task:
        return generate_scene(task_id, ui=task["ui"])
    return generate_scene(task_id)


def _find_story_context(collection, payload):
    previous = payload.get("previous")
    if previous is not None:
        previous_task = collection.find_one({"_id": _previous_object_id(previous)})
        if isinstance(previous_task, dict) and "story_context" in previous_task:
            return previous_task["story_context"]
    root = collection.find_one(
        {
            "payload.queue_session_id": payload.get("queue_session_id"),
            "payload.previous": None,
        }
    )
    if isinstance(root, dict):
        return root.get("story_context")
    return None


def _canonical_previous_choice(collection, payload):
    """Validate a successor's choice handoff and return provider-only context.

    The client carries identifiers only.  Human-readable option text is always
    recovered from the already validated predecessor scene, so task payloads
    cannot rewrite the branch that the provider sees.
    """
    previous = payload.get("previous")
    selected = payload.get("previous_choice")
    if previous is None:
        if selected is not None:
            raise StoryContextError("root Gateway task cannot have previous_choice")
        return None

    predecessor = collection.find_one({"_id": _previous_object_id(previous)})
    if not isinstance(predecessor, dict):
        if selected is not None:
            raise StoryContextError("previous_choice predecessor task does not exist")
        return None

    result = predecessor.get("result")
    raw_dialogue = result.get("dialogue") if isinstance(result, dict) else None
    raw_terminal = raw_dialogue[-1] if isinstance(raw_dialogue, list) and raw_dialogue else None
    if not isinstance(raw_terminal, dict) or raw_terminal.get("type") != "choice":
        if selected is not None:
            raise StoryContextError(
                "previous_choice requires a terminal predecessor choice"
            )
        return None

    try:
        predecessor_context = _validate_context_checkpoint(predecessor)
        if predecessor_context is None:
            raise StoryContextError("predecessor story checkpoint is missing")
    except (
        KeyError,
        StoryContextError,
        StoryMetadataError,
        TypeError,
        ValueError,
    ) as error:
        raise StoryContextError(
            "predecessor choice requires a valid story_context"
        ) from error
    predecessor_payload = predecessor.get("payload")
    if (
        not isinstance(predecessor_payload, dict)
        or predecessor_payload.get("queue_session_id") != payload.get("queue_session_id")
        or predecessor_context["story_id"] != payload.get("queue_session_id")
    ):
        raise StoryContextError(
            "predecessor story context does not match queue_session_id"
        )

    terminal_choice = None
    if result is not None:
        try:
            validated_result = _validate_scene_result(
                predecessor["_id"],
                result,
                predecessor_context,
            )
        except (SceneContractError, StoryContextError, TypeError, ValueError) as error:
            raise StoryContextError("predecessor scene contract is invalid") from error
        if validated_result["dialogue"]:
            candidate = validated_result["dialogue"][-1]
            if candidate.get("type") == "choice":
                terminal_choice = candidate

    if terminal_choice is None:
        if selected is not None:
            raise StoryContextError(
                "previous_choice requires a terminal predecessor choice"
            )
        return None

    if predecessor.get("status") != "consumed":
        raise StoryContextError(
            "predecessor choice must be consumed before generating its successor"
        )
    if not isinstance(selected, dict) or set(selected) != {"choice_id", "option_id"}:
        raise StoryContextError(
            "successor of a choice requires previous_choice identifiers"
        )
    choice_id = selected.get("choice_id")
    option_id = selected.get("option_id")
    if choice_id != terminal_choice["choice_id"]:
        raise StoryContextError("previous_choice.choice_id does not match predecessor")

    option = next(
        (item for item in terminal_choice["options"] if item["id"] == option_id),
        None,
    )
    if option is None:
        raise StoryContextError("previous_choice.option_id is not a predecessor option")

    resolution = predecessor.get("choice_resolution")
    canonical = {
        "scene_id": str(predecessor["_id"]),
        "choice_id": choice_id,
        "option_id": option_id,
        "option_text": option["text"],
    }
    if not isinstance(resolution, dict):
        raise StoryContextError("predecessor choice_resolution is missing")
    if set(resolution) != set(canonical) or resolution != canonical:
        raise StoryContextError(
            "predecessor choice_resolution does not exactly match the selected option"
        )

    return canonical


def _validate_context_checkpoint(task):
    has_context = "story_context" in task
    has_metadata = "story_metadata" in task
    if not has_context and not has_metadata:
        return None
    if not has_context or not has_metadata:
        raise StoryContextError("story metadata checkpoint is incomplete")
    context = validate_story_context(task["story_context"])
    character_asset_ids = {
        asset["asset_id"]
        for asset in context["story_request"]["assets"]
        if asset["category"] == "characters"
    }
    metadata = validate_story_metadata_v1(
        task["story_metadata"],
        character_asset_ids,
    )
    if metadata != context["story_metadata"]:
        raise StoryContextError("saved story_metadata does not match story_context")
    return context


def _validate_scene_result(task_id, result, story_context=None):
    if not isinstance(result, dict):
        raise SceneContractError("generated scene result must be an object")
    result = deepcopy(result)
    backgrounds = None
    characters = None
    if story_context is not None:
        backgrounds = story_context["allowed_background_resources"]
        characters = story_context["allowed_character_resources"]
        trusted_ui = story_context["ui"]
        if "ui" in result and result["ui"] != trusted_ui:
            raise SceneContractError("scene.ui must match the trusted story context")
        if trusted_ui:
            result["ui"] = deepcopy(trusted_ui)
        else:
            result.pop("ui", None)
    validate_scene_v1(
        result,
        background_images=backgrounds,
        character_images=characters,
    )
    if result["scene_id"] != str(task_id):
        raise SceneContractError("scene.scene_id must equal the task id")
    serialize_scene_v1(
        result,
        background_images=backgrounds,
        character_images=characters,
    )
    return result


def _provider_retry_policy(task):
    previous_failures = task.get("provider_failure_count", 0)
    if (
        not isinstance(previous_failures, int)
        or isinstance(previous_failures, bool)
        or previous_failures < 0
    ):
        previous_failures = 0
    failure_number = previous_failures + 1
    if failure_number >= MAX_PROVIDER_ATTEMPTS:
        return False, 0.0
    retryable = True
    jitter_seed = hashlib.sha256(
        f"{task.get('_id', '')}:{failure_number}".encode("utf-8")
    ).digest()[0]
    jitter = 0.8 + (jitter_seed / 255.0) * 0.4
    delay = min(
        MAX_PROVIDER_RETRY_DELAY_SECONDS,
        DEFAULT_RETRY_DELAY_SECONDS * (2 ** (failure_number - 1)) * jitter,
    )
    return retryable, delay


def _lease_token(task):
    lease = task.get("lease")
    token = lease.get("token") if isinstance(lease, dict) else None
    if not isinstance(token, str) or not token:
        raise ValueError("claimed task is missing its lease token")
    return token


def _provider_metadata_draft(provider, story_id, story_request, ui):
    method = getattr(provider, "generate_metadata_draft", None)
    if callable(method):
        return method(
            story_id,
            deepcopy(story_request),
            ui=deepcopy(ui),
        )
    # Transitional providers written for the original combined interface did
    # not own metadata. Keep them usable while the deterministic local draft
    # remains the explicit fallback.
    return build_deterministic_metadata_draft(story_request)


def _provider_scene(provider, scene_id, story_context, ui):
    method = getattr(provider, "generate_scene", None)
    if callable(method):
        return method(
            str(scene_id),
            deepcopy(story_context),
            ui=deepcopy(ui),
        )
    output = provider.generate(
        str(scene_id),
        deepcopy(story_context),
        ui=deepcopy(ui),
    )
    if not isinstance(output, GatewayOutput):
        raise StoryMetadataError("provider output must be GatewayOutput")
    if output.story_metadata != story_context["story_metadata"]:
        raise StoryMetadataError(
            "provider story_metadata must match the durable story context"
        )
    return output.scene


async def handle_ready_to_generate(repository, task, provider=None, *, now=None):
    """Process one already-claimed ``generating`` task under its lease token."""
    task_id = task["_id"]
    token = _lease_token(task)
    gateway = provider or DeterministicTemplateProvider()

    if not _is_gateway_task(task, repository.collection):
        try:
            saved_result = task.get("result")
            if saved_result is not None:
                scene = _validate_scene_result(task_id, saved_result)
            else:
                scene = generate_legacy_scene_for_task(task)
                _validate_scene_result(task_id, scene)
                if not repository.save_generation_result(task_id, token, scene, now=now):
                    return False
            return repository.finalize_generation(task_id, token, scene, now=now)
        except (SceneContractError, TypeError, ValueError) as error:
            return repository.fail(
                task_id,
                token,
                code="scene_contract_invalid",
                message=str(error),
                transient=False,
                now=now,
            )
        except Exception as error:
            log.error(f"Legacy generator failed for {task_id}: {error}")
            return repository.fail(
                task_id,
                token,
                code="generation_failed",
                message="Scene generation failed before producing a valid result.",
                transient=True,
                retry_delay_seconds=DEFAULT_RETRY_DELAY_SECONDS,
                now=now,
            )

    payload = task["payload"]
    queue_session_id = payload.get("queue_session_id")
    previous = payload.get("previous")
    if not isinstance(queue_session_id, str) or not queue_session_id:
        return repository.fail(
            task_id,
            token,
            code="story_request_invalid",
            message="Gateway task payload requires a non-empty queue_session_id.",
            transient=False,
            now=now,
        )

    try:
        previous_choice = _canonical_previous_choice(
            repository.collection,
            payload,
        )
        story_context = _validate_context_checkpoint(task)
        if story_context is None:
            if previous is None:
                if "story_request" not in payload:
                    raise StoryRequestError("root Gateway task requires story_request")
                trusted_story_id = validate_story_id(queue_session_id)
                trusted_request = validate_story_request_v1(payload["story_request"])
                trusted_ui = validate_story_ui(_payload_ui(task))
                if not repository.renew(task_id, token, now=now):
                    return False
                metadata_draft = _provider_metadata_draft(
                    gateway,
                    trusted_story_id,
                    trusted_request,
                    trusted_ui,
                )
                story_context = build_story_context(
                    trusted_story_id,
                    trusted_request,
                    trusted_ui,
                    metadata_draft=metadata_draft,
                )
            else:
                inherited = _find_story_context(repository.collection, payload)
                if inherited is None:
                    return repository.fail(
                        task_id,
                        token,
                        code="story_context_pending",
                        message="Predecessor story context is not ready yet.",
                        transient=True,
                        retry_delay_seconds=DEFAULT_RETRY_DELAY_SECONDS,
                        now=now,
                    )
                story_context = validate_story_context(inherited)

            if story_context["story_id"] != queue_session_id:
                raise StoryContextError(
                    "inherited story context does not match queue_session_id"
                )
            metadata = story_context["story_metadata"]
            if not repository.save_story_progress(
                task_id,
                token,
                metadata,
                story_context,
                now=now,
            ):
                return False
            task["story_metadata"] = deepcopy(metadata)
            task["story_context"] = deepcopy(story_context)
        elif story_context["story_id"] != queue_session_id:
            raise StoryContextError(
                "saved story context does not match queue_session_id"
            )

        saved_previous_choice = task.get(
            "previous_choice_context",
            _CHECKPOINT_UNSET,
        )
        if previous_choice is None:
            if saved_previous_choice is not _CHECKPOINT_UNSET:
                raise StoryContextError(
                    "saved previous_choice_context has no predecessor choice"
                )
        elif saved_previous_choice is _CHECKPOINT_UNSET:
            if not repository.save_previous_choice_context(
                task_id,
                token,
                previous_choice,
                now=now,
            ):
                return False
            task["previous_choice_context"] = deepcopy(previous_choice)
        elif saved_previous_choice != previous_choice:
            raise StoryContextError(
                "predecessor choice changed after the successor checkpoint"
            )
    except StoryRequestError as error:
        return repository.fail(
            task_id,
            token,
            code="story_request_invalid",
            message=str(error),
            transient=False,
            now=now,
        )
    except (StoryContextError, StoryMetadataError, GatewayProviderOutputError) as error:
        return repository.fail(
            task_id,
            token,
            code=(
                "story_context_invalid"
                if isinstance(error, StoryContextError)
                else "provider_output_invalid"
            ),
            message=str(error),
            transient=False,
            now=now,
        )
    except GatewayProviderTransientError as error:
        log.error(f"Gateway metadata provider failed for {task_id}: {error}")
        retryable, retry_delay = _provider_retry_policy(task)
        return repository.fail(
            task_id,
            token,
            code="provider_failed",
            message="Story provider failed before producing valid metadata.",
            transient=retryable,
            retry_delay_seconds=retry_delay,
            increment_provider_failure=True,
            now=now,
        )
    except GatewayProviderPermanentError as error:
        log.error(f"Gateway metadata provider rejected task {task_id}: {error}")
        return repository.fail(
            task_id,
            token,
            code="provider_failed",
            message="Story provider rejected the metadata request.",
            transient=False,
            now=now,
        )
    except Exception as error:
        log.error(f"Gateway metadata provider failed for {task_id}: {error}")
        retryable, retry_delay = _provider_retry_policy(task)
        return repository.fail(
            task_id,
            token,
            code="provider_failed",
            message="Story provider failed before producing valid metadata.",
            transient=retryable,
            retry_delay_seconds=retry_delay,
            increment_provider_failure=True,
            now=now,
        )

    saved_result = task.get("result")
    if saved_result is not None:
        try:
            scene = _validate_scene_result(task_id, saved_result, story_context)
        except (SceneContractError, TypeError, ValueError) as error:
            return repository.fail(
                task_id,
                token,
                code="provider_output_invalid",
                message=str(error),
                transient=False,
                now=now,
            )
        return repository.finalize_generation(task_id, token, scene, now=now)

    metadata = story_context["story_metadata"]
    provider_context = deepcopy(story_context)
    if previous_choice is not None:
        provider_context["previous_choice"] = previous_choice
    if not repository.renew(task_id, token, now=now):
        return False
    try:
        scene = _validate_scene_result(
            task_id,
            _provider_scene(
                gateway,
                task_id,
                provider_context,
                metadata.get("ui"),
            ),
            story_context,
        )
    except (
        StoryMetadataError,
        SceneContractError,
        GatewayProviderOutputError,
        TypeError,
        ValueError,
    ) as error:
        return repository.fail(
            task_id,
            token,
            code="provider_output_invalid",
            message=str(error),
            transient=False,
            now=now,
        )
    except GatewayProviderPermanentError as error:
        log.error(f"Gateway scene provider rejected task {task_id}: {error}")
        return repository.fail(
            task_id,
            token,
            code="provider_failed",
            message="Story provider rejected the scene request.",
            transient=False,
            now=now,
        )
    except Exception as error:
        log.error(f"Gateway provider failed for {task_id}: {error}")
        retryable, retry_delay = _provider_retry_policy(task)
        return repository.fail(
            task_id,
            token,
            code="provider_failed",
            message="Story provider failed before producing a valid scene.",
            transient=retryable,
            retry_delay_seconds=retry_delay,
            increment_provider_failure=True,
            now=now,
        )

    if not repository.save_generation_result(task_id, token, scene, now=now):
        return False
    return repository.finalize_generation(task_id, token, scene, now=now)


async def handle_ready_to_compile(repository, task, *, now=None):
    """Publish one already-claimed scene and complete only under its compile lease."""
    task_id = task["_id"]
    token = _lease_token(task)
    result = task.get("result")
    if result is None:
        return repository.fail_compile(
            task_id,
            token,
            code="scene_missing",
            message="Generated task has no scene result to compile.",
            transient=False,
            now=now,
        )
    try:
        context = None
        if "story_context" in task:
            context = validate_story_context(task["story_context"])
        _validate_scene_result(task_id, result, context)
        serialized_scene = serialize_scene_v1(
            result,
            background_images=(
                context["allowed_background_resources"] if context is not None else None
            ),
            character_images=(
                context["allowed_character_resources"] if context is not None else None
            ),
        )
    except (SceneContractError, StoryContextError, TypeError, ValueError) as error:
        return repository.fail_compile(
            task_id,
            token,
            code="scene_contract_invalid",
            message=str(error),
            transient=False,
            now=now,
        )

    scene_dir = os.path.abspath(os.path.join(os.getcwd(), "Novel", "game", "scenes"))
    scene_path = os.path.join(scene_dir, f"scene_{task_id}.json")
    temporary_path = None
    try:
        os.makedirs(scene_dir, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=scene_dir,
            prefix=f"scene_{task_id}.",
            suffix=".tmp",
            delete=False,
        ) as temporary_file:
            temporary_path = temporary_file.name
            temporary_file.write(serialized_scene)
            temporary_file.flush()
            os.fsync(temporary_file.fileno())

        # A stale compiler must not perform the externally visible replace.
        if not repository.renew_compile(task_id, token, now=now):
            os.remove(temporary_path)
            return False
        os.replace(temporary_path, scene_path)
        temporary_path = None
        with open(scene_path, "rb") as scene_file:
            persisted_scene = json.loads(scene_file.read().decode("utf-8"))
        _validate_scene_result(task_id, persisted_scene, context)
    except (OSError, json.JSONDecodeError, SceneContractError, TypeError, ValueError) as error:
        if temporary_path and os.path.exists(temporary_path):
            try:
                os.remove(temporary_path)
            except OSError:
                pass
        log.error(f"Error writing file {scene_path}: {error}")
        return repository.fail_compile(
            task_id,
            token,
            code="scene_write_failed",
            message="Unable to atomically persist and verify scene JSON.",
            transient=True,
            retry_delay_seconds=DEFAULT_RETRY_DELAY_SECONDS,
            now=now,
        )

    completed = repository.complete_compile(task_id, token, now=now)
    if completed:
        log.info(f"{task_id}: compiling -> done")
    return completed


async def run_task_manager_iteration(repository, provider=None, *, now=None):
    """Run one bounded startup/poll/recovery iteration."""
    worked = False
    if repository.promote_next_new(now=now) is not None:
        worked = True
    if repository.promote_next_generated(now=now) is not None:
        worked = True

    generation_task = repository.claim_next(now=now)
    if generation_task is not None:
        worked = True
        await handle_ready_to_generate(
            repository,
            generation_task,
            provider=provider,
            now=now,
        )

    compile_task = repository.claim_next_compile(now=now)
    if compile_task is not None:
        worked = True
        await handle_ready_to_compile(repository, compile_task, now=now)
    return worked


def _default_worker_id():
    return "{}:{}:{}".format(
        socket.gethostname(),
        os.getpid(),
        uuid.uuid4().hex[:12],
    )


async def run_task_manager(
    collection,
    *,
    provider=None,
    repository=None,
    worker_id=None,
    poll_interval_seconds=DEFAULT_POLL_INTERVAL_SECONDS,
):
    """Continuously sweep MongoDB; Change Streams are not the source of truth."""
    task_repository = repository or TaskRepository(
        collection,
        worker_id=worker_id or _default_worker_id(),
    )
    task_repository.ensure_indexes()
    log.info("task polling and recovery loop started")
    while True:
        worked = False
        try:
            worked = await run_task_manager_iteration(task_repository, provider=provider)
        except Exception as error:
            # A claimed task remains leased and becomes reclaimable after expiry.
            log.error(f"Task polling iteration failed: {error}")
        if not worked:
            await asyncio.sleep(poll_interval_seconds)
