"""HTTP contracts for personal categories."""

from datetime import UTC, datetime
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from financeiq.modules.categories.domain import CategoryKind


class CategoryRenameRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    name: str = Field(description="Category name, 1–100 Unicode code points.")


class CategoryCreateRequest(CategoryRenameRequest):
    kind: CategoryKind


class CategoryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    kind: CategoryKind
    name: str
    created_at: AwareDatetime
    archived_at: AwareDatetime | None

    @field_validator("created_at", "archived_at")
    @classmethod
    def _as_utc(cls, value: datetime | None) -> datetime | None:
        return None if value is None else value.astimezone(UTC)


class CategoryListResponse(BaseModel):
    items: list[CategoryResponse]
