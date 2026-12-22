"""HTTP and stored preview contracts for the Money Manager profile."""

from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from financeiq.api.scalars import MoneyAmount
from financeiq.modules.imports.limits import WORKBOOK_MAX_MOVEMENTS
from financeiq.modules.imports.xlsx_types import ParserIssue, SheetName
from financeiq.shared.financial_evidence import TransactionKind

type PreviewStatus = Literal[
    "processing", "preview", "rejected", "expired", "abandoned", "accepted"
]


class MappingChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mapping_id: UUID
    account_id: UUID


class MappingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_preview_version: Annotated[int, Field(strict=True, gt=0)]
    mappings: Annotated[list[MappingChoice], Field(max_length=WORKBOOK_MAX_MOVEMENTS)]


class _MovementChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    movement_id: UUID


class InsertChoice(_MovementChoice):
    decision: Literal["insert"]


class PendingChoice(_MovementChoice):
    decision: Literal["pending"]


class LinkChoice(_MovementChoice):
    decision: Literal["link"]
    fact_id: UUID


type MatchChoice = Annotated[
    InsertChoice | PendingChoice | LinkChoice, Field(discriminator="decision")
]


class MatchDecisionsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_preview_version: Annotated[int, Field(strict=True, gt=0)]
    decisions: Annotated[
        list[MatchChoice], Field(min_length=1, max_length=WORKBOOK_MAX_MOVEMENTS)
    ]


class Diagnostic(BaseModel):
    code: str
    reason: str
    action: str
    sheet: SheetName | None = None
    row: int | None = None
    field: str | None = None
    side: Literal["outgoing", "incoming"] | None = None
    mapping_id: UUID | None = None

    @classmethod
    def from_parser(cls, issue: ParserIssue) -> Diagnostic:
        return cls(
            code=issue.code,
            reason=issue.reason,
            action=issue.action,
            sheet=issue.sheet,
            row=issue.row,
            field=issue.field,
            side=issue.side,
        )


class MatchDecisionIssue(Diagnostic):
    movement_id: UUID


class PreviewTotals(BaseModel):
    currency: Literal["RUB"] = "RUB"
    inflow: MoneyAmount
    outflow: MoneyAmount
    net: MoneyAmount


class PreviewSummary(BaseModel):
    source_row_count: int
    movement_count: int
    invalid_row_count: int
    warning_row_count: int
    totals: PreviewTotals | None = None
    proposed_insert_count: int | None = None
    pending_count: int | None = None
    required_actions: list[str] = Field(default_factory=list)
    warnings: list[Diagnostic] = Field(default_factory=list)


class Preview(BaseModel):
    batch_id: UUID
    attempt_id: UUID
    status: PreviewStatus
    expires_at: datetime
    preview_version: int | None = None
    preview_digest: str | None = None
    summary: PreviewSummary | None = None
    issue: Diagnostic | None = None
    accepted_result: dict[str, JsonValue] | None = None
    cancellation_id: UUID | None = None


class MappingItem(BaseModel):
    mapping_id: UUID
    source_account_name: str
    account_id: UUID | None


class CategoryProposal(BaseModel):
    category_id: UUID
    rule_id: UUID
    origin: Literal["rule"] = "rule"


class MovementProposal(BaseModel):
    decision: Literal["insert", "pending", "link"]
    selected_fact_id: UUID | None = None
    kind: TransactionKind
    category: CategoryProposal | None = None
    match_group_id: int | None
    available_decisions: list[Literal["insert", "link"]]
    available_kinds: list[TransactionKind]
    transfer_actions: list[Literal["confirm_pair", "confirm_single"]]
    warnings: list[Diagnostic] = Field(default_factory=list)


class PreviewMovement(BaseModel):
    movement_id: UUID
    mapping_id: UUID
    side: Literal["single", "outgoing", "incoming"]
    account_id: UUID | None
    occurred_on: date
    amount: MoneyAmount
    proposal: MovementProposal | None


class PreviewRow(BaseModel):
    sheet: SheetName
    row_number: int
    source_values: dict[str, JsonValue]
    errors: list[Diagnostic]
    warnings: list[Diagnostic]
    movements: list[PreviewMovement]


class MatchCandidate(BaseModel):
    fact_id: UUID
    revision: int
    match: Literal["exact", "similar", "cancelled"]
    cancellation_id: UUID | None
    observation_count: int


class MatchObservation(BaseModel):
    observation_id: UUID
    attempt_id: UUID
    sheet: SheetName
    row_number: int
    side: Literal["single", "outgoing", "incoming"]
    source_account_name: str
    excel_date_system: Literal["1900", "1904"] | None
    source_values: dict[str, JsonValue] | None
    cancelled: bool


class PreviewPage[Item](BaseModel):
    items: list[Item]
    next_cursor: str | None
    preview_version: int | None
