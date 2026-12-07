"""HTTP contracts for personal categories and rules."""

from datetime import UTC, datetime
from typing import Annotated, Self, TypedDict
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    GetJsonSchemaHandler,
    RootModel,
    field_validator,
    model_validator,
    with_config,
)
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import CoreSchema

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


_JsonUUID = Annotated[UUID, Field(strict=False)]
_RulePattern = Annotated[str, Field(min_length=1, max_length=200)]
_RulePriority = Annotated[int, Field(ge=1, le=2_147_483_647)]


class RuleCreateRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    category_id: _JsonUUID
    pattern: _RulePattern
    priority: _RulePriority
    is_active: bool = True


@with_config(
    ConfigDict(
        strict=True,
        extra="forbid",
        hide_input_in_errors=True,
        json_schema_extra={"minProperties": 1},
    )
)
class _RulePatchFields(TypedDict, total=False):
    category_id: _JsonUUID
    pattern: _RulePattern
    is_active: bool


class RulePatchRequest(RootModel[_RulePatchFields]):
    @model_validator(mode="after")
    def _require_change(self) -> Self:
        if not self.root:
            raise ValueError("At least one field is required.")
        return self

    @classmethod
    def __get_pydantic_json_schema__(
        cls, core_schema: CoreSchema, handler: GetJsonSchemaHandler
    ) -> JsonSchemaValue:
        # Manual body registration puts this model directly in OpenAPI components.
        schema = super().__get_pydantic_json_schema__(core_schema, handler)
        return handler.resolve_ref_schema(schema) | {"title": cls.__name__}


class RulePriorityUpdate(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    rule_id: _JsonUUID
    priority: _RulePriority


class RulePrioritiesRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    items: list[RulePriorityUpdate] = Field(min_length=1)

    @field_validator("items")
    @classmethod
    def _unique_rule_ids(
        cls, items: list[RulePriorityUpdate]
    ) -> list[RulePriorityUpdate]:
        if len({item.rule_id for item in items}) != len(items):
            raise ValueError("Rule IDs must be unique.")
        return items


class RuleResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    category_id: UUID
    pattern: str
    priority: int
    is_active: bool
    created_at: AwareDatetime

    @field_validator("created_at")
    @classmethod
    def _as_utc(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)


class RuleListResponse(BaseModel):
    items: list[RuleResponse]
