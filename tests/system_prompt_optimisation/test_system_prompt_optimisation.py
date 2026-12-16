"""Unit tests for the system-prompt optimisation lever (offline -- no model calls, no AWS).

Mirrors tests/model_routing/: covers the flag schema, the prompt registry,
per-turn telemetry, the benchmark roll-up, and a stubbed handle_turn on both
orchestrator exit paths. The frozen-version and v2-rule checks live in
test_prompt_freeze.py, which does not need strands and so is never skipped.
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import sys
from types import SimpleNamespace

import pytest

pytest.importorskip("strands")

from strands.types.exceptions import MaxTokensReachedException

import agents.orchestrator.agent as agent_mod
from agents.orchestrator.pattern_telemetry import record_system_prompt
from agents.orchestrator.prompts import ORCHESTRATOR_PROMPT, ORCHESTRATOR_PROMPT_V2
from shared.flags_schema import ALL_FEATURES, SYSTEM_PROMPT_OPTIMISATION, FlagConfig
from tokenomics import flags as flags_mod
from tokenomics.identity import RunContext
from tokenomics.system_prompts import resolve_system_prompt

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _flags(on: bool, **params) -> FlagConfig:
    return FlagConfig.from_dict({SYSTEM_PROMPT_OPTIMISATION: {"enabled": on, "params": params}})


# ---- flag schema -----------------------------------------------------------


def test_schema_round_trip_and_signature():
    cfg = _flags(True, version="v2")
    again = FlagConfig.from_dict(cfg.to_dict())
    assert again.system_prompt_optimisation.enabled is True
    assert again.system_prompt_params().version == "v2"
    assert "system_prompt_optimisation=v2" in again.flag_signature()
    # Different versions must produce different signatures (metering/benchmark identity).
    assert _flags(True, version="v1").flag_signature() != again.flag_signature()
    assert SYSTEM_PROMPT_OPTIMISATION in ALL_FEATURES


def test_missing_flag_is_off():
    cfg = FlagConfig.from_dict({"prompt_cache": {"enabled": True}})
    assert cfg.system_prompt_optimisation.enabled is False
    assert "system_prompt_optimisation" not in cfg.flag_signature()


def test_version_defaults_to_v2():
    assert _flags(True).system_prompt_params().version == "v2"
    assert _flags(True, version="").system_prompt_params().version == "v2"


# ---- registry --------------------------------------------------------------


def test_off_resolves_to_the_original_prompt_object():
    resolved = resolve_system_prompt("orchestrator", _flags(False))
    assert resolved.version == "v1"
    # The same object, not a copy: OFF is byte-identical to pre-pattern behaviour.
    assert resolved.text is ORCHESTRATOR_PROMPT


def test_off_ignores_a_configured_version():
    assert resolve_system_prompt("orchestrator", _flags(False, version="v2")).version == "v1"


def test_on_resolves_to_v2():
    resolved = resolve_system_prompt("orchestrator", _flags(True))
    assert resolved.version == "v2"
    assert resolved.text is ORCHESTRATOR_PROMPT_V2
    assert resolved.baseline_chars == len(ORCHESTRATOR_PROMPT)
    assert resolved.chars == len(ORCHESTRATOR_PROMPT_V2)


def test_unknown_version_falls_back_to_default(caplog):
    resolved = resolve_system_prompt("orchestrator", _flags(True, version="v99"))
    assert resolved.version == "v2"
    assert "unknown version" in caplog.text


# ---- per-turn telemetry ----------------------------------------------------


def test_record_system_prompt_off_is_none():
    flags = _flags(False)
    assert record_system_prompt(flags, resolve_system_prompt("orchestrator", flags)) is None


def test_record_system_prompt_on_block():
    flags = _flags(True)
    block = record_system_prompt(flags, resolve_system_prompt("orchestrator", flags))
    assert block == {
        "enabled": True,
        "version": "v2",
        "chars": {"orchestrator": len(ORCHESTRATOR_PROMPT_V2)},
        "baseline_chars": {"orchestrator": len(ORCHESTRATOR_PROMPT)},
    }


# ---- control-plane roll-up -------------------------------------------------


def _load_cp_metrics():
    path = os.path.join(_ROOT, "src", "control-plane", "lib", "metrics.py")
    spec = importlib.util.spec_from_file_location("cp_metrics_system_prompt", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_metrics_aggregate_rolls_up_system_prompt():
    metrics = _load_cp_metrics()
    block = {"version": "v2", "chars": {"orchestrator": 1564}, "baseline_chars": {"orchestrator": 3879}}
    agg = metrics.aggregate([{"usage": {"system_prompt": block}}, {"usage": {"system_prompt": block}}])
    assert agg["system_prompt_versions"] == ["v2"]
    assert agg["system_prompt_chars"] == 1564
    assert agg["system_prompt_baseline_chars"] == 3879
    # Absent block -> empty / zero (independently deployable planes).
    off = metrics.aggregate([{"usage": {"cost_usd": 0.0}}])
    assert off["system_prompt_versions"] == []
    assert off["system_prompt_chars"] == 0


def test_feature_stats_system_prompt_branch():
    if (p := os.path.join(_ROOT, "src", "control-plane")) not in sys.path:
        sys.path.insert(0, p)
    for var in ("FLAGS_TABLE", "RUNS_TABLE", "USAGE_PLANS_TABLE", "METRICS_TABLE"):
        os.environ.setdefault(var, f"test-{var.lower()}")
    try:
        bm = importlib.import_module("handlers.benchmarks")
    except Exception as exc:
        pytest.skip(f"control-plane benchmarks not importable offline: {exc!r}")

    m = {"system_prompt_versions": ["v2"], "system_prompt_chars": 1564, "system_prompt_baseline_chars": 3879}
    stats = {s["key"]: s["value"] for s in bm._feature_stats(["system_prompt_optimisation"], m)}
    assert stats["Prompt version"] == "v2"
    assert stats["Orchestrator prompt size"] == "1,564 chars (-60% vs v1)"
    # Feature not in the run -> no rows, even if the metrics carry the fields.
    assert bm._feature_stats([], m) == []


# ---- handle_turn integration (stubbed orchestrator -- no Bedrock) ----------


def _fake_agent_class(*, result=None, raises=None, seen=None):
    class _FakeAgent:
        def __init__(self, **kwargs):
            if seen is not None:
                seen.append(kwargs.get("system_prompt"))
            self.messages = []
            self.event_loop_metrics = SimpleNamespace(
                accumulated_usage={"inputTokens": 60, "outputTokens": 8}
            )

        def __call__(self, message=None, **kw):
            if raises is not None:
                raise raises
            return result

    return _FakeAgent


def _run_turn(monkeypatch, fake_cls, on: bool):
    monkeypatch.setattr(agent_mod, "Agent", fake_cls)
    flags_mod.set_override(_flags(on))
    try:
        ctx = RunContext(user_id="itest-user", profile={"name": "Bob", "tier": "prime"}, run_id=None)
        return agent_mod.handle_turn("What can you help with?", ctx)
    finally:
        flags_mod.set_override(None)


_RESULT = SimpleNamespace(
    stop_reason="end_turn",
    metrics=SimpleNamespace(accumulated_usage={"inputTokens": 100, "outputTokens": 20}),
)


def test_handle_turn_on_uses_v2_and_reports_it(monkeypatch):
    seen: list = []
    tr = _run_turn(monkeypatch, _fake_agent_class(result=_RESULT, seen=seen), on=True)
    assert seen == [ORCHESTRATOR_PROMPT_V2]
    assert tr.usage["system_prompt"]["version"] == "v2"


def test_handle_turn_off_uses_v1_and_omits_block(monkeypatch):
    seen: list = []
    tr = _run_turn(monkeypatch, _fake_agent_class(result=_RESULT, seen=seen), on=False)
    assert seen == [ORCHESTRATOR_PROMPT]
    assert "system_prompt" not in tr.usage


def test_handle_turn_on_maxtokens_path_reports_it(monkeypatch):
    tr = _run_turn(monkeypatch, _fake_agent_class(raises=MaxTokensReachedException("cap")), on=True)
    assert tr.usage["system_prompt"]["version"] == "v2"
    assert tr.reply  # non-empty fallback reply


@pytest.mark.parametrize("on", [True, False])
def test_failed_turn_usage_event_reports_prompt_version(monkeypatch, on):
    # A turn that raises after model calls started still emits a usage event
    # (for its spend); it must report which prompt ran, like the other paths.
    from agents.orchestrator import turn_results

    events: list[dict] = []
    monkeypatch.setattr(turn_results.metering, "emit_usage", lambda **kw: events.append(kw))
    boom = RuntimeError("bedrock exploded")
    with pytest.raises(RuntimeError) as exc:
        _run_turn(monkeypatch, _fake_agent_class(raises=boom), on=on)
    assert exc.value is boom
    assert len(events) == 1
    if on:
        assert events[0]["usage"]["system_prompt"]["version"] == "v2"
    else:
        assert "system_prompt" not in events[0]["usage"]
