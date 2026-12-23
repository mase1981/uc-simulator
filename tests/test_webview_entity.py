"""Unit tests for UC Web View entity support."""

import unittest

from webview_entity import WebViewEntity


class WebViewEntityTests(unittest.TestCase):
    def setUp(self):
        self.definition = {
            "entity_id": "symphony-vp-web",
            "entity_type": "webview",
            "name": {"en": "Symphony VP Web Control"},
            "features": [],
            "options": {"url": "http://192.168.1.50:8080", "zoom": 80},
        }

    def test_definition_is_loaded(self):
        entity = WebViewEntity.from_definition(self.definition)
        self.assertEqual(entity.entity_id, "symphony-vp-web")
        self.assertEqual(entity.name, "Symphony VP Web Control")
        self.assertEqual(entity.url, "http://192.168.1.50:8080")
        self.assertEqual(entity.zoom, 80)
        self.assertEqual(entity.state, "ON")
        self.assertEqual(entity.auth_type, "none")

    def test_defaults_and_localized_name_fallback(self):
        definition = self.definition | {"name": {"fr": "Contrôle VP"}, "options": {"url": "https://example.com"}}
        entity = WebViewEntity.from_definition(definition)
        self.assertEqual(entity.name, "Contrôle VP")
        self.assertEqual(entity.zoom, 100)
        self.assertEqual(entity.reload_interval, 0)

    def test_display_details_do_not_expose_secrets(self):
        definition = self.definition | {
            "options": {
                "url": "https://example.com",
                "auth": {"type": "bearer", "token": "top-secret-token"},
                "cookies": [{"name": "session", "value": "secret-cookie"}],
            }
        }
        entity = WebViewEntity.from_definition(definition)
        self.assertNotIn("top-secret-token", entity.display_details)
        self.assertNotIn("secret-cookie", entity.display_details)
        self.assertIn("Auth: bearer", entity.display_details)
        self.assertIn("Cookies: 1", entity.display_details)

    def test_preview_options_hold_full_options_without_leaking_into_repr(self):
        options = {"url": "https://example.com", "auth": {"type": "bearer", "token": "top-secret-token"}}
        entity = WebViewEntity.from_definition(self.definition | {"options": options})
        self.assertNotIn("top-secret-token", repr(entity))
        self.assertEqual(entity.preview_options(), options)
        entity.preview_options()["auth"]["token"] = "changed"
        self.assertEqual(entity.preview_options()["auth"]["token"], "top-secret-token")

    def test_update_definition_refreshes_preview_options(self):
        entity = WebViewEntity.from_definition(self.definition)
        entity.update_definition(self.definition | {"options": {"url": "https://example.com", "device_api": True}})
        self.assertTrue(entity.preview_options()["device_api"])

    def test_supported_options(self):
        definition = self.definition | {
            "options": {
                "url": "https://example.com/status",
                "zoom": 70,
                "reload_interval": 60,
                "show_navigation": True,
                "device_api": True,
                "user_agent": "desktop",
                "background_color": "#102030",
                "auth": {"type": "basic", "username": "viewer", "password": "secret"},
                "cookies": [{"name": "layout", "value": "compact"}],
                "tls": {"allow_invalid_certificate": True},
                "buttons": {"BACK": {"action": "function", "function": "back_or_close"}},
                "user": {"zoom": 90},
            },
        }
        entity = WebViewEntity.from_definition(definition)
        self.assertEqual(entity.zoom, 70)
        self.assertEqual(entity.reload_interval, 60)
        self.assertTrue(entity.show_navigation)
        self.assertTrue(entity.device_api)
        self.assertEqual(entity.auth_type, "basic")
        self.assertEqual(entity.cookie_count, 1)

    def test_invalid_urls_are_rejected(self):
        for url in (
            "",
            "example.com",
            "file:///tmp/page.html",
            "javascript:alert(1)",
            "https://user:password@example.com",
            "https://example.com:99999",
        ):
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    WebViewEntity.from_definition(self.definition | {"options": {"url": url}})

    def test_required_url_and_empty_features(self):
        with self.assertRaises(ValueError):
            WebViewEntity.from_definition(self.definition | {"options": {}})
        with self.assertRaises(ValueError):
            WebViewEntity.from_definition(self.definition | {"features": ["open"]})

    def test_invalid_display_options_are_rejected(self):
        invalid_options = [
            {"zoom": 24},
            {"zoom": 401},
            {"zoom": True},
            {"reload_interval": 1},
            {"reload_interval": 86401},
            {"show_navigation": "true"},
            {"device_api": 1},
            {"background_color": "red"},
            {"user_agent": "x" * 257},
        ]
        for option in invalid_options:
            with self.subTest(option=option):
                with self.assertRaises(ValueError):
                    WebViewEntity.from_definition(
                        self.definition | {"options": {"url": "https://example.com", **option}}
                    )

    def test_authentication_is_validated_without_retaining_credentials(self):
        invalid_auth = [
            {"type": "unknown"},
            {"type": "basic"},
            {"type": "bearer"},
            {"type": "header", "header_name": "X-Key"},
        ]
        for auth in invalid_auth:
            with self.subTest(auth=auth):
                with self.assertRaises(ValueError):
                    WebViewEntity.from_definition(
                        self.definition | {"options": {"url": "https://example.com", "auth": auth}}
                    )

    def test_cookies_and_tls_are_validated(self):
        invalid_options = [
            {"cookies": [{"name": "session"}]},
            {"cookies": [{"name": "session", "value": "x"}] * 21},
            {"tls": {"certificate_sha256": "not-a-fingerprint"}},
            {"tls": {"allow_invalid_certificate": "yes"}},
        ]
        for option in invalid_options:
            with self.subTest(option=option):
                with self.assertRaises(ValueError):
                    WebViewEntity.from_definition(
                        self.definition | {"options": {"url": "https://example.com", **option}}
                    )

    def test_state_updates(self):
        entity = WebViewEntity.from_definition(self.definition)
        entity.update_attributes({"state": "UNAVAILABLE"})
        self.assertEqual(entity.state, "UNAVAILABLE")
        with self.assertRaises(ValueError):
            entity.update_attributes({"state": "OFF"})

    def test_updated_definition_preserves_state_and_updates_url(self):
        entity = WebViewEntity.from_definition(self.definition)
        entity.update_attributes({"state": "UNAVAILABLE"})
        updated = self.definition | {"options": {"url": "https://example.com/new", "zoom": 90}}
        entity.update_definition(updated)
        self.assertEqual(entity.url, "https://example.com/new")
        self.assertEqual(entity.zoom, 90)
        self.assertEqual(entity.state, "UNAVAILABLE")


if __name__ == "__main__":
    unittest.main()
