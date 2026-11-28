"""Fakes for the two Cursor seams: the macOS keychain read and the model API request.

No test may run `security` or open a connection. `block_cursor_reach` makes either
fail the test that reaches it, and `CursorApi` stands in for the model API.
"""

from __future__ import annotations

import io
import json
from unittest import mock

CURSOR_ENV = ("CURSOR_CONFIG_DIR", "CURSOR_AUTH_TOKEN", "CURSOR_API_KEY")
TOKEN = "synthetic-cursor-token-not-real"


def drop_cursor_env(env):
    """Remove the variables that would point a test at a developer's Cursor setup."""

    for name in CURSOR_ENV:
        env.pop(name, None)
    return env


def api_variant(slug, *, max_mode=None, context=None, string_form=False):
    """One variant. Protobuf JSON leaves out a false flag, so `max_mode=None` writes none."""

    variant = {"variantStringRepresentation" if string_form else "legacySlug": slug}
    if max_mode is not None:
        variant["isMaxMode"] = max_mode
    if context is not None:
        variant["parameterValues"] = [{"id": "context", "value": context}, {"id": "effort", "value": "high"}]
    return variant


def api_model(name, variants, *, non_max=True):
    model = {"name": name, "variants": variants}
    if non_max is not None:
        model["supportsNonMaxMode"] = non_max
    return model


def default_api_models():
    """Three models for the slugs the fake `cursor-agent models` lists."""

    return [
        api_model("GPT-5.4 Mini", [api_variant("gpt-5.4-mini-low")]),
        api_model("Claude Opus 5.5", [api_variant("claude-opus-5-5-high", context="300k")], non_max=False),
        api_model("Composer 2.5", [api_variant("composer-2.5", context="200k")]),
    ]


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


class CursorApi:
    """Replaces `_cursor_urlopen`: records each request, then answers or raises."""

    def __init__(self, models=None, *, body=None, error=None):
        self.models = default_api_models() if models is None else models
        self.body = body
        self.error = error
        self.requests = []
        self.timeouts = []

    def fail(self, error):
        self.error = error

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        self.timeouts.append(timeout)
        if self.error is not None:
            raise self.error
        body = self.body if self.body is not None else json.dumps({"models": self.models}).encode()
        return FakeResponse(body)


def block_cursor_reach(testcase, *modules):
    """Fail any test that would run `security` or open a real Cursor connection."""

    def reached(*arguments, **keywords):
        raise AssertionError("a test reached the real macOS keychain or the Cursor network")

    for module in modules:
        for name in ("_cursor_security_run", "_cursor_urlopen"):
            patcher = mock.patch.object(module, name, side_effect=reached)
            patcher.start()
            testcase.addCleanup(patcher.stop)


def install_cursor_api(testcase, api, *modules):
    for module in modules:
        patcher = mock.patch.object(module, "_cursor_urlopen", api)
        patcher.start()
        testcase.addCleanup(patcher.stop)
    return api
