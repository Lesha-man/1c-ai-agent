from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import replace

from tools.onec import (
    DEFAULT_CONTROLS,
    OneCTools,
    OperationControls,
    OperationStatus,
    SearchMatch,
    SourcePath,
)

from .ambiguity import ambiguity_questions, final_candidates
from .candidate import CandidateAccumulator, accumulate_search_hit, rank, read_and_expand
from .context import assemble_context
from .failures import failure_question, record_operation_failure
from .model import (
    DISCOVERY_SCHEMA_VERSION,
    DiscoveryBundle,
    DiscoveryFailure,
    DiscoveryRequest,
    DiscoverySourceKind,
)
from .resolution import match_sort_key
from .resolution_paths import canonical_metadata_root_paths

SourceProvenanceResolver = Callable[[SourcePath], tuple[str, str]]

_QUOTED_IDENTIFIER = re.compile(r"`([^`\r\n]{1,128})`")
_CODELIKE_TERM = re.compile(r"[A-Za-zА-Яа-яЁё_][A-Za-zА-Яа-яЁё0-9_.]*")
_METADATA_FIELD_SIGNAL = re.compile(r"(?iu)\b(?:реквизит\w*|attribute\w*|field\w*)\b")
_METADATA_SCALAR_SIGNAL = re.compile(
    r"(?iu)(?:"
    r"\b(?:строка|string)\s*\(\s*\d+\s*\)|"
    r"\b(?:число|number)\s*\(\s*\d+\s*,\s*\d+\s*\)|"
    r"\b(?:булево|boolean)\b"
    r")"
)
_MUTABLE_METADATA_ROOT_PREFIXES = ("Catalogs/", "Documents/")
_FORM_OBJECT_DIRECTORIES = {"Catalog": "Catalogs", "Document": "Documents"}


class DiscoveryEngine:
    def __init__(
        self,
        tools: OneCTools,
        *,
        source_revision: str,
        source_origin: str,
        source_provenance: SourceProvenanceResolver | None = None,
    ) -> None:
        revision = source_revision.strip()
        origin = source_origin.strip()
        if not revision or not origin:
            raise ValueError("discovery source origin and revision must be explicit")
        self._tools = tools
        self._source_revision = revision
        self._source_origin = origin
        self._source_provenance = source_provenance

    async def discover(
        self,
        request: DiscoveryRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> DiscoveryBundle:
        truncation: set[str] = set()
        unresolved: set[str] = set()
        failures: list[DiscoveryFailure] = []
        accumulators: dict[str, CandidateAccumulator] = {}

        search_terms = _selected_search_terms(request)
        if _requested_search_terms_omitted(request, search_terms):
            truncation.add("search-term-budget")

        quoted = _quoted_search_terms(request, search_terms)
        exact_matches: dict[str, tuple[SearchMatch, ...]] = {}
        exact_reasons: dict[str, str] = {}
        cancelled = False
        for term in quoted:
            matches, cancelled = await self._exact_form_matches(term, controls)
            if cancelled:
                break
            if matches:
                key = term.casefold()
                exact_matches[key] = matches
                exact_reasons[key] = "exact-form-root"
        if (
            not exact_matches
            and not cancelled
            and _supports_exact_metadata_attribute_anchor(request)
        ):
            for term in quoted:
                matches, cancelled = await self._exact_metadata_matches(term, controls)
                if cancelled:
                    break
                if matches:
                    key = term.casefold()
                    exact_matches[key] = matches
                    exact_reasons[key] = "exact-metadata-root"
        if len(exact_matches) != 1:
            exact_matches.clear()
            exact_reasons.clear()
        exact_anchor = bool(exact_matches)

        budget_hits: set[tuple[str, int, str]] = set()
        quoted_keys = {term.casefold() for term in quoted}
        for term in search_terms:
            if cancelled:
                break
            folded = term.casefold()
            direct = exact_matches.get(folded)
            if direct is not None:
                for match in direct:
                    accumulate_search_hit(accumulators, term, match)
                    accumulator = accumulators[match.path.value]
                    accumulator.reasons.discard(f"search:{term}")
                    accumulator.reasons.add(f"{exact_reasons[folded]}:{term}")
                continue
            if exact_anchor and folded in quoted_keys:
                continue

            result = await self._tools.search_code(term, controls)
            if result.status is not OperationStatus.SUCCEEDED or result.value is None:
                failure_item, cancelled = record_operation_failure(
                    failures,
                    truncation,
                    request.budget,
                    term,
                    result,
                )
                unresolved.add(failure_question("search", term, failure_item))
                if cancelled:
                    break
                continue

            for match in sorted(result.value, key=match_sort_key):
                hit_key = (match.path.value, match.line or 0, match.excerpt)
                if hit_key not in budget_hits:
                    if len(budget_hits) >= request.budget.max_search_hits:
                        truncation.add("search-hit-budget")
                        continue
                    budget_hits.add(hit_key)
                accumulate_search_hit(accumulators, term, match)

        direct_ranked = rank(accumulators.values())
        reserve = _dependency_reserve(request)
        initial_limit = max(1, request.budget.max_candidates - reserve)
        pending = direct_ranked[:initial_limit]
        selected = {candidate.source_path.value: candidate for candidate in pending}

        snapshots: dict[str, str] = {}
        digests: dict[str, str] = {}
        if not cancelled:
            snapshots, digests, cancelled = await read_and_expand(
                self._tools,
                selected,
                pending,
                request.budget,
                controls,
                failures,
                unresolved,
                truncation,
            )

        omitted = [
            candidate
            for candidate in direct_ranked[initial_limit:]
            if candidate.source_path.value not in selected
        ]
        if not cancelled and omitted and len(selected) < request.budget.max_candidates:
            capacity = request.budget.max_candidates - len(selected)
            backfill = omitted[:capacity]
            for candidate in backfill:
                selected[candidate.source_path.value] = candidate

            no_expand = replace(
                request.budget,
                max_dependency_depth=0,
                max_dependency_queries=0,
            )
            extra_snapshots, extra_digests, cancelled = await read_and_expand(
                self._tools,
                selected,
                list(backfill),
                no_expand,
                controls,
                failures,
                unresolved,
                truncation,
            )
            snapshots.update(extra_snapshots)
            digests.update(extra_digests)
            omitted = omitted[len(backfill) :]

        if omitted:
            truncation.add("candidate-budget")
        if cancelled:
            unresolved.add("discovery stopped after cancellation")

        ranked = rank(selected.values())
        candidates = final_candidates(ranked)
        unresolved.update(ambiguity_questions(candidates))
        snippets, context_bytes, context_tokens = assemble_context(
            ranked,
            snapshots,
            digests,
            request.external_context,
            budget=request.budget,
            source_origin=self._source_origin,
            source_revision=self._source_revision,
            source_provenance=self._source_provenance,
            truncation=truncation,
        )
        selected_skills = tuple(
            sorted(
                {
                    item.context_id
                    for item in request.external_context
                    if item.kind is DiscoverySourceKind.SKILL
                }
            )
        )
        return DiscoveryBundle(
            DISCOVERY_SCHEMA_VERSION,
            request.task_goal,
            request.search_terms,
            candidates,
            snippets,
            selected_skills,
            tuple(failures),
            tuple(sorted(unresolved)),
            context_bytes,
            context_tokens,
            bool(truncation),
            tuple(sorted(truncation)),
        )

    async def _exact_form_matches(
        self,
        term: str,
        controls: OperationControls,
    ) -> tuple[tuple[SearchMatch, ...], bool]:
        path = _semantic_form_source_path(term)
        if path is None:
            return (), False
        try:
            read_text = self._tools.read_text
        except AttributeError:
            return (), False

        result = await read_text(path, controls)
        if result.status is OperationStatus.CANCELLED:
            return (), True
        if result.status is OperationStatus.SUCCEEDED and result.value is not None:
            return (SearchMatch(path, term),), False
        return (), False

    async def _exact_metadata_matches(
        self,
        term: str,
        controls: OperationControls,
    ) -> tuple[tuple[SearchMatch, ...], bool]:
        try:
            read_text = self._tools.read_text
        except AttributeError:
            return (), False

        matches: list[SearchMatch] = []
        for path in canonical_metadata_root_paths(term):
            if not path.value.startswith(_MUTABLE_METADATA_ROOT_PREFIXES):
                continue
            result = await read_text(path, controls)
            if result.status is OperationStatus.CANCELLED:
                return (), True
            if result.status is OperationStatus.SUCCEEDED and result.value is not None:
                matches.append(SearchMatch(path, term))
        return tuple(matches), False


def _selected_search_terms(request: DiscoveryRequest) -> tuple[str, ...]:
    limit = request.budget.max_search_terms
    priority = _priority_goal_terms(request.task_goal)
    combined: list[str] = []
    seen: set[str] = set()
    for term in (*priority, *request.search_terms):
        key = term.casefold()
        if key in seen:
            continue
        seen.add(key)
        combined.append(term)
        if len(combined) >= limit:
            break
    bounded = tuple(combined)

    quoted = {
        match.group(1).strip().casefold()
        for match in _QUOTED_IDENTIFIER.finditer(request.task_goal)
        if match.group(1).strip()
    }
    if not quoted:
        return bounded

    explicit: list[str] = []
    code_like: list[str] = []
    for term in bounded:
        folded = term.casefold()
        if folded in quoted:
            explicit.append(term)
        elif _has_code_signal(term):
            code_like.append(term)
    selected = (*explicit, *code_like)
    return selected or bounded


def _requested_search_terms_omitted(
    request: DiscoveryRequest,
    selected: tuple[str, ...],
) -> bool:
    selected_keys = {term.casefold() for term in selected}
    return any(term.casefold() not in selected_keys for term in request.search_terms)


def _priority_goal_terms(goal: str) -> tuple[str, ...]:
    result: list[str] = []
    seen: set[str] = set()
    for match in _CODELIKE_TERM.finditer(goal):
        term = match.group(0)
        if not _has_code_signal(term):
            continue
        key = term.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(term)
    return tuple(result)


def _quoted_search_terms(
    request: DiscoveryRequest,
    search_terms: tuple[str, ...],
) -> tuple[str, ...]:
    quoted = {
        match.group(1).strip().casefold()
        for match in _QUOTED_IDENTIFIER.finditer(request.task_goal)
        if match.group(1).strip()
    }
    return tuple(term for term in search_terms if term.casefold() in quoted)


def _supports_exact_metadata_attribute_anchor(request: DiscoveryRequest) -> bool:
    quoted = tuple(_QUOTED_IDENTIFIER.finditer(request.task_goal))
    if len(quoted) < 2:
        return False
    return bool(
        _METADATA_FIELD_SIGNAL.search(request.task_goal)
        and _METADATA_SCALAR_SIGNAL.search(request.task_goal)
    )


def _semantic_form_source_path(term: str) -> SourcePath | None:
    parts = term.split(".")
    if len(parts) == 8:
        (
            object_type,
            object_name,
            form_marker,
            form_name,
            control_marker,
            control_name,
            attribute_marker,
            attribute_name,
        ) = parts
        markers_valid = (
            form_marker == "Form"
            and control_marker == "InputField"
            and attribute_marker == "Attribute"
        )
    elif len(parts) == 10:
        (
            object_type,
            object_name,
            form_marker,
            form_name,
            group_marker,
            group_name,
            control_marker,
            control_name,
            attribute_marker,
            attribute_name,
        ) = parts
        markers_valid = (
            form_marker == "Form"
            and group_marker == "Group"
            and control_marker == "InputField"
            and attribute_marker == "Attribute"
            and bool(group_name)
        )
    else:
        return None
    directory = _FORM_OBJECT_DIRECTORIES.get(object_type)
    if (
        directory is None
        or not markers_valid
        or not object_name
        or not form_name
        or not control_name
        or not attribute_name
    ):
        return None
    try:
        return SourcePath(f"{directory}/{object_name}/Forms/{form_name}/Ext/Form.xml")
    except ValueError:
        return None


def _has_code_signal(term: str) -> bool:
    if _CODELIKE_TERM.fullmatch(term) is None:
        return False
    if "." in term:
        # A trailing sentence period must not turn ordinary prose into a broad
        # source-code query. Dotted code identifiers still require non-empty
        # identifier segments on both sides of every dot.
        return not (term.startswith(".") or term.endswith(".") or ".." in term)
    if "_" in term or any(char.isdigit() for char in term):
        return True
    letters = [char for char in term if char.isalpha()]
    return bool(
        letters
        and any(char.islower() for char in letters)
        and any(char.isupper() for char in term[1:])
    )


def _dependency_reserve(request: DiscoveryRequest) -> int:
    if request.budget.max_dependency_depth <= 0 or request.budget.max_candidates <= 1:
        return 0
    return max(1, request.budget.max_candidates // 3)
