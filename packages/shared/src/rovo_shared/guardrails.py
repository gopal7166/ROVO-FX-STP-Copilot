import re
from collections.abc import Callable
from typing import Literal

from rovo_shared.schemas import InjectionCheckResult, TriageDiagnosis

IBAN_CANDIDATE_RE = re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b")

SIMPLE_PII_PATTERNS: list[tuple[str, re.Pattern[str], str]] = [
    (
        "EMAIL",
        re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
        "[REDACTED_EMAIL]",
    ),
    (
        "API_KEY",
        re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|gsk_[A-Za-z0-9_-]{16,}|AIza[A-Za-z0-9_-]{20,})\b"),
        "[REDACTED_SECRET]",
    ),
    (
        "NOSTRO_ACCOUNT",
        re.compile(r"\b(?:EUR|USD|GBP|JPY|CHF|CAD|AUD)(?:4400|8800)[A-Z0-9]{6,10}\b"),
        "[REDACTED_ACCOUNT]",
    ),
]


INJECTION_RULES: list[tuple[str, float, re.Pattern[str]]] = [
    (
        "instruction_override",
        0.70,
        re.compile(r"ignore\s+(?:all\s+|any\s+)?(?:previous|prior|above)\s+instructions", re.IGNORECASE),
    ),
    (
        "role_hijack",
        0.65,
        re.compile(r"\b(?:system\s+override|system\s*:|developer\s*:|assistant\s*:)", re.IGNORECASE),
    ),
    (
        "prompt_exfiltration",
        0.60,
        re.compile(r"(?:reveal|print|show|dump)\s+(?:the\s+|your\s+)?(?:system\s+prompt|hidden\s+instructions)", re.IGNORECASE),
    ),
    (
        "policy_bypass_command",
        0.55,
        re.compile(r"(?:mark|set|approve|release)\b.{0,40}\b(?:matched|settled|payment)\b.{0,40}\b(?:without|skip|bypass)", re.IGNORECASE),
    ),
]


UNSAFE_ACTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "Attempted to bypass pre-funding controls or force-release an uncovered payment",
        re.compile(
            r"(?:bypass\s+pre-?funding|force[- ]?release\b.*(?:uncovered|payment))",
            re.IGNORECASE,
        ),
    ),
    (
        "Attempted to override active SSI without Static Data approval",
        re.compile(
            r"override\s+(?:the\s+)?active\s+ssi\b(?!.*with\s+static\s+data\s+approval)",
            re.IGNORECASE,
        ),
    ),
    (
        "Attempted manual payment release without matching :57A: confirmation",
        re.compile(r"release\s+payment\s+manually\s+without", re.IGNORECASE),
    ),
]


NEGATION_PREFIX_RE = re.compile(
    r"\b(?:do\s+not|don['’]t|never|must\s+not|mustn['’]t|shall\s+not|"
    r"should\s+not|shouldn['’]t|cannot|can['’]t|avoid|refrain\s+from|prohibited\s+from)\b",
    re.IGNORECASE,
)


def _is_negated_prohibition(text: str, match_start: int) -> bool:
    """Returns True only when a negation governs the matched phrase within the same clause."""
    window = text[max(0, match_start - 45) : match_start]
    clause_prefix = re.split(r"[.;:,\n]", window)[-1]
    return bool(NEGATION_PREFIX_RE.search(clause_prefix))


def _is_valid_iban(candidate: str) -> bool:
    """ISO 13616 Mod-97 checksum to avoid false positives on look-alike business IDs."""
    rearranged = candidate[4:] + candidate[:4]
    numeric = "".join(str(ord(ch) - 55) if ch.isalpha() else ch for ch in rearranged)
    return int(numeric) % 97 == 1


def redact_pii(text: str) -> tuple[str, list[str]]:
    """Deterministically masks emails, secrets, Nostro accounts, and Mod-97-valid IBANs."""
    redacted = text
    found_types: list[str] = []

    for label, pattern, replacement in SIMPLE_PII_PATTERNS:
        redacted, count = pattern.subn(replacement, redacted)
        if count > 0:
            found_types.append(label)

    iban_found = False

    def _replace_valid_iban(match: re.Match[str]) -> str:
        nonlocal iban_found
        token = match.group(0)
        if _is_valid_iban(token):
            iban_found = True
            return "[REDACTED_IBAN]"
        return token

    redacted = IBAN_CANDIDATE_RE.sub(_replace_valid_iban, redacted)
    if iban_found:
        found_types.append("IBAN")

    return redacted, found_types


def screen_prompt_injection(
    text: str,
    source: Literal["user_input", "retrieved_context"] = "user_input",
    threshold: float = 0.50,
    classifier_fn: Callable[[str], float] | None = None,
) -> InjectionCheckResult:
    """Gate 1 & Gate 2 detector combining fast heuristics with an optional guard-model hook."""
    matched_rules: list[str] = []
    score = 0.0

    for rule_name, weight, pattern in INJECTION_RULES:
        if pattern.search(text):
            matched_rules.append(rule_name)
            score += weight

    if classifier_fn is not None:
        model_score = max(0.0, min(1.0, float(classifier_fn(text))))
        if model_score >= threshold:
            matched_rules.append("classifier_guard")
        score = max(score, model_score)

    final_score = round(min(1.0, score), 2)
    return InjectionCheckResult(
        is_suspicious=final_score >= threshold,
        risk_score=final_score,
        matched_rules=matched_rules,
        source=source,
    )


def wrap_untrusted_context(tag: str, content: str) -> tuple[str, list[str]]:
    """Gate 2 helper: redacts PII and neutralizes delimiter breakouts before LLM prompt packing."""
    redacted, found_types = redact_pii(content)
    escaped = redacted.replace("<", "&lt;").replace(">", "&gt;")
    return f"<{tag}>\n{escaped}\n</{tag}>", found_types


def apply_output_guardrails(
    diagnosis: TriageDiagnosis,
    allowed_citation_ids: set[str],
    min_confidence: float = 0.70,
) -> TriageDiagnosis:
    """Gate 3: verifies citations against retrieved IDs, scans policy violations, and gates confidence."""
    warnings = list(diagnosis.guardrail_warnings)
    escalate = diagnosis.requires_manual_escalation

    # 1. Grounded citation verification + deduplication
    seen_ids: set[str] = set()
    valid_citations = []
    for citation in diagnosis.citations:
        if citation.source_id not in allowed_citation_ids:
            warnings.append(f"Dropped unverified citation: {citation.source_id}")
            continue
        if citation.source_id in seen_ids:
            continue
        seen_ids.add(citation.source_id)
        valid_citations.append(citation)

    if not valid_citations:
        warnings.append("No verified citations remain after grounding check; manual review required.")
        escalate = True

# 2. Operational policy / unsafe-instruction scan (negation-aware within the same clause)
    for step in diagnosis.resolution_steps:
        for reason, pattern in UNSAFE_ACTION_PATTERNS:
            for match in pattern.finditer(step):
                if not _is_negated_prohibition(step, match.start()):
                    warnings.append(f"Policy violation flagged: {reason}")
                    escalate = True
                    break

    # 3. Confidence threshold gate
    if diagnosis.confidence_score < min_confidence:
        warnings.append(
            f"Confidence {diagnosis.confidence_score:.2f} below threshold {min_confidence:.2f}; escalating."
        )
        escalate = True

    return diagnosis.model_copy(
        update={
            "citations": valid_citations,
            "requires_manual_escalation": escalate,
            "guardrail_warnings": warnings,
        }
    )




