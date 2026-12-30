import unittest
from unittest.mock import MagicMock, patch

from services import miniprogram_food_change_service as service


class MiniProgramFoodChangeServiceTest(unittest.TestCase):
    def test_parse_fenced_json(self):
        result = service._parse_json_object('```json\n{"is_food_change_intent": true}\n```')
        self.assertIs(result["is_food_change_intent"], True)

    def test_normalize_cat_status_drops_unknown_fields(self):
        result = service._normalize_cat_status({"age": "3岁", "symptoms": ["软便"], "secret": "x"})
        self.assertEqual(result, {"age": "3岁", "symptoms": ["软便"]})

    def test_candidate_score_prefers_matching_brand_and_product(self):
        exact = service._candidate_score("皇家", "肠胃舒适成猫粮", {"standard_brand": "皇家", "product_name": "肠胃舒适成猫粮"})
        other = service._candidate_score("皇家", "肠胃舒适成猫粮", {"standard_brand": "渴望", "product_name": "六种鱼"})
        self.assertGreater(exact, 0.9)
        self.assertGreater(exact, other)

    def test_brand_only_does_not_guess_a_product(self):
        self.assertIsNone(service.match_catalog_product("皇家", ""))

    def test_product_list_pages_all_brands_after_availability_filter(self):
        raw = [{"formula_id": i, "compare_available": i % 2 == 0} for i in range(1, 526)]
        def options(**kwargs):
            offset, limit = kwargs["offset"], kwargs["limit"]
            self.assertEqual(kwargs["brand"], "")
            return {"items": raw[offset:offset + limit]}
        with patch.object(service, "list_standardized_product_options", side_effect=options):
            first = service.list_catalog_products_by_brand("", limit=20, page=1)
            second = service.list_catalog_products_by_brand("", limit=20, page=2)
            late = service.list_catalog_products_by_brand("", limit=20, page=13)
            last = service.list_catalog_products_by_brand("", limit=20, page=14)
        self.assertEqual([x["formula_id"] for x in first["items"]], list(range(2, 42, 2)))
        self.assertEqual([x["formula_id"] for x in second["items"]], list(range(42, 82, 2)))
        self.assertEqual([x["formula_id"] for x in late["items"]], list(range(482, 522, 2)))
        self.assertEqual([x["formula_id"] for x in last["items"]], [522, 524])
        self.assertTrue(first["has_more"])
        self.assertFalse(last["has_more"])

    def test_search_pagination_preserves_sorted_results(self):
        options = [{"brand_id": 1, "brand": "皇家", "product_id": i,
                    "product_name": f"猫粮{i:02}", "formula_id": i,
                    "label": f"皇家 猫粮{i:02}"} for i in range(1, 7)]
        with (patch.object(service, "list_standardized_product_options", return_value={"items": options}),
              patch.object(service, "_load_catalog_aliases", return_value=({}, {}))):
            first = service.search_catalog_products("皇家", limit=2, page=1)
            second = service.search_catalog_products("皇家", limit=2, page=2)
            last = service.search_catalog_products("皇家", limit=2, page=3)
        ids = [row["formula_id"] for group in (first, second, last) for row in group["suggestions"]]
        self.assertEqual(ids, list(range(1, 7)))
        self.assertTrue(first["has_more"])
        self.assertFalse(last["has_more"])

    def test_search_splits_brand_alias_from_product_text(self):
        options = [
            {
                "brand_id": 1, "brand": "皇家", "product_id": 11,
                "product_name": "肠胃舒适成猫粮", "standard_product_name": "肠胃舒适成猫粮",
                "display_subtitle": "", "formula_id": 111, "label": "皇家 肠胃舒适成猫粮",
            },
            {
                "brand_id": 2, "brand": "渴望", "product_id": 22,
                "product_name": "六种鱼", "standard_product_name": "六种鱼",
                "display_subtitle": "", "formula_id": 222, "label": "渴望 六种鱼",
            },
        ]
        with (
            patch.object(service, "list_standardized_product_options", return_value={"items": options}),
            patch.object(service, "_load_catalog_aliases", return_value=({1: ["Royal Canin"]}, {})),
        ):
            result = service.search_catalog_products("Royal Canin 肠胃", limit=5)

        self.assertEqual(result["interpretation"]["brand"]["brand_id"], 1)
        self.assertEqual(result["interpretation"]["product_text"], "肠胃")
        self.assertEqual(result["suggestions"][0]["formula_id"], 111)
        self.assertTrue(all(item["brand_id"] == 1 for item in result["suggestions"]))

    def test_search_rejects_empty_query(self):
        with self.assertRaisesRegex(ValueError, "q 不能为空"):
            service.search_catalog_products(" ")

    def test_representative_images_use_formula_id_and_clear_old_fallbacks(self):
        items = [
            {'formula_id': 1, 'main_image_url': 'old', 'main_images': ['old']},
            {'formula_id': 2, 'main_image_url': 'brand', 'main_images': ['brand']},
            {'formula_id': 3, 'main_image_url': 'old', 'main_images': ['old']},
        ]
        conn = MagicMock()
        cursor = conn.__enter__.return_value.cursor.return_value.__enter__.return_value
        cursor.fetchall.return_value = [
            {'formula_id': 1, 'main_image_url': 'https://example.com/winner.jpg'},
            {'formula_id': 1, 'main_image_url': 'https://example.com/other.jpg'},
            {'formula_id': 3, 'main_image_url': ''},
        ]
        with patch.object(service, '_connect_feature', return_value=conn):
            service._use_representative_images(items)
        self.assertEqual(items[0]['main_image_url'], 'https://example.com/winner.jpg')
        self.assertEqual(items[0]['main_images'], ['https://example.com/winner.jpg'])
        self.assertIsNone(items[1]['main_image_url'])
        self.assertEqual(items[1]['main_images'], [])
        self.assertIsNone(items[2]['main_image_url'])
        self.assertIn('sold_count DESC, id ASC', cursor.execute.call_args.args[0])

    def test_analyze_rejects_empty_message(self):
        with self.assertRaisesRegex(ValueError, "message 不能为空"):
            service.analyze_and_store({"message": ""})

    def test_ingredient_categories_use_database_semantics(self):
        self.assertEqual(service._ingredient_category({"source_type": "animal", "is_protein": 1}), "animal_protein")
        self.assertEqual(service._ingredient_category({"is_plant_protein": 1}), "plant_protein")
        self.assertEqual(service._ingredient_category({"primary_nutrition_role": "脂肪酸支持"}), "fat")
        self.assertEqual(service._ingredient_category({"ingredient_family": "纤维来源类"}), "fiber")


if __name__ == "__main__":
    unittest.main()
