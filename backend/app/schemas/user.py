from datetime import datetime
from typing import Literal

from pydantic import BaseModel, EmailStr

# Whether the invitation email went out. The account exists either way; without SMTP the
# administrator finishes onboarding with Set Password Manually and Activate.
InvitationEmail = Literal["sent", "not_configured", "failed"]


class UserInvite(BaseModel):
    email: EmailStr
    role_id: int
    name: str | None = None


class BulkInvite(BaseModel):
    invites: list[UserInvite]


class UserUpdate(BaseModel):
    role_id: int | None = None
    name: str | None = None


class AcceptInviteRequest(BaseModel):
    token: str
    password: str
    name: str | None = None


class UserResponse(BaseModel):
    id: int
    email: str
    name: str | None
    role_id: int
    role_name: str = ""
    status: str
    organization_id: int
    last_login: datetime | None = None
    session_credentials_configured: bool = False
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class UserListResponse(BaseModel):
    users: list[UserResponse]
    total: int


class UserInviteResponse(UserResponse):
    invitation_email: InvitationEmail


class BulkInviteResult(BaseModel):
    email: str
    status: Literal["invited", "already_exists"]
    user_id: int | None = None
    invitation_email: InvitationEmail | None = None


class BulkInviteResponse(BaseModel):
    results: list[BulkInviteResult]
    total_invited: int
