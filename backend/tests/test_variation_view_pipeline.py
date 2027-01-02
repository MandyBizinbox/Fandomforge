"""Variation-image contract: no real credentials, files, HTTP, or MongoDB."""
from copy import deepcopy
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

import routes_main as routes
from models import ProductTemplate, ProductVariation


CONFIG = "__production_configuration__"


def fixture():
    screens = [
        {"id": "screen-a", "view_key": "front", "view": "front", "name": "Front", "image_url": "/base-front.png"},
        {"id": "screen-b", "view_key": "back", "view": "back", "name": "Back", "image_url": "/base-back.png"},
    ]
    overrides = {"screen-a": "/black-front.png", "screen-b": "/black-back.png"}
    stored = [{**screen, "image_url": overrides[screen["id"]]} for screen in screens]
    return {
        "id": "tee", "name": "Test blank", "slug": "test-blank", "category": "Tee",
        "mockup_screens": screens,
        "variation_inheritance": {"mode": "individual"},
        "variations": [
            {
                "id": "xl",
                "mockup_screen_overrides": overrides,
                "print_area_overrides": {
                    CONFIG: {"screens": stored, "print_areas": []},
                    "chest": {"x_pct": 12},
                },
            },
            {"id": "m", "mockup_screen_overrides": {"screen-a": "/other.png"}},
        ],
    }


class ScreenPatchTests(TestCase):
    def test_partial_patch_and_explicit_remove(self):
        template = fixture()
        original = deepcopy(template)
        xl = template["variations"][0]
        edited = routes._apply_variation_view_patch(template, xl, {"screen-a": "/xl.png"})
        self.assertEqual(edited["mockup_screen_overrides"], {"screen-a": "/xl.png", "screen-b": "/black-back.png"})
        self.assertEqual(edited["print_area_overrides"]["chest"], {"x_pct": 12})
        restored = routes._apply_variation_view_patch(template, edited, {"screen-a": None})
        self.assertEqual(restored["mockup_screen_overrides"], {"screen-b": "/black-back.png"})
        self.assertEqual([view["image_url"] for view in restored["print_area_overrides"][CONFIG]["screens"]],
                         ["/base-front.png", "/black-back.png"])
        self.assertEqual(original, template)

    def test_empty_map_preserves_siblings_and_null_survives_model_dump(self):
        template = fixture()
        v = template["variations"][0]
        self.assertEqual(routes._apply_variation_view_patch(template, v, {}), v)
        payload = routes.TemplateVariationPatch(mockup_screen_overrides={"front": None})
        self.assertEqual(payload.model_dump(exclude_none=True), {"mockup_screen_overrides": {"front": None}})

    def test_legacy_overrides_and_explicit_clear(self):
        template = fixture()
        legacy = {"id": "v", "mockup_screen_overrides": {"front": "/a", "screen-b": "/b"}}
        for value in ("", None):
            result = routes._apply_variation_view_patch(template, legacy, {"screen-a": value})
            self.assertEqual(result["mockup_screen_overrides"], {"screen-b": "/b"})
            self.assertNotIn("print_area_overrides", result)

    def test_reject_unresolved_stored_view_and_inherited_profile(self):
        template = fixture()
        v = template["variations"][0]
        with self.assertRaises(HTTPException) as error:
            routes._apply_variation_view_patch(template, v, {"unknown": "/unknown.png"})
        self.assertEqual(error.exception.status_code, 422)
        template["variation_inheritance"]["mode"] = "attribute"
        with self.assertRaises(HTTPException) as error:
            routes._apply_variation_view_patch(template, v, {"screen-a": "/direct.png"})
        self.assertEqual(error.exception.status_code, 409)


class VariationRouteTests(IsolatedAsyncioTestCase):
    async def test_route_save_and_reload_and_conflict(self):
        stored = fixture()
        collection = SimpleNamespace()
        collection.find_one = AsyncMock(side_effect=lambda *_: deepcopy(stored))

        async def write(query, update):
            if query["variations"] != stored["variations"]:
                return SimpleNamespace(matched_count=0)
            stored.update(deepcopy(update["$set"]))
            return SimpleNamespace(matched_count=1)

        collection.update_one = AsyncMock(side_effect=write)
        db = SimpleNamespace(product_templates=collection)
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db=db)))

        async def edit(value):
            payload = routes.TemplateVariationPatch(mockup_screen_overrides={"screen-a": value})
            return await routes.admin_update_template_variation("tee", "xl", payload, request, user={})

        with patch.object(routes, "_require_manager_permission"):
            await edit("/new.png")
            doc = ProductTemplate(**deepcopy(stored)).model_dump()
            self.assertEqual(doc["variations"][0]["mockup_screen_overrides"]["screen-b"], "/black-back.png")
            self.assertEqual(doc["variations"][0]["print_area_overrides"][CONFIG]["screens"][0]["image_url"], "/new.png")
            self.assertEqual(doc["variations"][1]["mockup_screen_overrides"], {"screen-a": "/other.png"})
            await edit(None)
            self.assertEqual(stored["variations"][0]["mockup_screen_overrides"], {"screen-b": "/black-back.png"})
            collection.update_one = AsyncMock(return_value=SimpleNamespace(matched_count=0))
            with self.assertRaises(HTTPException) as error:
                await edit("/stale.png")
            self.assertEqual(error.exception.status_code, 409)


class ProductMockupRoundTripTests(TestCase):
    def test_creator_submission_keeps_scoped_images_after_normalization(self):
        template_rows = [{"id": key, "attributes": {"Size": key}} for key in ("m", "xl", "xxl")]
        shared = {"image_url": "/shared.png", "variation_ids": ["xl", "xxl"], "variation_id": "xl"}
        wrong = {"image_url": "/m.png", "variation_ids": ["m"]}
        submitted = [
            {"id": "shop-" + v["id"], "template_variation_id": v["id"], "variation_mockups": [wrong, shared]}
            for v in template_rows
        ]
        results = routes._template_product_variations_with_overrides(submitted, template_rows)
        saved = [ProductVariation.model_validate(row).model_dump() for row in results]
        self.assertEqual([row["mockup_images"] for row in saved], [["/m.png"], ["/shared.png"], ["/shared.png"]])
        self.assertEqual(saved[1]["primary_mockup_image_url"], "/shared.png")
        self.assertEqual(saved[2]["variation_mockups"][0]["variation_ids"], ["xxl"])

    def test_unscoped_legacy_images_still_round_trip(self):
        row = routes._template_variation_to_product_variation(
            {"id": "xl"}, {"mockup_images": ["/one.png", "/one.png", "/two.png"]}
        )
        self.assertEqual(row["primary_mockup_image_url"], "/one.png")
        self.assertEqual(row["mockup_images"], ["/one.png", "/two.png"])


class CanonicalSaveBoundaryTests(IsolatedAsyncioTestCase):
    async def test_create_and_edit_preserve_group_owned_galleries(self):
        import product_normalization_service as service

        ids = ("black-m", "black-xl", "white-m")
        template_rows = [{"id": key, "attributes": {"Size": key}} for key in ids]
        template = {"id": "tee", "variations": template_rows}
        db = SimpleNamespace(
            product_templates=SimpleNamespace(find_one=AsyncMock(return_value=template)),
            print_options=SimpleNamespace(find=lambda *args: SimpleNamespace(
                to_list=AsyncMock(return_value=[]))),
        )

        async def core_normalizer(**kwargs):
            data = kwargs["data"]
            return {**data, "variations": routes._template_product_variations_with_overrides(
                data["variations"], template_rows)}

        async def manufacturing_rules(db, data, **kwargs):
            return {**data, "manufacturing_validation_status": "valid"}

        payload = {
            "template_id": "tee",
            "band_id": "untrusted",
            "selected_template_variation_ids": list(ids),
            "variations": [
                {"id": "shop-" + key, "template_variation_id": key,
                 "mockup_images": ["/wrong.png"], "price_override": 199}
                for key in ids
            ],
            "artwork_groups": [{
                "id": "shared-artwork", "variation_ids": list(ids),
                "variation_mockups": [
                    {"image_url": "/" + key + ".png", "variation_ids": [key]}
                    for key in ids
                ],
            }],
        }
        original = deepcopy(payload)
        with patch.object(service, "apply_production_rules",
                          side_effect=manufacturing_rules) as rules:
            for editing in (False, True):
                data = deepcopy(payload)
                if editing:
                    data["id"] = "existing-product"
                result = await service.normalize_builder_product_payload(
                    db=db, data=data, creator={}, user=None,
                    allow_admin_publish=False, core_normalizer=core_normalizer)
                rows = [ProductVariation.model_validate(row).model_dump()
                        for row in result["variations"]]
                self.assertEqual([row["mockup_images"] for row in rows],
                                 [["/" + key + ".png"] for key in ids])
                self.assertEqual([row["price_override"] for row in rows], [199] * 3)
                self.assertNotIn("band_id", result)
                self.assertEqual(result["manufacturing_validation_status"], "valid")
            self.assertEqual(rules.await_count, 2)
        self.assertEqual(payload, original)
