"""Verify the Money Manager fingerprint's canonical bytes and exact comparisons."""

from datetime import date
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from uuid import UUID

from financeiq.modules.imports.matching import (
    FINGERPRINT_VERSION,
    fingerprint_movement,
    matches_observation,
)
from financeiq.modules.imports.matching_repository import MovementKey
from financeiq.modules.imports.normalization import normalize_workbook_row
from financeiq.modules.imports.xlsx_parser import parse_workbook
from financeiq.modules.imports.xlsx_types import WorkbookRow
from tests.support.money_manager_xlsx import build_workbook

KEY = MovementKey(
    UUID("a807eb47-6e8d-4ed1-bcc4-f5a2355bb71b"),
    date(2026, 10, 1),
    Decimal("-1.230"),
)


def test_fingerprint_uses_exact_compact_json_bytes() -> None:
    comment = '  Ё/Кафе\n\t"е\u0308"  '
    canonical = (
        '["money_manager_match_v1","money_manager",'
        '"a807eb47-6e8d-4ed1-bcc4-f5a2355bb71b","2026-10-01","-1.23","RUB",'
        r'"  Ё/Кафе\n\t\"ё\"  "]'
    ).encode()
    assert fingerprint_movement(KEY, comment) == sha256(canonical).digest()
    assert fingerprint_movement(KEY, comment) != fingerprint_movement(
        KEY, comment.strip()
    )
    assert fingerprint_movement(KEY, comment) != fingerprint_movement(
        KEY, comment.replace("ё", "ё")
    )


def test_exact_match_checks_comment_and_can_compare_an_older_version() -> None:
    digest = fingerprint_movement(KEY, "Кафе")
    assert matches_observation("Кафе", digest, "Кафе", FINGERPRINT_VERSION, digest)
    assert not matches_observation("Кафе", digest, "кафе", FINGERPRINT_VERSION, digest)
    assert not matches_observation(
        "Кафе", digest, "Кафе", FINGERPRINT_VERSION, b"x" * 32
    )
    assert matches_observation("Кафе", digest, "Кафе", "older_version", b"x" * 32)


def test_equivalent_excel_date_systems_produce_the_same_fingerprints(
    tmp_path: Path,
) -> None:
    fingerprints = []
    for case in ("approved", "date_system_1904"):
        path = tmp_path / f"{case}.xlsx"
        path.write_bytes(build_workbook(case))
        fingerprints.append(
            [
                fingerprint_movement(
                    MovementKey(KEY.account_id, movement.occurred_on, movement.amount),
                    movement.source_comment,
                )
                for event in parse_workbook(path, today=date(2026, 10, 5))
                if isinstance(event, WorkbookRow)
                for movement in normalize_workbook_row(event).movements
            ]
        )
    assert len(fingerprints[0]) == 7
    assert fingerprints[0] == fingerprints[1]
