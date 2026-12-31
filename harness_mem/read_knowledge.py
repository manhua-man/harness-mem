"""Clean default retrieval over separated current knowledge."""

from __future__ import annotations

import re
from hashlib import sha256
from collections import Counter
from itertools import zip_longest
from math import log1p
from pathlib import Path
from typing import Callable

from harness_mem.core.schemas import KnowledgeEntry
from harness_mem.core.schemas.source_report import readable_knowledge_statement
from harness_mem.storage.local_memory_backend import LocalMemoryBackend


_CJK_RUN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]+")
# Question scaffolding is not a topic. This is lexical matching, not a synonym
# dictionary or a semantic model; the Agent still reformulates empty queries.
_QUESTION_WORDS = re.compile(
    "请问|之前|以前|已经|这个|那个|我们|你们|怎么|如何|什么|哪些|是否|一下|"
    "可以|需要|问题|解决|处理|记得|记住|了吗|的吗"
)
_GENERIC_ACTION_PAIRS = frozenset({"自动", "开启", "关闭", "启用", "停用", "使用", "默认"})
_QUESTION_FRAMING = re.compile(
    r"我想|只想|上次|那次|这次|当时|现在|最后|之后|后来|为什么|接下来|"
    r"能不能|有没有|是不是|能直接|可以直接|光凭|还是|能否|到底|还有|"
    r"一些|几个|那条|这条|这边|[的了吗呢吧]"
)
_QUERY_WRAPPERS = {"`": "`", '"': '"', "'": "'", "“": "”", "‘": "’", "【": "】"}
# Keep technical identifiers atomic; surrounding prose punctuation is a separator.
_WORD = re.compile(r"(?:--?|[./@])?[a-z0-9_]+(?:[./:\\=@-]+[a-z0-9_]+)*(?:\+\+|#)?")
_ENGLISH_GRAMMAR_WORDS = frozenset(
    "a an the to of for in on with about my our your their its and or but not "
    "don t s m d re ve ll".split()
)
_ENGLISH_QUESTION_WORDS = _ENGLISH_GRAMMAR_WORDS | frozenset(
    "how what why when where which who is are was were do does did "
    "can could should would will may i we you it this that these those "
    "please tell me use enable disable".split()
)
_ENGLISH_QUESTION_CLAUSE = re.compile(
    r"\b(?:how|what|why|when|where|which|who)\s+"
    r"(?:is|are|was|were|do|does|did|can|could|should|would|will|may|i|we|you|it)\b",
    re.IGNORECASE,
)
_QUESTION_PART_BREAK = re.compile(
    r"(?<=[?？])\s*|[；;]\s*|"
    r"(?<=[\u3400-\u9fff])(?=(?:以及|另外|再|又)(?:怎么|如何|为什么|有哪些|哪些|是否|能否))|"
    r"\s+(?=(?:and|also|or)\s+(?:how|what|why|when|where|which|did|can|does)\b)",
    re.IGNORECASE,
)
_CJK_DIRECT_QUESTION = re.compile(
    r"怎么|怎样|如何|为什么|哪些|哪[个些种一步层]|什么|有没有|是不是|是否|"
    r"能(?:不能|否|说明|证明|代表|看出)|[吗么][?？]?$"
)
_CJK_INDIRECT_QUESTION = re.compile(r"(?:不清楚|不确定|不知道|没想好)[^，,。]*")
_CJK_BACKGROUND_END = re.compile(r"(?:之后|以后|之前|以前|时|的情况下)[。]?$")
_NAMED_SUBJECT = re.compile(
    r"《([^》]{2,80})》|`([^`]{2,80})`|"
    r"(?<![A-Za-z0-9_./-])(?:[A-Za-z][A-Za-z0-9_-]*[A-Z0-9][A-Za-z0-9_-]*|"
    r"[A-Z][a-z]{2,}|/[a-z][a-z0-9_-]+)(?![A-Za-z0-9_-])",
)


def question_parts(query: str) -> list[str]:
    """Keep explicit requests in their original wording and order."""
    if not is_natural_question(query) or len(query) > 1800:
        return []
    segments = []
    for part in _QUESTION_PART_BREAK.split(query):
        clauses = re.split(r"([，,]\s*|(?<=。)\s*)", part.strip())
        current = clauses[0]
        for separator, clause in zip(clauses[1::2], clauses[2::2]):
            direct = _CJK_DIRECT_QUESTION.search(_CJK_INDIRECT_QUESTION.sub("", clause))
            if current and direct:
                segments.append(current)
                current = clause
            else:
                current += separator + clause
        if current:
            segments.append(current)
    # Context still contributes to ranking the intact question, but it should
    # not be presented as something the reader must answer on its own.
    if (len(segments) >= 2
            and (_CJK_INDIRECT_QUESTION.search(segments[0]) or _CJK_BACKGROUND_END.search(segments[0]))
            and not _CJK_DIRECT_QUESTION.search(_CJK_INDIRECT_QUESTION.sub("", segments[0]))):
        segments = segments[1:]
    if not 2 <= len(segments) <= 6:
        return []
    return segments


def _question_subjects(text: str) -> set[str]:
    subjects = {next((group for group in match.groups() if group), match[0]).casefold()
                for match in _NAMED_SUBJECT.finditer(text)}
    return subjects - _ENGLISH_QUESTION_WORDS


def contextual_part_matches(
    query: str, part: str, displayed: list[tuple[int, str, str]], direct: list[int],
) -> list[int]:
    """Ground part hints in the subject mentioned here or elsewhere in the question."""
    anchors = _question_subjects(part) or _question_subjects(query)
    topic_terms = _cjk_query_pairs(_QUESTION_FRAMING.sub(" ", _CJK_DIRECT_QUESTION.sub(" ", part)))
    anchored = []
    lexical = []
    for position, title, statement in displayed:
        title, statement = title.casefold(), statement.casefold()
        title_names = {name for name in anchors if name in title}
        names = title_names | {name for name in anchors if name in statement}
        overlap = sum(term in title or term in statement for term in topic_terms)
        if names:
            anchored.append((position, len(title_names), len(names), overlap, position in direct))
        elif overlap >= 2:
            lexical.append((position, overlap))
    if anchored:
        anchored.sort(key=lambda row: (-row[1], -row[2], -row[3], -row[4], row[0]))
        supported = {position for position, overlap in lexical if position in direct and overlap >= 4}
        return sorted(supported | {row[0] for row in anchored[:4]})
    return direct or sorted(position for position, _ in sorted(lexical, key=lambda row: -row[1])[:4])


def _unwrap_query_term(term: str) -> str:
    # Remove paired presentation wrappers, never technical punctuation such as
    # the leading dot in .env or the colon in a configuration key.
    while len(term) >= 2 and term[0] in _QUERY_WRAPPERS:
        if term[-1] != _QUERY_WRAPPERS[term[0]]:
            break
        term = term[1:-1]
    return term


def _cjk_query_pairs(query: str) -> set[str]:
    pairs: set[str] = set()
    for run in _CJK_RUN.findall(_QUESTION_WORDS.sub(" ", query)):
        pairs.update(
            run[index : index + 2] for index in range(len(run) - 1)
            if run[index : index + 2] not in _GENERIC_ACTION_PAIRS
        )
    return pairs


def is_long_query(query: str) -> bool:
    """Identify multi-part Chinese requests needing local-topic discovery."""
    count = len(_cjk_query_pairs(query))
    # Natural questions can be substantially shorter than a multi-sentence
    # task while still containing more than one requested concept. Preserve
    # exact technical-identifier searches on the original short-query path.
    return count >= 12 or (
        count >= 8 and bool(_QUESTION_WORDS.search(query)) and not _WORD.findall(query.casefold())
    )


def is_natural_question(query: str) -> bool:
    return (is_long_query(query) or bool(_ENGLISH_QUESTION_CLAUSE.search(query))
            or (len(_cjk_query_pairs(query)) >= 4 and bool(re.search(r"[？?]", query))))


def _focused_compound(query: str) -> tuple[str, str] | None:
    """Recognize a single named subject plus one short Chinese topic."""
    words = list(dict.fromkeys(
        word for word in _WORD.findall(query.casefold()) if word not in _ENGLISH_GRAMMAR_WORDS
    ))
    runs = _CJK_RUN.findall(query)
    if len(words) != 1 or len(runs) != 1 or not 4 <= len(runs[0]) <= 8:
        return None
    return words[0], runs[0]


def is_focused_compound_query(query: str) -> bool:
    """These searches may contain weaker partial-topic candidates."""
    return _focused_compound(query) is not None


def _term_counts(text: str) -> Counter[str]:
    counts = Counter(_WORD.findall(text.casefold()))
    for run in _CJK_RUN.findall(text):
        counts.update(run)
        counts.update(run[index : index + 2] for index in range(len(run) - 1))
    return counts


def _searchable_fields(entry: KnowledgeEntry) -> tuple[str, str]:
    """Rank the authored content independently of attribution metadata."""
    if entry.source_report is not None:
        return entry.source_report.topic_title or "", entry.source_report.text
    return entry.title, entry.statement


def _literal_match(entry: KnowledgeEntry, query: str) -> bool:
    """Support both the displayed body and pre-existing attributed copies."""
    return bool(query) and query in {
        entry.title.casefold(), entry.statement.casefold(),
        _searchable_fields(entry)[1].casefold(),
        readable_knowledge_statement(entry.statement, entry.source_report).casefold(),
    }


async def search_current_knowledge(
    backend: LocalMemoryBackend,
    *,
    project_name: str | None = None,
    query: str,
    limit: int | None = None,
    project_root: str | Path | None = None,
    source_context: bool = False,
    expand_long_query: bool = False,
    task_context: str | None = None,
    discovery: dict | None = None,
    source_kinds: dict[str, tuple[str, ...]] | None = None,
) -> list[KnowledgeEntry]:
    """Return only current, separated knowledge with deterministic text ranking."""

    entries = await _current_entries(
        backend,
        project_name=project_name,
        project_root=project_root,
        source_kinds=source_kinds,
    )
    return rank_current_knowledge(
        entries, query=query, project_name=project_name, limit=limit,
        source_context=source_context, expand_long_query=expand_long_query,
        data_dir=getattr(backend, "data_dir", None), task_context=task_context,
        discovery=discovery, source_kinds=source_kinds,
    )


def _topic_context(entry: KnowledgeEntry) -> str:
    """Only structured, authored paths can supply context for a short fact."""
    if entry.source_report is not None or len(entry.module_path) < 2:
        return ""
    return " ".join(dict.fromkeys(
        part for part in entry.module_path if part not in (entry.title, entry.effective_project)
    ))


_QUESTION_FLOOR = 0.55
_SUPPORT_FLOOR = 0.45


def _question_neighbors(
    query: str, lexical: list[KnowledgeEntry], neighbors: list[KnowledgeEntry],
    similarities: dict[str, float],
) -> list[KnowledgeEntry]:
    """Use weak neighbors only when the question independently supports them."""
    if not neighbors or not similarities:
        return neighbors
    strong = [row for row in neighbors if similarities[row.id] >= _QUESTION_FLOOR]
    terms = _passage_terms(query)
    if not terms:
        return strong

    # Two different facts pointing at the same owner can support an extra
    # aspect of a question. A single hit in both routes is still one fact.
    leads = {row.id: row for row in lexical[:3] + strong[:3]}
    owners = Counter(row.effective_project for row in leads.values())
    lexical_ids = {row.id for row in lexical}
    peak = similarities[neighbors[0].id]
    added_terms: set[str] = set()
    selected = []
    for rank, row in enumerate(neighbors, 1):
        score = similarities[row.id]
        title, body = _searchable_fields(row)
        in_title = _passage_matches(title, terms)
        cues = in_title | _passage_matches(body, terms)
        supported_owner = owners[row.effective_project] >= 2
        if score >= _QUESTION_FLOOR:
            # Keep the first two semantic matches for paraphrases. Drop the
            # unsupported fringe only when the query has a clear anchor.
            if (rank > 2 and peak >= 0.65 and score < 0.60 and not cues
                    and row.id not in lexical_ids and not supported_owner):
                continue
            selected.append(row)
            continue
        if row.id in lexical_ids or not (cues - added_terms):
            continue
        # A close heading match can stand alone. An isolated mention in a
        # body needs a second clue from other facts in the same project.
        near_lead = score >= max(0.50, peak - 0.05) and rank <= 3
        if (near_lead and in_title) or (supported_owner and (in_title or near_lead)):
            selected.append(row)
            added_terms.update(cues)
    return selected


def _fuse_question_matches(
    lexical: list[KnowledgeEntry], semantic: list[KnowledgeEntry], similarities: dict[str, float],
) -> list[KnowledgeEntry]:
    """Keep both routes, giving a clear lead more weight than two tail hits."""
    if not lexical or not semantic:
        return lexical or semantic
    # Smaller rank offset than general search: a top result from either
    # route can beat a candidate ranked fifth or lower by both.
    scores = {entry.id: 1 / (3 + rank) for rank, entry in enumerate(lexical, 1)}
    for rank, entry in enumerate(semantic, 1):
        # Interpolate between the Chinese independent-match floor and the stricter
        # general threshold. A marginal neighbor still contributes a vote.
        confidence = min(1.0, max(0.0, (similarities.get(entry.id, 0.60) - _QUESTION_FLOOR) / 0.10))
        scores[entry.id] = scores.get(entry.id, 0.0) + (0.5 + confidence) / (3 + rank)
    # If both routes independently identify the same project, give related
    # evidence a small advantage. Never narrow the search to that project.
    owner = lexical[0].effective_project
    candidates = {entry.id: entry for entry in lexical + semantic}
    if owner and owner == semantic[0].effective_project:
        for key, entry in candidates.items():
            if entry.effective_project == owner:
                scores[key] *= 1.25
    return sorted(candidates.values(), key=lambda entry: -scores[entry.id])


def rank_current_knowledge(
    entries: list[KnowledgeEntry], *, query: str, project_name: str | None,
    data_dir: Path | None, limit: int | None = None, source_context: bool = False,
    expand_long_query: bool = False, task_context: str | None = None,
    discovery: dict | None = None, source_kinds: dict[str, tuple[str, ...]] | None = None,
    user_search: bool = False,
) -> list[KnowledgeEntry]:
    """Rank an already scoped snapshot. Only Search opts into question recovery."""
    natural = expand_long_query and is_natural_question(query)
    # Keep source comparison, explicit task recall and literal lookups unchanged.
    chinese_question = (
        user_search and expand_long_query and not source_context and task_context is None
        and _unwrap_query_term(query) == query and bool(_CJK_RUN.search(query))
        and (natural or (query.endswith(("?", "？")) and bool(_CJK_DIRECT_QUESTION.search(query))
                         and bool(_cjk_query_pairs(query))))
    )
    count_terms = None
    exact: list[KnowledgeEntry] = []
    if not query.strip():
        ranked = sorted(entries, key=lambda entry: (entry.title, entry.effective_project, entry.id))
    else:
        counts_by_text: dict[str, Counter[str]] = {}

        def cached_term_counts(text: str) -> Counter[str]:
            # Only pure text features are shared, for this call's lifetime.
            # Rankings read these counters without mutating them; query-specific
            # document frequency, weights and admission still run independently.
            if text not in counts_by_text:
                counts_by_text[text] = _term_counts(text)
            return counts_by_text[text]

        count_terms = cached_term_counts
        ranked = _rank_current_entries(entries, query, count_terms=count_terms,
                                       source_context=source_context or natural or chinese_question,
                                       chinese_question=chinese_question)
        if not ranked:
            ranked = _rank_conjoined_topics(entries, query, count_terms=count_terms)
        if expand_long_query and not source_context:
            focused = _rank_focused_compound_candidates(entries, query, count_terms=count_terms)
            if focused:
                # Give the named-subject channel a chance without hiding
                # matching facts from other projects in the original channel.
                merged: list[KnowledgeEntry] = []
                seen: set[int] = set()
                for candidates in zip_longest(focused, ranked):
                    for entry in candidates:
                        if entry is not None and id(entry) not in seen:
                            seen.add(id(entry))
                            merged.append(entry)
                ranked = merged
        # A caller may explicitly search the complete rendered title or body
        # for readback, including a report's attribution. Preserve that literal
        # lookup without using shared report boilerplate as a relevance signal.
        exact_query = query.strip().casefold()
        exact = [entry for entry in entries if _literal_match(entry, exact_query)]
        if exact:
            exact_objects = {id(entry) for entry in exact}
            ranked = exact + [entry for entry in ranked if id(entry) not in exact_objects]
    if task_context is not None or natural or chinese_question:
        from harness_mem.embedding.current_semantic import semantic_discovery

        if data_dir is None:
            raise ValueError("Semantic discovery requires a data directory.")
        namespace = str(Path(data_dir).resolve())
        # The heading is often closer to a question than a terse answer.
        # Keep the original document view, including all qualifications.
        headings = {}
        if chinese_question:
            for entry in entries:
                title = _searchable_fields(entry)[0]
                if title.strip():
                    headings[entry.id] = f"{_topic_context(entry)} {title}".strip()
        similarities: dict[str, float] = {}
        semantic = semantic_discovery(
            [(entry.id, "\n".join(_searchable_fields(entry))) for entry in entries],
            query=query, task_context=task_context or "", namespace=namespace,
            **({"headings": headings} if headings else {}),
            **({"candidate_scores": similarities} if chinese_question else {}),
            **({"minimum_score": _SUPPORT_FLOOR if chinese_question else 0.65} if task_context is None else {}),
        )
        if discovery is not None:
            discovery.update(
                status=semantic.status, reason=semantic.reason,
                binding=sha256(("current-context-semantic-v2\n" + namespace + "\n" + semantic.binding).encode()).hexdigest(),
            )
        if semantic.status == "available":
            by_id = {entry.id: entry for entry in entries}
            semantic_entries = [by_id[identity] for identity in semantic.ordered_ids if identity in by_id]
            if chinese_question:
                semantic_entries = _question_neighbors(query, ranked, semantic_entries, similarities)
                combined = _fuse_question_matches(ranked, semantic_entries, similarities)
            elif task_context is None:
                # A match in both channels should outrank a stray literal span
                # from another project. Keep both independent discovery routes.
                scores: dict[str, float] = {}
                for lane in (ranked, semantic_entries):
                    for rank, entry in enumerate(lane, 1):
                        scores[entry.id] = scores.get(entry.id, 0.0) + 1 / (12 + rank)
                combined = [by_id[identity] for identity in sorted(scores, key=scores.__getitem__, reverse=True)]
            else:
                semantic_ids = {entry.id for entry in semantic_entries}
                combined = semantic_entries + [entry for entry in ranked if entry.id not in semantic_ids]
            # Preserve literal readback priority even when semantic discovery participates.
            exact_query = query.strip().casefold()
            exact = [entry for entry in combined if _literal_match(entry, exact_query)]
            exact_ids = {entry.id for entry in exact}
            ranked = exact + [entry for entry in combined if entry.id not in exact_ids]
    parts = question_parts(query) if expand_long_query and not source_context else []
    if parts:
        prioritized = _prioritize_question_parts(
            entries, ranked, parts, count_terms=count_terms or _term_counts, discovery=discovery,
        )
        exact_objects = {id(entry) for entry in exact}
        ranked = exact + [entry for entry in prioritized if id(entry) not in exact_objects]
    if chinese_question and not exact and ranked:
        _include_related_evidence(entries, ranked, query, count_terms or _term_counts)
    results = _deduplicate_current(ranked, across_projects=project_name is None, source_kinds=source_kinds)
    if chinese_question and not parts and not exact and len(results) > 1:
        _rerank_by_passage(results, query)
    return results if limit is None else results[: max(0, int(limit))]


def _include_related_evidence(
    entries: list[KnowledgeEntry], ranked: list[KnowledgeEntry], query: str,
    count_terms: Callable[[str], Counter[str]],
) -> None:
    """Complete a multi-clause request from one anchor in the current snapshot."""
    if not re.search(r"[，,。；;？?！!]\s*\w", query):
        return
    anchor = ranked[0]
    owner = anchor.effective_project
    if not owner or anchor.source_report is not None:
        return
    terms = _passage_terms(query)
    title, body = _searchable_fields(anchor)
    covered = _passage_matches(title + " " + body, terms)
    missing = terms - covered
    if not covered or not missing:
        return

    # Count only features from the anchor and the outstanding request.
    # Reuse the lexical pass. Never draw links from report boilerplate.
    def features(row: KnowledgeEntry) -> set[str]:
        return count_terms(row.title).keys() | count_terms(row.statement).keys()

    links = {t for t in features(anchor) - terms
             if len(t) >= 2 and not t.isdecimal() and t not in _ENGLISH_QUESTION_WORDS}
    if not links:
        return
    pool = [r for r in entries if r.effective_project == owner and r.source_report is None]
    # Pending duplicate copies must not turn a rare association into a common one.
    pool = _deduplicate_current([anchor, *pool], across_projects=True)
    if len(pool) < 2:
        return
    cues = links | missing
    matches = [(r, features(r) & cues) for r in pool]
    df = Counter(t for _, hits in matches for t in hits)
    rare = {t for t in links if df[t] <= max(2, len(pool) ** 0.5)}
    positions = {r.id: i for i, r in enumerate(ranked)}
    best = None
    for row, hits in matches:
        if row.id == anchor.id:
            continue
        shared = rare & hits
        if not shared:
            continue
        # Distinct identifiers can link a follow-up that omits both names.
        names = sum(bool(_WORD.fullmatch(t)) and len(t) >= 3 for t in shared)
        extra = hits & missing
        if names < 2 and (not extra or (not names and len(shared) < 2)):
            continue
        if row.id not in positions and not (names >= 2 or (names and len(extra) >= 2)):
            continue
        relevance = sum(1 / df[t] for t in sorted(extra)) + min(names, 2)
        key = (relevance, len(shared), -positions.get(row.id, len(ranked)), row.id)
        if best is None or key > best[0]:
            best = (key, row)
    if best is None:
        return
    row = best[1]
    position = positions.get(row.id)
    if position is not None:
        if position <= 3:
            return
        ranked.pop(position)
    ranked.insert(3, row)


def _passage_terms(query: str) -> set[str]:
    topic = _QUESTION_FRAMING.sub(" ", _CJK_DIRECT_QUESTION.sub(" ", query))
    return _cjk_query_pairs(topic) | (set(_WORD.findall(query.casefold())) - _ENGLISH_QUESTION_WORDS)


def _passage_matches(text: str, terms: set[str]) -> set[str]:
    return terms.intersection(_WORD.findall(text.casefold())) | {
        t for t in terms if _CJK_RUN.fullmatch(t) and t in text
    }


def _rerank_by_passage(results: list[KnowledgeEntry], query: str) -> None:
    """Prefer a joint explanation over scattered mentions, without changing recall."""
    terms = _passage_terms(query)
    if len(terms) < 2:
        return

    def evidence(entry: KnowledgeEntry) -> tuple[set[str], list[set[str]]]:
        passages = [_passage_matches(text, terms) for field in _searchable_fields(entry)
                    for text in re.split(r"[。！？；\n]|(?<=[.!?])\s+", field) if text]
        return set().union(*passages), passages

    # One backward pass. Each displaced neighbor moves down at most one
    # position. Keep ties, semantic-only matches and different topics stable.
    lower = evidence(results[-1])
    for i in range(len(results) - 2, -1, -1):
        upper = evidence(results[i])
        hits, passages = upper
        strongest = max(map(len, passages), default=0)
        if len(hits) >= 2 and any(hits <= group and len(group) > strongest for group in lower[1]):
            results[i], results[i + 1] = results[i + 1], results[i]
        else:
            lower = upper


def passage_preview(query: str, body: str, length: int) -> str:
    """Show the densest overlapping window, marking each clipped end."""
    terms = _passage_terms(query)
    step = max(1, length // 2)
    last = len(body) - length
    starts = (min(i, last) for i in range(0, last + step, step))
    start = max(starts, key=lambda i: len(_passage_matches(body[i:i + length], terms)))
    end = start + length
    return ("…" if start else "") + body[start:end].strip() + ("…" if end < len(body) else "")


def _prioritize_question_parts(
    entries: list[KnowledgeEntry], overall: list[KnowledgeEntry], parts: list[str],
    *, count_terms: Callable[[str], Counter[str]], discovery: dict | None,
) -> list[KnowledgeEntry]:
    """Give each explicit part first-page space, using the full question as context."""
    # Fuse whole-question and part rankings before pagination. A literal
    # match for one follow-up should not reserve a slot ahead of every
    # other result for the intact question.
    by_id = {(entry.project_name, entry.id): entry for entry in overall}
    # The intact wording carries the subject that later clauses can omit.
    # Its leading ranks therefore receive more weight than a part alone.
    scores = {key: 1 / (3 + rank) for rank, key in enumerate(by_id, 1)}
    lanes: list[list[KnowledgeEntry]] = []
    for part in parts:
        matches = _rank_current_entries(entries, part, count_terms=count_terms)
        if not matches:
            # A follow-up without its subject can share a few meaningful
            # terms with a leading result while missing the standalone cutoff.
            matches = _rank_current_entries(overall[:6], part, count_terms=count_terms, source_context=True)
        for rank, entry in enumerate(matches, 1):
            key = (entry.project_name, entry.id)
            scores[key] = scores.get(key, 0.0) + 1 / (12 + rank)
        lanes.append(matches)
    part_matches = []
    for lane in lanes:
        leading = sorted(lane, key=lambda entry: -scores[(entry.project_name, entry.id)])[:3]
        matches_by_id = {(entry.project_name, entry.id): entry for entry in leading}
        by_id.update(matches_by_id)
        part_matches.append(set(matches_by_id))
    if discovery is not None:
        discovery["question_parts"] = parts
        discovery["part_matches"] = part_matches
    return [by_id[key] for key in sorted(by_id, key=scores.__getitem__, reverse=True)]


def _rank_focused_compound_candidates(
    entries: list[KnowledgeEntry], query: str,
    *, count_terms: Callable[[str], Counter[str]],
) -> list[KnowledgeEntry]:
    """Find named-subject candidates matching parts of one compound topic.

    This is a weaker discovery channel, not a project filter or relevance
    judgment. Require the subject as an exact token in the topic title, or as
    the exact project label, and leave all original candidates available.
    """
    focused = _focused_compound(query)
    if focused is None:
        return []
    subject, topic = focused
    project_entries = [entry for entry in entries if entry.effective_project.casefold() == subject]
    streams: list[list[KnowledgeEntry]] = []
    for index in range(len(topic) - 1):
        pair = topic[index:index + 2]
        if pair in _GENERIC_ACTION_PAIRS:
            continue
        text_ranked = _rank_current_entries(entries, f"{subject} {pair}", count_terms=count_terms)
        text_ranked = [entry for entry in text_ranked if subject in _WORD.findall(
            _searchable_fields(entry)[0].casefold()
        ) and pair in " ".join(_searchable_fields(entry))]
        if text_ranked:
            streams.append(text_ranked)
        if project_entries:
            scoped = _rank_current_entries(project_entries, pair, count_terms=count_terms)
            if scoped:
                streams.append(scoped)
    ranked: list[KnowledgeEntry] = []
    seen: set[int] = set()
    for row in zip_longest(*streams):
        for entry in row:
            if entry is not None and id(entry) not in seen:
                seen.add(id(entry))
                ranked.append(entry)
    return ranked


def _rank_conjoined_topics(
    entries: list[KnowledgeEntry], query: str,
    *, count_terms: Callable[[str], Counter[str]] | None = None,
) -> list[KnowledgeEntry]:
    """Recover two explicit Chinese topics only when both independently match.

    Keep all nonempty original rankings and literal/technical queries unchanged.
    This is a bounded lexical fallback, not semantic query decomposition: there
    is one conjunction, two complete CJK phrases, and no recursive splitting.
    The already selected entries preserve the caller's project/source scope.
    """
    if any(wrapper in query for pair in _QUERY_WRAPPERS.items() for wrapper in pair):
        return []
    if len(re.findall(r"以及|和|与", query)) != 1:
        return []
    parts = [part.strip() for part in re.split(r"以及|和|与", query, maxsplit=1)]
    if len(parts) != 2 or any(len(part) < 2 or not _CJK_RUN.fullmatch(part) for part in parts):
        return []
    groups = [_rank_current_entries(entries, part, count_terms=count_terms) for part in parts]
    if not all(groups):
        return []
    # Interleave topics so a page need not consume one whole topic before
    # reaching the other. Normal deduplication and whole-fact budgets still run.
    return [entry for row in zip_longest(*groups) for entry in row if entry is not None]


def _rank_current_entries(
    entries: list[KnowledgeEntry], query: str,
    *, count_terms: Callable[[str], Counter[str]] | None = None,
    source_context: bool = False, chinese_question: bool = False,
) -> list[KnowledgeEntry]:
    count_terms = _term_counts if count_terms is None else count_terms
    topic = _QUESTION_FRAMING.sub(" ", _CJK_DIRECT_QUESTION.sub(" ", query)) if chinese_question else query
    query_pairs = _cjk_query_pairs(topic)
    query_words = _WORD.findall(query.casefold())
    words = set(query_words)
    terms = words.copy()
    # Keyword lists such as "SQL WHERE" are already topic words. Remove
    # scaffolding only from a natural-language question, not every identifier.
    if query_words and (query_words[0] in _ENGLISH_QUESTION_WORDS
                        or _ENGLISH_QUESTION_CLAUSE.search(query)):
        terms.difference_update(_ENGLISH_QUESTION_WORDS)
    elif query_words and query_words[0] != "sql":
        # Prose and commands also contain grammar-only matches. Bare SQL lists
        # keep operator words; explicit quotes/capitalization are restored below.
        terms.difference_update(_ENGLISH_GRAMMAR_WORDS)
    # A standalone identifier is a literal lookup, even when SQL or another
    # technical language uses the same spelling as English question scaffolding.
    if len(words) == 1:
        terms.update(words)
    explicit_identifiers: set[str] = set()
    for match in re.finditer(_WORD.pattern, query, flags=re.IGNORECASE):
        word = match.group()
        if len(word) > 1 and any(character.isupper() for character in word[1:]):
            terms.add(word.casefold())
            explicit_identifiers.add(word.casefold())
    quoted_identifiers: set[str] = set()
    for opening, closing in _QUERY_WRAPPERS.items():
        # Apostrophes inside contractions/possessives are not quotation marks.
        left, right = (r"(?<!\w)", r"(?!\w)") if opening == "'" else ("", "")
        for match in re.finditer(left + re.escape(opening) + "(.*?)" + re.escape(closing) + right, query):
            quoted_identifiers.update(_WORD.findall(match.group(1).casefold()))
    terms.update(quoted_identifiers)
    explicit_identifiers.update(quoted_identifiers)
    if chinese_question:
        explicit_identifiers.update(_question_subjects(query) & terms)
    terms.update(query_pairs)
    single = _unwrap_query_term(query.strip()).strip()
    if len(single) == 1 and _CJK_RUN.fullmatch(single):
        terms.add(single)
    cjk_runs = [run for run in _CJK_RUN.findall(_QUESTION_WORDS.sub(" ", query)) if len(run) >= 2]
    # Bind an actually attested multiword name before ranking. Otherwise a
    # question about Claude Code can match an unrelated use of either word.
    # Do not combine independent CamelCase identifiers or invent phrases that
    # no current fact contains (for example a product plus a requested topic).
    searchable_fields = [_searchable_fields(entry) for entry in entries]
    named_phrases = {
        match.group().casefold()
        for match in re.finditer(r"\b[A-Z][a-z]+(?:[ \t]+[A-Z][a-z]+)+\b", query)
        if any(match.group().casefold() in f"{title} {statement}".casefold()
               for title, statement in searchable_fields)
    }
    phrase_patterns = {
        phrase: re.compile(r"(?<!\w)" + re.escape(phrase) + r"(?!\w)")
        for phrase in named_phrases
    }
    for phrase in named_phrases:
        terms.difference_update(phrase.split())
        explicit_identifiers.difference_update(phrase.split())
        terms.add(phrase)
    terms.update(quoted_identifiers)
    explicit_identifiers.update(quoted_identifiers)
    ordered_terms = sorted(terms)

    def field_terms(text: str) -> Counter[str]:
        counted = count_terms(text)
        if not phrase_patterns:
            return counted
        return counted + Counter({
            phrase: len(pattern.findall(text.casefold()))
            for phrase, pattern in phrase_patterns.items()
        })

    fields = [(field_terms(title), field_terms(statement))
              for title, statement in searchable_fields]
    contents = [title + statement for title, statement in fields]
    # Document frequency uses content, never category labels. Repeated wording
    # cannot make a broad product term more discriminating. Identical facts
    # count once so pending duplicates cannot shift the relevance cutoff.
    documents = {
        (entry.title.casefold(), " ".join(entry.statement.casefold().split())): content
        for entry, content in zip(entries, contents)
    }
    # Estimate single-character support over distinct facts in the selected
    # scope. A single fact gives no information about character rarity.
    rare_chars: set[str] = set()
    if chinese_question and len(documents) > 1:
        chars = set("".join(query_pairs))
        counts = Counter(char for doc in documents.values() for char in chars.intersection(doc))
        rare_chars = {char for char, count in counts.items() if count <= max(1, len(documents) // 4)}

    # Unrelated projects must not turn a shared background word into a rare
    # topic. Measure discrimination within this query's matching documents.
    documents = {
        identity: content for identity, content in documents.items()
        if terms.intersection(content)
    }
    weights = {}
    distinctive_terms: set[str] = set()
    for term in ordered_terms:
        frequency = sum(term in content for content in documents.values())
        weights[term] = log1p((len(documents) - frequency + 0.5) / (frequency + 0.5))
        # Chinese queries keep their existing phrase/partial-match admission.
        if frequency == 1 and not query_pairs:
            distinctive_terms.add(term)

    question_clauses = [
        clause
        for clause in re.split(r"[，,。？！；;!?]", topic)
    ] if chinese_question else []
    scored = []
    secondary = []
    for entry, (raw_title, raw_statement), (title, _statement), content in zip(
        entries, searchable_fields, fields, contents,
    ):
        matches = terms.intersection(content)
        pairs = matches.intersection(query_pairs)
        # A category alone cannot surface a project. Require a separate
        # authored term and discount path evidence relative to the title.
        context_terms: set[str] = set()
        if chinese_question and matches:
            context = _topic_context(entry)
            if context:
                scope = count_terms(f"{entry.effective_project} {context}")
                context_terms = {
                    term for term in (terms & scope.keys()) - matches
                    if any(term not in hit and hit not in term for hit in matches)
                }
                matches.update(context_terms)
                pairs.update(context_terms & query_pairs)
        supported_title = False
        # A question or transcript may span multiple topics. Two matching
        # pairs can surface a candidate even when most of the prose differs.
        if not (
            (len(pairs) >= 2 and (source_context or len(pairs) * 2 >= len(query_pairs)))
            or (chinese_question and pairs and matches - pairs)
            or any(
                (len(run) > 2 or len(query_pairs) <= 2
                 or run == entry.title.strip())
                and (run in raw_title or run in raw_statement)
                for run in cjk_runs
            )
        ):
            # For reordered words, require a separate uncommon character
            # in addition to the pair, with at least one cue in the title.
            if len(pairs) == 1 and rare_chars and matches == pairs:
                pair = next(iter(pairs))
                support = rare_chars.intersection(content).difference(pair)
                # If only a single character points at the title, it must
                # belong to the same phrase, not a different question clause.
                title_support = support.intersection(title)
                supported_title = bool(title_support) and any(
                    pair in clause and len(title_support.intersection(clause)) >= (1 if pair in title else 2)
                    for clause in question_clauses
                )
                if not supported_title and support and (pair in title or len(title_support) >= 2 or any(
                    char + pair in topic or pair + char in topic for char in title_support
                )):
                    secondary.append((entry, weights[pair], pair in title, len(support)))
            if not supported_title:
                matches.difference_update(query_pairs | context_terms)
        matched = [term for term in ordered_terms if term in matches]
        coverage = sum(weights[term] for term in matched)
        if not coverage:
            continue
        # Title evidence leads; frequency and category only break content ties.
        relevance = sum(
            weights[term] * (3 if term in title else 1.5 if term in context_terms else 1)
            for term in matched
        )
        if supported_title:
            relevance += coverage * 0.5
        repetitions = sum(min(content[term], 3) for term in matched)
        module = count_terms(" ".join(entry.module_path))
        category = sum(weights[term] for term in matched if term in module)
        scored.append((entry, coverage, relevance, repetitions, category, len(matched),
                       bool(supported_title or matches.intersection(explicit_identifiers | distinctive_terms)),
                       frozenset(matches)))

    # Keep direct multi-term topic evidence independently of a stronger match.
    # A full-term reference must not displace a short answer such as "Lease
    # timeout: Fourteen days". The relative check only filters weaker isolated
    # words such as the product name in a more specific Quickstart question.
    cutoff = max((item[1] for item in scored), default=0) / 2
    # Explicit identifiers and terms unique to one fact remain independent topics.
    # A many-word match elsewhere must not suppress its only current fact.
    admitted = [item for item in scored if item[1] >= cutoff or item[5] >= 2 or item[6]]
    # A lone shared product/background term does not answer a more specific
    # question when another fact also matches its requested topic. Preserve
    # independent explicit/unique identifiers and direct complete-title lookup.
    compound_terms = {term for item in scored if item[5] > 1 for term in item[7]}
    admitted = [item for item in admitted if not (
        item[5] == 1 and not item[6]
        and item[0].title.strip().casefold() != single.casefold()
        and bool(item[7].intersection(compound_terms))
    )]
    admitted.sort(key=lambda item: (
        -item[2], -item[1], -item[3], -item[4],
        item[0].title, item[0].effective_project, item[0].id,
    ))
    # Weak evidence must not displace a direct hit or raise its cutoff.
    secondary.sort(key=lambda item: (
        -item[1], -item[2], -item[3], item[0].title, item[0].effective_project, item[0].id,
    ))
    return [item[0] for item in admitted] + [row[0] for row in secondary]


async def list_current_knowledge(
    backend: LocalMemoryBackend,
    *,
    project_name: str | None = None,
    limit: int | None = None,
    project_root: str | Path | None = None,
    source_kinds: dict[str, tuple[str, ...]] | None = None,
) -> list[KnowledgeEntry]:
    """Return current knowledge, optionally filtered to an explicit project."""

    entries = await _current_entries(
        backend,
        project_name=project_name,
        project_root=project_root,
        source_kinds=source_kinds,
    )
    return browse_current_knowledge(entries, project_name=project_name, source_kinds=source_kinds, limit=limit)


def browse_current_knowledge(
    entries: list[KnowledgeEntry], *, project_name: str | None, limit: int | None = None,
    source_kinds: dict[str, tuple[str, ...]] | None = None,
) -> list[KnowledgeEntry]:
    ordered = sorted(
        entries,
        key=lambda entry: (entry.module_path, entry.title, entry.effective_project, entry.id),
    )
    results = _deduplicate_current(ordered, across_projects=project_name is None, source_kinds=source_kinds)
    return results if limit is None else results[: max(0, int(limit))]


async def _current_entries(
    backend: LocalMemoryBackend,
    *,
    project_name: str | None,
    project_root: str | Path | None,
    source_kinds: dict[str, tuple[str, ...]] | None = None,
) -> list[KnowledgeEntry]:
    """Use the current-knowledge owner without workspace or profile resolution."""

    store = backend.structured_store.knowledge_store
    entries = await store.list_entries(project_name, project_root=project_root, by_owner=True)
    if entries and getattr(backend, "data_dir", None):
        from contextlib import closing
        from harness_mem.knowledge_freshness import attach_files, stale_entries
        from harness_mem.storage.canonical_store import CanonicalStoreRuntime, canonical_store_path
        if canonical_store_path(backend.data_dir).is_file():
            with closing(CanonicalStoreRuntime(backend.data_dir, read_only=True)) as reader:
                attach_files(reader, entries)
            outdated = stale_entries(backend.data_dir, entries)
            if outdated:
                entries = [entry for entry in entries if entry.id not in outdated]
    if source_kinds is not None:
        source_kinds.update(await store.source_kinds_by_entry(entries))
    return entries


def _deduplicate_current(
    entries: list[KnowledgeEntry], *, across_projects: bool = False,
    source_kinds: dict[str, tuple[str, ...]] | None = None,
) -> list[KnowledgeEntry]:
    """Keep one deterministic representative of identical facts within a project.

    Assimilation should prevent duplicates, but a normal user-facing read must
    not repeat the same title/statement while a Review or Dream reconciliation
    is pending.  This does not merge near-matches or mutate truth; it only
    collapses byte-equivalent knowledge wording in the default projection.
    Project identity must remain visible: equal wording does not establish that
    a project-specific entry and a global or other-project entry have the same
    provenance or applicability.
    """

    deduplicated: list[KnowledgeEntry] = []
    seen: set[tuple[object, ...]] = set()
    for entry in entries:
        key: tuple[object, ...] = (
            (entry.effective_project,) if across_projects
            else tuple(part.casefold().strip() for part in entry.module_path),
            entry.title.casefold().strip(),
            " ".join(entry.statement.casefold().split()),
        )
        if entry.source_report is not None:
            report = entry.source_report
            key = (*key, report.source_id, report.source_revision, report.speaker,
                   tuple(report.exchange_indexes), report.period, report.session_id)
        elif source_kinds is not None:
            key = (*key, source_kinds.get(entry.id, ()))
        if key in seen:
            continue
        seen.add(key)
        deduplicated.append(entry)
    return deduplicated


__all__ = ["list_current_knowledge", "search_current_knowledge"]
