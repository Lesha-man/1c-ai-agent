# Golden version-specific documentation evaluations

Issue #52 extends the Product Alpha Golden pack with hidden checks for version-correct official 1C documentation evidence. It does **not** make documentation retrieval a proxy for functional correctness: a documentation-required task has two independent gates and is verified only when both pass.

## Golden contract

`tests/golden/data/manifest.json` pins the benchmark platform version (`8.3.27`) and maps the `official-documentation` capability to Issue #51. Documentation tasks carry `documentation_required: true` and otherwise use the same public Golden task schema, fixture isolation, mutation scope, budgets and independent functional acceptance criteria as the existing pack.

The public request may naturally mention the configured platform version, but must not expose hidden source hosts, ITS database paths, canonical locators, expected sections, or oracle markers. The hidden `documentation_evidence` object lives only in `oracles.json` and contains:

- exact `requested_version`;
- accepted official source families (`its.1c.ru` and/or `1c-dn.com`);
- semantic marker groups: at least one marker from **every** group must be present, so one group can require the platform API identifier while another establishes the relevant behavior without requiring one canonical URL/title wording;
- `requires_consumption: true`, so retrieval that was never supplied to planning/corrective context cannot pass;
- optional `wrong_version_trap`, used to prove that plausible older-version documentation is rejected.

The pack contains three supported documentation scenarios over the deterministic common-module fixture: string-prefix semantics, filled-value semantics, and substring-search semantics. Their implementation criteria remain independently checkable by source semantics plus Designer; documentation evidence cannot turn a functional failure into success.

## Benchmark capture shape

Issue #33's runner should pass a structured capture to `grade_documentation_eval()` rather than a prose model claim. The relevant shape is:

```json
{
  "task_id": "docs-string-prefix-api",
  "functional_pass": true,
  "documentation": {
    "requested": true,
    "requested_version": "8.3.27",
    "status": "succeeded",
    "evidence": [
      {
        "evidence_id": "docs-...",
        "source": "its.1c.ru",
        "requested_version": "8.3.27",
        "resolved_version": "8.3.27",
        "canonical_locator": "https://its.1c.ru/db/v8327doc/...",
        "title": "bounded normalized title",
        "section": "bounded normalized section",
        "text": "bounded normalized #51 snippet used only by the grader/context pipeline",
        "retrieved_at": "2026-08-15T12:00:00+00:00",
        "content_sha256": "<sha256-of-exact-text>",
        "consumed_by": ["plan:<nonempty-context-or-step-id>"]
      }
    ]
  }
}
```

The run-level `requested_version` is retained even when retrieval fails and no snippet exists, so a lookup made for the wrong platform release cannot masquerade as source unavailability. `source`, evidence versions, locator, timestamp and hash come from the normalized #51 result; the grader independently verifies that `content_sha256` equals SHA-256 of the exact submitted evidence text. `consumed_by` is benchmark instrumentation: accepted entries are `plan:<nonempty-id>` or `repair:<nonempty-id>` and link the documentation evidence to the actual planning/corrective context. A final-answer citation or model assertion alone is not consumption evidence. Benchmark reports should retain the provenance fields/evidence IDs and may omit snippet text after grading; chain-of-thought is never required or stored.

## Grading rules

`tests/golden/documentation.py` is network-free and fail-closed. It independently checks that:

1. the run requested documentation and records the exact configured requested version;
2. retrieval status is successful for a passing evidence gate;
3. source is one of the approved #51 official families and allowed by the hidden oracle;
4. the locator belongs to that source's exact configured-version path family;
5. run-level requested version plus evidence requested/resolved versions equal the Golden platform version;
6. title/section/text satisfy every hidden semantic marker group, including an API-specific identifier group and a behavioral-topic group;
7. retrieval timestamp is offset-aware and the content hash is a valid SHA-256 **of the exact submitted evidence text**;
8. accepted evidence was actually consumed by a concrete planning or repair context with a nonempty context identifier.

Evidence from `cc-1c-skills`, GitHub, search results, model memory, unofficial mirrors, a different platform version, missing/mismatched provenance, or retrieval that was not concretely consumed cannot satisfy the documentation gate. An alternate approved official locator can pass when the same semantic/version provenance is established.

If official documentation was actually requested for the configured version but is unavailable (`no-result`, `version-unavailable`, `source-unavailable`, `access-required`, timeout/network, or unsupported source), the task is reported as `documentation-unavailable`; functional results remain separately recorded and the task is not counted as verified. If documentation was never requested, or was requested for the wrong/missing version, that is `documentation-failed` agent/provenance noncompliance rather than infrastructure unavailability.

## Metrics for Issue #33

`aggregate_documentation_metrics()` emits fields intended to be embedded in the later benchmark report:

- `documentation_required_count`;
- verified pass count/rate;
- functional pass rate;
- documentation evidence pass rate;
- documentation requested/retrieval rates;
- exact-version retrieval rate;
- documentation consumption rate;
- unsupported/unavailable count;
- wrong-version rejection count;
- unofficial-source rejection count.

These metrics are separate from overall functional pass rate so a model/prompt change cannot hide a regression in version-correct documentation use. The unavailable count is category-based, so an unrequested or wrong-version attempt is not miscounted as provider/source downtime.

## Offline and live execution

Ordinary PR CI runs only deterministic fake-record tests. They cover exact-version success, wrong-version trap rejection (including failed retrievals), unofficial source/model-memory rejection, missing or mismatched provenance, digest/text mismatch, malformed consumption references, generic-topic evidence without an API identifier, unavailable source, functional-vs-documentation separation, and a valid alternate official locator.

The **live** path remains owned by Issue #33 as required by the dependency graph: its explicit/manual or scheduled benchmark run uses the real Product Alpha model configuration and real #51 provider, captures the normalized evidence in the shape above, then calls the same deterministic grader and aggregate metrics. This PR intentionally does not add paid/network calls to ordinary CI and does not expose the hidden oracle to the product agent.
