"""Shared audit persistence; financial meaning belongs to the scenario's service.

Stores actions and immutable before/after elements, without interpreting plans.
"""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    SmallInteger,
    Text,
    UniqueConstraint,
    func,
    insert,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from financeiq.db.base import Base
from financeiq.shared.financial_evidence import ActionEvidence


class FinancialAction(Base):
    __tablename__ = "financial_actions"
    __table_args__ = (
        CheckConstraint("isfinite(created_at)", name="created_at_finite"),
        CheckConstraint(
            "action_type IN ('confirm_balance', 'revoke_balance', 'confirm_history', "
            "'revoke_history', 'archive_account', 'restore_account', "
            "'import_confirm', 'import_cancel', 'set_kind', 'set_category', "
            "'confirm_transfer', 'replace_transfer', 'unlink_transfer', "
            "'link_refund', 'unlink_refund', 'confirm_unlinked_refund')",
            name="action_type_valid",
        ),
        CheckConstraint("plan_version > 0", name="plan_version_positive"),
        CheckConstraint("schema_version > 0", name="schema_version_positive"),
        CheckConstraint("octet_length(plan_digest) = 32", name="plan_digest_length"),
        CheckConstraint("jsonb_typeof(details) = 'object'", name="details_object"),
        CheckConstraint(
            "schema_version = 1 "
            "AND jsonb_typeof(details->'accepted_plan') IS NOT DISTINCT FROM 'object' "
            "AND jsonb_typeof(details->'result') IS NOT DISTINCT FROM 'object' "
            "AND jsonb_typeof(details->'accepted_plan'->'parameters') IS NOT DISTINCT FROM 'object' "
            "AND jsonb_typeof(details->'accepted_plan'->'consents') IS NOT DISTINCT FROM 'array' "
            "AND details->'accepted_plan' @> jsonb_build_object("
            "'user_id',user_id,'action_type',action_type,"
            "'account_id',account_id,'source_attempt_id',source_attempt_id) "
            "AND (action_type NOT IN ('import_confirm','import_cancel') OR "
            "(source_attempt_id IS NOT NULL AND account_id IS NULL)) "
            "AND (action_type NOT IN ('confirm_balance','revoke_balance','confirm_history',"
            "'revoke_history','archive_account','restore_account') OR "
            "(account_id IS NOT NULL AND source_attempt_id IS NULL)) "
            "AND (action_type NOT IN ('import_cancel','revoke_balance','revoke_history') OR "
            "(reason IS NOT NULL AND btrim(reason) <> ''))",
            name="evidence_v1",
        ),
        ForeignKeyConstraint(
            ["user_id", "source_attempt_id"],
            ["import_attempts.user_id", "import_attempts.id"],
            ondelete="RESTRICT",
            onupdate="RESTRICT",
            use_alter=True,
        ),
        ForeignKeyConstraint(
            ["user_id", "account_id"],
            ["accounts.user_id", "accounts.id"],
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        UniqueConstraint("user_id", "id"),
        UniqueConstraint("user_id", "request_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )
    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT", onupdate="RESTRICT")
    )
    request_id: Mapped[UUID] = mapped_column()
    action_type: Mapped[str] = mapped_column(Text)
    plan_version: Mapped[int] = mapped_column(Integer)
    plan_digest: Mapped[bytes] = mapped_column(LargeBinary)
    schema_version: Mapped[int] = mapped_column(SmallInteger, server_default=text("1"))
    account_id: Mapped[UUID | None] = mapped_column()
    source_attempt_id: Mapped[UUID | None] = mapped_column()
    reason_code: Mapped[str | None] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text)
    details: Mapped[dict[str, object]] = mapped_column(JSONB)


class FinancialActionTransaction(Base):
    __tablename__ = "financial_action_transactions"
    __table_args__ = (
        CheckConstraint("isfinite(created_at)", name="created_at_finite"),
        CheckConstraint(
            "jsonb_typeof(before_state) = 'object'", name="before_state_object"
        ),
        CheckConstraint(
            "jsonb_typeof(after_state) = 'object'", name="after_state_object"
        ),
        ForeignKeyConstraint(
            ["user_id", "action_id"],
            ["financial_actions.user_id", "financial_actions.id"],
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["user_id", "transaction_id"],
            ["transactions.user_id", "transactions.id"],
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        UniqueConstraint("user_id", "action_id", "transaction_id"),
        Index(
            "ix_financial_action_transactions_user_id_transaction_id",
            "user_id",
            "transaction_id",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT", onupdate="RESTRICT")
    )
    action_id: Mapped[UUID] = mapped_column()
    transaction_id: Mapped[UUID] = mapped_column()
    before_state: Mapped[dict[str, object]] = mapped_column(JSONB)
    after_state: Mapped[dict[str, object]] = mapped_column(JSONB)


async def get_financial_action(
    session: AsyncSession, *, user_id: UUID, request_id: UUID
) -> FinancialAction | None:
    statement = select(FinancialAction).where(
        FinancialAction.user_id == user_id,
        FinancialAction.request_id == request_id,
    )
    return (await session.scalars(statement)).one_or_none()


async def insert_financial_action(
    session: AsyncSession,
    *,
    user_id: UUID,
    request_id: UUID,
    plan_version: int,
    schema_version: int,
    plan_digest: bytes,
    evidence: ActionEvidence,
    action_id: UUID | None = None,
    reason_code: str | None = None,
    reason: str | None = None,
) -> UUID:
    plan = evidence.accepted_plan
    statement = (
        insert(FinancialAction)
        .values(
            id=action_id or uuid4(),
            user_id=user_id,
            request_id=request_id,
            action_type=plan.action_type,
            account_id=plan.account_id,
            source_attempt_id=plan.source_attempt_id,
            plan_version=plan_version,
            schema_version=schema_version,
            plan_digest=plan_digest,
            reason_code=reason_code,
            reason=reason,
            details=evidence.model_dump(mode="json"),
        )
        .returning(FinancialAction.id)
    )
    return (await session.scalars(statement)).one()
