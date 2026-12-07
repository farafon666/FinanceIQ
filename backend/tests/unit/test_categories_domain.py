"""Versioned category text normalization, without HTTP or database state."""

import unicodedata
from uuid import uuid4

import pytest

from financeiq.modules.categories.domain import (
    MatchingRule,
    RuleMatch,
    category_text_v1,
    find_first_match,
    normalize_category_name,
    normalize_rule_pattern,
)
from financeiq.shared.financial_evidence import TransactionKind


def test_first_matching_rule_for_the_requested_kind() -> None:
    income = RuleMatch(category_id=uuid4(), rule_id=uuid4())
    first_expense = RuleMatch(category_id=uuid4(), rule_id=uuid4())
    later_expense = RuleMatch(category_id=uuid4(), rule_id=uuid4())
    rules = (
        MatchingRule(kind="income", pattern_key="кафе", match=income),
        MatchingRule(kind="expense", pattern_key="магазин", match=later_expense),
        MatchingRule(kind="expense", pattern_key="кафе", match=first_expense),
        MatchingRule(kind="expense", pattern_key="кафе у дома", match=later_expense),
    )

    assert find_first_match(rules, kind="expense", description="Кафе у дома") == (
        first_expense
    )
    assert find_first_match(rules, kind="income", description="Кафе у дома") == income
    assert find_first_match((), kind="income", description="Кафе у дома") is None


@pytest.mark.parametrize("kind", ["transfer", "refund", "unclassified"])
def test_matching_is_limited_to_income_and_expense(kind: TransactionKind) -> None:
    match = RuleMatch(category_id=uuid4(), rule_id=uuid4())
    rules = (
        MatchingRule(kind="income", pattern_key="кафе", match=match),
        MatchingRule(kind="expense", pattern_key="кафе", match=match),
    )

    assert find_first_match(rules, kind=kind, description="Кафе") is None


@pytest.mark.parametrize(
    ("description", "pattern", "expected"),
    [
        ("  ОПЛАТА\t\u00a0КАФЕ\nУ ДОМА  ", "оплата кафе у дома", True),
        ("Cafe\u0301", "Café", True),
        ("STRASSE", "Straße", True),
        ("s" * 400, "ß" * 200, True),
        ("Супермаркет", "маркет", True),
        ("Ёлка", "елка", False),
        ("Cafe", "Café", False),
        ("Latte", "Lаtte", False),  # Cyrillic а in the pattern.
        ("Скидка 10% _ * .", "10% _ * .", True),
        ("Скидка 100 a b c", "%", False),
        ("Скидка 100 a b c", "_", False),
        ("Скидка 100 a b c", "*", False),
        ("Скидка 100 a b c", ".", False),
        ("", "кафе", False),
        ("\t \u00a0\n", "кафе", False),
    ],
)
def test_matching_uses_literal_normalized_substring(
    description: str, pattern: str, expected: bool
) -> None:
    match = RuleMatch(category_id=uuid4(), rule_id=uuid4())
    rules = (
        MatchingRule(
            kind="expense", pattern_key=category_text_v1(pattern), match=match
        ),
    )

    assert find_first_match(rules, kind="expense", description=description) == (
        match if expected else None
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("  ОПЛАТА\t\u00a0КАФЕ\nУ ДОМА  ", "оплата кафе у дома"),
        ("Cafe\u0301", "café"),
        ("Straße", "strasse"),
        ("\u01f0", "\u01f0"),  # casefold decomposes this; the final NFC restores it.
        ("10% _ * .", "10% _ * ."),
        ("", ""),
        ("\t \u00a0\n", ""),
    ],
)
def test_category_text_v1(value: str, expected: str) -> None:
    assert category_text_v1(value) == expected
    assert category_text_v1(expected) == expected


@pytest.mark.parametrize(
    ("first", "second"), [("е", "ё"), ("Cafe", "Café"), ("a", "а")]
)
def test_meaningful_text_differences_are_preserved(first: str, second: str) -> None:
    assert category_text_v1(first) != category_text_v1(second)


def test_display_values_preserve_case_and_return_matching_key() -> None:
    original = " \tCafe\u0301\u00a0Straße "
    assert normalize_category_name(original) == ("Café Straße", "café strasse")
    assert normalize_rule_pattern(original) == "Café Straße"
    assert original == " \tCafe\u0301\u00a0Straße "


@pytest.mark.parametrize("length", [1, 100])
def test_name_length_boundaries_and_expanding_keys(length: int) -> None:
    name, key = normalize_category_name("ß" * length)
    assert name == "ß" * length
    assert key == "ss" * length


@pytest.mark.parametrize("length", [1, 200])
def test_pattern_length_boundaries_and_expanding_comparison(length: int) -> None:
    pattern = normalize_rule_pattern("ß" * length)
    assert pattern == "ß" * length
    assert category_text_v1(pattern) == "ss" * length


@pytest.mark.parametrize(
    "value",
    ["", " \t\n\u00a0", "я" * 101, " " * 100 + "a", "\u0344" * 51],
)
def test_invalid_name_lengths_are_rejected_without_truncation(value: str) -> None:
    # U+0344 expands under NFC, so both input and normalized limits matter.
    with pytest.raises(ValueError):
        normalize_category_name(value)


@pytest.mark.parametrize(
    "value", ["Без категории", " БЕЗ\t\u00a0КАТЕГОРИИ ", "без\nкатегории"]
)
def test_reserved_name_is_rejected(value: str) -> None:
    with pytest.raises(ValueError):
        normalize_category_name(value)


@pytest.mark.parametrize(
    "value",
    ["", " \t\n\u00a0", "я" * 201, " " * 200 + "a", "\u0344" * 101],
)
def test_invalid_patterns_are_rejected_without_truncation(value: str) -> None:
    with pytest.raises(ValueError):
        normalize_rule_pattern(value)


def test_normalization_unicode_tables_are_pinned() -> None:
    assert unicodedata.unidata_version == "16.0.0"
