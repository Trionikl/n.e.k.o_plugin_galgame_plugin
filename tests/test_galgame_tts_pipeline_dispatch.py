from __future__ import annotations

from typing import Any

import pytest

from market_plugins.galgame_plugin.models import STORE_TTS_OUTPUT_PIPELINE
from market_plugins.galgame_plugin.plugin_entries.galgame_set_tts_pipeline import (
    _GalgameSetTtsPipelineMixin,
)


class _RecordingPersist:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    def persist_config_override(self, key: str, value: Any) -> bool:
        self.calls.append((key, value))
        return True


class _FakePlugin(_GalgameSetTtsPipelineMixin):
    def __init__(self) -> None:
        self._cfg = type("Cfg", (), {"tts_output_pipeline": "agent"})()
        self._persist = _RecordingPersist()
        self._config_service = None

    def _not_configured_message(self) -> str:
        return "plugin not configured"


@pytest.mark.asyncio
async def test_dispatch_via_pipeline_kwarg_sets_cfg_and_persists() -> None:
    plugin = _FakePlugin()

    result = await plugin.galgame_set_tts_pipeline(pipeline="direct")

    assert result.is_ok(), f"expected Ok, got {result!r}"
    assert result.value["tts_output_pipeline"] == "direct"
    assert plugin._cfg.tts_output_pipeline == "direct"
    assert plugin._persist.calls == [(STORE_TTS_OUTPUT_PIPELINE, "direct")]


@pytest.mark.asyncio
async def test_dispatch_via_value_kwarg_still_works() -> None:
    plugin = _FakePlugin()

    result = await plugin.galgame_set_tts_pipeline(value="off")

    assert result.is_ok()
    assert result.value["tts_output_pipeline"] == "off"
    assert plugin._cfg.tts_output_pipeline == "off"
    assert plugin._persist.calls == [(STORE_TTS_OUTPUT_PIPELINE, "off")]


@pytest.mark.asyncio
async def test_dispatch_without_any_value_is_err() -> None:
    plugin = _FakePlugin()

    result = await plugin.galgame_set_tts_pipeline()

    assert result.is_err()
    assert plugin._cfg.tts_output_pipeline == "agent"
    assert plugin._persist.calls == []


@pytest.mark.asyncio
async def test_dispatch_with_invalid_pipeline_is_err() -> None:
    plugin = _FakePlugin()

    result = await plugin.galgame_set_tts_pipeline(pipeline="bogus")

    assert result.is_err()
    assert plugin._cfg.tts_output_pipeline == "agent"
    assert plugin._persist.calls == []
