"""System-prompt registry (the `system_prompt_optimisation` pattern).

Maps (agent role, flag config) to a frozen prompt version. This is the one place
that knows every version:

  * flag OFF -> SYSTEM_PROMPT_BASELINE_VERSION ("v1", the original prompt). The
    v1 entry IS the original constant, not a copy, so OFF is byte-identical to the
    pre-pattern behaviour by construction.
  * flag ON  -> the configured version (`params.version`, default "v2"); an
    unknown version falls back to the default and logs a warning.

The prompt is chosen where the agent is constructed (`Agent(system_prompt=...)`).
The orchestrator is rebuilt every turn, so a flag flip applies on the next turn --
the same construction-time toggle as prompt caching's `CacheConfig`, no hook.

Only the orchestrator has versions in V1 (it carries ~2/3 of all system-prompt
text and runs on Sonnet). The registry is keyed by role so the specialists can
be added later as new entries without a new mechanism.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from agents.orchestrator.prompts import ORCHESTRATOR_PROMPT, ORCHESTRATOR_PROMPT_V2
from shared.flags_schema import (
    SYSTEM_PROMPT_BASELINE_VERSION,
    SYSTEM_PROMPT_DEFAULT_VERSION,
    FlagConfig,
)

logger = logging.getLogger(__name__)

# role -> version -> frozen prompt text. Never edit an entry's text in place:
# tests pin each version's SHA-256. Add a new version instead.
PROMPTS: dict[str, dict[str, str]] = {
    "orchestrator": {
        "v1": ORCHESTRATOR_PROMPT,
        "v2": ORCHESTRATOR_PROMPT_V2,
    },
}


@dataclass(frozen=True)
class ResolvedPrompt:
    """The system prompt chosen for one agent role on this turn."""

    role: str
    version: str
    text: str
    baseline_chars: int  # len(v1) for the role, so telemetry can show the reduction

    @property
    def chars(self) -> int:
        return len(self.text)


def resolve_system_prompt(role: str, flags: FlagConfig) -> ResolvedPrompt:
    """The prompt version + text for `role` under `flags`."""
    versions = PROMPTS[role]
    if not flags.system_prompt_optimisation.enabled:
        version = SYSTEM_PROMPT_BASELINE_VERSION
    else:
        version = flags.system_prompt_params().version
        if version not in versions:
            logger.warning(
                "[system_prompt] unknown version %r for %s; using %s",
                version,
                role,
                SYSTEM_PROMPT_DEFAULT_VERSION,
            )
            version = SYSTEM_PROMPT_DEFAULT_VERSION
    return ResolvedPrompt(
        role=role,
        version=version,
        text=versions[version],
        baseline_chars=len(versions[SYSTEM_PROMPT_BASELINE_VERSION]),
    )
