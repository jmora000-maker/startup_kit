"""Deterministic text measurement, font-stepping, and clause truncation engine for Client Kickoff Deck (HTL-48 / DECK-21).

Reuses the proven character-width and line-height heuristics established in
src/generators/onboarding_deck/layout.py (DECK-21).
"""

from dataclasses import dataclass
import logging
import math
import os
import re
import textwrap
from typing import Callable, List, Optional, Sequence, Tuple

from src.core.interfaces import ILLMClient
from src.config import config
from src.llm.prompts import (
    CONDENSE_PROBLEM_STATEMENT_PROMPT,
    CONDENSE_SOLUTION_OVERVIEW_PROMPT,
    CONDENSE_WHY_ARE_WE_DOING_THIS_PROMPT,
)
from src.generators.deck_numeric_facts import (
    DeckNumericFacts,
    classify_day_claim_category,
    extract_day_mentions,
)
from src.generators.onboarding_deck.layout import (
    AVG_CHAR_WIDTH_FACTOR,
    LINE_HEIGHT_FACTOR,
)

logger = logging.getLogger(__name__)

BOLD_CHAR_WIDTH_FACTOR = 0.58

# DCK-03: Generic filler / boilerplate phrases flagged ONLY when introduced by LLM condensation
# (i.e., present in candidate output and absent from pre-condensation source text).
_GENERIC_CONDENSATION_PHRASES: Tuple[str, ...] = (
    "lorem ipsum",
    "[insert",
    "<placeholder>",
    "synergistic",
    "best-in-class",
    "cutting-edge",
    "holistic approach",
    "leverage synergies",
    "end-to-end solution",
    "world-class",
    "seamless integration",
    "drive value",
    "transformative solution",
    "maximize roi",
    "digital transformation journey",
)

# Tokens that look like uppercase acronyms but are too generic to treat as dropped fact anchors.
_IGNORED_ACRONYM_ANCHORS = frozenset({"AI", "IT", "OK", "OR", "US", "UK", "EU", "TO", "IN", "ON", "AT", "BY", "OF", "AS", "IS", "AN", "BE", "NO", "SO", "UP", "ID", "VS"})

_NUMBER_TOKEN_RE = re.compile(r"(?:\$|€|£|¥)?\d+(?:,\d{3})*(?:\.\d+)?%?")
_ACRONYM_TOKEN_RE = re.compile(r"\b[A-Z][A-Z0-9&]{1,}(?:-[A-Z0-9]+)*\b")
_CONDENSATION_SYSTEM_PROMPT = "You are a senior delivery director rewriting slide content."


@dataclass(frozen=True)
class DeckCondensationFinding:
    """Single DCK-03 self-critique finding on an LLM-condensed deck narrative field."""

    check_id: str
    field_name: str
    category: str
    message: str
    retryable: bool = True


def _extract_numeric_tokens(text: str) -> set[str]:
    """Extract normalized numeric/currency/percentage tokens for condensation fidelity checking."""
    return {m.replace(",", "").lower() for m in _NUMBER_TOKEN_RE.findall(text or "")}


def _extract_anchor_acronyms(text: str) -> set[str]:
    """Extract high-signal uppercase acronyms/abbreviations (e.g. OCP, AWS, PG&E, SLA, TCO)."""
    return {
        tok
        for tok in _ACRONYM_TOKEN_RE.findall(text or "")
        if tok not in _IGNORED_ACRONYM_ANCHORS and len(tok) >= 2
    }


def critique_condensed_text(
    source_text: str,
    candidate_text: str,
    *,
    field_name: str,
    max_chars: int,
    numeric_facts: Optional[DeckNumericFacts] = None,
) -> List[DeckCondensationFinding]:
    """Run DCK-03/DCK-04 self-critique checks on an LLM-condensed narrative against its pre-condensation input.

    Attribution rule: only flags defects introduced by the condensation rewrite itself (length overflow,
    incomplete/ellipsis truncation, introduced numeric mismatch, introduced generic filler phrasing, or
    complete loss of high-signal anchor acronyms/numbers from source_text). When ``numeric_facts`` is
    provided, day-count claims in candidate prose are also verified strictly in-category (DCK-04).
    """
    findings: List[DeckCondensationFinding] = []
    source = str(source_text or "").strip()
    cand = str(candidate_text or "").strip()

    if not cand:
        findings.append(
            DeckCondensationFinding(
                check_id="DCK-03",
                field_name=field_name,
                category="incomplete_sentence",
                message=f"{field_name}: condensed output was empty.",
            )
        )
        return findings

    if cand.endswith("...") or cand.endswith("…"):
        findings.append(
            DeckCondensationFinding(
                check_id="DCK-03",
                field_name=field_name,
                category="incomplete_sentence",
                message=f"{field_name}: condensed output ended with ellipsis ('...'). Rewrite into complete sentence(s).",
            )
        )
    elif cand[-1] not in ".!?":
        findings.append(
            DeckCondensationFinding(
                check_id="DCK-03",
                field_name=field_name,
                category="incomplete_sentence",
                message=f"{field_name}: condensed output did not end with sentence-ending punctuation.",
            )
        )

    if len(cand) > max_chars:
        findings.append(
            DeckCondensationFinding(
                check_id="DCK-03",
                field_name=field_name,
                category="length_overflow",
                message=(
                    f"{field_name}: condensed output is {len(cand)} chars, exceeding max_chars={max_chars}. "
                    "Shorten cleanly without losing core meaning or cutting mid-sentence."
                ),
            )
        )

    # Introduced numeric mismatch: numbers in output that never appeared in source_text.
    source_nums = _extract_numeric_tokens(source)
    cand_nums = _extract_numeric_tokens(cand)
    introduced_nums = sorted(cand_nums - source_nums)
    if introduced_nums:
        findings.append(
            DeckCondensationFinding(
                check_id="DCK-03",
                field_name=field_name,
                category="numeric_mismatch",
                message=(
                    f"{field_name}: condensed output introduced numeric value(s) not in source input: "
                    f"{', '.join(introduced_nums)}."
                ),
            )
        )

    # Generic phrasing not present in pre-condensation input.
    source_lower = source.lower()
    cand_lower = cand.lower()
    introduced_phrases = [
        phrase
        for phrase in _GENERIC_CONDENSATION_PHRASES
        if phrase in cand_lower and phrase not in source_lower
    ]
    if introduced_phrases:
        findings.append(
            DeckCondensationFinding(
                check_id="DCK-03",
                field_name=field_name,
                category="generic_phrasing",
                message=(
                    f"{field_name}: condensed output introduced generic phrasing not in source input: "
                    f"{', '.join(introduced_phrases)}."
                ),
            )
        )

    # Dropped key facts: if source contains concrete acronyms/numbers, ensure at least one anchor survives.
    source_acronyms = _extract_anchor_acronyms(source)
    if source_acronyms:
        cand_acronyms = _extract_anchor_acronyms(cand)
        # Also allow case-insensitive substring match for acronyms embedded in mixed-case tokens.
        retained = [a for a in source_acronyms if a in cand_acronyms or a.lower() in cand_lower]
        if not retained:
            sample = ", ".join(sorted(source_acronyms)[:4])
            findings.append(
                DeckCondensationFinding(
                    check_id="DCK-03",
                    field_name=field_name,
                    category="dropped_fact",
                    message=(
                        f"{field_name}: condensed output dropped all key source identifiers/acronyms ({sample}). "
                        "Retain at least the core project/system identifiers from the input."
                    ),
                )
            )

    # DCK-04: Category-aware day-count verification against DeckNumericFacts (no flattened union).
    if numeric_facts is not None:
        for sent in re.split(r"(?<=[.!?])\s+|\n+", cand):
            day_mentions = extract_day_mentions(sent)
            if not day_mentions:
                continue
            category = classify_day_claim_category(None, sent)
            allowed_days = numeric_facts.days_for_category(category)
            if allowed_days is None:
                findings.append(
                    DeckCondensationFinding(
                        check_id="DCK-04",
                        field_name=field_name,
                        category="numeric_category_ambiguous",
                        message=(
                            f"{field_name}: day-count claim(s) {day_mentions} in sentence could not be "
                            f"attributed to a verified baseline category: '{sent.strip()}'."
                        ),
                    )
                )
            else:
                invalid_days = [d for d in day_mentions if d not in allowed_days]
                if invalid_days:
                    expected_str = str(sorted(allowed_days)) if allowed_days else "[]"
                    findings.append(
                        DeckCondensationFinding(
                            check_id="DCK-04",
                            field_name=field_name,
                            category="numeric_category_mismatch",
                            message=(
                                f"{field_name}: day-count value(s) {invalid_days} do not match allowed "
                                f"'{category}' values {expected_str} in sentence: '{sent.strip()}'."
                            ),
                        )
                    )

    return findings


def _append_condensation_feedback(
    base_prompt: str,
    findings: Sequence[DeckCondensationFinding],
    attempt: int,
) -> str:
    """Append DCK-03 critique feedback to a condensation prompt for retry."""
    bullets = "\n".join(f"- [{f.check_id}/{f.category}] {f.message}" for f in findings)
    return (
        f"{base_prompt}\n\n"
        f"PREVIOUS ATTEMPT {attempt} FAILED SELF-CRITIQUE:\n"
        f"{bullets}\n"
        "Revise your rewrite to resolve every issue above. Return ONLY the rewritten prose."
    )


def format_deck_condensation_escalation_notes(
    findings: Sequence[DeckCondensationFinding],
    *,
    field_name: str,
    attempts: int,
) -> List[str]:
    """Format exhausted DCK-03 condensation findings for Fact Review / ArtifactState notes."""
    if not findings:
        return []
    retry_word = "retry" if attempts == 1 else "retries"
    header = (
        f"DCK-03 condensation for '{field_name}' exhausted {attempts} {retry_word}; "
        "used deterministic sentence-slicing fallback:"
    )
    details = "; ".join(f"[{f.category}] {f.message}" for f in findings)
    return [f"{header} {details}"]


def _condense_with_critique_retry(
    clean: str,
    *,
    field_name: str,
    prompt_template: str,
    max_chars: int,
    llm_client: Optional[ILLMClient],
    fallback_fn: Callable[[str, int], str],
    max_retries: Optional[int] = None,
    escalation_notes: Optional[List[str]] = None,
    findings_out: Optional[List[DeckCondensationFinding]] = None,
    numeric_facts: Optional[DeckNumericFacts] = None,
) -> str:
    """Execute an LLM condensation call with DCK-03 critique-and-retry, falling back deterministically on exhaustion."""
    retries_limit = config.max_deck_retries if max_retries is None else max(0, int(max_retries))
    client = llm_client or _get_default_llm_client()

    if client is not None and hasattr(client, "generate_text"):
        base_prompt = prompt_template.format(text=clean, max_chars=max_chars)
        last_findings: List[DeckCondensationFinding] = []
        attempts_made = 0

        for attempt in range(retries_limit + 1):
            attempts_made = attempt
            prompt = (
                base_prompt
                if attempt == 0
                else _append_condensation_feedback(base_prompt, last_findings, attempt)
            )
            try:
                rewritten = client.generate_text(
                    prompt=prompt,
                    system_prompt=_CONDENSATION_SYSTEM_PROMPT,
                )
                rewritten_clean = str(rewritten or "").strip().strip('"').strip("'").strip()
                findings = critique_condensed_text(
                    clean,
                    rewritten_clean,
                    field_name=field_name,
                    max_chars=max_chars,
                    numeric_facts=numeric_facts,
                )
                if not findings:
                    logger.info(
                        "Successfully condensed %s via LLM (length %d -> %d, attempt %d/%d).",
                        field_name,
                        len(clean),
                        len(rewritten_clean),
                        attempt + 1,
                        retries_limit + 1,
                    )
                    return rewritten_clean
                last_findings = findings
                logger.warning(
                    "LLM condensation for %s failed DCK-03 self-critique (attempt %d/%d): %s",
                    field_name,
                    attempt + 1,
                    retries_limit + 1,
                    [f.message for f in findings],
                )
            except Exception as exc:
                last_findings = [
                    DeckCondensationFinding(
                        check_id="DCK-03",
                        field_name=field_name,
                        category="llm_error",
                        message=f"LLM condensation for {field_name} raised error: {exc}",
                    )
                ]
                logger.warning(
                    "LLM condensation for %s failed (attempt %d/%d): %s",
                    field_name,
                    attempt + 1,
                    retries_limit + 1,
                    exc,
                )

        if last_findings:
            notes = format_deck_condensation_escalation_notes(
                last_findings,
                field_name=field_name,
                attempts=attempts_made,
            )
            logger.warning(
                "DCK-03 condensation retries exhausted for %s (%d attempt(s)); falling back to deterministic clause selection.",
                field_name,
                attempts_made + 1,
            )
            if escalation_notes is not None:
                escalation_notes.extend(notes)
            if findings_out is not None:
                findings_out.extend(last_findings)
    else:
        logger.info(
            "No LLM client available for %s condensation; using deterministic clause fallback.",
            field_name,
        )

    return fallback_fn(clean, max_chars)


def _get_default_llm_client() -> Optional[ILLMClient]:
    """Helper to instantiate default LangChainLLMClient if API keys are configured and not in offline test runner."""
    if "PYTEST_CURRENT_TEST" in os.environ:
        return None
    try:
        from src.llm.client import LangChainLLMClient
        if config.anthropic_api_key or config.openai_api_key:
            return LangChainLLMClient()
    except Exception as exc:
        logger.debug("Could not initialize default LangChainLLMClient: %s", exc)
    return None


def wrap_lines(
    text: str,
    width_in: float,
    size_pt: float,
    char_width_factor: float = AVG_CHAR_WIDTH_FACTOR,
) -> int:
    """Estimated rendered line count with word wrapping and character width factor (HTL-48 / HTL-49)."""
    chars_per_line = max(1, int((width_in * 72.0) / (char_width_factor * size_pt)))
    total = 0
    for raw_line in str(text).splitlines() or [""]:
        clean = raw_line.strip()
        if not clean:
            total += 1
            continue
        wrapped = textwrap.wrap(clean, width=chars_per_line, break_long_words=True)
        total += max(1, len(wrapped))
    return total


def estimate_text_height(
    text: str,
    width_in: float,
    size_pt: float,
    line_height_factor: float = LINE_HEIGHT_FACTOR,
    char_width_factor: float = AVG_CHAR_WIDTH_FACTOR,
    is_bold: bool = False,
) -> float:
    """Estimated rendered text height in points based on font size, box width, and typography weight (DECK-21 / HTL-48 / HTL-49)."""
    if not text:
        return 0.0
    factor = BOLD_CHAR_WIDTH_FACTOR if is_bold else char_width_factor
    num_lines = wrap_lines(text, width_in, size_pt, char_width_factor=factor)
    return num_lines * line_height_factor * size_pt


def truncate_at_clause(
    text: str,
    max_chars: int,
    suffix: str = "...",
) -> str:
    """Truncate text at a natural sentence or clause boundary within max_chars limit."""
    clean = str(text or "").strip()
    if len(clean) <= max_chars:
        return clean

    target_len = max(10, max_chars - len(suffix))
    slice_text = clean[:target_len]

    # Find last natural clause boundary (. , ; :)
    match = re.search(r"([.;:,])\s+[^.;:,]*$", slice_text)
    if match and match.start(1) > int(target_len * 0.5):
        boundary_pos = match.start(1)
        return clean[:boundary_pos].rstrip() + suffix

    # Fallback to last whitespace boundary
    last_space = slice_text.rfind(" ")
    if last_space > int(target_len * 0.5):
        return clean[:last_space].rstrip() + suffix

    return slice_text.rstrip() + suffix


def _fallback_condense_sentences(clean: str, max_chars: int) -> str:
    """Deterministic sentence-slicing fallback for problem_statement / why_are_we_doing_this."""
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", clean) if s.strip()]
    if sentences:
        if len(sentences[0]) <= max_chars:
            if len(sentences) > 1 and len(f"{sentences[0]} {sentences[1]}") <= max_chars:
                return f"{sentences[0]} {sentences[1]}"
            return sentences[0]

        s0 = sentences[0]
        s0_sub = re.sub(r",\s*which\s+[^,.]*", "", s0)
        s0_sub = re.sub(r",\s*and\s+its\s+failure\s+to\s+[^,.]*", "", s0_sub)
        if len(s0_sub) <= max_chars:
            return s0_sub.rstrip(" ,") + "."

        return s0[:max_chars].rsplit(" ", 1)[0].rstrip(" ,;.") + "."

    return clean[:max_chars].rsplit(" ", 1)[0].rstrip(" ,;.") + "."


def _fallback_condense_solution_overview(clean: str, max_chars: int) -> str:
    """Deterministic sentence-packing fallback for solution_overview."""
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", clean) if s.strip()]
    if sentences:
        result_s = []
        cur_len = 0
        for s in sentences:
            add_len = len(s) + (1 if result_s else 0)
            if cur_len + add_len <= max_chars:
                result_s.append(s)
                cur_len += add_len
            else:
                break
        if result_s:
            return " ".join(result_s)

        s0 = sentences[0]
        if len(s0) > max_chars:
            return s0[:max_chars].rsplit(" ", 1)[0].rstrip(" ,;.") + "."
        return s0

    return clean


def condense_problem_statement(
    text: str,
    max_chars: int = 180,
    llm_client: Optional[ILLMClient] = None,
    *,
    max_retries: Optional[int] = None,
    escalation_notes: Optional[List[str]] = None,
    findings_out: Optional[List[DeckCondensationFinding]] = None,
    numeric_facts: Optional[DeckNumericFacts] = None,
) -> str:
    """Condense problem statement into 1-2 concise sentences within max_chars preserving full semantic meaning via LLM rewriting (HTL-109 / DCK-03)."""
    clean = str(text or "").strip()
    if not clean or len(clean) <= max_chars or clean.startswith("["):
        return clean

    return _condense_with_critique_retry(
        clean,
        field_name="problem_statement",
        prompt_template=CONDENSE_PROBLEM_STATEMENT_PROMPT,
        max_chars=max_chars,
        llm_client=llm_client,
        fallback_fn=_fallback_condense_sentences,
        max_retries=max_retries,
        escalation_notes=escalation_notes,
        findings_out=findings_out,
        numeric_facts=numeric_facts,
    )


def condense_why_are_we_doing_this(
    text: str,
    max_chars: int = 180,
    llm_client: Optional[ILLMClient] = None,
    *,
    max_retries: Optional[int] = None,
    escalation_notes: Optional[List[str]] = None,
    findings_out: Optional[List[DeckCondensationFinding]] = None,
    numeric_facts: Optional[DeckNumericFacts] = None,
) -> str:
    """Condense 'Why are we doing this' purpose into 1-2 concise sentences within max_chars preserving full strategic intent via LLM rewriting (HTL-109 / DCK-03)."""
    clean = str(text or "").strip()
    if not clean or len(clean) <= max_chars or clean.startswith("["):
        return clean

    return _condense_with_critique_retry(
        clean,
        field_name="why_are_we_doing_this",
        prompt_template=CONDENSE_WHY_ARE_WE_DOING_THIS_PROMPT,
        max_chars=max_chars,
        llm_client=llm_client,
        fallback_fn=_fallback_condense_sentences,
        max_retries=max_retries,
        escalation_notes=escalation_notes,
        findings_out=findings_out,
        numeric_facts=numeric_facts,
    )


def condense_solution_overview(
    text: str,
    max_chars: int = 300,
    llm_client: Optional[ILLMClient] = None,
    *,
    max_retries: Optional[int] = None,
    escalation_notes: Optional[List[str]] = None,
    findings_out: Optional[List[DeckCondensationFinding]] = None,
    numeric_facts: Optional[DeckNumericFacts] = None,
) -> str:
    """Condense solution overview into 2-3 cohesive sentences within max_chars preserving full semantic meaning via LLM rewriting (HTL-109 / DCK-03)."""
    clean = str(text or "").strip()
    if not clean or len(clean) <= max_chars or clean.startswith("["):
        return clean

    return _condense_with_critique_retry(
        clean,
        field_name="solution_overview",
        prompt_template=CONDENSE_SOLUTION_OVERVIEW_PROMPT,
        max_chars=max_chars,
        llm_client=llm_client,
        fallback_fn=_fallback_condense_solution_overview,
        max_retries=max_retries,
        escalation_notes=escalation_notes,
        findings_out=findings_out,
        numeric_facts=numeric_facts,
    )


def select_fitting_font_size(
    text: str,
    width_in: float,
    max_height_in: float,
    candidate_sizes: Sequence[float],
    min_font_floor: float = 8.0,
    is_bold: bool = False,
) -> Tuple[float, str]:
    """Select the largest candidate font size that fits within (width_in, max_height_in).

    If the text still does not fit at the minimum candidate font size, returns the smallest
    candidate size and text (or truncated text if caller uses truncation).
    """
    if not text:
        return candidate_sizes[0] if candidate_sizes else 11.0, ""

    max_height_pt = max_height_in * 72.0
    sorted_sizes = sorted(candidate_sizes, reverse=True)

    for sz in sorted_sizes:
        h = estimate_text_height(text, width_in, sz, is_bold=is_bold)
        if h <= max_height_pt + 1e-4:
            return sz, text

    floor_size = sorted_sizes[-1] if sorted_sizes else min_font_floor
    return floor_size, text


def estimate_deliverables_height(
    items: Sequence[str],
    width_in: float,
    font_size_pt: float,
    bullet_indent_in: float = 0.27,
) -> float:
    """Accurately estimate total rendered height in points for bulleted deliverables."""
    if not items:
        return 0.0
    inner_w = max(0.5, width_in - bullet_indent_in)
    total_lines = sum(wrap_lines(it, inner_w, font_size_pt) for it in items if it and it.strip())
    spacing_pt = max(0, len(items) - 1) * (1.0 if font_size_pt < 9.0 else 1.5)
    return total_lines * LINE_HEIGHT_FACTOR * font_size_pt + spacing_pt


def extract_deliverable_id(item: str) -> str:
    """Extract deliverable ID (e.g. 'D-01', 'DEL-01', 'M-01') from deliverable string."""
    clean = str(item or "").strip()
    match = re.match(r"^([A-Za-z0-9]+(?:-[A-Za-z0-9]+)+|[A-Za-z]\d+)\b", clean)
    if match:
        return match.group(1)
    tokens = clean.split()
    if tokens:
        first = tokens[0].rstrip(":")
        return first
    return clean


def format_deliverables_overflow(omitted_items: Sequence[str]) -> str:
    """Format Slide 3-style explicit-ID overflow summary line (HTL-50)."""
    clean_omitted = [it for it in omitted_items if it and it.strip()]
    if not clean_omitted:
        return ""
    ids = [extract_deliverable_id(it) for it in clean_omitted]
    id_list_str = ", ".join(ids)
    return f"+{len(clean_omitted)} more: {id_list_str} (see Project Delivery Workbook · Project Schedule)"


def fit_deliverables_for_block(
    deliverables: Sequence[str],
    width_in: float,
    max_height_in: float,
    font_size_pt: float,
    bullet_indent_in: float = 0.27,
) -> Tuple[List[str], int]:
    """Determine how many deliverables fit in (width_in, max_height_in) at font_size_pt (HTL-49 / HTL-50).

    Returns (displayed_items, overflow_count).
    If all deliverables fit, returns (list(deliverables), 0).
    If not all fit, returns (deliverables[:k] + [summary_line], len(deliverables) - k)
    where summary_line explicitly lists omitted deliverable IDs matching Onboarding Deck Slide 3.
    """
    clean_delivs = [d for d in deliverables if d and d.strip()]
    if not clean_delivs:
        return [], 0

    max_h_pt = max_height_in * 72.0
    # 1. Try displaying ALL deliverables
    if estimate_deliverables_height(clean_delivs, width_in, font_size_pt, bullet_indent_in) <= max_h_pt + 1e-4:
        return list(clean_delivs), 0

    # 2. Iteratively test k deliverables + summary line, from len(clean_delivs) - 1 down to 0
    total = len(clean_delivs)
    for k in range(total - 1, -1, -1):
        cand_delivs = list(clean_delivs[:k])
        omitted = clean_delivs[k:]
        ovf = len(omitted)
        summary = format_deliverables_overflow(omitted)
        cand = cand_delivs + [summary] if summary else cand_delivs
        if estimate_deliverables_height(cand, width_in, font_size_pt, bullet_indent_in) <= max_h_pt + 1e-4:
            return cand, ovf

    # 3. Fallback: If even k=0 full summary doesn't fit, truncate the ID list in the summary line so it fits within max_height_in
    omitted = clean_delivs
    ovf = len(omitted)
    ids = [extract_deliverable_id(it) for it in omitted]
    inner_w = max(0.5, width_in - bullet_indent_in)
    summary = format_deliverables_overflow(omitted)
    for m in range(len(ids) - 1, 0, -1):
        short_ids = ", ".join(ids[:m]) + "..."
        cand_summary = f"+{ovf} more: {short_ids} (see Project Delivery Workbook · Project Schedule)"
        if estimate_text_height(cand_summary, inner_w, font_size_pt) <= max_h_pt:
            summary = cand_summary
            break
    else:
        summary = f"+{ovf} more deliverables (see Project Delivery Workbook · Project Schedule)"

    return [summary], ovf
