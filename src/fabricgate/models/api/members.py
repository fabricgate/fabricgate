"""Pydantic models for namespace member management."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import ConfigDict, Field

from fabricgate.models.common import ApiResponseModel, FabricGateModel


class MemberRole(StrEnum):
    """Member roles - aligned with API token scopes."""

    OWNER = "owner"
    ADMIN = "admin"
    WRITE = "write"
    READ = "read"


class NamespaceMemberResponse(ApiResponseModel):
    """Response model for a single namespace member."""

    model_config = ConfigDict(from_attributes=True)

    user_id: int
    username: str
    github_login: str | None = None
    """GitHub login of the linked account as of the user's last sign-in; None for other identity providers.

    The username can differ from it (a user chooses one when the GitHub login is unavailable),
    so this is what tells who the account belongs to."""
    role: MemberRole = Field(..., strict=False)  # JSON / ORM sends a string
    joined_at: datetime = Field(..., strict=False)  # JSON sends an ISO 8601 string


class NamespaceMembersListResponse(ApiResponseModel):
    """Response model for namespace members list."""

    members: list[NamespaceMemberResponse]
    total: int


class NamespaceMyRoleResponse(ApiResponseModel):
    """Response model for the authenticated caller's role in a namespace."""

    role: MemberRole | None = Field(default=None, strict=False)  # JSON sends a string or null


class AddMemberRequest(FabricGateModel):
    """Request model to add a new member to a namespace."""

    username: str = Field(..., min_length=1, max_length=64)
    role: MemberRole = Field(..., strict=False)  # FastAPI validates JSON bodies via dict (str -> StrEnum)


class UpdateMemberRoleRequest(FabricGateModel):
    """Request model to update a member's role."""

    role: MemberRole = Field(..., strict=False)  # FastAPI validates JSON bodies via dict (str -> StrEnum)
