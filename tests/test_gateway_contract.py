import unittest
from copy import deepcopy

from core.gateway import DeterministicTemplateProvider
from core.scene_contract import SceneContractError, validate_scene_v1
from core.story_contract import (
    StoryMetadataError,
    StoryRequestError,
    StoryContextError,
    build_story_context,
    validate_story_context,
    validate_story_metadata_v1,
    validate_story_request_v1,
)


def make_story_request():
    return {
        "version": 1,
        "mode": "advanced",
        "genres": ["mystery"],
        "wishes": "A quiet investigation at dusk.",
        "tone": "melancholic",
        "setting": "A coastal town",
        "length": "short",
        "pacing": "measured",
        "title_seed": "Salt Memory",
        "cast_asset_ids": ["akari"],
        "assets": [
            {
                "asset_id": "akari",
                "category": "characters",
                "title": "Акари",
                "tags": ["athletic", "direct"],
                "variant_id": "constructed",
                "resource": "akari casual neutral",
                "description": "Прямая и энергичная героиня.",
                "pose_id": "neutral",
                "outfit_id": "casual",
                "image_name": "akari casual neutral",
            },
            {
                "asset_id": "coast",
                "category": "locations",
                "title": "Берег",
                "tags": ["coastal", "windy"],
                "variant_id": "dusk",
                "resource": "bg coastal overlook dusk",
                "description": "Ветреный берег в сумерках.",
            },
        ],
    }


class StoryRequestContractTests(unittest.TestCase):
    def test_accepts_current_client_shape_without_aliasing(self):
        request = make_story_request()

        trusted = validate_story_request_v1(request)
        request["assets"][0]["resource"] = "mutated"

        self.assertEqual(trusted["assets"][0]["resource"], "akari casual neutral")

    def test_rejects_unknown_fields_and_invalid_client_limits(self):
        cases = []
        unknown = make_story_request()
        unknown["future"] = True
        cases.append(unknown)
        empty = make_story_request()
        empty["genres"] = []
        empty["wishes"] = "   "
        cases.append(empty)
        oversized = make_story_request()
        oversized["wishes"] = "x" * 4001
        cases.append(oversized)
        duplicate_resource = make_story_request()
        duplicate_resource["assets"].append(deepcopy(duplicate_resource["assets"][1]))
        duplicate_resource["assets"][-1]["asset_id"] = "second_coast"
        cases.append(duplicate_resource)

        for value in cases:
            with self.subTest(value=value):
                with self.assertRaises(StoryRequestError):
                    validate_story_request_v1(value)

    def test_advanced_cast_must_reference_exported_character_assets(self):
        request = make_story_request()
        request["cast_asset_ids"] = ["coast"]

        with self.assertRaises(StoryRequestError):
            validate_story_request_v1(request)


class StoryMetadataContractTests(unittest.TestCase):
    def test_metadata_matches_client_v1_contract(self):
        metadata = {
            "schema_version": 1,
            "story_id": "queue-1",
            "title": "Salt Memory",
            "synopsis": "A quiet investigation at dusk.",
            "cast": [
                {
                    "character_id": "akari",
                    "display_name": "Акари",
                    "asset_id": "akari",
                }
            ],
            "ui": {"theme_id": "literary"},
        }

        self.assertEqual(validate_story_metadata_v1(metadata), metadata)

        malformed = deepcopy(metadata)
        malformed["cast"].append(deepcopy(malformed["cast"][0]))
        with self.assertRaises(StoryMetadataError):
            validate_story_metadata_v1(malformed)

    def test_persisted_context_rejects_location_asset_in_cast(self):
        request = make_story_request()
        request.pop("cast_asset_ids")
        context = build_story_context("queue-1", request)
        context["story_metadata"]["cast"][0]["asset_id"] = "coast"

        with self.assertRaises(StoryContextError):
            validate_story_context(context)


class DynamicSceneResourceTests(unittest.TestCase):
    def test_per_task_resources_extend_validation_without_changing_legacy_defaults(self):
        context = build_story_context(
            "queue-1", make_story_request(), {"theme_id": "literary"}
        )
        output = DeterministicTemplateProvider().generate(
            scene_id="task-1",
            story_context=context,
            ui={"theme_id": "literary"},
        )

        with self.assertRaises(SceneContractError):
            validate_scene_v1(output.scene)
        self.assertIs(
            validate_scene_v1(
                output.scene,
                background_images=context["allowed_background_resources"],
                character_images=context["allowed_character_resources"],
            ),
            output.scene,
        )

    def test_provider_is_stable_and_copies_root_ui_into_metadata(self):
        context = build_story_context(
            "queue-1", make_story_request(), {"theme_id": "literary"}
        )
        provider = DeterministicTemplateProvider()

        first = provider.generate("task-1", context, ui={"theme_id": "literary"})
        second = provider.generate("task-1", context, ui={"theme_id": "literary"})

        self.assertEqual(first.scene, second.scene)
        self.assertEqual(context["story_metadata"]["story_id"], "queue-1")
        self.assertEqual(context["story_metadata"]["title"], "Salt Memory")
        self.assertEqual(
            context["story_metadata"]["ui"], {"theme_id": "literary"}
        )


if __name__ == "__main__":
    unittest.main()
