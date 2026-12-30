"""burnctl pricing — the single source of truth for token rates.

WHY THIS FILE EXISTS. Until 2026-11-11 there were two price tables measuring the
same corpus (`~/.claude/projects/**/*.jsonl`) and they disagreed:

  1. `config.py:MODEL_PRICING` — three family keys, no source, no date.
  2. A sibling internal project's own rate table — version keys, with a cited
     source and a date, plus one multiplier verified against a real bill.

A rate table without a date is not a fact, it is a memory. This file carries
both: every rate below is traceable to SOURCE, and SOURCE names when it was read.
Re-read it from the Pricing row of the bundled `claude-api` skill, or from
platform.claude.com, before trusting any figure derived from it.

THIS IS THE TABLE `scanner.py` PRICES WITH, as of 2026-11-16. See
LEGACY_FAMILY_PRICING for what burnctl charged before that, and by how much it
was wrong. Repricing was a data decision, not a patch: `cost_usd` is computed at
scan time and persisted, so rows written before the cutover still carry the old
rates. They are identified by `sessions.cost_source IS NULL` — 79.3% of rows at
the time of writing — and any sum spanning both populations mixes two tables.
"""

import re

SOURCE = (
    "Anthropic first-party API list rates, per million tokens. Read 2026-11-11 "
    "from the Claude Code bundled `claude-api` skill, 'Current Models' table, "
    "which states its own cache date as 2026-10-06. Cache multipliers from the "
    "same skill: cache read ~0.10x input, cache write (5-minute) ~1.25x input. "
    "The 1-hour cache-write factor of 2.00x and its live-bill verification "
    "(19,848 1h-cache tokens on haiku = $0.039696 of a $0.04004 bill, "
    "2026-09-27) come from a sibling internal rate table, which is the "
    "better-sourced of the two tables this file reconciles. "
    "The entries marked 2026-12-17 in PRICES, the regional Bedrock premium and "
    "two corrected cache reads (Sonnet 5.5, Mythos 5.1) were read that day from "
    "https://platform.claude.com/docs/en/about-claude/pricing.md. "
    "The entries marked 2026-12-30 (Opus 5.6, Sonnet 5.6) were read that day "
    "from https://platform.claude.com/docs/en/about-claude/pricing"
)

SOURCE_DATE = "2026-11-11"
UPSTREAM_CACHE_DATE = "2026-10-06"

# Per million tokens, USD. Keys are exact model IDs — never date-suffixed.
PRICES = {
    # Fable 5.2, fetched 2026-12-17 from
    # https://platform.claude.com/docs/en/about-claude/pricing.md
    # USD per MTok: input $8, 5m cache write $10, 1h cache write $16,
    # cache read $0.20, output $40. The writes equal CACHE_MULT x input; the
    # read does not (0.025x), so it has its own CACHE_READ entry.
    "claude-fable-5-2":  {"input": 8.00,  "output": 40.00},
    "claude-fable-5-1":  {"input": 10.00, "output": 50.00},
    "claude-mythos-5-1": {"input": 10.00, "output": 50.00},
    "claude-fable-5":    {"input": 10.00, "output": 50.00},
    "claude-opus-5-5":   {"input": 4.00,  "output": 20.00},
    "claude-opus-5":     {"input": 5.00,  "output": 25.00},
    "claude-opus-4-8":   {"input": 5.00,  "output": 25.00},
    "claude-opus-4-7":   {"input": 5.00,  "output": 25.00},
    "claude-opus-4-6":   {"input": 5.00,  "output": 25.00},
    "claude-sonnet-5-5": {"input": 2.00,  "output": 10.00},
    "claude-sonnet-5":   {"input": 2.00,  "output": 10.00},
    "claude-sonnet-4-6": {"input": 3.00,  "output": 15.00},
    "claude-haiku-5-5":  {"input": 0.10,  "output": 0.50},
    "claude-haiku-4-5":  {"input": 1.00,  "output": 5.00},

    # The rest of the models on that page, fetched 2026-12-17 from the same URL.
    # USD per MTok, as printed:
    #               input   5m write  1h write  cache read  output
    #   Mythos 5.2  $8      $10       $16       $0.20       $40
    #   Mythos 5    $10     $12.50    $20       $1          $50
    #   Opus 4.5    $5      $6.25     $10       $0.50       $25
    #   Opus 4.1    $15     $18.75    $30       $1.50       $75
    #   Opus 4      $15     $18.75    $30       $1.50       $75
    #   Sonnet 4.5  $3      $3.75     $6        $0.30       $15
    #   Sonnet 4    $3      $3.75     $6        $0.30       $15
    # The page marks Opus 4.1, Opus 4, Sonnet 4.5 and Sonnet 4 as retired except
    # on partner clouds. They stay listed because old transcripts name them too.
    "claude-mythos-5-2": {"input": 8.00,  "output": 40.00},
    "claude-mythos-5":   {"input": 10.00, "output": 50.00},
    "claude-opus-4-5":   {"input": 5.00,  "output": 25.00},
    "claude-opus-4-1":   {"input": 15.00, "output": 75.00},
    "claude-opus-4":     {"input": 15.00, "output": 75.00},
    "claude-sonnet-4-5": {"input": 3.00,  "output": 15.00},
    "claude-sonnet-4":   {"input": 3.00,  "output": 15.00},

    # Read 2026-12-30 from
    # https://platform.claude.com/docs/en/about-claude/pricing
    # USD per MTok, as printed:
    #               input   5m write  1h write  cache read  output
    #   Opus 5.6    $4      $5        $8        $0.20       $20
    #   Sonnet 5.6  $2      $2.50     $4        $0.10       $10
    # Before this, both fell to LEGACY_FAMILY_PRICING (opus 15/75, sonnet 3/15)
    # and were labelled family-approx. The reads are 0.05x input, so both also
    # have a CACHE_READ entry.
    "claude-opus-5-6":   {"input": 4.00,  "output": 20.00},
    "claude-sonnet-5-6": {"input": 2.00,  "output": 10.00},
}

# Cache-read rates that are published per model rather than as a multiple of
# input. These WIN over CACHE_MULT, and they are the reason a flat multiplier is
# not good enough: 0.10x of Opus 5.5's $4.00 input would be $0.40, but the
# published cache-read rate is $0.20 — a flat 0.10x overstates it by 2x.
# A flat-multiplier table applies 0.10x unconditionally and inherits that error.
CACHE_READ = {
    "claude-fable-5-2":  0.20,
    "claude-mythos-5-2": 0.20,
    "claude-opus-5-5":   0.20,
    # Corrected 2026-12-17 from the pricing.md page cited in PRICES. Sonnet 5.5
    # read $0.20 here, and Mythos 5.1 had no entry, so it took 0.10x = $1.00.
    "claude-sonnet-5-5": 0.10,
    "claude-mythos-5-1": 0.25,
    "claude-fable-5-1":  0.25,
    # Read 2026-12-30, same page and URL as the 2026-12-30 PRICES entries.
    "claude-opus-5-6":   0.20,
    "claude-sonnet-5-6": 0.10,
}

# Fallback multipliers, applied to a model's INPUT rate when CACHE_READ has no
# entry for it. cache_1h is the factor verified against a live bill (see SOURCE).
CACHE_MULT = {"cache_read": 0.10, "cache_5m": 1.25, "cache_1h": 2.00}

# Haiku 5.5 is priced in two bands by prompt size. Rates above are the <=100K
# band; beyond it the rates are these. Nothing in burnctl bands by prompt size
# yet, so this is recorded, not applied.
PROMPT_BAND_OVERRIDES = {
    "claude-haiku-5-5": {
        "over_tokens": 100_000,
        "input": 0.50,
        "output": 2.50,
    },
}

# ─── What burnctl actually charges today ──────────────────────────────────
#
# `config.py:MODEL_PRICING`, verbatim. `scanner.py normalize_model()` maps
# every model string onto one of these three keys and discards the version, so
# an Opus 5.5 session ($4/$20) and an Opus 5 session ($5/$25) are both billed at
# the single "claude-opus" rate below. Unrecognised models — Fable included, at a
# real $10/$50 — fall through to "claude-sonnet".
#
# These look like Claude 3-era rates. They are kept here, unchanged, so the drift
# is measurable instead of merely asserted. Do not "fix" this dict: it documents
# the live behaviour. Correct rates live in PRICES above.
LEGACY_FAMILY_PRICING = {
    "claude-opus":   {"input": 15.00, "output": 75.00, "cache_read": 1.50,  "cache_write": 18.75},
    "claude-sonnet": {"input": 3.00,  "output": 15.00, "cache_read": 0.30,  "cache_write": 3.75},
    "claude-haiku":  {"input": 0.25,  "output": 1.25,  "cache_read": 0.025, "cache_write": 0.30},
}

# Which model each legacy family key was really standing in for. MEASURED on
# 2026-11-16, not assumed: 22,172 DB rows were joined back to their transcripts
# by (session_id, request_id) and the exact model ID read off. The modal model
# per family was:
#
#   claude-opus    -> claude-opus-5      11,758 rows  (then opus-4-8 4,945, opus-4-7 160)
#   claude-sonnet  -> claude-sonnet-4-6   3,539 rows  (then sonnet-5-5 1,580, sonnet-5 25)
#   claude-haiku   -> claude-haiku-4-5      141 rows  (then haiku-5-5 24)
#
# An earlier version of this file guessed the NEWEST model in each family
# instead. That guess made the drift look uniformly like an overstatement,
# which is wrong: see legacy_drift() below.
LEGACY_FAMILY_ASSUMED_AS = {
    "claude-opus":   "claude-opus-5",
    "claude-sonnet": "claude-sonnet-4-6",
    "claude-haiku":  "claude-haiku-4-5",
}

# The legacy table has ONE cache_write rate per family, so it cannot express a
# 1-hour cache write (2.00x input) as distinct from a 5-minute one (1.25x).
# Every 1-hour write was therefore charged at the 5-minute rate — a 1.6x
# UNDER-charge on that component, and the reason sonnet-4-6 rows got dearer
# when repriced even though their input/output/cache_read rates were identical.
LEGACY_CACHE_WRITE_IS_TTL_BLIND = True


# Regional Bedrock endpoints cost 10 percent more than global ones for Claude
# 4.5 and later; _NO_REGIONAL_PREMIUM lists the older models in PRICES. Same page
# and date as Fable 5.2 above, section "Cloud platform pricing". The prefixes are
# the ones Anthropic documents, at
# https://platform.claude.com/docs/en/build-with-claude/claude-on-amazon-bedrock-legacy
# An undocumented prefix is refused: us-gov, for one, has no such premium.
#
# Only an id that names its region can be charged for it. A bare `anthropic.`
# id, and every Vertex id, looks the same on a global and a regional endpoint;
# those get the global rate, which is 10 percent low if the call was regional.
REGIONAL_PREMIUM = 1.10
_REGIONAL_PREFIXES = ("us", "eu", "jp", "au")
_NO_REGIONAL_PREMIUM = ("claude-opus-4-1", "claude-opus-4", "claude-sonnet-4")

# [region.]anthropic.ID[-YYYYMMDD][-vN[:N]]  Bedrock
# ID[@YYYYMMDD]                              Vertex
# ID[-YYYYMMDD]                              first-party
# each with an optional [1m] cost-state suffix.
_MODEL_STRING = re.compile(
    r"(?P<bedrock>(?:(?P<region>global|%s)\.)?anthropic\.)?"
    r"(?P<id>claude-[a-z0-9-]+?)"
    r"(?:[-@][0-9]{8})?"
    r"(?P<version>-v[0-9]+(?::[0-9]+)?)?"
    r"(?:\[1m\])?" % "|".join(_REGIONAL_PREFIXES))


def _parse_model(model):
    """(exact model ID, price multiplier), or (None, None) if not priced."""
    match = _MODEL_STRING.fullmatch(str(model or "").strip().lower())
    if match is None or match["id"] not in PRICES:
        return None, None
    if match["version"] and not match["bedrock"]:
        return None, None
    premium = (match["region"] in _REGIONAL_PREFIXES
               and match["id"] not in _NO_REGIONAL_PREMIUM)
    return match["id"], REGIONAL_PREMIUM if premium else 1.0


def normalise_model(model):
    """Exact model ID for a raw model string, or None if it is not priced.

    Accepts the first-party, Bedrock and Vertex spellings in _MODEL_STRING, in
    any case and with surrounding whitespace. Returns None rather than guessing:
    an unpriced model must never silently cost 0, and must never silently be
    charged as something else.

    The ID alone does not carry the regional Bedrock premium; cost_of() does.
    """
    return _parse_model(model)[0]


def cache_read_rate(model_id):
    """Published cache-read rate for an exact model ID, in USD per million."""
    if model_id in CACHE_READ:
        return CACHE_READ[model_id]
    return PRICES[model_id]["input"] * CACHE_MULT["cache_read"]


def cache_write_rate(model_id, ttl="5m"):
    """Cache-write rate for an exact model ID, in USD per million."""
    key = "cache_1h" if ttl == "1h" else "cache_5m"
    return PRICES[model_id]["input"] * CACHE_MULT[key]


def cost_of(model, tokens):
    """Cost in USD for one message, or None if the model is not priced.

    `tokens` keys: input, output, cache_read, cache_5m, cache_1h — all optional.
    Returns None for an unknown model so the caller must decide what to do;
    a silent 0.0 is how an unpriced model disappears from a cost report.
    """
    model_id, multiplier = _parse_model(model)
    if model_id is None:
        return None
    p = PRICES[model_id]
    per = 1_000_000.0
    total = 0.0
    total += tokens.get("input", 0) / per * p["input"]
    total += tokens.get("output", 0) / per * p["output"]
    total += tokens.get("cache_read", 0) / per * cache_read_rate(model_id)
    total += tokens.get("cache_5m", 0) / per * cache_write_rate(model_id, "5m")
    total += tokens.get("cache_1h", 0) / per * cache_write_rate(model_id, "1h")
    return total * multiplier


def legacy_drift():
    """How wrong the live family rates are, per family.

    Returns {family: {field: factor}} where factor > 1 means burnctl charged
    MORE than the published rate for the model that family was standing in
    for, and factor < 1 means it charged LESS.

    The drift runs BOTH WAYS, which is the part that is easy to get wrong:

      opus   — charged 3.00x too much (a $15 input against a real $5)
      sonnet — exactly right on input/output/cache_read (the legacy $3/$15
               happens to match sonnet-4-6), so the only error on those rows
               is the TTL-blind cache write above
      haiku  — charged 0.25x, i.e. FOUR TIMES TOO LITTLE (a $0.25 input
               against a real $1.00 for haiku-4-5)

    So "burnctl overstates cost" is true of the aggregate only because opus
    dominates the spend. Per model it is not a single direction.
    """
    out = {}
    for family, legacy in LEGACY_FAMILY_PRICING.items():
        model_id = LEGACY_FAMILY_ASSUMED_AS[family]
        current = {
            "input": PRICES[model_id]["input"],
            "output": PRICES[model_id]["output"],
            "cache_read": cache_read_rate(model_id),
            "cache_write": cache_write_rate(model_id, "5m"),
        }
        out[family] = {
            "assumed_as": model_id,
            "factors": {
                field: (legacy[field] / current[field] if current[field] else None)
                for field in ("input", "output", "cache_read", "cache_write")
            },
        }
    return out


if __name__ == "__main__":
    print("burnctl pricing — source dated %s (upstream table cached %s)"
          % (SOURCE_DATE, UPSTREAM_CACHE_DATE))
    print()
    print("Drift of the live family rates vs the published rates:")
    for family, info in sorted(legacy_drift().items()):
        print("  %-14s standing in for %s" % (family, info["assumed_as"]))
        for field, factor in info["factors"].items():
            if factor is None:
                print("      %-12s n/a" % field)
            else:
                print("      %-12s %.2fx" % (field, factor))
