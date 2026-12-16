# System Prompt Optimisation — Optimisation Pattern

Deeper technical reference for the `system_prompt_optimisation` lever. For the quick tour see
`DEVELOPER_GUIDE.md §3.6`.

---

## 1. The problem

The system prompt is **re-sent on every model call**, so every token in it is paid for again on
every call, every turn, every session. The orchestrator's prompt is the largest fixed block in the
request: ~3.9k characters (~970 tokens, estimated as characters ÷ 4), sent on about two Claude
Sonnet 5.5 calls per turn.

Much of it repeats itself. The specialist descriptions restate the `ask_knowledge` / `ask_order`
tool docstrings, which the model already receives in the same request, and "don't fabricate /
ground every claim" is stated three times under Rules and again under Conversation memory. The
cost of a long prompt grows linearly with traffic.

This is **AWS Well-Architected Agentic AI Lens — AGENTCOST02-BP02**, which recommends compressing
system prompts to the minimum tokens needed for accurate task completion, and versioning prompts so
cost can be tracked per version.

## 2. The lever

A flag-gated overlay (`system_prompt_optimisation`), OFF by default. ON → the orchestrator is built
with a trimmed, frozen prompt version (`v2`). OFF → the original prompt (`v1`), byte-identical to
the pre-pattern behaviour (the honest baseline). No new SDK mechanism: the prompt is chosen where
the orchestrator is already constructed each turn, and the prompt-caching pattern is unchanged.

Each prompt text has a version label: `v1` is the original prompt, and every change ships as the
next number (`v2`, `v3`, …). Versions are never edited once released.

| Version | Size | What it is |
|---|---|---|
| `v1` | 3,879 chars (~970 tokens) | The original `ORCHESTRATOR_PROMPT`. Used when the flag is OFF |
| `v2` | 1,564 chars (~390 tokens), **−60%** | Same rules, repetition removed. Used when the flag is ON |

**What was trimmed (`v1` → `v2`).** Rules kept, repetition removed. The "never invent" list is kept
word for word and the routing rules are kept in substance, because they carry the behaviour.

| `v1` section | `v2` | Why |
|---|---|---|
| Intro + Your role | Merged into one short paragraph | Same content said twice |
| The specialists you can delegate to | Folded into the Routing bullets (each tool's topics, plus "it already acts on the signed-in customer") | The tool docstrings, sent in the same request, already describe each tool |
| How to classify and route | Reworded and shortened; example questions dropped | The behaviour that matters most |
| Conversation memory | One short paragraph | Same rule, fewer words |
| Rules | Deduplicated into three bullets | "Don't fabricate" was stated three times |
| Response style + Outcome | Merged into one Style paragraph | Kept the format, length and escalation rules; dropped "plain language, avoid hype" and "resolve the conversation" |

**Scope: orchestrator only.** It holds ~2/3 of all system-prompt text and runs on the most expensive
model. The specialists' prompts are ~215–265 tokens on Haiku 5.5, so trimming them saves close to
nothing, and their prefixes are likely already below Bedrock's cache minimum.

**Tool docstrings are not changed.** They are part of the fixed prefix too, but they are shared by
both runs, so editing them would change the baseline. The duplication is removed from the prompt.

## 3. High-level architecture

```
  Customer ──HTTPS──► Chat UI (S3 + CloudFront) ──POST /chat──► Chat API (API GW + Lambda)
                                                                          │ InvokeAgentRuntime
  ═══════════════ APP PLANE — AgentCore Runtime (Strands) ════════════════╪═════════════════════
                                                                          ▼
  Tokenomics-Flags (DynamoDB): system_prompt_optimisation = on | off
     └─ read per turn ──► resolve_system_prompt("orchestrator", flags)
                            OFF → v1 (original, byte-identical)
                            ON  → params.version (default v2; unknown → v2)
                                          │
                                          ▼
  ┌────────────────────────────────────────────────────────────────────────────────────┐
  │ ORCHESTRATOR — Agent(system_prompt = orch_prompt.text,                             │
  │                      tools = [ask_knowledge, ask_order])                           │
  │ built fresh every turn → a flag flip applies on the next turn                      │
  └────────────────────────────────────────────────────────────────────────────────────┘
                │ ask_knowledge                                  │ ask_order
                ▼                                                ▼
     KNOWLEDGE (prompt unchanged)                     ORDER (prompt unchanged)
                │                                                │
                ▼  all model calls                               ▼
  ┌────────────────────────────────────────────────────────────────────────────────────┐
  │ Amazon Bedrock — request prefix: tools → system → messages                         │
  │ (prompt cache, when ON, places a checkpoint after the system prompt)               │
  └────────────────────────────────────────────────────────────────────────────────────┘

  per turn: usage + system_prompt block (version · chars · baseline_chars)
     ├─ in the turn response ──► benchmark roll-up:
     │                           "Prompt version" · "Orchestrator prompt size" (e.g. "1,564 chars (-60% vs v1)")
     └─ UsageRecorded (EventBridge) ──► metering consumer ──► live analytics
```

## 4. Choosing and freezing the prompt (`src/app-plane/tokenomics/system_prompts.py`)

**The registry** maps `(role, flags)` to a `ResolvedPrompt(role, version, text, baseline_chars)`:

- **OFF → `v1`.** The `v1` entry *is* the original `ORCHESTRATOR_PROMPT` object, not a copy, so OFF
  is byte-identical by construction.
- **ON → `params.version`** (default `v2`). An unknown version falls back to `v2` with a warning.
  The version string only selects a frozen text; it is never interpolated into a prompt.
- **Construction time, not a hook.** `handle_turn` passes `orch_prompt.text` to
  `Agent(system_prompt=...)`. The orchestrator is rebuilt every turn, so a flag flip applies on the
  next turn with no redeploy, the same toggle behaviour as prompt caching's `CacheConfig`. A hook
  that rewrites the prompt mid-turn would add a moving part and could change the prompt between
  calls of one turn, which would also miss the cache.
- **Memory restore is unaffected.** AgentCore Memory restores messages keyed by
  `(session_id, agent_id)`; the system prompt is not persisted, so toggling mid-session is safe.

**Every version is frozen.** A one-byte change to the system prompt invalidates the cached prefix
for every session. So `tests/system_prompt_optimisation/` pins the SHA-256 of every
`(role, version)` text; editing a frozen version fails the unit tests (`make test`). To change a
prompt, add a new version (`v3`) and register it, never edit an existing one. The same tests check
that no version contains `{}` format placeholders or ISO dates (nothing volatile in a cached
prefix), that `v2` still carries every required rule (both tools, the "never invent" list, human
escalation, no internal names), and that it stays at least 40% shorter than `v1`.

## 5. Interaction with prompt caching

Verified against strands-agents 1.61.0 and the Bedrock prompt-caching guide:

- Bedrock processes cache checkpoints in the order **tools → system → messages** and matches by
  prefix. `CacheConfig(strategy="auto")` (the prompt-caching pattern) places one checkpoint at the
  end of the system prompt and one on the last user message, so the orchestrator's first
  checkpoint covers tools + system.
- Claude Sonnet 5.5 and Haiku 5.5 need **512 tokens per cache checkpoint**. The orchestrator's
  tools + `v2` prompt stays above it, so the trimmed prompt still caches (cache hit rate in the
  benchmark below: 87.2% → 87.9%).
- **The cached prefix is shared across sessions**: after a few cache writes, almost every call within
  the TTL reads it (each hit resets the TTL; cross-Region inference can add writes). With caching ON,
  trimmed tokens are therefore almost all cache reads ($0.10/M on Sonnet 5.5, vs $2.00/M for
  uncached input), so trimming saves very little once the prompt is cached.

| Prompt cache | What the trimmed tokens would have cost | Effect of `v2` |
|---|---|---|
| OFF | Full input price on every call | Clear saving on every turn |
| ON, warm cache | Cache reads | Roughly neutral |
| ON, cold cache (gaps longer than the TTL, low traffic, a routing switch to a cold model) | One cache write per expiry | Small saving |

**Message for partners:** the two levers save on the same tokens. Trimming pays off where the prompt
isn't cached; once it is cached, it is already cheap. If dynamic content is ever needed in a
prompt, put it after the cache checkpoint (Strands honours a caller-placed `cachePoint` block in a
`list[SystemContentBlock]` prompt), never inside the cached prefix.

## 6. Telemetry, metering & benchmarks

Each turn adds a `system_prompt` block to the usage payload when the flag is ON — `version`,
`chars` and `baseline_chars` for the orchestrator — on every path that ran the orchestrator: a
normal turn, an output-cap cutoff, and a turn that failed after model calls had started.
`flag_signature()` carries the configured version (`system_prompt_optimisation=v2`); the block records
the version that actually ran (an unknown configured version falls back to `v2`) and the prompt
size. It rides inside the existing
`UsageRecorded` EventBridge event (no new event type, no new table). There is no new cost bucket: a
shorter prompt simply shows up as fewer orchestrator input tokens. `lib/metrics.aggregate` rolls up
the version and size per run, and `handlers/benchmarks._feature_stats` renders **Prompt version**
and **Orchestrator prompt size** alongside the baseline-vs-candidate cost delta.

### Benchmark results

Measured on a deployed stack with the Benchmarking page's full scenario set (5 conversations × 5
turns, 25 customer turns per run). Run A = prompt optimisation OFF (`v1`), Run B = ON (`v2`); every
other feature is identical between A and B. A **control** run (identical settings on both sides,
memory on, prompt optimisation off) varied by **5.4%** in cost from chance alone, so differences
smaller than about ±5% are noise.

| Other features (on in both runs) | Cost OFF → ON | Saving | Orchestrator input tokens |
|---|---|---|---|
| Conversation memory only | $0.3066 → $0.2505 | **18.3%** | −23% |
| None (memory off) | $0.2876 → $0.2132 | **25.9%** | −34% |
| Memory + context management | $0.3367 → $0.2426 | **28.0%** | −33% |
| Memory + model routing | $0.1546 → $0.1117 | **27.7%** | −21% |
| Memory + prompt caching | $0.0909 → $0.0924 | ~0% (within noise) | −18% (cache reads) |

- **No conflicts.** No combination made prompt optimisation measurably more expensive. Its savings
  stack with context management and model routing.
- **Bigger saving with less history.** With memory off, or with context management keeping the
  history short, the system prompt is a larger share of each request, so trimming it removes a
  larger share of the cost.
- **Model routing:** the dollar saving is a little smaller than with memory only ($0.043 vs $0.056)
  because some orchestrator steps already run on Haiku; part of the 27.7% comes from routing making
  slightly different decisions between runs.
- **All features together.** With memory, prompt caching, context management, model routing and
  prompt optimisation all on, the same workload cost **73% less** than with everything off
  ($0.2870 → $0.0780) and than with memory only ($0.3013 → $0.0804). These are separate runs from
  the table, so their baselines differ slightly from the table's. That is the framework's combined
  saving; with caching on, prompt optimisation contributes little of it.
- **Live chat** (same question, fresh conversation, flag OFF → ON): "What is your return policy?"
  4,213 → 2,707 orchestrator tokens, $0.0100 → $0.0070 per turn, with the same answer.

## 7. Configuration

| Flag | `system_prompt_optimisation` — on/off only in the UI |
|------|------------------------------------------------------|
| Params | `version` — the prompt version used when ON (default `v2`; unknown ⇒ `v2`). OFF always uses `v1` |
| Applies | at orchestrator construction — next turn; no redeploy |
| Infra | none: no new model, table, permission or environment variable |

## 8. Quality tradeoff

Low–medium, not formally scored in V1. `v2` keeps every rule and only drops repetition, but shorter
instructions can shift routing or tone. Across the five comparisons in the table and the control
(300 replies), specialist calls matched between OFF and ON as often as the control matched itself
(20–22 of 25 turns), there were no errors, and the facts in the answers were unchanged.

One consistent behaviour change: `v1` has a separate "Outcome" section about escalation and often
offers to escalate to a human agent; `v2` folds this into one sentence, offers it less often, and
tells the customer to contact support instead. If the escalation offer should stay, restore it in
a new version (`v3`); `v2` is frozen.

**Not done in V1:** trimming the specialist prompts; compressing tool docstrings; dropping the
memory section when memory is off (it would tie two flags together and split the cache by flag
combination); storing versions in Bedrock Prompt Management (in-code constants frozen by test give
the same immutability with git as history); generating the trimmed version with Bedrock Advanced
Prompt Optimization, whose `shortenPrompt` option returns a shorter prompt only if it scores at
least as well on an evaluation set — a natural follow-up for partners shortening their own prompts.

## 9. References

- [AWS Well-Architected Agentic AI Lens — AGENTCOST02-BP02 Cost optimize token consumption through efficient prompt engineering](https://docs.aws.amazon.com/wellarchitected/latest/agentic-ai-lens/agentcost02-bp02.html)
- [Amazon Bedrock prompt caching](https://docs.aws.amazon.com/bedrock/latest/userguide/prompt-caching.html)
- [Amazon Bedrock Advanced Prompt Optimization — shorten prompts](https://docs.aws.amazon.com/bedrock/latest/userguide/advanced-prompt-optimization-shorten.html)
