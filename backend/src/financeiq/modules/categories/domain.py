"""Categorization rules and category_text_v1 (CPython 3.14.10 / Unicode 16.0.0)."""

from dataclasses import dataclass
from typing import Literal
from unicodedata import normalize
from uuid import UUID

from financeiq.shared.financial_evidence import TransactionKind

CategoryKind = Literal["income", "expense"]


@dataclass(frozen=True, slots=True)
class RuleMatch:
    category_id: UUID
    rule_id: UUID


@dataclass(frozen=True, slots=True)
class MatchingRule:
    kind: str
    pattern_key: str
    match: RuleMatch


def _display_text(value: str) -> str:
    return " ".join(normalize("NFC", value).split())


def category_text_v1(value: str) -> str:
    """Normalize a comparison value without changing the source description."""
    return normalize("NFC", _display_text(value).casefold())


def find_first_match(
    rules: tuple[MatchingRule, ...], *, kind: TransactionKind, description: str
) -> RuleMatch | None:
    """Select from one owner's eligible rules in ascending priority order."""
    if kind not in ("income", "expense"):
        return None

    description_key = category_text_v1(description)
    if not description_key:
        return None

    for rule in rules:
        if rule.kind == kind and rule.pattern_key in description_key:
            return rule.match
    return None


def _validated_display(value: str, limit: int) -> str:
    if not 1 <= len(value) <= limit:
        raise ValueError("Text length is outside the allowed range.")
    display = _display_text(value)
    if not 1 <= len(display) <= limit:
        raise ValueError("Normalized text length is outside the allowed range.")
    return display


def normalize_category_name(value: str) -> tuple[str, str]:
    """Return a validated display name and its matching, untruncated key."""
    name = _validated_display(value, 100)
    if "\0" in name:
        raise ValueError("Invalid category name.")
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("Invalid category name.") from None
    key = category_text_v1(name)
    if key == "без категории":
        raise ValueError("This category name is reserved.")
    return name, key


def normalize_rule_pattern(value: str) -> str:
    """Validate a display pattern; matching uses category_text_v1 separately."""
    pattern = _validated_display(value, 200)
    if "\0" in pattern:
        raise ValueError("Invalid rule pattern.")
    try:
        pattern.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("Invalid rule pattern.") from None
    return pattern
