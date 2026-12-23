"""Validation and state model for Unfolded Circle Web View entities."""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

_VALID_STATES = {"ON", "UNAVAILABLE", "UNKNOWN"}
_VALID_AUTH_TYPES = {"none", "basic", "bearer", "header"}
_COLOR_PATTERN = re.compile(r"^#[0-9A-Fa-f]{6}$")
_FINGERPRINT_PATTERN = re.compile(r"^(?:[0-9A-Fa-f]{2}:?){32}$")


def _localized_name(value: Any, fallback: str) -> str:
    """Return a readable name without assuming a particular locale."""
    if isinstance(value, str) and value:
        return value
    if isinstance(value, dict):
        if value.get("en"):
            return value["en"]
        for language, translated in value.items():
            if language.startswith("en_") and translated:
                return translated
        for translated in value.values():
            if translated:
                return str(translated)
    return fallback


def _require_mapping(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"Web View {name} must be an object")
    return value


def _validate_options(options: Any) -> dict[str, Any]:
    """Validate the integration-provided options supported by the UC Web View spec."""
    options = _require_mapping(options, "options")
    url = options.get("url")
    if not isinstance(url, str) or not url or len(url) > 2048:
        raise ValueError("Web View options.url must be a non-empty URL up to 2048 characters")
    try:
        parsed = urlsplit(url)
        valid_port = parsed.port is None or 1 <= parsed.port <= 65535
    except ValueError as ex:
        raise ValueError("Web View options.url has an invalid host or port") from ex
    if (
        parsed.scheme.lower() not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or not valid_port
    ):
        raise ValueError("Web View options.url must be an absolute HTTP or HTTPS URL without embedded credentials")

    zoom = options.get("zoom", 100)
    if isinstance(zoom, bool) or not isinstance(zoom, int) or not 25 <= zoom <= 400:
        raise ValueError("Web View options.zoom must be an integer from 25 to 400")

    reload_interval = options.get("reload_interval", 0)
    if (
        isinstance(reload_interval, bool)
        or not isinstance(reload_interval, int)
        or (reload_interval != 0 and not 10 <= reload_interval <= 86400)
    ):
        raise ValueError("Web View options.reload_interval must be 0 or an integer from 10 to 86400")

    for flag in ("show_navigation", "device_api"):
        if flag in options and not isinstance(options[flag], bool):
            raise ValueError(f"Web View options.{flag} must be a boolean")

    user_agent = options.get("user_agent")
    if user_agent is not None and (not isinstance(user_agent, str) or len(user_agent) > 256):
        raise ValueError("Web View options.user_agent must be a string up to 256 characters")

    background_color = options.get("background_color")
    if background_color is not None and (
        not isinstance(background_color, str) or not _COLOR_PATTERN.fullmatch(background_color)
    ):
        raise ValueError("Web View options.background_color must use #RRGGBB format")

    auth = options.get("auth")
    if auth is not None:
        auth = _require_mapping(auth, "options.auth")
        auth_type = auth.get("type", "none")
        if auth_type not in _VALID_AUTH_TYPES:
            raise ValueError("Web View options.auth.type is not supported")
        if auth_type == "basic" and not isinstance(auth.get("username"), str):
            raise ValueError("Web View basic authentication requires a username")
        if auth_type == "bearer" and not isinstance(auth.get("token"), str):
            raise ValueError("Web View bearer authentication requires a token")
        if auth_type == "header":
            if not isinstance(auth.get("header_name"), str) or not isinstance(auth.get("header_value"), str):
                raise ValueError("Web View header authentication requires a header name and value")

    tls = options.get("tls")
    if tls is not None:
        tls = _require_mapping(tls, "options.tls")
        fingerprint = tls.get("certificate_sha256")
        if fingerprint is not None and (
            not isinstance(fingerprint, str) or not _FINGERPRINT_PATTERN.fullmatch(fingerprint)
        ):
            raise ValueError("Web View TLS certificate_sha256 must contain 32 hexadecimal bytes")
        if "allow_invalid_certificate" in tls and not isinstance(tls["allow_invalid_certificate"], bool):
            raise ValueError("Web View TLS allow_invalid_certificate must be a boolean")

    cookies = options.get("cookies")
    if cookies is not None:
        if not isinstance(cookies, list) or len(cookies) > 20:
            raise ValueError("Web View options.cookies must be a list of at most 20 cookies")
        for cookie in cookies:
            cookie = _require_mapping(cookie, "cookie")
            if not isinstance(cookie.get("name"), str) or not cookie["name"]:
                raise ValueError("Each Web View cookie requires a name")
            if not isinstance(cookie.get("value"), str):
                raise ValueError("Each Web View cookie requires a value")

    for section in ("buttons", "user"):
        if section in options:
            _require_mapping(options[section], f"options.{section}")

    return options


@dataclass
class WebViewEntity:
    """Safe, display-oriented representation of a UC Web View entity."""

    entity_id: str
    name: str
    url: str
    state: str = "ON"
    zoom: int = 100
    reload_interval: int = 0
    show_navigation: bool = False
    device_api: bool = False
    auth_type: str = "none"
    cookie_count: int = 0
    user_agent: str = "default"
    options: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_definition(cls, definition: dict[str, Any]) -> WebViewEntity:
        """Build a Web View entity from an integration entity definition."""
        if not isinstance(definition, dict):
            raise ValueError("Web View definition must be an object")
        if definition.get("entity_type", "webview") != "webview":
            raise ValueError("Entity type must be webview")
        entity_id = definition.get("entity_id")
        if not isinstance(entity_id, str) or not entity_id:
            raise ValueError("Web View entity_id must be a non-empty string")
        features = definition.get("features", [])
        if not isinstance(features, list) or features:
            raise ValueError("Web View entities do not support features")

        options = _validate_options(definition.get("options"))
        attributes = _require_mapping(definition.get("attributes", {}), "attributes")
        state = attributes.get("state", "ON")
        if state not in _VALID_STATES:
            raise ValueError(f"Web View state {state!r} is not supported")

        auth = options.get("auth") or {}
        return cls(
            entity_id=entity_id,
            name=_localized_name(definition.get("name"), entity_id),
            url=options["url"],
            state=state,
            zoom=options.get("zoom", 100),
            reload_interval=options.get("reload_interval", 0),
            show_navigation=options.get("show_navigation", False),
            device_api=options.get("device_api", False),
            auth_type=auth.get("type", "none"),
            cookie_count=len(options.get("cookies", [])),
            user_agent=options.get("user_agent", "default"),
            options=copy.deepcopy(options),
        )

    def update_definition(self, definition: dict[str, Any]) -> None:
        """Apply a complete updated definition while retaining the last known state."""
        updated = self.from_definition(definition)
        current_state = self.state
        self.name = updated.name
        self.url = updated.url
        self.zoom = updated.zoom
        self.reload_interval = updated.reload_interval
        self.show_navigation = updated.show_navigation
        self.device_api = updated.device_api
        self.auth_type = updated.auth_type
        self.cookie_count = updated.cookie_count
        self.user_agent = updated.user_agent
        self.options = updated.options
        if "state" in definition.get("attributes", {}):
            self.state = updated.state
        else:
            self.state = current_state

    def update_attributes(self, attributes: dict[str, Any]) -> None:
        """Apply a Web View state update."""
        attributes = _require_mapping(attributes, "attributes")
        if "state" in attributes:
            state = attributes["state"]
            if state not in _VALID_STATES:
                raise ValueError(f"Web View state {state!r} is not supported")
            self.state = state

    def preview_options(self) -> dict[str, Any]:
        """Return a copy of the full validated options, including secrets, for the preview process only."""
        return copy.deepcopy(self.options)

    @property
    def display_details(self) -> str:
        """Return non-secret options useful while testing the page."""
        return (
            f"Zoom: {self.zoom}%  |  Reload: {self.reload_interval or 'Off'} s  |  "
            f"Navigation: {'On' if self.show_navigation else 'Off'}  |  "
            f"Device API: {'On' if self.device_api else 'Off'}  |  "
            f"Auth: {self.auth_type}  |  Cookies: {self.cookie_count}"
        )
