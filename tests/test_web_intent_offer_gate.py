"""Regression: toggle on + no web intent must not offer web tools."""
import pytest
from pathlib import Path

_CHAT_ROUTES = Path(__file__).resolve().parent.parent / "routes" / "chat_routes.py"


def test_web_tool_offer_requires_intent_not_just_toggle():
    """The disabled_tools logic must gate web tools on intent, not just toggle."""
    source = _CHAT_ROUTES.read_text(encoding="utf-8")
    # The fix introduces _has_web_intent and uses it in the disabled_tools checks
    assert "_has_web_intent" in source
    # The toggle alone must not un-disable web tools
    assert "_search_enabled and _has_web_intent" in source
    # Authority never derives a grant from the toggle
    assert "_search_enabled" not in source.split("capabilities=")[1].split(")")[0]


def test_forced_tools_web_requires_intent():
    """_forced_tools must not add web tools from toggle alone."""
    source = _CHAT_ROUTES.read_text(encoding="utf-8")
    # Find the _forced_tools web section
    idx = source.index("_forced_tools = set(WEB_TOOL_NAMES)")
    # The line before should check _has_web_intent
    context = source[max(0, idx - 120):idx]
    assert "_has_web_intent" in context
