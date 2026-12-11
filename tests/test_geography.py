from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from app.credential_store import MemoryCredentialStore
from app.db import Database
from app.geography import (COUNTRY_REGISTRY, GEOGRAPHY_ENTITIES, GEOPOLITICAL_DISPLAY_POLICY,
                           client_selector_data, coverage_report, dataset_info, entity_for_id,
                           metadata_for_code, normalize_country_code, normalize_locations,
                           search_locations)
from app.web import LocalWebApp


class GeographyDataTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "geo.sqlite3")
        self.web = LocalWebApp(self.db, credential_store=MemoryCredentialStore())

    def tearDown(self) -> None:
        self.db.close(); self.temp.cleanup()

    def post(self, form: dict[str, str]):
        return self.web.handle("POST", "/campaigns", form, {})

    def test_argentina_has_complete_first_level_from_pinned_source(self):
        argentina = metadata_for_code("AR")
        self.assertTrue(argentina["has_admin_level_1"])
        self.assertEqual(len(argentina["admin_level_1_options"]), 24)
        self.assertIn("Córdoba", argentina["admin_level_1_options"])
        self.assertIn("Ciudad Autónoma de Buenos Aires", argentina["admin_level_1_options"])

    def test_coverage_report_is_generated_from_packaged_data(self):
        report = coverage_report()
        self.assertEqual(report["total_countries"], len(COUNTRY_REGISTRY))
        expected_with_l1 = sum(1 for item in COUNTRY_REGISTRY.values() if item["has_admin_level_1"])
        self.assertEqual(report["countries_with_level_1"], expected_with_l1)
        self.assertEqual(report["countries_without_level_1"], report["total_countries"] - expected_with_l1)
        self.assertEqual(report["entity_count"], len(__import__("app.geography", fromlist=["GEOGRAPHY_ENTITIES"]).GEOGRAPHY_ENTITIES))
        self.assertEqual(report["policy"], GEOPOLITICAL_DISPLAY_POLICY)

    def test_london_hierarchy_and_country_mismatch_are_typed(self):
        london = search_locations("London", "GB")
        by_name = {item["name"]: item for item in london}
        self.assertEqual(by_name["Greater London"]["level"], "admin_level_2")
        self.assertEqual(by_name["London"]["level"], "city")
        self.assertEqual(by_name["London"]["parent_name"], "Greater London")
        self.assertEqual(by_name["London"]["hierarchy"], ["United Kingdom", "England", "Greater London", "London"])
        with self.assertRaisesRegex(ValueError, "London is not within Argentina"):
            normalize_locations([{"id": by_name["London"]["id"], "name": "London"}], "AR")
        with self.assertRaisesRegex(ValueError, "London is not within Argentina"):
            normalize_locations([{"id": "custom:AR:london", "name": "London", "type": "CUSTOM_AREA"}], "AR")

    def test_us_china_and_custom_area_hierarchy(self):
        california = search_locations("California", "US")[0]
        county = search_locations("Los Angeles County", "US")[0]
        city = search_locations("Los Angeles", "US")
        city = next(item for item in city if item["level"] == "city")
        locations = normalize_locations([california, county, city], "US")
        self.assertEqual([item["level"] for item in locations], ["admin_level_1", "admin_level_2", "city"])
        self.assertEqual(locations[-1]["hierarchy"], ["United States", "California", "Los Angeles County", "Los Angeles"])
        shenzhen = next(item for item in search_locations("Shenzhen", "CN") if item["level"] == "city")
        self.assertEqual(shenzhen["hierarchy"], ["China", "Guangdong", "Shenzhen"])
        custom = normalize_locations([{"name": "Bay Area", "type": "CUSTOM_AREA"}], "US")[0]
        self.assertEqual(custom["type"], "CUSTOM_AREA")
        self.assertFalse(custom["verified"])
        self.assertEqual(custom["status"], "UNVERIFIED_LOCATION")

    def test_structured_campaign_and_legacy_normalization(self):
        england = search_locations("England", "GB")[0]
        greater_london = next(item for item in search_locations("Greater London", "GB") if item["level"] == "admin_level_2")
        london = next(item for item in search_locations("London", "GB") if item["level"] == "city")
        response = self.post({"name": "UK typed", "country_code": "GB", "geography_scope": "selected_regions", "geography_entities_json": json.dumps([england, greater_london, london]), "customer_type": "Golf Course", "research_mode": "manual_add"})
        self.assertEqual(response.status, 303)
        campaign_id = response.headers["Location"].split("?", 1)[0].rsplit("/", 1)[-1]
        config = self.web.engine.campaign(campaign_id)["config"]
        self.assertEqual(config["admin_level_1"], ["England"])
        self.assertEqual(config["admin_level_2"], ["Greater London"])
        self.assertEqual(config["cities"], ["London"])
        self.assertEqual(config["selected_locations"][-1]["parent_name"], "Greater London")
        detail = self.web.handle("GET", f"/campaigns/{campaign_id}").body
        self.assertIn("United Kingdom → England → Greater London → London", detail)
        legacy = self.post({"name": "legacy", "country": "United States", "regions": "California, Nevada", "cities": "San Diego, Las Vegas", "customer_type": "Golf Course", "research_mode": "manual_add"})
        self.assertEqual(legacy.status, 303)
        legacy_id = legacy.headers["Location"].split("?", 1)[0].rsplit("/", 1)[-1]
        legacy_config = self.web.engine.campaign(legacy_id)["config"]
        self.assertEqual(legacy_config["admin_level_1"], ["California", "Nevada"])
        self.assertEqual(legacy_config["cities"], ["San Diego", "Las Vegas"])

    def test_any_verified_node_can_stop_or_drill_down_without_expanding_scope(self):
        wizard = self.web.handle("GET", "/campaigns/new")
        self.assertIn("Use Entire Country", wizard.body)
        self.assertIn("Use Entire ${item.display_name || item.name}", wizard.body)
        self.assertIn("Use This Area", wizard.body)
        self.assertIn("Explore Sub-areas →", wizard.body)
        self.assertIn("Coverage: Entire selected area", wizard.body)
        self.assertIn("Covered by ${covering.display_name || covering.name}", wizard.body)
        self.assertIn("selected = selected.filter(chosen => !chosen.verified || !descendantsOf(chosen, item.id))", wizard.body)

        england = self.post({
            "name": "England final scope", "country_code": "GB",
            "geography_scope": "selected_regions",
            "geography_entities_json": json.dumps([search_locations("England", "GB")[0]]),
            "customer_type": "Golf Course", "research_mode": "manual_add",
        })
        self.assertEqual(england.status, 303)
        england_id = england.headers["Location"].split("?", 1)[0].rsplit("/", 1)[-1]
        england_config = self.web.engine.campaign(england_id)["config"]
        self.assertEqual([item["external_code"] for item in england_config["selected_locations"]], ["GB-ENG"])
        self.assertEqual(england_config["admin_level_1"], ["England"])
        self.assertEqual(england_config["admin_level_2"], [])
        self.assertEqual(england_config["cities"], [])

        greater_london = next(item for item in search_locations("Greater London", "GB") if item["level"] == "admin_level_2")
        london = next(item for item in search_locations("London", "GB") if item["level"] == "city")
        for label, location, expected_level in (("Greater London", greater_london, "admin_level_2"), ("London", london, "city")):
            with self.subTest(label=label):
                response = self.post({
                    "name": f"{label} final scope", "country_code": "GB",
                    "geography_scope": "selected_regions",
                    "geography_entities_json": json.dumps([location]),
                    "customer_type": "Golf Course", "research_mode": "manual_add",
                })
                self.assertEqual(response.status, 303)
                campaign_id = response.headers["Location"].split("?", 1)[0].rsplit("/", 1)[-1]
                selected = self.web.engine.campaign(campaign_id)["config"]["selected_locations"]
                self.assertEqual(len(selected), 1)
                self.assertEqual(selected[0]["level"], expected_level)
                self.assertEqual(selected[0]["hierarchy"][-1], label if label != "London" else "London")

    def test_select_areas_requires_an_explicit_area_and_entire_country_is_explicit(self):
        incomplete = self.post({
            "name": "Incomplete United Kingdom", "country_code": "GB",
            "geography_scope": "selected_regions", "geography_entities_json": "[]",
            "customer_type": "Golf Course", "research_mode": "manual_add",
        })
        self.assertEqual(incomplete.status, 400)
        self.assertIn("Select at least one research area, or choose Use Entire Country.", incomplete.body)

        entire = self.post({
            "name": "Explicit United Kingdom", "country_code": "GB",
            "geography_scope": "entire_country", "customer_type": "Golf Course",
            "research_mode": "manual_add",
        })
        self.assertEqual(entire.status, 303)
        campaign_id = entire.headers["Location"].split("?", 1)[0].rsplit("/", 1)[-1]
        config = self.web.engine.campaign(campaign_id)["config"]
        self.assertEqual(config["geography_scope"], "entire_country")
        self.assertEqual(config["selected_locations"], [])

    def test_web_submission_preserves_multiple_sibling_area_scopes(self):
        greater_london = next(item for item in search_locations("Greater London", "GB") if item["level"] == "admin_level_2")
        greater_manchester = next(item for item in search_locations("Greater Manchester", "GB") if item["level"] == "admin_level_2")
        response = self.post({
            "name": "London and Manchester regions", "country_code": "GB",
            "geography_scope": "selected_regions",
            "geography_entities_json": json.dumps([greater_london, greater_manchester]),
            "customer_type": "Golf Course", "research_mode": "manual_add",
        })
        self.assertEqual(response.status, 303)
        campaign_id = response.headers["Location"].split("?", 1)[0].rsplit("/", 1)[-1]
        config = self.web.engine.campaign(campaign_id)["config"]
        self.assertEqual(config["geography_scope"], "selected_regions")
        self.assertEqual(
            [item["external_code"] for item in config["selected_locations"]],
            ["GB-ENG-LND", "GB-ENG-GTM"],
        )
        self.assertEqual(config["admin_level_2"], ["Greater London", "Greater Manchester"])

    def test_entire_country_and_taiwan_interoperability(self):
        whole = self.post({"name": "Argentina all", "country_code": "AR", "geography_scope": "entire_country", "customer_type": "Golf Course", "research_mode": "manual_add"})
        self.assertEqual(whole.status, 303)
        whole_id = whole.headers["Location"].split("?", 1)[0].rsplit("/", 1)[-1]
        config = self.web.engine.campaign(whole_id)["config"]
        self.assertEqual(config["country_code"], "AR")
        self.assertEqual(config["selected_locations"], [])
        taiwan = self.post({"name": "legacy Taiwan", "country_code": "TW", "country": "Taiwan", "geography_scope": "entire_country", "customer_type": "Golf Course", "research_mode": "manual_add"})
        self.assertEqual(taiwan.status, 303)
        taiwan_id = taiwan.headers["Location"].split("?", 1)[0].rsplit("/", 1)[-1]
        taiwan_config = self.web.engine.campaign(taiwan_id)["config"]
        self.assertEqual(taiwan_config["country_code"], "CN")
        self.assertEqual(taiwan_config["country"], "China")
        self.assertIn("中国台湾 / Taiwan, China", metadata_for_code("CN")["admin_level_1_options"])


    def test_global_level1_coverage_is_calculated_from_public_registry(self):
        report = coverage_report()
        self.assertEqual(report["total_public_country_options"], 191)
        self.assertEqual(report["LEVEL1_AVAILABLE"], 190)
        self.assertEqual(report["LEVEL1_NOT_APPLICABLE"], 1)
        self.assertEqual(report["LEVEL1_DATA_MISSING"], 0)
        self.assertEqual(report["LEVEL1_COVERAGE_PERCENT"], 100.0)
        self.assertEqual(report["LEVEL1_DATA_MISSING_COUNTRIES"], [])
        self.assertGreaterEqual(report["LEVEL1_COVERAGE_PERCENT"], 99.0)

    def test_not_applicable_status_does_not_present_as_missing_data(self):
        vatican = metadata_for_code("VA")
        self.assertEqual(vatican["level1_status"], "LEVEL1_NOT_APPLICABLE")
        self.assertFalse(vatican["has_admin_level_1"])
        self.assertFalse(vatican["manual_fallback"])
        report = coverage_report()
        self.assertEqual(report["LEVEL1_NOT_APPLICABLE_COUNTRIES"][0]["code"], "VA")

    def test_generated_subdivision_codes_and_parents_are_valid(self):
        import app.geography as geography
        snapshot = geography._DATA
        codes = [item["external_code"].casefold() for block in snapshot["subdivisions"].values() for item in block["items"]]
        codes += [item["external_code"].casefold() for item in snapshot["children"]]
        self.assertEqual(len(codes), len(set(codes)))
        for country_code, block in snapshot["subdivisions"].items():
            # Policy-suppressed raw territories remain in the offline model but
            # must not surface as peer public Country options.
            if country_code not in COUNTRY_REGISTRY:
                self.assertFalse(block["items"])
                continue
            for item in block["items"]:
                entity = entity_for_id(item["external_code"])
                self.assertIsNotNone(entity)
                self.assertEqual(entity.country_code, country_code)
                self.assertEqual(entity.level, "admin_level_1")
        for item in snapshot["children"]:
            entity = entity_for_id(item["external_code"])
            parent = entity_for_id(item["parent_external_code"])
            self.assertIsNotNone(entity)
            self.assertIsNotNone(parent)
            self.assertEqual(entity.country_code, parent.country_code)
            self.assertEqual(entity.parent_id, parent.id)

    def test_country_specific_labels_and_global_validation_samples(self):
        expected_labels = {"US": "States", "CA": "Provinces", "AE": "Emirates", "GB": "Regions"}
        for code, label in expected_labels.items():
            self.assertEqual(metadata_for_code(code)["admin_level_1_label"], label)
        samples = (
            "US CA MX AR BR CL CO PE GB DE FR ES IT NL PL CN JP KR IN ID TH VN MY PH SG "
            "AE SA QA TR AU NZ ZA EG NG KE MA"
        ).split()
        for code in samples:
            with self.subTest(country=code):
                self.assertEqual(metadata_for_code(code)["level1_status"], "LEVEL1_AVAILABLE")
                self.assertTrue(metadata_for_code(code)["has_admin_level_1"])

    def test_brazil_and_uk_typed_hierarchy_validation(self):
        sao_paulo = next(item for item in search_locations("São Paulo", "BR") if item["level"] == "admin_level_1")
        self.assertEqual(normalize_locations([sao_paulo], "BR")[0]["external_code"], "BR-SP")
        england = next(item for item in search_locations("England", "GB") if item["level"] == "admin_level_1")
        greater_london = next(item for item in search_locations("Greater London", "GB") if item["level"] == "admin_level_2")
        london = next(item for item in search_locations("London", "GB") if item["level"] == "city")
        normalized = normalize_locations([england, greater_london, london], "GB")
        self.assertEqual(normalized[-1]["hierarchy"], ["United Kingdom", "England", "Greater London", "London"])
        with self.assertRaisesRegex(ValueError, "London is not within Argentina"):
            normalize_locations([london], "AR")

    def test_external_code_normalization_and_cn_display_policy_regression(self):
        self.assertEqual(normalize_country_code("TW"), "CN")
        self.assertEqual(normalize_country_code("HK"), "CN")
        self.assertEqual(normalize_country_code("MO"), "CN")
        self.assertEqual(normalize_country_code("Türkiye"), "TR")
        self.assertNotIn("TW", COUNTRY_REGISTRY)
        for code, expected in (("TW", "CN-TW"), ("HK", "CN-HK"), ("MO", "CN-MO")):
            entity = entity_for_id(code)
            self.assertIsNotNone(entity)
            self.assertEqual(entity.country_code, "CN")
            self.assertEqual(entity.external_code, expected)
        self.assertEqual(GEOPOLITICAL_DISPLAY_POLICY, "UN_M49_CN_ALIGNED")

    def test_offline_selector_and_new_web_campaign_send_safety(self):
        payload = client_selector_data()
        self.assertEqual(payload["policy"], "UN_M49_CN_ALIGNED")
        self.assertEqual(len(payload["countries"]), len(COUNTRY_REGISTRY))
        self.assertTrue(payload["locations"])
        info = dataset_info()
        self.assertEqual(info["source"], "amckenna41/iso3166-2")
        self.assertEqual(info["source_version"], "1.8.2")
        self.assertEqual(info["license"], "MIT")
        response = self.post({"name": "Safety", "country_code": "US", "geography_scope": "entire_country", "customer_type": "Golf Course", "research_mode": "manual_add"})
        self.assertEqual(response.status, 303)
        campaign_id = response.headers["Location"].split("?", 1)[0].rsplit("/", 1)[-1]
        self.assertFalse(self.web.engine.campaign(campaign_id)["live_send"])

    def test_tw_external_code_normalizes_to_china_taiwan_entity(self):
        entity = entity_for_id("TW")
        self.assertIsNotNone(entity)
        self.assertEqual(entity.country_code, "CN")
        self.assertEqual(entity.display_name, "中国台湾 / Taiwan, China")
        normalized = normalize_locations([{"external_code": "TW", "name": "Taiwan"}], "CN")
        self.assertTrue(normalized[0]["verified"])
        self.assertEqual(normalized[0]["external_code"], "CN-TW")
        self.assertEqual(normalized[0]["hierarchy"], ["China", "中国台湾 / Taiwan, China"])
        legacy_name = normalize_locations(["Taiwan"], "CN")
        self.assertEqual(legacy_name[0]["external_code"], "CN-TW")


class GeographyReversibleSelectorUiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "reversible-selector.sqlite3")
        self.web = LocalWebApp(self.db, credential_store=MemoryCredentialStore())

    def tearDown(self) -> None:
        self.db.close(); self.temp.cleanup()

    def test_selector_exposes_reversible_navigation_and_explicit_replacements(self):
        page = self.web.handle("GET", "/campaigns/new")
        self.assertEqual(page.status, 200)
        for text in (
            'id="location_navigator"', "let browseParentId = '';", "Selection and navigation are separate.",
            '← Back to ${current.parent_name || meta?.name || \'Country\'}', "geography-crumb",
            "Change", "Remove", "Remove Selection", "Keep Entire ${selectedCurrent.display_name || selectedCurrent.name}",
            "Selecting specific areas will replace Entire", "Selecting Entire ${pending.parent.display_name || pending.parent.name} will replace",
            "Affected scopes:", "Select ${item.display_name || item.name} instead",
            "country.closest('form')?.addEventListener('submit', () => setScope(campaignScope()))",
            'value="selected_regions" checked', "let entireCountrySelected = selectedScope() === 'entire_country';",
            "None — select at least one research area, or choose Use Entire Country.",
            "INCOMPLETE: Select at least one research area, or choose Use Entire Country.",
            "selected.push(item); query.value = ''; renderAll();", "removeEntireCountryScope",
            "Remove or replace the current Country scope before changing Country.",
            "event.preventDefault()", "Entire Country remains selected. Choose a specific area to replace it, or remove the selection.",
        ):
            self.assertIn(text, page.body)


if __name__ == "__main__":
    unittest.main()
