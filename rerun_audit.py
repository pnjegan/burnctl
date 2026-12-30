"""burnctl rerun-audit — subagent work paid for twice after a compaction.

The pattern, in one line: a parent session spawns a subagent, the subagent's
result lands in the parent's context, auto-compaction later drops it, and the
parent spawns the SAME subagent again to get the answer back.

What is observed and what is inferred -- the distinction matters, so it is drawn
here rather than left to a reader:

  OBSERVED  the same spawn request, byte-for-byte in (subagent_type,
            description, prompt), issued more than once in one parent
            transcript, with at least one compaction event strictly between two
            of those issues. Both halves are read from the transcript.
  OBSERVED  the compaction's own numbers: preTokens, postTokens and
            cumulativeDroppedTokens come from the `compactMetadata` the client
            writes, not from any estimate of ours.
  MEASURED  the tokens of the subagent transcripts under that parent, and their
            cost where pricing.py can name the model.
  INFERRED  that the re-issue was CAUSED by the compaction. A repeat with a
            compaction in between is consistent with a dropped result, and it is
            the signal worth showing an operator, but it is not proof: an
            operator may re-run the same work deliberately. This module reports
            such repeats WITHOUT a compaction between them as a separate control
            count, precisely so the inference can be judged rather than trusted.

Why the spawn fingerprint is the right key. Subagent transcripts cannot be
linked to the spawn that created them: measured read-only on this machine
2026-12-12, all 38 subagent transcripts carry `sourceToolAssistantUUID`, and
none of those 1,848 distinct values matches any record uuid in any parent
transcript -- they refer to the subagent's own records. `agentId` equals the
`agent-<hash>` of the filename and carries no parent spawn reference. So the
spawn request itself is the only stable identity for "the same work asked for
again", and the attribution of cost to a spawn is by time, named below.

Compaction is NOT `type == "summary"`. In the current client format a
compaction is a `type == "system"` record carrying `compactMetadata`, with a
companion `type == "user"` record flagged `isCompactSummary`. (compact_audit.py
still counts `type == "summary"`, which this format does not emit -- noted, not
fixed here.)

Also detected: both `Task` and `Agent` spawn tool names. The tool is named
`Task` in Claude Code and `Agent` in some harnesses; keying on one would have
made this detector silently find nothing in half the corpora it will meet. On
this machine the name is `Agent`, 50 calls.

A spawn is counted ONCE per `tool_use` id, and this is not a detail. The same
spawn appears twice in a transcript: once as a `type == "assistant"` record with
a timestamp, and once as a `type == "api-request-blob"` record with none,
carrying the identical tool_use id. Fingerprinting without that dedup turns
every single spawn into a "duplicate". Measured on this machine 2026-12-12: all
7 apparent repeats across 2 sessions were this artifact, 0 were real -- so the
naive version of this detector would have reported 4 re-run candidates, with
prices attached, where nothing was re-run. The dedup is the difference between a
detector and a fabricator.

Cost of the duplicate is MEASURED where possible and `None` -- unknown -- where
the model cannot be priced, never 0. Same rule as the scanner: an unknown cost
is null, not zero.

FOUR WAYS THIS DETECTOR LIED, and the guard for each. A review reproduced all
four from scratch against the first version, one of them overstating by roughly
five orders of magnitude. They are listed because each guard looks like
over-caution until you know what it is for.

  1. WRONG TRANSCRIPT. Attribution took the earliest subagent transcript
     starting at or after the re-issue, with no sibling check. A cheap re-run
     with an unrelated expensive agent starting one second later reported
     $25.00 for work that cost $0.00046. Guard: when more than one transcript
     starts inside the attribution window, refuse to price
     ("ambiguous-multiple-candidates"). An unpriced honest finding beats a
     priced wrong one.
  2. RETRY AFTER FAILURE. The detector read only `tool_use` blocks, never the
     `tool_result`. A first spawn that errored, was interrupted, or never
     returned was scored as "work paid for twice" -- when in truth the second
     run was the ONLY run. This is the most likely real-world trigger, since
     re-issuing an identical prompt is exactly what one does after a failure.
     Guard: results are read, and a repeat whose earlier issue did not succeed
     is classified as a retry and excluded from findings.
  3. DELIBERATE REPETITION. A /loop, a scheduled task, or "run that again"
     produces the positive shape exactly. It cannot be distinguished from
     waste by transcript alone, so it is not claimed to be: the control count
     exists for this, and crucially the output no longer reads "Control: 0" as
     if that were support -- in a session where every repeat straddles a
     compaction, control is 0 BY CONSTRUCTION, which is the worst case rather
     than the safest.
  4. A FINDING WITH NO MEASUREMENT. The noise floor read
     `if tokens and tokens < MIN`, and 0 is falsy, so a candidate whose
     transcript was pruned -- no tokens, no cost -- passed straight through
     and was written to waste_events. Guard: unmeasured candidates are counted
     and reported, never recorded as waste.

Nothing printed here carries a prompt, a path, or a filesystem-looking label.
See _safe_label: the spawn `description` is free-form text written near the
user's own work, and a review demonstrated it printing both an absolute path
and a plausible PII string verbatim.
"""
import glob
import hashlib
import json
import os
import re
from collections import defaultdict

try:
    import pricing
except ImportError:          # pragma: no cover - pricing is in-tree
    pricing = None

from resume_audit import _record_timestamp

# Both names for the subagent-spawning tool. See module docstring.
SPAWN_TOOLS = ("Task", "Agent")

# A re-issue is only interesting if the work is non-trivial; a tiny repeated
# spawn is noise, not money. Measured in tokens of the attributed transcript.
_MIN_RERUN_TOKENS = 1000

# Two transcripts starting this close together after a re-issue cannot be told
# apart by time, so neither is priced. See attribute_cost.
_ATTRIBUTION_WINDOW = 120.0


def spawn_fingerprint(tool_input):
    """Stable identity for "this exact work was asked for".

    Keyed on subagent_type + description + prompt. The prompt is hashed, never
    stored or printed: it is user content, and this module must stay safe to run
    on a machine whose transcripts are private. Only the 16-char digest leaves
    this function.
    """
    if not isinstance(tool_input, dict):
        return None
    parts = (
        str(tool_input.get("subagent_type") or ""),
        str(tool_input.get("description") or ""),
        str(tool_input.get("prompt") or ""),
    )
    if not any(parts):
        return None
    return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()[:16]


def _iter_records(path):
    try:
        with open(path, "r", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    continue
    except (IOError, OSError):
        return


_PATHISH = re.compile(r"[/\\]|@|\d{4,}")


def _safe_label(text):
    """A short label safe to print, or "" if nothing survives.

    The spawn `description` is free-form text composed next to whatever the
    user is working on. A review printed `/Users/alice/myproject/.env` and a
    string containing an SSN straight out of this field, while the function's
    own docstring claimed it printed no paths. Rather than trust the field,
    each whitespace-separated token is dropped if it contains a path
    separator, an "@", or a run of four or more digits.
    """
    if not text:
        return ""
    kept = [t for t in str(text).split() if not _PATHISH.search(t)]
    return " ".join(kept)[:46]


def _result_outcome(blk):
    """ok / error / interrupted, for one tool_result block."""
    if blk.get("is_error"):
        return "error"
    content = blk.get("content")
    if isinstance(content, list):
        text = " ".join(str(c.get("text", "")) for c in content
                        if isinstance(c, dict))
    else:
        text = str(content or "")
    low = text.lower()
    if "interrupted by user" in low or "request was aborted" in low:
        return "interrupted"
    if not text.strip():
        return "empty"
    return "ok"


def read_parent(path, cutoff_ts=None):
    """(compactions, spawns) for one parent transcript.

    Each spawn carries `outcome`: "ok", "error", "interrupted", "empty" or
    "absent" (no tool_result found at all). A repeat is only evidence of work
    paid for twice if the EARLIER issue actually produced a result; see the
    module docstring, failure 2.

    compactions: [{"ts", "pre_tokens", "post_tokens", "dropped_tokens",
                   "trigger"}]
    spawns:      [{"ts", "fingerprint", "description"}]

    cutoff_ts filters by record timestamp. A record with NO timestamp is kept:
    dropping it would silently shrink the window, and an undated compaction is
    still evidence that one happened.
    """
    compactions, spawns = [], []
    # tool_use id -> index in `spawns`. One real spawn, one entry, even though
    # the transcript records it twice (see module docstring).
    seen_tool_ids = {}
    artifacts = 0
    # tool_use id -> outcome of its tool_result.
    results = {}
    for d in _iter_records(path):
        if not isinstance(d, dict):
            continue
        ts = _record_timestamp(d)
        if cutoff_ts is not None and ts is not None and ts < cutoff_ts:
            continue
        cm = d.get("compactMetadata")
        if isinstance(cm, dict):
            compactions.append({
                "ts": ts,
                "pre_tokens": cm.get("preTokens"),
                "post_tokens": cm.get("postTokens"),
                "dropped_tokens": cm.get("cumulativeDroppedTokens"),
                "trigger": cm.get("trigger"),
            })
        msg = d.get("message") if isinstance(d.get("message"), dict) else {}
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for blk in content:
            if not isinstance(blk, dict):
                continue
            if blk.get("type") == "tool_result":
                tid = blk.get("tool_use_id")
                if tid and tid not in results:
                    results[tid] = _result_outcome(blk)
                continue
            if blk.get("type") != "tool_use":
                continue
            if blk.get("name") not in SPAWN_TOOLS:
                continue
            fp = spawn_fingerprint(blk.get("input"))
            if fp is None:
                continue
            tool_id = blk.get("id")
            if tool_id and tool_id in seen_tool_ids:
                # Same spawn, second recording. Keep whichever copy has a
                # timestamp -- the blob copy has none, and an undated spawn
                # cannot be ordered against a compaction.
                artifacts += 1
                prev = spawns[seen_tool_ids[tool_id]]
                if prev["ts"] is None and ts is not None:
                    prev["ts"] = ts
                continue
            if tool_id:
                seen_tool_ids[tool_id] = len(spawns)
            spawns.append({
                "ts": ts,
                "fingerprint": fp,
                "tool_id": tool_id,
                # Short label only. The prompt is never carried.
                "description": _safe_label(
                    (blk.get("input") or {}).get("description")),
            })
    for sp in spawns:
        sp["outcome"] = results.get(sp.get("tool_id"), "absent")
    return compactions, spawns


def agent_costs(parent_dir, cutoff_ts=None):
    """Measured tokens and cost per subagent transcript under one parent.

    Returns {agent_id: {"first_ts", "last_ts", "tokens", "cost_usd", "models"}}.

    cost_usd is None when no record's model can be priced -- unknown, not zero.
    A transcript mixing priced and unpriced models contributes only the priced
    part and is marked partial, so a number is never silently short.
    """
    out = {}
    pattern = os.path.join(parent_dir, "subagents", "*.jsonl")
    for fp in glob.glob(pattern):
        agent_id = os.path.basename(fp)[:-6]
        if agent_id.startswith("agent-"):
            agent_id = agent_id[len("agent-"):]
        acc = {"first_ts": None, "last_ts": None, "tokens": 0,
               "cost_usd": None, "models": set(), "unpriced_records": 0,
               "priced_records": 0}
        for d in _iter_records(fp):
            if not isinstance(d, dict):
                continue
            ts = _record_timestamp(d)
            if cutoff_ts is not None and ts is not None and ts < cutoff_ts:
                continue
            msg = d.get("message") if isinstance(d.get("message"), dict) else {}
            usage = msg.get("usage") or d.get("usage")
            if not isinstance(usage, dict):
                continue
            if ts is not None:
                if acc["first_ts"] is None or ts < acc["first_ts"]:
                    acc["first_ts"] = ts
                if acc["last_ts"] is None or ts > acc["last_ts"]:
                    acc["last_ts"] = ts
            inp = int(usage.get("input_tokens") or 0)
            outp = int(usage.get("output_tokens") or 0)
            cread = int(usage.get("cache_read_input_tokens") or 0)
            cc = usage.get("cache_creation")
            c5 = c1 = 0
            if isinstance(cc, dict):
                c5 = int(cc.get("ephemeral_5m_input_tokens") or 0)
                c1 = int(cc.get("ephemeral_1h_input_tokens") or 0)
            if not isinstance(cc, dict):
                c5 = int(usage.get("cache_creation_input_tokens") or 0)
            acc["tokens"] += inp + outp
            model = msg.get("model") or d.get("model")
            if model:
                acc["models"].add(str(model))
            if pricing is None:
                continue
            c = pricing.cost_of(str(model or ""), {
                "input": inp, "output": outp, "cache_read": cread,
                "cache_5m": c5, "cache_1h": c1,
            })
            if c is None:
                acc["unpriced_records"] += 1
            else:
                acc["priced_records"] += 1
                acc["cost_usd"] = (acc["cost_usd"] or 0.0) + c
        acc["models"] = sorted(acc["models"])
        acc["cost_partial"] = bool(acc["unpriced_records"] and acc["priced_records"])
        out[agent_id] = acc
    return out


def find_reruns(compactions, spawns):
    """Repeated spawn fingerprints, split by whether a compaction sits between.

    Returns (across, control, retries):
      across  — repeats with >=1 compaction strictly between two issues, AND
                an earlier issue that actually succeeded. The re-run candidates.
      control — repeats with NO compaction between. Published alongside so the
                causal story can be checked rather than assumed: duplicates do
                happen for other reasons.
      A repeat with no DATED compaction between it lands in `control` only
      when every compaction in the transcript is dated. Otherwise it is
      dropped from both buckets, because it is unknown rather than clean.

      retries — repeats whose earlier issue errored, was interrupted, returned
                nothing, or has no result at all. Re-issuing an identical
                prompt is the normal response to a failure, and the second run
                is then the only run: no work was paid for twice. Reported as a
                count so the exclusion is visible rather than silent.

    Only spawns with a timestamp can be ordered, so undated spawns are counted
    as repeats but can never be classified as "across"; they land in neither
    bucket rather than being guessed into one.
    """
    by_fp = defaultdict(list)
    for sp in spawns:
        by_fp[sp["fingerprint"]].append(sp)
    comp_ts = sorted(c["ts"] for c in compactions if c["ts"] is not None)
    # An undated compaction cannot be placed between two issues. read_parent
    # deliberately keeps such records, but they must not then be silently
    # dropped: a repeat straddling one would land in `control`, i.e. be
    # reported as evidence AGAINST the pattern it is an instance of. When any
    # compaction is undated, "no dated compaction between" means "unknown",
    # not "none".
    undated_compactions = any(c["ts"] is None for c in compactions)
    across, control, retries = [], [], []
    for fp, items in by_fp.items():
        if len(items) < 2:
            continue
        dated = sorted((i for i in items if i["ts"] is not None),
                       key=lambda i: i["ts"])
        if len(dated) < 2:
            continue
        first, last = dated[0]["ts"], dated[-1]["ts"]
        between = [t for t in comp_ts if first < t < last]
        # Did anything actually complete before the last re-issue? If not,
        # this is a retry and nothing was bought twice.
        earlier_ok = any(i.get("outcome", "absent") == "ok"
                         for i in dated[:-1])
        rec = {
            "fingerprint": fp,
            "issues": len(dated),
            "first_ts": first,
            "last_ts": last,
            "description": dated[0]["description"],
            "compactions_between": len(between),
            "compaction_ts": between[0] if between else None,
            # The re-issue that followed the first compaction between.
            "reissue_ts": next((i["ts"] for i in dated
                                if between and i["ts"] > between[0]), None),
        }
        rec["earlier_outcomes"] = [i.get("outcome", "absent")
                                   for i in dated[:-1]]
        rec["compaction_dates_unknown"] = undated_compactions
        if not earlier_ok:
            retries.append(rec)
        elif between:
            across.append(rec)
        elif undated_compactions:
            pass   # unknown: neither a finding nor reassurance
        else:
            control.append(rec)
    for bucket in (across, control, retries):
        bucket.sort(key=lambda r: r["first_ts"])
    return across, control, retries


def attribute_cost(rerun, costs):
    """Cost of the duplicated work for one re-run candidate.

    ATTRIBUTION METHOD, stated because it is an attribution and not a
    measurement of the spawn itself: the subagent transcript whose first record
    is the earliest one at or after the re-issue timestamp is taken to be the
    re-run. Spawn and transcript cannot be linked directly (see module
    docstring), and nearest-after in time is the narrowest defensible choice.

    AND IT REFUSES WHEN THE WINDOW IS AMBIGUOUS. With several subagents under
    one parent, "earliest after" picked whichever transcript happened to start
    first -- a review built a cheap re-run with an unrelated expensive agent
    starting one second later and got $25.00 reported for $0.00046 of work.
    If more than one transcript starts inside _ATTRIBUTION_WINDOW of the
    re-issue, no figure is produced. A finding that says "unknown" is worth
    more than a finding that says the wrong number confidently.

    Returns (agent_id, cost_usd_or_None, tokens, method). cost_usd is None when
    the model cannot be priced, when the window is ambiguous, or when no
    transcript follows the re-issue at all (pruned from disk).
    """
    t = rerun.get("reissue_ts")
    if t is None:
        return None, None, 0, "no-reissue-timestamp"
    candidates = [(aid, a) for aid, a in costs.items()
                  if a["first_ts"] is not None and a["first_ts"] >= t]
    if not candidates:
        return None, None, 0, "no-transcript"
    candidates.sort(key=lambda p: p[1]["first_ts"])
    aid, acc = candidates[0]
    rivals = [c for c in candidates[1:]
              if c[1]["first_ts"] - acc["first_ts"] <= _ATTRIBUTION_WINDOW]
    if rivals:
        return (None, None, 0,
                f"ambiguous-multiple-candidates({1 + len(rivals)})")
    return (aid, acc["cost_usd"], acc["tokens"],
            "nearest-transcript-after-reissue")


def scan_for_reruns(days=30, base=None):
    """Re-run candidates across every parent transcript on disk.

    Returns a list of event dicts, newest first. Never raises on a bad file.

    No event carries a prompt, a source path, or an unfiltered label: a caller
    that json.dumps() this straight into a report must not thereby leak the
    user's filesystem. `session_id` is enough to find the transcript again.
    """
    import time
    cutoff_ts = time.time() - (days * 86400)
    root = base or os.path.expanduser("~/.claude/projects/")
    events = []
    control_total = 0
    retry_total = 0
    unmeasured_total = 0
    for path in glob.glob(f"{root}/**/*.jsonl", recursive=True):
        if "/subagents/" in path:
            continue
        compactions, spawns = read_parent(path, cutoff_ts)
        if not compactions or len(spawns) < 2:
            continue
        across, control, retries = find_reruns(compactions, spawns)
        control_total += len(control)
        retry_total += len(retries)
        if not across:
            continue
        parent_dir = os.path.dirname(path)
        session_id = os.path.basename(path)[:-6]
        costs = agent_costs(os.path.join(parent_dir, session_id), cutoff_ts)
        for r in across:
            aid, cost, tokens, method = attribute_cost(r, costs)
            # A candidate with no measurement is not a waste finding. The old
            # floor read `if tokens and tokens < MIN`, and 0 is falsy, so a
            # pruned transcript sailed through with no tokens and no cost and
            # was written to waste_events anyway.
            if tokens < _MIN_RERUN_TOKENS:
                unmeasured_total += 1
                continue
            dropped = next((c["dropped_tokens"] for c in compactions
                            if c["ts"] == r["compaction_ts"]), None)
            trigger = next((c["trigger"] for c in compactions
                            if c["ts"] == r["compaction_ts"]), None)
            acc = costs.get(aid) or {}
            events.append({
                "session_id": session_id,
                "fingerprint": r["fingerprint"],
                "description": r["description"],
                "issues": r["issues"],
                "earlier_outcomes": r["earlier_outcomes"],
                "compactions_between": r["compactions_between"],
                "compaction_ts": r["compaction_ts"],
                "reissue_ts": r["reissue_ts"],
                "dropped_tokens": dropped,
                "compaction_trigger": trigger,
                "agent_id": aid,
                "duplicate_cost_usd": cost,
                "duplicate_tokens": tokens,
                # True when the attributed transcript mixes priced and unpriced
                # models, so the dollar figure covers only part of the tokens
                # printed beside it. Was computed and then dropped on the floor.
                "cost_partial": bool(acc.get("cost_partial")),
                "attribution": method,
                "control_repeats_without_compaction": len(control),
            })
    events.sort(key=lambda e: e["reissue_ts"] or 0, reverse=True)
    for e in events:
        e["control_repeats_total"] = control_total
        e["retries_excluded_total"] = retry_total
        e["unmeasured_candidates_total"] = unmeasured_total
    return events


def run_rerun_audit(days=30, base=None):
    """CLI renderer.

    Prints no prompt, no filesystem path, and no unfiltered label -- the spawn
    description goes through _safe_label first, because this function's
    docstring once promised "nothing user-identifying" while printing an
    absolute path verbatim.
    """
    print(f"\nburnctl rerun-audit  (last {days} days)")
    print("=" * 64)
    print("Work paid for twice: the same subagent spawn re-issued after an")
    print("auto-compaction dropped the first result from context.")
    print()
    events = scan_for_reruns(days=days, base=base)
    if not events:
        print("  No re-run candidates found.")
        print()
        print("  This means no parent transcript repeated an identical subagent")
        print("  spawn with a compaction between the two issues. It is not a")
        print("  claim that no work was redone -- a re-run whose prompt differed")
        print("  by one character is invisible to this check.")
        return events

    priced = [e for e in events if e["duplicate_cost_usd"] is not None]
    unknown = len(events) - len(priced)
    total = sum(e["duplicate_cost_usd"] for e in priced)

    for e in events:
        cost = e["duplicate_cost_usd"]
        cost_s = f"${cost:.4f}" if cost is not None else "unknown"
        if cost is not None and e.get("cost_partial"):
            cost_s += "+"
        label = e["description"] or e["fingerprint"]
        print(f"  {label[:46]:<46} {cost_s:>11}")
        print(f"    issued {e['issues']}x · {e['compactions_between']} compaction(s) "
              f"between · {e['duplicate_tokens']:,} tokens redone")
        if e["dropped_tokens"]:
            print(f"    compaction dropped {e['dropped_tokens']:,} tokens "
                  f"(trigger: {e['compaction_trigger']})")
        print(f"    cost is an ESTIMATE by {e['attribution']}")
        if e.get("cost_partial"):
            print("    '+' = some records' models are unpriced, so the figure "
                  "covers only part of those tokens")
    print()
    # Never print a dollar total for a wholly unknown set: that is the
    # unknown-as-zero mistake this module exists to refuse.
    if priced:
        total_s = f"${total:.4f}" + (", " + str(unknown) + " unknown" if unknown else "")
    else:
        total_s = "unknown (no candidate could be priced)"
    print(f"  {len(events)} re-run candidate(s), duplicate cost {total_s}")
    e0 = events[0]
    print(f"  Every figure above is an attribution, not a measurement of the")
    print(f"  spawn itself: a spawn cannot be linked to its transcript.")
    print(f"  Excluded: {e0.get('retries_excluded_total', 0)} repeat(s) whose "
          f"earlier run failed or was interrupted (a retry is not a re-run), "
          f"and {e0.get('unmeasured_candidates_total', 0)} with no measurable "
          f"transcript.")
    ctrl = e0.get("control_repeats_total", 0)
    print(f"  Control: {ctrl} identical spawn(s) repeated with NO compaction")
    print("  between them. NOTE a control of 0 is not reassurance -- in a")
    print("  session where every repeat straddles a compaction (a /loop or a")
    print("  scheduled task) it is 0 by construction, which is the case most")
    print("  likely to be deliberate repetition rather than waste.")
    return events
