"""Provider boundary for story generation.

The default provider is intentionally local and deterministic.  Network-backed
providers can implement the same small interface later without coupling task
state transitions to an SDK.
"""

from copy import deepcopy
from dataclasses import dataclass

from core.story_contract import build_deterministic_metadata_draft


class GatewayProviderError(RuntimeError):
    """Safe base error raised by a configured generation provider."""


class GatewayProviderTransientError(GatewayProviderError):
    """A timeout or transport failure that can be retried under a new lease."""


class GatewayProviderPermanentError(GatewayProviderError):
    """A provider/configuration failure that retrying unchanged cannot fix."""


class GatewayProviderOutputError(GatewayProviderError):
    """A bounded provider response that is not valid contract JSON."""


@dataclass(frozen=True)
class GatewayOutput:
    scene: dict
    story_metadata: dict


class GatewayProvider:
    """Minimal provider boundary implemented by local and future LLM adapters."""

    def generate_metadata_draft(self, story_id, story_request, ui=None):
        raise NotImplementedError

    def generate_scene(self, scene_id, story_context, ui=None):
        raise NotImplementedError

    def generate(self, scene_id, story_context, ui=None):
        """Compatibility adapter for the first Gateway contract revision."""
        return GatewayOutput(
            scene=self.generate_scene(scene_id, story_context, ui=ui),
            story_metadata=deepcopy(story_context["story_metadata"]),
        )


class DeterministicTemplateProvider(GatewayProvider):
    """Generate a stable playable scene without network or paid API calls."""

    def generate_metadata_draft(self, story_id, story_request, ui=None):
        return build_deterministic_metadata_draft(story_request)

    def generate_scene(self, scene_id, story_context, ui=None):
        request = story_context["story_request"]
        metadata = deepcopy(story_context["story_metadata"])
        assets = {asset["asset_id"]: asset for asset in request["assets"]}
        cast = metadata["cast"]
        characters = {
            member["character_id"]: member["display_name"]
            for member in cast
        }

        dialogue = []
        backgrounds = story_context["allowed_background_resources"]
        if backgrounds:
            dialogue.append({"type": "scene", "target": backgrounds[0]})

        visible = cast[:2]
        if len(visible) == 1:
            transforms = ({"slot": "center", "yalign": 0.0},)
        else:
            transforms = (
                {"slot": "left", "yalign": 0.0},
                {"slot": "right", "yalign": 0.0, "flip": True},
            )
        for member, transform in zip(visible, transforms):
            dialogue.append(
                {
                    "type": "show",
                    "target": assets[member["asset_id"]]["resource"],
                    "transform": transform,
                }
            )

        previous_choice = story_context.get("previous_choice")
        synopsis = metadata["synopsis"] or "The story begins."
        dialogue.append(
            {
                "type": "line",
                "speaker": visible[0]["character_id"],
                "text": synopsis,
            }
        )
        if len(visible) == 1 and isinstance(previous_choice, dict):
            dialogue.append(
                {
                    "type": "line",
                    "speaker": visible[0]["character_id"],
                    "text": "I chose: {}".format(previous_choice["option_text"]),
                }
            )
        if len(visible) > 1:
            continuation = "Then we should decide what happens next."
            if isinstance(previous_choice, dict):
                continuation = "We chose: {}".format(previous_choice["option_text"])
            dialogue.append(
                {
                    "type": "line",
                    "speaker": visible[1]["character_id"],
                    "text": continuation,
                }
            )
        dialogue.extend(
            [
                {"type": "transition", "effect": "dissolve"},
                {"type": "return"},
            ]
        )

        scene = {
            "schema_version": 1,
            "scene_id": str(scene_id),
            "name": metadata["title"],
            "metadata": {"source": "deterministic_template_gateway"},
            "characters": characters,
            "dialogue": dialogue,
        }
        if ui is not None:
            scene["ui"] = deepcopy(ui)
        return scene
