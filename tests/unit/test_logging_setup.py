"""The ambient request context must not discard a value a call site supplied."""

from __future__ import annotations

import logging

from subzero.logging_setup import ContextFilter, principal_var, provider_var, tool_var

_LOGGER = logging.getLogger("subzero.logging_setup.test")


def _filtered(**extra: object) -> logging.LogRecord:
    record = _LOGGER.makeRecord(
        _LOGGER.name, logging.INFO, __file__, 1, "an event", (), None, extra=extra or None
    )
    ContextFilter().filter(record)
    return record


def test_supplied_provider_survives_the_filter() -> None:
    record = _filtered(provider="grok", id="abc")
    assert record.provider == "grok"
    assert record.id == "abc"


def test_supplied_principal_survives_the_filter() -> None:
    record = _filtered(principal="djm385@gmail.com")
    assert record.principal == "djm385@gmail.com"


def test_absent_fields_fall_back_to_the_ambient_context() -> None:
    provider_token = provider_var.set("claude")
    principal_token = principal_var.set("subject-1")
    tool_token = tool_var.set("session_update")
    try:
        record = _filtered()
    finally:
        provider_var.reset(provider_token)
        principal_var.reset(principal_token)
        tool_var.reset(tool_token)
    assert record.provider == "claude"
    assert record.principal == "subject-1"
    assert record.tool == "session_update"
    assert record.request_id == "-"


def test_ambient_default_is_used_when_nothing_is_supplied() -> None:
    assert _filtered().provider == "-"


def test_secrets_are_still_redacted() -> None:
    record = _filtered(provider="muse", device_token="szd_secret", api_key="sk-1")
    assert record.device_token == "[redacted]"
    assert record.api_key == "[redacted]"
    assert record.provider == "muse"
