# cold-spawn: investigated, not built

**Date:** 2026-12-12
**Branch:** `v5.0-session-1`
**Status:** NOT IMPLEMENTED — awaiting a product decision
**Requested:** "detect lone subagent spawns missing the 5-min cache window
(cold vs warm), add a fix-rules entry proved by fix-scoreboard"

## Verdict

The pattern could not be found on this host under any of four
operationalizations. Building the detector anyway would mean inventing
thresholds for a phenomenon with zero observed instances, pricing a
counterfactual, and emitting a CLAUDE.md rule telling the user to change a
behaviour that has not been shown to cost them anything. That is the class of
claim this product exists to refuse, and the request's own acceptance criterion
— "proved by fix-scoreboard" — cannot be met with no instances to prove.

So the measurements are recorded here and the decision is left to the owner.

## Corpus

Measured read-only, 2026-12-12, from `~/.claude/projects/**`:

| | |
|---|---|
| parent transcripts | 74 |
| subagent transcripts | 39 (38 with linkable usage) |
| parents with a compaction | 19 |
| spawns, lone vs batched | 19 lone / 20 batched |

"Lone" = no sibling spawn whose first billed request is within 300s.

## What was tested, and what came back

### 1. Spawn happens >5 min after the parent's last billed request

**0 of 39.** A subagent is spawned *during* an active parent turn, so the
parent was billed seconds earlier by construction. The time-gap reading of
"cold" cannot fire for a subagent spawn.

### 2. A lone spawn's 5-minute cache write is never read back inside the window

**0 of 19 lone spawns.** Every lone spawn that wrote a 5m cache entry had a
`cache_read` against it within 300s — usually its own next turn. The premium is
paid for a cache that *is* used.

### 3. A lone spawn misses a warm cache that batched siblings share

**Premise unsupported.** If batching produced a warm prefix, the 2nd..Nth
sibling would show `cache_read` on its first billed request. Measured:

| group | n | first request with cache_read > 0 | median cache_read | median input |
|---|---|---|---|---|
| lone | 19 | 4 | 0 | 2 |
| batch leader (1st) | 6 | 1 | 0 | 2 |
| batch follower (2nd+) | 14 | 6 | 0 | 2 |

Followers do read a cache slightly more often than leaders (6/14 vs 1/6), which
is the right direction, but the median is 0 in all three groups and the first
request carries ~2 input tokens. There is no money in this difference, and n is
far too small to set a threshold on.

### 4. A long subagent run expires the *parent's* 5-minute cache

The most plausible reading, and the one with real candidates:

| | |
|---|---|
| subagent wall-clock span | median 632s, min 13s, max 10,496s |
| spans > 300s (parent's 5m window should lapse) | **29 of 39** |
| of those 29, parent's next request was cold (cache write, no read) | **0** |
| of those 29, parent's next request was warm | **29** |

29 clean candidates, zero cold outcomes. Whatever the client does across a long
subagent wait, the parent's next request still reads a cache on this host.
This is the measurement that most strongly contradicts the premise, because the
conditions for it were plentiful rather than absent.

## What this is not

Not a claim that cold spawns never happen. A corpus of 74 parents on one
machine over ~21 days of retained JSONL (transcripts are pruned, see
`docs/` resume-audit notes) cannot establish that. It is a claim that the
pattern is not present *here*, so it cannot be detected, priced or proved
*here*.

Also not a claim that subagent spawns are cheap. The median first billed
request carries ~2 input tokens, which says the prefix cost shows up elsewhere
in the transcript, not that it is absent. `burnctl subagent-audit` already
reports the subagent cost split, and `burnctl resume-audit` already reports
cache-bust signals including `ttl_5m_ratio` and `cache_read_ratio`. A
cold-spawn command would overlap both.

## Options for the owner

1. **Drop it.** The two existing commands already cover the cache-TTL surface,
   with thresholds derived when the signal was present.
2. **Ship an observation-only command** — print the lone/batched split and the
   per-spawn cache figures, with no waste claim, no price and no CLAUDE.md
   rule. Honest, and cheap, but it is a report rather than the detector that
   was asked for, and it would find nothing to act on today.
3. **Define the pattern from the outside.** If there is a specific episode
   behind the request — a session where a spawn demonstrably paid full input
   price for a prefix it should have had cached — point at it and the detector
   can be built against that evidence instead of against a guess.

Option 3 is the one that would produce a real feature. Options 1 and 2 are both
defensible; inventing thresholds is not.
