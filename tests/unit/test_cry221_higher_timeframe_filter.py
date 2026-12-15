"""Unit test CRY-221 (CK-2): bộ lọc khung lớn cho setup trong overlay bot v2."""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from tests.unit.test_bot_config_resolver import World

from trading_bot.admin.web_router import _overlay_from_form
from trading_bot.config.bot_settings import BotConfigOverlay
from trading_bot.domain.market.overview import evaluate_higher_timeframe_filter


def test_bot_config_overlay_v1_rejects_htf_filter_and_v2_accepts() -> None:
    with pytest.raises(ValidationError):
        BotConfigOverlay.model_validate({"schema_version": 1, "higher_timeframe_filter": "block"})

    v2 = BotConfigOverlay.model_validate(
        {"schema_version": 2, "higher_timeframe_filter": "warn"}
    )
    assert v2.schema_version == 2
    assert v2.higher_timeframe_filter == "warn"


def test_resolver_preserves_v1_hash_and_applies_v2_htf_filter() -> None:
    world = World()
    v1 = world.resolve(world.version({"schema_version": 1}))
    v2_off_ver = world.version({"schema_version": 2, "higher_timeframe_filter": "off"})
    v2_off_ver.schema_version = 2
    v2_off = world.resolve(v2_off_ver)
    v2_block_ver = world.version({"schema_version": 2, "higher_timeframe_filter": "block"})
    v2_block_ver.schema_version = 2
    v2_block = world.resolve(v2_block_ver)

    assert v1.higher_timeframe_filter == "off"
    assert v1.verify_hash()
    assert v2_off.higher_timeframe_filter == "off"
    assert v2_off.verify_hash()
    assert v2_block.higher_timeframe_filter == "block"
    assert v2_block.verify_hash()
    assert v2_block.effective_hash != v2_off.effective_hash
    assert v2_block.strategy.release_content_hash == v1.strategy.release_content_hash


def test_evaluate_higher_timeframe_filter_modes() -> None:
    blocked = evaluate_higher_timeframe_filter(
        mode="block", setup_direction="LONG", higher_trend="down"
    )
    assert blocked["allowed"] is False
    assert blocked["reason_code"] == "HIGHER_TIMEFRAME_CONFLICT"

    warned = evaluate_higher_timeframe_filter(
        mode="warn", setup_direction="SHORT", higher_trend="up"
    )
    assert warned["allowed"] is True
    assert warned["reason_code"] == "HIGHER_TIMEFRAME_WARNING"

    off_mode = evaluate_higher_timeframe_filter(
        mode="off", setup_direction="LONG", higher_trend="down"
    )
    assert off_mode["allowed"] is True
    assert off_mode["warning"] is None

    aligned = evaluate_higher_timeframe_filter(
        mode="block", setup_direction="LONG", higher_trend="up"
    )
    assert aligned["allowed"] is True


def test_overlay_from_form_switches_to_v2_only_when_htf_filter_selected() -> None:
    plain = _overlay_from_form({})
    assert plain == {"schema_version": 1}

    with_htf = _overlay_from_form({"higher_timeframe_filter": "block"})
    assert with_htf == {"schema_version": 2, "higher_timeframe_filter": "block"}
