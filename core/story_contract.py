"""Strict, dependency-free contracts for story requests and metadata v1."""

from copy import deepcopy
import json
import math
import re


STORY_GENRES = {
    "adventure",
    "drama",
    "fantasy",
    "science_fiction",
    "mystery",
    "romance",
    "slice_of_life",
    "horror",
}
STORY_TONES = {"light", "balanced", "melancholic", "tense", "hopeful"}
STORY_LENGTHS = {"short", "medium", "long"}
STORY_PACING = {"dynamic", "measured", "slow_burn"}
ASSET_CATEGORIES = {"characters", "locations"}

REQUEST_FIELDS = {
    "version",
    "mode",
    "genres",
    "wishes",
    "assets",
    "tone",
    "setting",
    "length",
    "pacing",
    "title_seed",
    "cast_asset_ids",
}
REQUEST_REQUIRED_FIELDS = {"version", "mode", "genres", "wishes", "assets"}
ADVANCED_FIELDS = {
    "tone",
    "setting",
    "length",
    "pacing",
    "title_seed",
    "cast_asset_ids",
}
ASSET_FIELDS = {
    "asset_id",
    "category",
    "title",
    "tags",
    "variant_id",
    "resource",
    "description",
    "card_summary",
    "ai_profile",
    "pose_id",
    "outfit_id",
    "image_name",
}
ASSET_REQUIRED_FIELDS = {
    "asset_id",
    "category",
    "title",
    "tags",
    "variant_id",
    "resource",
    "description",
}
AI_PROFILE_FIELDS = {
    "characters": {
        "visual_identity": str,
        "temperament": str,
        "body_language": str,
        "scene_affordances": list,
        "continuity_rules": list,
        "avoid": list,
    },
    "locations": {
        "layout": str,
        "lighting": str,
        "atmosphere": str,
        "scene_affordances": list,
        "interactive_landmarks": list,
        "continuity_rules": list,
        "avoid": list,
    },
}

METADATA_FIELDS = {"schema_version", "story_id", "title", "synopsis", "cast", "ui"}
METADATA_DRAFT_FIELDS = {"title", "synopsis", "cast"}
CAST_FIELDS = {"character_id", "display_name", "asset_id"}
UI_FIELDS = {"theme_id", "palette_id", "font_pack_id"}
UI_IDENTIFIER_PATTERN = re.compile(r"^[a-z][a-z0-9]*(?:[_-][a-z0-9]+)*$")

MAX_IDENTIFIER = 256
MAX_ASSETS = 256
MAX_TAGS = 64
MAX_CAST = 64
MAX_WISHES = 4000
MAX_DESCRIPTION = 500
MAX_CARD_SUMMARY = 240
MAX_PROFILE_TEXT = 1000
MAX_PROFILE_LIST = 16
MAX_UI_IDENTIFIER = 64
MAX_CONTEXT_BYTES = 512 * 1024


class StoryRequestError(ValueError):
    """A stable validation error for an untrusted client story request."""


class StoryMetadataError(ValueError):
    """A stable validation error for generated story metadata."""


class StoryContextError(ValueError):
    """A stable validation error for persisted story context."""


def _fail(error_type, path, message):
    raise error_type(f"{path}: {message}")


def _require_object(value, required, allowed, path, error_type):
    if not isinstance(value, dict):
        _fail(error_type, path, "must be an object")
    missing = required - set(value)
    unknown = set(value) - allowed
    if missing:
        _fail(error_type, path, "missing fields: " + ", ".join(sorted(missing)))
    if unknown:
        _fail(error_type, path, "unsupported fields: " + ", ".join(sorted(unknown)))


def _bounded_string(value, path, maximum, error_type, *, nonempty=True):
    if not isinstance(value, str) or len(value) > maximum:
        _fail(error_type, path, f"must be a string up to {maximum} characters")
    if nonempty and not value.strip():
        _fail(error_type, path, "must be a non-empty string")


def _unique_string_list(value, path, maximum_items, error_type, *, allowed=None):
    if not isinstance(value, list) or len(value) > maximum_items:
        _fail(error_type, path, f"must be an array of at most {maximum_items} strings")
    seen = set()
    for index, item in enumerate(value):
        _bounded_string(item, f"{path}[{index}]", MAX_IDENTIFIER, error_type)
        if allowed is not None and item not in allowed:
            _fail(error_type, f"{path}[{index}]", "is unsupported")
        if item in seen:
            _fail(error_type, f"{path}[{index}]", "must be unique")
        seen.add(item)
    return seen


def _validate_enum(value, allowed, path, error_type):
    if not isinstance(value, str) or value not in allowed:
        _fail(error_type, path, "is unsupported")


def _validate_json_safe(value, path, error_type):
    """Reject values that Mongo can store but JSON scene tooling cannot reproduce."""
    stack = [(value, path)]
    while stack:
        item, item_path = stack.pop()
        if item is None or isinstance(item, (str, bool, int)):
            continue
        if isinstance(item, float):
            if not math.isfinite(item):
                _fail(error_type, item_path, "must be JSON-safe")
            continue
        if isinstance(item, list):
            stack.extend((child, f"{item_path}[{index}]") for index, child in enumerate(item))
            continue
        if isinstance(item, dict):
            for key, child in item.items():
                if not isinstance(key, str):
                    _fail(error_type, item_path, "object keys must be strings")
                stack.append((child, f"{item_path}.{key}"))
            continue
        _fail(error_type, item_path, "must be JSON-safe")


def _validate_ui(ui, path, error_type):
    _require_object(ui, set(), UI_FIELDS, path, error_type)
    for field, identifier in ui.items():
        if (
            not isinstance(identifier, str)
            or len(identifier) > MAX_UI_IDENTIFIER
            or UI_IDENTIFIER_PATTERN.fullmatch(identifier) is None
        ):
            _fail(error_type, f"{path}.{field}", "must be a lowercase bounded identifier")


def _validate_ai_profile(profile, category, path):
    expected = AI_PROFILE_FIELDS[category]
    _require_object(profile, set(expected), set(expected), path, StoryRequestError)
    for field, expected_type in expected.items():
        value = profile[field]
        if expected_type is str:
            _bounded_string(value, f"{path}.{field}", MAX_PROFILE_TEXT, StoryRequestError)
        else:
            _unique_string_list(
                value,
                f"{path}.{field}",
                MAX_PROFILE_LIST,
                StoryRequestError,
            )


def _validate_asset(asset, index):
    path = f"$.assets[{index}]"
    _require_object(asset, ASSET_REQUIRED_FIELDS, ASSET_FIELDS, path, StoryRequestError)
    for field in ("asset_id", "title", "variant_id", "resource"):
        _bounded_string(asset[field], f"{path}.{field}", MAX_IDENTIFIER, StoryRequestError)
    _validate_enum(asset["category"], ASSET_CATEGORIES, f"{path}.category", StoryRequestError)
    _unique_string_list(asset["tags"], f"{path}.tags", MAX_TAGS, StoryRequestError)
    _bounded_string(
        asset["description"],
        f"{path}.description",
        MAX_DESCRIPTION,
        StoryRequestError,
    )
    if "card_summary" in asset:
        _bounded_string(
            asset["card_summary"],
            f"{path}.card_summary",
            MAX_CARD_SUMMARY,
            StoryRequestError,
        )
    for field in ("pose_id", "outfit_id", "image_name"):
        if field in asset:
            _bounded_string(asset[field], f"{path}.{field}", MAX_IDENTIFIER, StoryRequestError)
    if "image_name" in asset and asset["image_name"] != asset["resource"]:
        _fail(StoryRequestError, f"{path}.image_name", "must match resource")
    if "ai_profile" in asset:
        _validate_ai_profile(asset["ai_profile"], asset["category"], f"{path}.ai_profile")


def validate_story_request_v1(value):
    """Validate the exact request emitted by the current Ren'Py story builder."""
    _validate_json_safe(value, "$", StoryRequestError)
    _require_object(value, REQUEST_REQUIRED_FIELDS, REQUEST_FIELDS, "$", StoryRequestError)
    if not isinstance(value["version"], int) or isinstance(value["version"], bool) or value["version"] != 1:
        _fail(StoryRequestError, "$.version", "must be integer 1")
    _validate_enum(value["mode"], {"basic", "advanced"}, "$.mode", StoryRequestError)
    if value["mode"] == "basic" and ADVANCED_FIELDS & set(value):
        _fail(StoryRequestError, "$", "basic mode cannot contain advanced fields")
    _unique_string_list(value["genres"], "$.genres", len(STORY_GENRES), StoryRequestError, allowed=STORY_GENRES)
    _bounded_string(value["wishes"], "$.wishes", MAX_WISHES, StoryRequestError, nonempty=False)
    if not value["genres"] and not value["wishes"].strip():
        _fail(StoryRequestError, "$", "genres or wishes must be provided")
    if not isinstance(value["assets"], list) or not 1 <= len(value["assets"]) <= MAX_ASSETS:
        _fail(StoryRequestError, "$.assets", f"must contain between 1 and {MAX_ASSETS} assets")
    asset_ids = set()
    resources = set()
    character_ids = set()
    for index, asset in enumerate(value["assets"]):
        _validate_asset(asset, index)
        if asset["asset_id"] in asset_ids:
            _fail(StoryRequestError, f"$.assets[{index}].asset_id", "must be unique")
        if asset["resource"] in resources:
            _fail(StoryRequestError, f"$.assets[{index}].resource", "must be unique")
        asset_ids.add(asset["asset_id"])
        resources.add(asset["resource"])
        if asset["category"] == "characters":
            character_ids.add(asset["asset_id"])
    if not character_ids:
        _fail(StoryRequestError, "$.assets", "must include at least one character asset")

    if "tone" in value:
        _validate_enum(value["tone"], STORY_TONES, "$.tone", StoryRequestError)
    if "setting" in value:
        _bounded_string(
            value["setting"], "$.setting", MAX_WISHES, StoryRequestError, nonempty=False
        )
    if "length" in value:
        _validate_enum(value["length"], STORY_LENGTHS, "$.length", StoryRequestError)
    if "pacing" in value:
        _validate_enum(value["pacing"], STORY_PACING, "$.pacing", StoryRequestError)
    if "title_seed" in value:
        _bounded_string(
            value["title_seed"],
            "$.title_seed",
            MAX_IDENTIFIER,
            StoryRequestError,
            nonempty=False,
        )
    if "cast_asset_ids" in value:
        cast_ids = _unique_string_list(
            value["cast_asset_ids"], "$.cast_asset_ids", MAX_CAST, StoryRequestError
        )
        if not cast_ids:
            _fail(StoryRequestError, "$.cast_asset_ids", "must not be empty when present")
        if not cast_ids <= character_ids:
            _fail(StoryRequestError, "$.cast_asset_ids", "must reference exported character assets")
    return deepcopy(value)


def validate_story_metadata_v1(value, allowed_asset_ids=None):
    """Validate and copy the strict metadata v1 contract used by Ren'Py."""
    _validate_json_safe(value, "$", StoryMetadataError)
    _require_object(value, METADATA_FIELDS - {"ui"}, METADATA_FIELDS, "$", StoryMetadataError)
    if not isinstance(value["schema_version"], int) or isinstance(value["schema_version"], bool) or value["schema_version"] != 1:
        _fail(StoryMetadataError, "$.schema_version", "must be integer 1")
    _bounded_string(value["story_id"], "$.story_id", MAX_IDENTIFIER, StoryMetadataError)
    _bounded_string(value["title"], "$.title", MAX_IDENTIFIER, StoryMetadataError)
    _bounded_string(value["synopsis"], "$.synopsis", MAX_WISHES, StoryMetadataError, nonempty=False)
    cast = value["cast"]
    if not isinstance(cast, list) or not 1 <= len(cast) <= MAX_CAST:
        _fail(StoryMetadataError, "$.cast", f"must contain between 1 and {MAX_CAST} members")
    seen = set()
    allowed = set(allowed_asset_ids) if allowed_asset_ids is not None else None
    for index, member in enumerate(cast):
        path = f"$.cast[{index}]"
        _require_object(member, CAST_FIELDS, CAST_FIELDS, path, StoryMetadataError)
        for field in CAST_FIELDS:
            _bounded_string(member[field], f"{path}.{field}", MAX_IDENTIFIER, StoryMetadataError)
        if member["character_id"] in seen:
            _fail(StoryMetadataError, f"{path}.character_id", "must be unique")
        if allowed is not None and member["asset_id"] not in allowed:
            _fail(StoryMetadataError, f"{path}.asset_id", "is not in the request asset catalog")
        seen.add(member["character_id"])
    if "ui" in value:
        _validate_ui(value["ui"], "$.ui", StoryMetadataError)
    return deepcopy(value)


def validate_story_metadata_draft(value, character_asset_ids):
    """Validate the provider-owned portion of story metadata.

    ``story_id`` and ``ui`` deliberately do not belong to this contract. They
    are trusted orchestration inputs and are added only after this validation.
    """
    _validate_json_safe(value, "$", StoryMetadataError)
    _require_object(
        value,
        METADATA_DRAFT_FIELDS,
        METADATA_DRAFT_FIELDS,
        "$",
        StoryMetadataError,
    )
    full = {
        "schema_version": 1,
        "story_id": "draft",
        "title": value["title"],
        "synopsis": value["synopsis"],
        "cast": value["cast"],
    }
    validated = validate_story_metadata_v1(full, character_asset_ids)
    return {
        "title": validated["title"],
        "synopsis": validated["synopsis"],
        "cast": validated["cast"],
    }


def _default_title(request):
    if request.get("title_seed"):
        return request["title_seed"].strip()
    if request["genres"]:
        return request["genres"][0].replace("_", " ").title()
    return "New Story"


def _default_synopsis(request):
    if request["wishes"].strip():
        return request["wishes"].strip()
    genres = ", ".join(item.replace("_", " ") for item in request["genres"])
    return f"A story shaped by {genres}."


def build_deterministic_metadata_draft(story_request):
    """Return the local provider's stable metadata-owned fields."""
    request = validate_story_request_v1(story_request)
    assets_by_id = {asset["asset_id"]: asset for asset in request["assets"]}
    character_assets = [
        asset for asset in request["assets"] if asset["category"] == "characters"
    ]
    selected_ids = request.get("cast_asset_ids") or [
        asset["asset_id"] for asset in character_assets
    ]
    return {
        "title": _default_title(request),
        "synopsis": _default_synopsis(request),
        "cast": [
            {
                "character_id": asset_id,
                "display_name": assets_by_id[asset_id]["title"],
                "asset_id": asset_id,
            }
            for asset_id in selected_ids
        ],
    }


def validate_story_id(story_id):
    _bounded_string(story_id, "$.story_id", MAX_IDENTIFIER, StoryContextError)
    return story_id


def validate_story_ui(ui):
    if ui is None:
        return None
    _validate_ui(ui, "$.ui", StoryContextError)
    return deepcopy(ui)


def build_story_context(story_id, story_request, ui=None, metadata_draft=None):
    """Build a durable JSON-safe context once, before any provider is called."""
    validate_story_id(story_id)
    request = validate_story_request_v1(story_request)
    trusted_ui = validate_story_ui(ui)

    assets_by_id = {asset["asset_id"]: asset for asset in request["assets"]}
    character_assets = [asset for asset in request["assets"] if asset["category"] == "characters"]
    character_asset_ids = {asset["asset_id"] for asset in character_assets}
    if metadata_draft is None:
        metadata_draft = build_deterministic_metadata_draft(request)
    draft = validate_story_metadata_draft(metadata_draft, character_asset_ids)
    metadata = {
        "schema_version": 1,
        "story_id": story_id,
        "title": draft["title"],
        "synopsis": draft["synopsis"],
        "cast": draft["cast"],
    }
    if trusted_ui is not None:
        metadata["ui"] = trusted_ui
    try:
        metadata = validate_story_metadata_v1(metadata, character_asset_ids)
    except StoryMetadataError as error:
        raise StoryContextError(str(error)) from error

    context = {
        "schema_version": 1,
        "story_id": story_id,
        "story_request": request,
        "story_metadata": metadata,
        "ui": trusted_ui if trusted_ui is not None else {},
        "allowed_background_resources": [
            asset["resource"] for asset in request["assets"] if asset["category"] == "locations"
        ],
        "allowed_character_resources": [
            asset["resource"] for asset in character_assets
        ],
    }
    return validate_story_context(context)


def validate_story_context(value):
    """Validate persisted context before it is reused by a successor task."""
    try:
        _validate_json_safe(value, "$", StoryContextError)
        _require_object(
            value,
            {
                "schema_version",
                "story_id",
                "story_request",
                "story_metadata",
                "ui",
                "allowed_background_resources",
                "allowed_character_resources",
            },
            {
                "schema_version",
                "story_id",
                "story_request",
                "story_metadata",
                "ui",
                "allowed_background_resources",
                "allowed_character_resources",
            },
            "$",
            StoryContextError,
        )
        if value["schema_version"] != 1 or isinstance(value["schema_version"], bool):
            _fail(StoryContextError, "$.schema_version", "must be integer 1")
        _bounded_string(value["story_id"], "$.story_id", MAX_IDENTIFIER, StoryContextError)
        request = validate_story_request_v1(value["story_request"])
        character_asset_ids = {
            asset["asset_id"]
            for asset in request["assets"]
            if asset["category"] == "characters"
        }
        metadata = validate_story_metadata_v1(
            value["story_metadata"],
            character_asset_ids,
        )
        if metadata["story_id"] != value["story_id"]:
            _fail(StoryContextError, "$.story_metadata.story_id", "must match story_id")
        _validate_ui(value["ui"], "$.ui", StoryContextError)
        expected_ui = value["ui"]
        if metadata.get("ui", {}) != expected_ui:
            _fail(StoryContextError, "$.story_metadata.ui", "must match context ui")
        requested_cast_ids = request.get("cast_asset_ids")
        if requested_cast_ids is not None:
            actual_cast_ids = [member["asset_id"] for member in metadata["cast"]]
            if actual_cast_ids != requested_cast_ids:
                _fail(
                    StoryContextError,
                    "$.story_metadata.cast",
                    "must use the requested cast assets in order",
                )
        expected_backgrounds = [
            asset["resource"] for asset in request["assets"] if asset["category"] == "locations"
        ]
        expected_characters = [
            asset["resource"] for asset in request["assets"] if asset["category"] == "characters"
        ]
        if value["allowed_background_resources"] != expected_backgrounds:
            _fail(StoryContextError, "$.allowed_background_resources", "must match request assets")
        if value["allowed_character_resources"] != expected_characters:
            _fail(StoryContextError, "$.allowed_character_resources", "must match request assets")
        raw = json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(raw) > MAX_CONTEXT_BYTES:
            _fail(StoryContextError, "$", "exceeds raw byte limit")
    except (StoryRequestError, StoryMetadataError) as error:
        raise StoryContextError(str(error)) from error
    return deepcopy(value)
