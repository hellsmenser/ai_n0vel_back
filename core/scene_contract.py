"""Dependency-free mirror of the current Ren'Py scene contract v1."""

import json
import math
import re

BACKGROUND_IMAGES = {"bg_forest", "bg_tavern_interior"}
CHARACTER_IMAGES = {
    "lira neutral", "lira sad", "lira angry", "lira smile",
    "kael neutral", "kael serious", "kael tired",
}
ALLOWED_ROOT_KEYS = {"schema_version", "scene_id", "name", "metadata", "ui", "characters", "dialogue"}
ALLOWED_UI_KEYS = {"theme_id", "palette_id", "font_pack_id"}
ALLOWED_ACTION_TYPES = {
    "line", "scene", "show", "animate", "transition", "pause", "jump", "return", "choice",
}
CHARACTER_SLOTS = {"far_left", "left", "center", "right", "far_right"}
MAX_DIALOGUE_ACTIONS = 500
MAX_CHARACTERS = 64
MAX_IDENTIFIER_LENGTH = 256
MAX_UI_IDENTIFIER_LENGTH = 64
MAX_TEXT_LENGTH = 4000
MAX_CHOICE_TEXT_LENGTH = 500
MAX_CHOICE_OPTIONS = 6
MAX_CHOICE_IDENTIFIER_LENGTH = 64
MAX_GENERIC_STRING_LENGTH = 4096
MAX_SCENE_DEPTH = 20
MAX_SCENE_NODES = 10000
MAX_SCENE_RAW_BYTES = 1024 * 1024
PRODUCTION_JUMP_LABELS = {"next_scene"}
JSON_INDENT = 2
JSON_SEPARATORS = (",", ": ")
UI_IDENTIFIER_PATTERN = re.compile(r"^[a-z][a-z0-9]*(?:[_-][a-z0-9]+)*$")
CHOICE_IDENTIFIER_PATTERN = UI_IDENTIFIER_PATTERN


class SceneContractError(ValueError):
    """A stable, user-safe contract validation error."""


def _fail(message):
    raise SceneContractError(message)


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _scan_scene_limits(root):
    """Iteratively apply the same structural limits as the Ren'Py client."""
    stack = [(root, "$", 1)]
    nodes = 0
    while stack:
        value, path, depth = stack.pop()
        nodes += 1
        if nodes > MAX_SCENE_NODES:
            _fail("scene exceeds node limit")
        if depth > MAX_SCENE_DEPTH:
            _fail("scene exceeds nesting depth")
        if isinstance(value, str):
            if len(value) > MAX_GENERIC_STRING_LENGTH:
                _fail(f"{path} string exceeds length limit")
        elif isinstance(value, list):
            for index in range(len(value) - 1, -1, -1):
                stack.append((value[index], f"{path}[{index}]", depth + 1))
        elif isinstance(value, dict):
            for key, item in value.items():
                if not isinstance(key, str):
                    _fail(f"{path} object key must be a string")
                if len(key) > MAX_GENERIC_STRING_LENGTH:
                    _fail(f"{path} object key exceeds length limit")
                stack.append((item, f"{path}.{key}", depth + 1))


def _require_keys(value, required, allowed, path):
    if not isinstance(value, dict):
        _fail(f"{path} must be an object")
    missing = required - set(value)
    unknown = set(value) - allowed
    if missing:
        _fail(f"{path} missing fields: {', '.join(sorted(missing))}")
    if unknown:
        _fail(f"{path} has unsupported fields: {', '.join(sorted(unknown))}")


def _validate_identifier(value, path):
    if not isinstance(value, str) or not value or len(value) > MAX_IDENTIFIER_LENGTH:
        _fail(f"{path} must be a non-empty string up to {MAX_IDENTIFIER_LENGTH} characters")


def _validate_ui(ui):
    _require_keys(ui, set(), ALLOWED_UI_KEYS, "scene.ui")
    for key, value in ui.items():
        if (
            not isinstance(value, str)
            or len(value) > MAX_UI_IDENTIFIER_LENGTH
            or UI_IDENTIFIER_PATTERN.fullmatch(value) is None
        ):
            _fail(
                f"scene.ui.{key} must be a lowercase identifier up to "
                f"{MAX_UI_IDENTIFIER_LENGTH} characters"
            )


def _validate_choice_identifier(value, path):
    if (
        not isinstance(value, str)
        or len(value) > MAX_CHOICE_IDENTIFIER_LENGTH
        or CHOICE_IDENTIFIER_PATTERN.fullmatch(value) is None
    ):
        _fail(
            f"{path} must be a lowercase identifier up to "
            f"{MAX_CHOICE_IDENTIFIER_LENGTH} characters"
        )


def _validate_resource_target(value, path, resources, message):
    _validate_identifier(value, path)
    if value not in resources:
        _fail(message)


def _validate_transform(transform, path):
    _require_keys(transform, set(), {"slot", "xalign", "yalign", "alpha", "flip"}, path)
    if "slot" in transform and "xalign" in transform:
        _fail(f"{path}.slot and {path}.xalign are mutually exclusive")
    if "slot" in transform and (
        not isinstance(transform["slot"], str) or transform["slot"] not in CHARACTER_SLOTS
    ):
        _fail(f"{path}.slot must be a supported character slot")
    for key in ("xalign", "yalign", "alpha"):
        if key in transform and not _is_number(transform[key]):
            _fail(f"{path}.{key} must be finite numeric")
    if "flip" in transform and not isinstance(transform["flip"], bool):
        _fail(f"{path}.flip must be boolean")


def _validate_action(action, index, characters, background_images, character_images):
    path = f"dialogue[{index}]"
    if not isinstance(action, dict):
        _fail(f"{path} must be an object")
    action_type = action.get("type")
    if not isinstance(action_type, str) or not action_type:
        _fail(f"{path}.type must be a non-empty string")
    if action_type not in ALLOWED_ACTION_TYPES:
        _fail(f"{path}.type is unsupported")
    common = {"type", "metadata"}
    if action_type == "line":
        _require_keys(action, {"type", "speaker", "text"}, common | {"speaker", "text"}, path)
        _validate_identifier(action["speaker"], f"{path}.speaker")
        if action["speaker"] not in characters:
            _fail(f"{path}.speaker is not declared")
        if not isinstance(action["text"], str) or len(action["text"]) > MAX_TEXT_LENGTH:
            _fail(f"{path}.text must be a string up to {MAX_TEXT_LENGTH} characters")
    elif action_type == "scene":
        _require_keys(action, {"type", "target"}, common | {"target"}, path)
        _validate_resource_target(
            action["target"], f"{path}.target", background_images,
            f"{path}.target is not a supported background",
        )
    elif action_type == "show":
        _require_keys(action, {"type", "target"}, common | {"target", "transform"}, path)
        _validate_resource_target(
            action["target"], f"{path}.target", character_images,
            f"{path}.target is not a supported character image",
        )
        if "transform" in action:
            _validate_transform(action["transform"], f"{path}.transform")
    elif action_type == "animate":
        _require_keys(action, {"type", "target", "effect"}, common | {"target", "effect"}, path)
        _validate_resource_target(
            action["target"], f"{path}.target", character_images,
            f"{path}.target is not a supported character image",
        )
        effect = action["effect"]
        _require_keys(effect, {"type"}, {"type", "xoffset", "duration", "repeat"}, f"{path}.effect")
        _validate_identifier(effect["type"], f"{path}.effect.type")
        if effect["type"] != "shake":
            _fail(f"{path}.effect.type is unsupported")
        if "xoffset" in effect and (not _is_number(effect["xoffset"]) or not 1 <= effect["xoffset"] <= 200):
            _fail(f"{path}.effect.xoffset must be a number from 1 to 200")
        if "duration" in effect and (not _is_number(effect["duration"]) or not 0 < effect["duration"] <= 2):
            _fail(f"{path}.effect.duration must be a number from 0 to 2")
        if "repeat" in effect and (not isinstance(effect["repeat"], int) or isinstance(effect["repeat"], bool) or not 1 <= effect["repeat"] <= 20):
            _fail(f"{path}.effect.repeat must be an integer from 1 to 20")
    elif action_type == "transition":
        _require_keys(action, {"type", "effect"}, common | {"effect"}, path)
        _validate_identifier(action["effect"], f"{path}.effect")
        if action["effect"] not in {"fade", "dissolve"}:
            _fail(f"{path}.effect is unsupported")
    elif action_type == "pause":
        _require_keys(action, {"type", "duration"}, common | {"duration"}, path)
        if not _is_number(action["duration"]) or not 0 <= action["duration"] <= 60:
            _fail(f"{path}.duration must be a number from 0 to 60")
    elif action_type == "jump":
        _require_keys(action, {"type", "target"}, common | {"target"}, path)
        _validate_identifier(action["target"], f"{path}.target")
        if action["target"] not in PRODUCTION_JUMP_LABELS:
            _fail(f"{path}.target is not an approved production label")
    elif action_type == "choice":
        _require_keys(
            action,
            {"type", "choice_id", "options"},
            common | {"choice_id", "options"},
            path,
        )
        _validate_choice_identifier(action["choice_id"], f"{path}.choice_id")
        options = action["options"]
        if not isinstance(options, list) or not 2 <= len(options) <= MAX_CHOICE_OPTIONS:
            _fail(f"{path}.options must contain from 2 to {MAX_CHOICE_OPTIONS} options")
        option_ids = set()
        for option_index, option in enumerate(options):
            option_path = f"{path}.options[{option_index}]"
            _require_keys(option, {"id", "text"}, {"id", "text"}, option_path)
            _validate_choice_identifier(option["id"], f"{option_path}.id")
            if option["id"] in option_ids:
                _fail(f"{path}.options IDs must be unique")
            option_ids.add(option["id"])
            text = option["text"]
            if (
                not isinstance(text, str)
                or not text.strip()
                or len(text) > MAX_CHOICE_TEXT_LENGTH
            ):
                _fail(
                    f"{option_path}.text must be a non-empty string up to "
                    f"{MAX_CHOICE_TEXT_LENGTH} characters"
                )
    else:
        _require_keys(action, {"type"}, common, path)
    if "metadata" in action and not isinstance(action["metadata"], dict):
        _fail(f"{path}.metadata must be an object")


def validate_scene_v1(scene, background_images=None, character_images=None):
    """Validate and return a v1 scene, or raise ``SceneContractError``."""
    backgrounds = BACKGROUND_IMAGES if background_images is None else _validate_resource_set(
        background_images, "background_images"
    )
    characters_resources = CHARACTER_IMAGES if character_images is None else _validate_resource_set(
        character_images, "character_images"
    )
    _scan_scene_limits(scene)
    _require_keys(scene, {"schema_version", "scene_id", "characters", "dialogue"}, ALLOWED_ROOT_KEYS, "scene")
    if not isinstance(scene["schema_version"], int) or isinstance(scene["schema_version"], bool) or scene["schema_version"] != 1:
        _fail("scene.schema_version must be integer 1")
    _validate_identifier(scene["scene_id"], "scene.scene_id")
    if "name" in scene and not isinstance(scene["name"], str):
        _fail("scene.name must be a string")
    if "metadata" in scene and not isinstance(scene["metadata"], dict):
        _fail("scene.metadata must be an object")
    if "ui" in scene:
        _validate_ui(scene["ui"])
    characters = scene["characters"]
    if not isinstance(characters, dict) or len(characters) > MAX_CHARACTERS:
        _fail(f"scene.characters must contain at most {MAX_CHARACTERS} entries")
    for key, value in characters.items():
        _validate_identifier(key, "scene.characters key")
        if not isinstance(value, str) or not value or len(value) > MAX_IDENTIFIER_LENGTH:
            _fail("scene.characters values must be non-empty strings up to 256 characters")
    dialogue = scene["dialogue"]
    if not isinstance(dialogue, list) or len(dialogue) > MAX_DIALOGUE_ACTIONS:
        _fail(f"scene.dialogue must contain at most {MAX_DIALOGUE_ACTIONS} actions")
    for index, action in enumerate(dialogue):
        _validate_action(action, index, characters, backgrounds, characters_resources)
    choice_indexes = [
        index
        for index, action in enumerate(dialogue)
        if isinstance(action, dict) and action.get("type") == "choice"
    ]
    if len(choice_indexes) > 1:
        _fail("scene.dialogue must contain at most one choice action")
    if choice_indexes and choice_indexes[0] != len(dialogue) - 1:
        _fail("scene.dialogue choice action must be terminal")
    return scene


def _validate_resource_set(resources, path):
    if not isinstance(resources, (set, frozenset, list, tuple)):
        _fail(f"{path} must be a collection of resource identifiers")
    trusted = set()
    for resource in resources:
        _validate_identifier(resource, path)
        trusted.add(resource)
    return trusted


def serialize_scene_v1(scene, background_images=None, character_images=None):
    """Return the sole publish representation or raise ``SceneContractError``."""
    validate_scene_v1(
        scene,
        background_images=background_images,
        character_images=character_images,
    )
    try:
        raw_bytes = json.dumps(
            scene,
            ensure_ascii=False,
            allow_nan=False,
            indent=JSON_INDENT,
            separators=JSON_SEPARATORS,
        ).encode("utf-8")
    except (TypeError, ValueError) as error:
        raise SceneContractError("scene is not JSON serializable") from error
    if len(raw_bytes) > MAX_SCENE_RAW_BYTES:
        _fail("serialized scene exceeds raw byte limit")
    return raw_bytes
