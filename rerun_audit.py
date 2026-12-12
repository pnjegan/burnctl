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
"""
import glob
import hashlib
import json
import os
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


def read_parent(path, cutoff_ts=None):
    """(compactions, spawns) for one parent transcript.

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
            if not isinstance(blk, dict) or blk.get("type") != "tool_use":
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
                "description": str((blk.get("input") or {}).get("description")
                                   or "")[:80],
            })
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

    Returns (across, control):
      across  — repeats with >=1 compaction strictly between two issues. The
                re-run candidates.
      control — repeats with NO compaction between. Published alongside so the
                causal story can be checked rather than assumed: duplicates do
                happen for other reasons.

    Only spawns with a timestamp can be ordered, so undated spawns are counted
    as repeats but can never be classified as "across"; they land in neither
    bucket rather than being guessed into one.
    """
    by_fp = defaultdict(list)
    for s in spawns:
        by_fp[s["fingerprint"]].append(s)
    comp_ts = sorted(c["ts"] for c in compactions if c["ts"] is not None)
    across, control = [], []
    for fp, items in by_fp.items():
        if len(items) < 2:
            continue
        dated = sorted((i for i in items if i["ts"] is not None),
                       key=lambda i: i["ts"])
        if len(dated) < 2:
            continue
        first, last = dated[0]["ts"], dated[-1]["ts"]
        between = [t for t in comp_ts if first < t < last]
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
        (across if between else control).append(rec)
    across.sort(key=lambda r: r["first_ts"])
    control.sort(key=lambda r: r["first_ts"])
    return across, control


def attribute_cost(rerun, costs):
    """Cost of the duplicated work for one re-run candidate.

    ATTRIBUTION METHOD, stated because it is an attribution and not a
    measurement of the spawn itself: the subagent transcript whose first record
    is the earliest one at or after the re-issue timestamp is taken to be the
    re-run. Spawn and transcript cannot be linked directly (see module
    docstring), and nearest-after in time is the narrowest defensible choice.

    Returns (agent_id, cost_usd_or_None, tokens, method). cost_usd is None when
    the chosen transcript's model cannot be priced -- unknown, not zero -- and
    (None, None, 0, "no-transcript") when nothing follows the re-issue, which
    happens when the transcript has been pruned from disk.
    """
    t = rerun.get("reissue_ts")
    if t is None:
        return None, None, 0, "no-reissue-timestamp"
    candidates = [(aid, a) for aid, a in costs.items()
                  if a["first_ts"] is not None and a["first_ts"] >= t]
    if not candidates:
        return None, None, 0, "no-transcript"
    aid, acc = min(candidates, key=lambda p: p[1]["first_ts"])
    return aid, acc["cost_usd"], acc["tokens"], "nearest-transcript-after-reissue"


def scan_for_reruns(days=30, base=None):
    """Re-run candidates across every parent transcript on disk.

    Returns a list of event dicts, newest first. Never raises on a bad file.
    """
    import time
    cutoff_ts = time.time() - (days * 86400)
    root = base or os.path.expanduser("~/.claude/projects/")
    events = []
    control_total = 0
    for path in glob.glob(f"{root}/**/*.jsonl", recursive=True):
        if "/subagents/" in path:
            continue
        compactions, spawns = read_parent(path, cutoff_ts)
        if not compactions or len(spawns) < 2:
            continue
        across, control = find_reruns(compactions, spawns)
        control_total += len(control)
        if not across:
            continue
        parent_dir = os.path.dirname(path)
        session_id = os.path.basename(path)[:-6]
        costs = agent_costs(os.path.join(parent_dir, session_id), cutoff_ts)
        if not costs:
            costs = agent_costs(parent_dir, cutoff_ts)
        for r in across:
            aid, cost, tokens, method = attribute_cost(r, costs)
            if tokens and tokens < _MIN_RERUN_TOKENS:
                continue
            dropped = next((c["dropped_tokens"] for c in compactions
                            if c["ts"] == r["compaction_ts"]), None)
            trigger = next((c["trigger"] for c in compactions
                            if c["ts"] == r["compaction_ts"]), None)
            events.append({
                "session_id": session_id,
                "source_path": path,
                "fingerprint": r["fingerprint"],
                "description": r["description"],
                "issues": r["issues"],
                "compactions_between": r["compactions_between"],
                "compaction_ts": r["compaction_ts"],
                "reissue_ts": r["reissue_ts"],
                "dropped_tokens": dropped,
                "compaction_trigger": trigger,
                "agent_id": aid,
                "duplicate_cost_usd": cost,
                "duplicate_tokens": tokens,
                "attribution": method,
                "control_repeats_without_compaction": len(control),
            })
    events.sort(key=lambda e: e["reissue_ts"] or 0, reverse=True)
    for e in events:
        e["control_repeats_total"] = control_total
    return events


def run_rerun_audit(days=30, base=None):
    """CLI renderer. Prints nothing user-identifying: no prompts, no paths."""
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
        label = e["description"] or e["fingerprint"]
        print(f"  {label[:46]:<46} {cost_s:>10}")
        print(f"    issued {e['issues']}x · {e['compactions_between']} compaction(s) "
              f"between · {e['duplicate_tokens']:,} tokens redone")
        if e["dropped_tokens"]:
            print(f"    compaction dropped {e['dropped_tokens']:,} tokens "
                  f"(trigger: {e['compaction_trigger']})")
    print()
    print(f"  {len(events)} re-run candidate(s), duplicate cost ${total:.4f}"
          + (f", {unknown} unknown" if unknown else ""))
    ctrl = events[0].get("control_repeats_total", 0)
    print(f"  Control: {ctrl} identical spawn(s) repeated with NO compaction")
    print("  between them. Repeats happen for other reasons too; the figure")
    print("  above is a candidate set, not a proven cause.")
    return events
