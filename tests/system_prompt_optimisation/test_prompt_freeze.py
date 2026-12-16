"""Prompt-freeze tests: no strands import, so they can never be skipped with the rest."""

from __future__ import annotations

import hashlib
import re

import pytest

from agents.orchestrator.prompts import ORCHESTRATOR_PROMPT, ORCHESTRATOR_PROMPT_V2
from tokenomics.system_prompts import PROMPTS

# Every (role, version) is FROZEN: a one-byte change invalidates the cached
# prefix for every session. If this test fails, do NOT update the hash -- revert
# the edit and add a new version (v3, ...) to tokenomics/system_prompts.py.
FROZEN_SHA256 = {
    ("orchestrator", "v1"): "e18adab52a9c92acc0859e765f0510d08a45576f806d2f79e82630db08215ad1",
    ("orchestrator", "v2"): "879056b70b8f693ef9931aebc7b11d52a91d3f61a7f5bd151162cf46f9d87066",
}


# ---- frozen versions (byte-stability) --------------------------------------


def test_every_registered_version_is_frozen():
    registered = {(role, v) for role, versions in PROMPTS.items() for v in versions}
    assert registered == set(FROZEN_SHA256), "register the new version's hash in FROZEN_SHA256"
    for (role, version), expected in FROZEN_SHA256.items():
        actual = hashlib.sha256(PROMPTS[role][version].encode("utf-8")).hexdigest()
        assert actual == expected, (
            f"{role} prompt {version} changed. Frozen versions must never be edited "
            "(a one-byte change breaks the prompt cache for every session); revert it "
            "and add a new version instead."
        )


@pytest.mark.parametrize("role,version", sorted(FROZEN_SHA256))
def test_no_volatile_content(role, version):
    text = PROMPTS[role][version]
    assert "{" not in text and "}" not in text, "no format placeholders in a cached prefix"
    assert not re.search(r"\b\d{4}-\d{2}-\d{2}\b", text), "no dates in a cached prefix"
    # (Fixed example ids such as v1's "ORD-1002" are static text, so they are fine.)


# ---- v2 keeps the rules that carry behaviour --------------------------------


def test_v2_keeps_required_rules():
    v2 = ORCHESTRATOR_PROMPT_V2
    for must in (
        "ask_knowledge",
        "ask_order",
        "signed-in customer",
        "Never invent order numbers",
        "tracking numbers",
        "dates",
        "prices",
        "policy",
        "Call only the specialists you need",
        "human agent",
        "Never mention tools, customer ids",
    ):
        assert must in v2, f"v2 dropped a required rule: {must!r}"


def test_v2_is_materially_shorter():
    assert len(ORCHESTRATOR_PROMPT_V2) <= 0.6 * len(ORCHESTRATOR_PROMPT)
