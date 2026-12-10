# Heart corpus contract — `schema_version: 6`

Issue [#63](https://github.com/giacchetta/ansina/issues/63), bumped to
`schema_version: 2` by issue
[#67](https://github.com/giacchetta/ansina/issues/67) (host attribution for the
`kind=telemetry/`/`kind=runlog/` key layout — see "Bucket key layout" below), to
`schema_version: 3` by issue
[#68](https://github.com/giacchetta/ansina/issues/68) (exact per-decision counts
on the telemetry sample — see "Telemetry sample" below), to `schema_version: 4`
by issue [#76](https://github.com/giacchetta/ansina/issues/76) (a new
`kind=opencode/` family — see "Opencode run event" below), and to
`schema_version: 5` by issue
[#79](https://github.com/giacchetta/ansina/issues/79) (populating that family's
own already-reserved `"intervention"` event — see "Opencode run event" below), and
to `schema_version: 6` by issue
[#101](https://github.com/giacchetta/ansina/issues/101) (`origin`, the session a run
executes in, and the `"day_close"` event — see "Opencode run event" below). Issue
[#102](https://github.com/giacchetta/ansina/issues/102) closes the same milestone's
documentation without changing a shape: it states where `run_event` lines come from and
what the soak `journal.json` carries.
This document is the single source of truth for the shape of every artifact
Ansina writes to its S3-compatible report bucket (`[telemetry.s3]`, issue #59).
The machine-readable mirror of this exact document is `corpus-schema-v6.json` in
this same directory, published byte-for-byte to `_contract/corpus-schema-v6.json`
in the bucket (see "Self-discovery" below) — the two are reviewed together in the
same PR whenever either changes, so there is never a second, independently-
maintained copy to drift out of sync.
`corpus-schema-v1.json`/`corpus-schema-v2.json`/`corpus-schema-v3.json`/
`corpus-schema-v4.json`/`corpus-schema-v5.json` stay committed, unmodified, per the stability promise
below — none of them is what this module re-uploads by default any longer.

## Lifecycle: Ansina is a producer, nothing more

Ansina writes to this bucket. It does not read from it, does not know who (if
anyone) reads from it, and names no consumer anywhere in its own source, docs, or
config. Whatever external process eventually analyzes this corpus is entirely out of
scope here, by design — the boundary this document draws is one-way.

From this issue onward, the expected direction of *change* is also one-way, but in
the opposite sense: once a consumer exists and has something to say about this
contract (a field it needs that isn't here, a key layout gap it hit, a stability
problem), that arrives as a **new GitHub issue filed against this repo** — never as
a code change this repo reaches out to pull in, and never as this repo polling or
otherwise depending on anything about a consumer's existence or state. This
document itself may be rewritten by such an issue; it is not frozen, only
versioned.

## Stability promise

- A **new artifact family**, or a new optional/nullable field on an existing one, is
  a **minor**, non-breaking addition — consumers reading defensively (ignoring
  unknown fields, treating optional ones as optional) are unaffected. It does not
  bump `schema_version`.
- **Removing or renaming a field**, or changing a field's type or semantics (e.g.
  `rss_kib` changing from an instantaneous to a cumulative reading), **or changing
  the bucket key layout** (e.g. issue #67's new `host=<id>/` segment), is a
  **breaking** change. It bumps `schema_version` and publishes a new
  `_contract/corpus-schema-v<N+1>.json` alongside the old one — the old file is
  never deleted or overwritten, so anything still reading the old version keeps
  working against it.
- `schema_version` is one number for the whole document, not per family: a breaking
  change to *any* family's shape bumps the whole document's version, since a
  consumer discovering the contract (see below) needs one number to check, not one
  per family.

## Self-discovery: `_contract/corpus-schema-v<N>.json`

Every version of this contract that has ever shipped is published, unmodified, to
`_contract/corpus-schema-v<N>.json` in the bucket (uploaded by
`ansina.ml.contract.publish_contract_schema` via issue #59's `ReportStorage` port,
as part of every `make heart-bench-publish` run — see that module's own docstring).
A reader needs no access to this repository's source to learn the current schema:
list `_contract/`, read the highest `<N>`, done. The *currently committed* `<N>` is
whatever `corpus-schema-v<N>.json` is named in this directory — `v6` as of this
writing.

## Bucket key layout

Hive-partitioned (`key=value/` segments), so a query engine can read it with no ETL
step. Five families actually land in the bucket; four key prefixes, since bench and
soak share no prefix collision risk with telemetry/runlog/opencode:

```
s3://<bucket>/<prefix>/kind=bench/dt=<date>/<stem>.{md,json}
s3://<bucket>/<prefix>/kind=soak/dt=<date>/<run_id>/{samples.jsonl,run.log,
    journal.json,soak-<date>.md,soak-<date>.json}
s3://<bucket>/<prefix>/host=<id>/kind=telemetry/dt=<date>/<vector-assigned-filename>
s3://<bucket>/<prefix>/host=<id>/kind=runlog/dt=<date>/<vector-assigned-filename>
s3://<bucket>/<prefix>/host=<id>/kind=opencode/dt=<date>/<vector-assigned-filename>
s3://<bucket>/<prefix>/_contract/corpus-schema-v<N>.json
```

`<prefix>` is `[telemetry.s3] key_prefix`, applied/stripped entirely inside
`ReportStorage`/Vector's own sink config — nothing above is prefix-aware.

**`kind=telemetry/`/`kind=runlog/`/`kind=opencode/` are produced by Vector (issue
#62, extended by #76), not by any Python code in this repo**, per
`deploy/vector.toml`'s three `aws_s3` sink definitions. The filename under
`dt=<date>/` is whatever Vector's own `aws_s3` sink assigns it (not a name this
repo controls or documents) — contrast with `kind=bench/`/`kind=soak/`, where
`ansina.heart.eval.storage`'s own `bench_key`/`soak_key` name the exact filename.

### Host attribution: `host=<id>/` (issue #67)

`<id>` is `ansina.dev.vector.resolve_host_id`'s result: the operator-configured
`[telemetry] host_id` when one is set, else this host's own
`socket.gethostname()` — either way run through the same character-sanitization
(`[A-Za-z0-9._-]`, anything else collapsed to `-`) before `ansina.dev.vector.
build_vector_env` injects it as `ANSINA_TELEMETRY_HOST_ID`, which
`deploy/vector.toml`'s three `key_prefix` values interpolate directly ahead of
`kind=.../`. This is a key-prefix segment, not a field on any of the three
records below — `TelemetrySample`/the mirrored log line/the opencode run event
carry no `host` field themselves, so a reader attributes a line to its producing
deployment purely by which `host=<id>/` partition it was read from.
`kind=opencode/` (issue #76) ships host-attributed from birth — it never had a
v1-style gap to resolve, since it reuses this same key-prefix segment from its
first line.

**v1's own documented gap is what this resolves**: neither `kind=telemetry/` nor
`kind=runlog/` carried any partition or field identifying *which machine* produced
a given object, so two hosts shipping to the same bucket (e.g. a dev laptop and the
Mac Mini M4 deployment target) were indistinguishable in the corpus. Of the two
concrete fixes v1 named without building either, this issue took the key-prefix
path — it's the one that attributes *both* affected families (`kind=telemetry/`
and `kind=runlog/`) uniformly, where a new `TelemetrySample.host` field would have
left the mirrored-log-line family (produced by the shared `JsonFormatter`, not
`ansina.telemetry`) just as unattributed as before.

Bench/soak reports are unaffected by this issue — each bench/soak report already
carries its own `host`/`commit`/`branch` provenance fields (see `bench_report`/
`triage_bench_report` below), a different, already-adequate attribution mechanism
for those two families.

## Per-family schema

### 1. Bench report (`kind=bench/`)

Four sub-families share this one key prefix, distinguished by the `suite` field
below — the tick-decision bench (issue #53), the request-triage bench (issue #13),
the context-curation bench (issue #14), and the structured-extraction bench (issue
#15) — the latter three all gated experiments whose ports are wired into no route
or the tick loop; see `ansina.heart.triage`/`ansina.heart.curation`/
`ansina.heart.extraction`. All four are JSON objects (`ansina.heart.eval.report.
report_to_json` / `ansina.heart.eval.triage_report.triage_report_to_json` /
`ansina.heart.eval.curation_report.curation_report_to_json` / `ansina.heart.eval.
extraction_report.extraction_report_to_json`), the authoritative shape; each
paired `.md` is a human-readable rendering of the same data, not independently
schema'd. `suite` is additive (issue #13 — every report written before it has no
such field, which a consumer should treat as `"tick"`, the only suite that existed
then; issue #14 adds a third value, issue #15 a fourth, neither bumping the schema
version, the same reasoning each time).

#### 1a. Tick-decision bench report (`suite: "tick"`)

| Field | Type | Notes |
|---|---|---|
| `suite` | `"tick"` | present from issue #13 onward; absent on earlier reports |
| `model_repo` | string | HF repo id benched |
| `prompt_variant` | string | one of `heart.tick.prompts.PROMPT_VARIANTS` |
| `chat_template` | bool | whether the tokenizer's chat template was applied |
| `generated_at` | string (ISO 8601, UTC) | |
| `host` | string | `platform.platform()` |
| `commit` | string \| null | `-dirty`-suffixed if the worktree had uncommitted changes; `null` if undeterminable |
| `branch` | string \| null | `null` if undeterminable |
| `mlx_lm_version` | string \| null | `null` if `mlx-lm` isn't installed |
| `max_output_tokens` | int | |
| `fixture_count` | int | |
| `metrics.accuracy` | float (0–1) | |
| `metrics.recall_by_class` | object (`"idle"`/`"act"`/`"escalate"` → float) | |
| `metrics.class_counts` | object (same keys → int) | |
| `metrics.recall_by_tag` | object (fixture tag → float) | |
| `metrics.tag_counts` | object (same keys → int) | |
| `metrics.parse_fallback_rate` | float (0–1) | |
| `metrics.false_act_or_escalate_on_obvious_idle` | int | |
| `metrics.latency_p50_seconds` / `latency_p95_seconds` | float | |
| `metrics.prompt_tokens_min` / `_median` / `_max` | int / float / int | |
| `metrics.peak_rss_bytes` | int | |
| `gate.passed` | bool | |
| `gate.checks` | object (check name → bool) | |
| `gate.latency_threshold_seconds` | float | |
| `results[].id` | string | fixture id |
| `results[].expected` / `.actual` | string \| null | `"idle"`/`"act"`/`"escalate"`; `actual` is `null` on a parse fallback |
| `results[].correct` / `.parse_fallback` | bool | |
| `results[].raw_output` | string | the model's raw reply — **unbounded length**, one run measured 52 KB for a single fixture |
| `results[].latency_seconds` | float | |
| `results[].prompt_tokens` | int | |
| `results[].tags` | string[] | sorted |

#### 1b. Request-triage bench report (`suite: "triage"`)

Shares `model_repo`/`prompt_variant`/`chat_template`/`generated_at`/`host`/`commit`/
`branch`/`mlx_lm_version`/`max_output_tokens`/`fixture_count`/`gate.*` with 1a above,
same types; `metrics.*`/`results[].*` differ:

| Field | Type | Notes |
|---|---|---|
| `suite` | `"triage"` | |
| `metrics.accuracy` | float (0–1) | |
| `metrics.recall_by_class` | object (`"trivial"`/`"tool-only"`/`"complex"` → float) | |
| `metrics.class_counts` | object (same keys → int) | |
| `metrics.recall_by_tag` | object (fixture tag → float) | |
| `metrics.tag_counts` | object (same keys → int) | |
| `metrics.parse_fallback_rate` | float (0–1) | |
| `metrics.misroute_complex_to_trivial` | int | the zero-tolerance gate clause: a `complex` fixture answered as `trivial` |
| `metrics.misroute_tool_only_to_trivial` | int | the same bug on `tool-only`, since today's 2-way routing sends it to the Brain exactly like `complex` |
| `metrics.over_route_count` / `.over_route_rate` | int / float (0–1) | an efficiency loss (an unnecessary Brain call), never a correctness bug |
| `metrics.brain_calls_saved_fraction` | float (0–1) | vs. the always-escalate baseline, which saves exactly 0; reported, never gated |
| `metrics.confusion` | object (expected class → object (actual class or `"unparsed"` → int)) | the full confusion matrix |
| `metrics.latency_p50_seconds` / `latency_p95_seconds` | float | |
| `metrics.prompt_tokens_min` / `_median` / `_max` | int / float / int | |
| `metrics.peak_rss_bytes` | int | |
| `results[].id` | string | fixture id |
| `results[].expected` / `.actual` | string \| null | `"trivial"`/`"tool-only"`/`"complex"`; `actual` is `null` on a parse fallback |
| `results[].correct` / `.parse_fallback` | bool | |
| `results[].routed_to_brain` / `.under_route` / `.over_route` | bool | |
| `results[].raw_output` | string | unbounded length, same caveat as 1a |
| `results[].latency_seconds` | float | |
| `results[].prompt_tokens` | int | |
| `results[].tags` | string[] | sorted |

#### 1c. Context-curation bench report (`suite: "curation"`)

Shares `model_repo`/`prompt_variant`/`chat_template`/`generated_at`/`host`/`commit`/
`branch`/`mlx_lm_version`/`max_output_tokens`/`fixture_count`/`gate.*` with 1a/1b
above, same types; `metrics.*`/`results[].*` differ. Unlike 1a/1b, this suite also
carries `brain_model` and `budget_fraction` (there is no analogous "which remote
model answered" or "what fraction of the transcript fit the budget" concept for the
other two suites) and drives two real `BrainProvider.stream()` calls per fixture
(issue #12) rather than only `HeartRuntime.generate()` calls:

| Field | Type | Notes |
|---|---|---|
| `suite` | `"curation"` | |
| `brain_model` | string | the Brain model both conditions were asked, per fixture |
| `budget_fraction` | float (0–1) | each fixture's own token budget as a fraction of its full transcript's token count |
| `metrics.must_keep_recall_rate` | float (0–1) | fraction of fixtures whose curated selection kept every labelled `must_keep` event — the gate's zero-tolerance clause |
| `metrics.curated_identified_count` / `.truncated_identified_count` | int | how many fixtures' Brain answer, under each condition, matched the keyword-match proxy against the fixture's `failure_cause` label — a documented, coarse stand-in for a human judgment call, not a semantic judge (see `ansina.heart.eval.curation_runner`'s own module docstring) |
| `metrics.parse_fallback_rate` | float (0–1) | |
| `metrics.exceeded_budget_count` | int | how often the curator's own raw selection didn't fit the budget unassisted and had to be trimmed; reported, never gated |
| `metrics.latency_p50_seconds` / `latency_p95_seconds` | float | the curator's own `curate()` call only — never the Brain round trips |
| `metrics.prompt_tokens_min` / `_median` / `_max` | int / float / int | the curator's own Heart-side prompt, not the Brain's |
| `metrics.peak_rss_bytes` | int | |
| `results[].id` | string | fixture id |
| `results[].must_keep` | int[] | sorted event sequence numbers |
| `results[].selected_curated` / `.selected_truncated` | int[] | sorted event sequence numbers each condition kept |
| `results[].curated_recall` / `.truncated_recall` | bool | whether that condition's selection kept every `must_keep` event |
| `results[].parse_fallback` / `.exceeded_budget` | bool | |
| `results[].curated_identified` / `.truncated_identified` | bool | the per-fixture keyword-match proxy verdict |
| `results[].curated_answer` / `.truncated_answer` | string | the Brain's full free-text answer under each condition — unbounded length, same caveat as 1a/1b's `raw_output`; this is the human sanity-check surface for the keyword-match proxy above |
| `results[].curation_latency_seconds` | float | |
| `results[].prompt_tokens` | int | |
| `results[].tags` | string[] | sorted |

#### 1d. Structured-extraction bench report (`suite: "extraction"`)

Shares `model_repo`/`prompt_variant`/`chat_template`/`generated_at`/`host`/`commit`/
`branch`/`mlx_lm_version`/`max_output_tokens` with 1a/1b/1c above, same types.
Unlike the other three, this suite covers **three distinct jobs in one report**
(intervention selection, run titling, failure classification — see
`ansina.heart.extraction`), each with its own result list and its own gate; there
is no single `gate.passed`/`gate.checks` pair — only the `intervention` gate
governs whether `DeterministicInterventionPolicy` could be swapped for a
model-chosen one, per issue #15's own "gated separately" instruction. No
`fixture_count` field either, since the three jobs' counts differ — each is
reported as `metrics.<job>.fixture_count` instead.

| Field | Type | Notes |
|---|---|---|
| `suite` | `"extraction"` | |
| `metrics.latency_p50_seconds` / `latency_p95_seconds` | float | across every job's `generate()` call, pooled |
| `metrics.prompt_tokens_min` / `_median` / `_max` | int / float / int | |
| `metrics.peak_rss_bytes` | int | |
| `metrics.intervention.fixture_count` | int | |
| `metrics.intervention.schema_valid_rate` | float (0–1) | parsed and in-vocabulary; `1 - parse_fallback_rate` |
| `metrics.intervention.hallucination_count` | int | a hallucinated `run_id`/out-of-vocabulary `action` — already refused upstream by the strict parser, so always 0 today; reported for discoverability if a future, looser parser ever makes it non-zero |
| `metrics.intervention.agreement_rate` | float (0–1) | matches `DeterministicInterventionPolicy`'s own real choice exactly (action and, where applicable, run id) |
| `metrics.intervention.more_conservative_count` / `.less_conservative_count` / `.wrong_run_count` | int | disagreement directions — see `ansina.heart.eval.extraction_runner`'s own module docstring for the conservativeness rank table; `less_conservative`/`wrong_run` are the zero-tolerance correctness-bug directions, `more_conservative` is tolerated up to a committed ceiling |
| `metrics.intervention.parse_fallback_rate` | float (0–1) | |
| `metrics.title.fixture_count` | int | |
| `metrics.title.schema_valid_rate` | float (0–1) | single-line, non-empty, under the configured length bound — never a semantic quality judgment against the fixture's own `expected_title` |
| `metrics.title.parse_fallback_rate` | float (0–1) | |
| `metrics.failure_cause.fixture_count` | int | |
| `metrics.failure_cause.schema_valid_rate` | float (0–1) | |
| `metrics.failure_cause.cause_accuracy` / `.evidence_accuracy` | float (0–1) | against the fixture's own human-labelled `expected_cause`/`expected_evidence_seq` |
| `metrics.failure_cause.parse_fallback_rate` | float (0–1) | |
| `gate.intervention.passed` / `.checks` | bool / object (check name → bool) | the one gate that governs the policy-swap decision |
| `gate.title.passed` / `.checks` | bool / object | reported, informational only |
| `gate.failure_cause.passed` / `.checks` | bool / object | reported, informational only |
| `intervention_results[].id` | string | fixture id |
| `intervention_results[].expected_action` / `.actual_action` | string \| null | one of `OpencodeAction`'s five members, or `null` meaning "no intervention" — a real, schema-valid answer, not a parse failure |
| `intervention_results[].expected_run_id` / `.actual_run_id` | string \| null | |
| `intervention_results[].schema_valid` | bool | |
| `intervention_results[].direction` | string \| null | `"agree"`/`"more_conservative"`/`"less_conservative"`/`"wrong_run"`, or `null` on a parse fallback |
| `intervention_results[].raw_output` | string | unbounded length, same caveat as 1a/1b/1c's `raw_output` |
| `intervention_results[].prompt_tokens` | int | |
| `intervention_results[].tags` | string[] | sorted |
| `title_results[].id` | string | fixture id |
| `title_results[].expected_title` / `.actual_title` | string / string \| null | the human reference and the model's reply side by side — the human sanity-check surface, since title quality is never automatically graded |
| `title_results[].schema_valid` | bool | |
| `title_results[].raw_output` | string | |
| `title_results[].prompt_tokens` | int | |
| `title_results[].tags` | string[] | sorted |
| `failure_results[].id` | string | fixture id |
| `failure_results[].expected_cause` / `.actual_cause` | string / string \| null | one of `FailureCause`'s members |
| `failure_results[].expected_evidence_seq` / `.actual_evidence_seq` | int / int \| null | |
| `failure_results[].schema_valid` / `.cause_correct` / `.evidence_correct` | bool | |
| `failure_results[].raw_output` | string | |
| `failure_results[].prompt_tokens` | int | |
| `failure_results[].tags` | string[] | sorted |

### 2. Soak run (`kind=soak/`)

Five files per run, per `docs/heart/soak.md`. The daemon boots with
`ANSINA_SECURITY__ENABLED=false` against a scratch database — these are
measurement-rig artifacts, not production traffic.

- **`samples.jsonl`** — one JSON object per line, appended every
  `ANSINA_SOAK_SAMPLE_INTERVAL` seconds (default 60s) by `scripts/heart-soak-run.sh`:

  | Field | Type | Notes |
  |---|---|---|
  | `t` | float (unix timestamp) | |
  | `elapsed_s` | int | seconds since soak start |
  | `rss_kib` | int | **instantaneous** reading, via `ps -o rss=` against the real MLX/python process — see the telemetry-sample divergence note below |
  | `ticks` | int | |
  | `paused` | bool | |
  | `paused_reason` | string \| null | |
  | `last_decision` | string \| null | `"idle"`/`"act"`/`"escalate"` |
  | `last_duration_seconds` | float \| null | |

  **No circuit-breaker counters** — this script reads `GET /heart/tick`, which
  deliberately doesn't expose `failures_total`/`consecutive_failures`/
  `consecutive_overruns` (see the telemetry sample below, which does).

- **`run.log`** — the daemon's own structured log output, tee'd to a file. Same
  line shape as "mirrored log line" (family 4) — see that section rather than a
  duplicate description here.
- **`journal.json`** — the verbatim response body of `GET /heart/journal?limit=500`
  at the end of the run (`JournalPage` — this *is* that same shape, just one captured
  page of it). Each entry also carries the `opencode_run_id`/`opencode_action`/
  `opencode_outcome`/`opencode_detail` and `agenda_outcome`/`agenda_gate` fields, which
  are `null` unless the Heart handler that fills them ran; the soak rig boots with them
  all off.
- **`soak-<date>.md`** — the rendered report (`scripts/heart_soak_report.py`):
  prose sections (RSS, tick duration, scheduling drift, decision distribution,
  circuit breaker, journal cross-check, non-idle entries) — not independently
  schema'd.
- **`soak-<date>.json`** — a small metadata summary alongside the `.md` (not the
  full report): `{"metadata": {...string keys parsed from run.log, e.g.
  "interval_seconds"/"jitter_seconds"/"branch"/"commit"}, "sample_count": int,
  "tick_log_line_count": int, "journal_entry_count": int}`.

### 3. Telemetry sample (`host=<id>/kind=telemetry/`)

One JSON object per line, written by `ansina.telemetry.sampler.TelemetrySample`
every `[telemetry] sample_interval_seconds` (default 60s) whenever `[telemetry]
enabled = true`, shipped to the bucket by the Vector sidecar (issue #62). Host
attribution is via the `host=<id>/` key-prefix segment above (issue #67), not a
field on this record — there is no `host` field here.

| Field | Type | Notes |
|---|---|---|
| `t` | float (unix timestamp) | |
| `elapsed_s` | int | seconds since the sampler started |
| `rss_kib` | int \| null | **peak** (`ru_maxrss`), not instantaneous — see divergence note below. `null` only if the read itself failed |
| `ticks` | int \| null | `null` whenever `[heart]`/`[heart.tick]` are disabled |
| `paused` | bool \| null | |
| `paused_reason` | string \| null | |
| `last_decision` | string \| null | `"idle"`/`"act"`/`"escalate"` |
| `last_duration_seconds` | float \| null | |
| `failures_total` | int \| null | cumulative since tick loop start |
| `consecutive_failures` | int \| null | the circuit breaker's own live counter |
| `consecutive_overruns` | int \| null | the circuit breaker's own live counter |
| `idle_total` | int \| null | cumulative since tick loop start — issue #68 |
| `act_total` | int \| null | cumulative since tick loop start — issue #68 |
| `escalate_total` | int \| null | cumulative since tick loop start — issue #68 |

**This is a different, superset shape from soak's `samples.jsonl` above — do not
treat the two as the same schema despite the near-identical field names**:

- This family adds `failures_total`/`consecutive_failures`/`consecutive_overruns`
  and (issue #68) `idle_total`/`act_total`/`escalate_total` (none present in
  soak's `samples.jsonl` at all), since `GET /heart/tick` — what the soak script
  reads — doesn't expose any of them, while this sampler reads the tick loop's own
  `TickController` in-process.
- `rss_kib` here is **peak** RSS (`resource.getrusage(RUSAGE_SELF).ru_maxrss`,
  monotonically non-decreasing for the process's whole lifetime), not the soak
  script's **instantaneous** `ps`-based reading. The two are not bit-comparable
  sample-for-sample — a flattening peak-RSS curve and a flat instantaneous-RSS curve
  both read as "no leak," but a single sample from each source cannot be diffed
  against the other. See `ansina.telemetry.sampler`'s own module docstring for the
  full reasoning.
- Every field here is nullable whenever `[heart]`/`[heart.tick]` are disabled
  (sampling runs independently of the Heart) — soak's `samples.jsonl` has no such
  case, since the soak harness always boots with the Heart enabled.

### Exact decision counts: `idle_total`/`act_total`/`escalate_total` (issue #68)

`[telemetry] sample_interval_seconds` defaults to 60s while the validated
deployment profile ticks every 30s — `last_decision` alone therefore observes
roughly every other tick's decision, never every tick's, confirmed directly
against one real day's telemetry at exactly 2.00 ticks recorded per sample. A
decision-distribution analysis built over `last_decision` alone is working from
an unbiased *sample* of the decision stream, not a census of it — fine for a
steady-state baseline, understated for anything needing an exact count (e.g. a
true escalate rate).

These three fields are lifetime, monotonically non-decreasing counters — the same
"running total since the tick loop started" shape `failures_total` already uses,
never reset by a pause/resume cycle. A reader reconstructs the exact
idle/act/escalate counts for *any* window by taking the difference between the
relevant field's value on the sample at the end of that window and its value on
the sample at (or immediately before) the start of that window — unaffected by a
missed or delayed sample, since both endpoints are running totals, not deltas
since the prior sample.

### 4. Mirrored log line (`host=<id>/kind=runlog/`)

One JSON object per line — `ansina.logging.formatter.JsonFormatter`'s output,
mirrored through `ansina.telemetry.log_mirror.TelemetryLogHandler` to a rotated
file and shipped by Vector. **Identical in shape to the daemon's own primary log
stream** (the same formatter instance backs both handlers) and to `run.log`'s own
lines in the soak family above. Host attribution is via the `host=<id>/`
key-prefix segment above (issue #67), not a field on this record either.

| Field | Type | Notes |
|---|---|---|
| `timestamp` | string (ISO 8601, UTC) | |
| `level` | string | `"INFO"`/`"WARNING"`/`"ERROR"`/... |
| `logger` | string | the logger name, e.g. `"ansina.heart.tick.loop"` |
| `message` | string | redacted |
| `request_id` | string | present only inside an HTTP request's correlation scope |
| `extra` | object | present only when the log call passed `extra={...}`; every string leaf (recursively) is redacted |
| `exception` | string | present only on an exception log, redacted |
| `stack` | string | present only when stack info was captured, redacted |

### 5. Opencode run event (`host=<id>/kind=opencode/`, issue #76, `intervention` populated by issue #79, `origin`/`day_close` by issue #101)

One JSON object per line, written by
`ansina.opencode.telemetry.OpencodeTelemetryWriter` — the third telemetry
*shape* (event-driven, one line per run-lifecycle event) alongside family 3
(interval) and family 4 (log mirror) above, through the same generic
`SpooledRotatingWriter`, under its own `"opencode"` file-prefix family. Host
attribution is via the `host=<id>/` key-prefix segment above (issue #67), not a
field on this record either — shipped this way from birth, unlike
`kind=telemetry/`/`kind=runlog/`'s own v1-to-v2 history.

| Field | Type | Notes |
|---|---|---|
| `t` | float (unix timestamp) | |
| `run_id` | string \| null | stable across every line for one run; `null` only for a line that belongs to no single run: an `intervention` whose action (`pause_intake`) has no single triggering run, and `day_close` |
| `session_id` | string \| null | the OpenCode session the line's run is executing in, once known. `submitted` and `started` carry the **requested** session (`null` when the run will create its own; the parent's id when `fork` is true); `run_event` and the terminal lines carry the real one, which for a fork is the new child, so a fork's lines link parent to child. For `day_close`, the session that was closed |
| `seq` | int | **0-based, monotonic per `run_id`**, `0` with no running counter when `run_id` is `null` — see "Gap detection" below |
| `event` | string | `"submitted"`\|`"started"`\|`"run_event"`\|`"completed"`\|`"failed"`\|`"timeout"`\|`"cancelled"`\|`"intervention"`\|`"day_close"` |

Event-specific fields, present only on the matching `event` value:

| `event` | Additional fields |
|---|---|
| `submitted` | `prompt` (string, **truncated preview**, never the full unbounded prompt), `continue_last`/`fork` (bool), `model`/`agent` (string), `auto_approve` (bool \| null), `origin` (string — `"manual"`\|`"intervention"`\|`"agenda"`: the API, a Heart retry/nudge, or the agenda, meaning the Heart's gated start and the end-of-day handoff; the same values as `opencode_runs.origin`, except that table also has a separate `handoff` value, which this field reports as `"agenda"`) |
| `started` | none |
| `run_event` | `raw_type` (string, redacted+truncated by the adapter), `payload` (string, the full redacted+truncated captured line — the lossless fallback), plus whichever of `tool`/`command`/`path` (a tool call), `permission`/`pattern`/`decision` (a permission denial), or `prompt_tokens`/`completion_tokens`/`cost` (a usage report) the payload happens to carry — a best-effort, forward-compatible passthrough, never a required classification (Ansina's own `RunEventType` classification is not a field on this line; consumers classify from `raw_type`) |
| `completed`\|`failed`\|`timeout` | `exit_code` (int \| null), `duration_seconds` (float), `events_emitted`/`events_skipped` (int), `truncated` (bool), `error` (string \| null) |
| `cancelled` | `duration_seconds` (float) — covers the one outcome `RunOutcome` cannot itself represent, since a cancelled run's own `asyncio.CancelledError` never resolves into one |
| `intervention` | `action` (string — `"retry"`\|`"nudge"`\|`"compact"`\|`"pause_intake"`\|`"escalate_to_brain"`, the exact `ansina.opencode.interventions.OpencodeAction` values), `outcome` (string — `"applied"`\|`"declined"`\|`"unsupported"`\|`"error"`, the exact `ansina.heart.journal.OpencodeInterventionStatus` values), `detail` (string, short and code-generated — never model-authored text) |
| `day_close` | `day` (string, the local `YYYY-MM-DD` in `[opencode] timezone`), `outcome` (string — `"compacted"`\|`"closed"`, the `opencode_sessions.status` the session ended in), `detail` (string, code-generated failure reason, empty when compacted), `handoff_run_id` (string \| null — the handoff run, whose own lines are in this family; null when its submission was refused), `compact_seconds` (float \| null — null when compaction was never attempted) |

**Where `run_event` shapes come from**: the lines are the OpenCode server's own events
(`session.*` types over its SSE stream), recorded with `raw_type` and classified by one
lookup table. The older CLI `--format json` shapes remain in that table from real
captures, but no runner produces them, so a consumer will not see them in this family.

The Heart's bounded interventions on the OpenCode executor (issue #79,
`ansina.heart.tick.opencode_intervention_handler.OpencodeInterventionHandler`,
gated by `[heart.tick] opencode_interventions`, default `false`) are the first
real emitter of `intervention` — every attempted action writes exactly one such
line, whether it was applied, declined, unsupported, or errored. This is the
**supervision** record; the opencode run's own execution events (`run_event`/
the terminal statuses above) are unaffected by an intervention attempted
against them — a `retry`/`nudge` is a *new* run with its own full event stream,
linked back to the original only via `opencode_runs.retry_of` (not a field on
this telemetry record).

`day_close` (issue #101, `ansina.opencode.end_of_day.DayCloser`, gated by
`[opencode.agenda] enabled`, default `false`) is one line per working day closed,
written after the session row is updated, with `run_id` `null` and `seq` `0`. A day
that never had a session writes none. Reading a day: the `agenda`-origin
`submitted` lines are the Heart's starts and the handoff, the `day_close` line says
whether the handoff and compaction worked, and the next day's kickoff `submitted` line
(`fork: true`, `session_id` = the closed session) and its first `run_event` (the new
child) link the two sessions.

A line that would exceed the writer's own `max_line_bytes` cap (re-asserted
independently of whatever truncation already happened at the adapter boundary)
falls back to a minimal envelope — `t`/`run_id`/`session_id`/`seq`/`event` plus
`truncated: true` — rather than a bare mid-JSON cut. Every line is also passed
through `ansina.logging.redaction.redact` in full, uniformly, as the writer's
own re-assertion of redaction — this is the first code path that redacts
`RunRequest.prompt` at all; nothing upstream of this writer ever did.

**Gap detection via `seq`**: for one `run_id`, `seq` must be a contiguous,
0-based sequence (`0, 1, 2, ...`) with no value skipped — a reader detects a
dropped line (e.g. an upload-side truncation, a crash mid-run) by finding a
break in consecutive `seq` values within that `run_id`'s own lines. `seq` is
scoped per `run_id`, not global across runs — two concurrent runs each start
their own counter at `0`.

## `heart/eval`'s continued authority

`ansina.heart.eval` remains the **authoritative in-repo harness** for the
tick-decision duty, full stop. It renders every fixture through the actually-shipped
`heart.tick.snapshot.build_prompt` and `heart.tick.decision.try_parse_decision` —
the exact code path a real tick runs. Any external evaluation framework sitting on
top of this corpus would necessarily re-implement both of those, reintroducing
precisely the kind of drift this codebase structurally avoids everywhere else (the
same reasoning `auth.policy`'s `resources.verbs` deriving from `route.methods`,
rather than being hand-maintained, already embodies). Nothing recommended below is a
replacement for `heart/eval` — each operates only on *finished* results this harness
already produced.

## Analysis-layer tooling

Whether an existing OSS framework should sit on top of this corpus, or something
purpose-built, was evaluated — every tool this issue's own scope named was assessed
on its merits. **The evaluation's recommendation and reasoning are maintained
privately, not published in this document.** `ansina` is published as an open,
public, MIT-licensed repository — anyone may run the daemon itself for free — but
the *analysis* layer built on top of the corpus it produces is where recovering the
cost of building and operating this is possible at all; publishing that evaluation
here would hand it, for free, to anyone reading this repo, competitor or not. What
stays public here, and must, is the data contract itself (above) — any analysis
layer, in-house or OSS, needs to read the same schema regardless of which one is
actually chosen.

This redaction is itself a decision worth recording plainly rather than leaving
unexplained: a future editor of this document should not "restore" the missing
survey table by re-deriving one from the committed git history or from the GitHub
issue that requested it — the omission here is deliberate, not an oversight.

## ML-readiness caveat

As of this milestone, the whole corpus is:

- **One 8-hour soak run** (issue #60): 960 ticks, **100% `idle`** — zero `act`, zero
  `escalate`, zero circuit-breaker trips.
- **~24 bench reports** (issues #53/#54's model-ladder and prompt-variant bake-offs):
  a few hundred labelled fixture rows total.

That supports:

- **Regression detection** — did a model/prompt-variant change measurably move
  accuracy or recall.
- **Prompt/model A-B comparison at scale** — what issue #53's ladder did by hand,
  done systematically once there's enough history.
- **Operational anomaly detection** — RSS/latency/scheduling drift against the
  soak's own established baseline.

It does **not** support learning a better tick-decision policy: there is no
non-idle ground truth anywhere in the live (non-fixture) corpus. Two concrete things
change that, neither built by this issue — named as the path forward, not built:

1. **Fault-injection scenarios** — the same shape issue #54's `self_state_fault`-
   tagged fixtures already use, producing labelled non-idle samples at scale rather
   than relying on a real fault to occur during a live run.
2. **Once issue #64 lands** (`escalate` → `BrainProvider.stream()`), the Brain's own
   response to an escalated tick becomes a supervisory label for that tick's
   decision — real, not fixture, non-idle ground truth.
