"""Member auth routes select their audience before invoking shared record flows."""

from fastapi import APIRouter, BackgroundTasks, Depends, Request, status
from fastapi.security import HTTPAuthorizationCredentials

from app.api import auth
from app.core.security import get_current_user, load_user_from_access_token, security
from app.records.user import UserRecord
from app.schemas.member_auth import MemberAuthUser, MemberRegisterInitResponse, MemberTokenResponse
from app.schemas.schemas import (
    IdentityBindRequest,
    IdentityUnbindRequest,
    MultiTenantResponse,
    OAuthCallbackRequest,
    RegisterInitRequest,
    UserLogin,
    UserUpdate,
    VerifyEmailRequest,
)
from app.services.auth_audience import AuthAudience, require_member_user
from app.services.auth_throttle import throttle_sign_in

router = APIRouter(prefix="/member/auth", tags=["member-auth"])


async def get_member_user(credentials: HTTPAuthorizationCredentials = Depends(security)) -> UserRecord:
    """The bearer's membership as SQL has it now: a session snapshot may still miss a promotion or a company move."""
    user = await load_user_from_access_token(
        credentials.credentials, require_active=False, enforce_password_change=False, fresh=True
    )
    require_member_user(user)
    return user


async def get_current_member(current_user: UserRecord = Depends(get_current_user)) -> UserRecord:
    require_member_user(current_user)
    return current_user


@router.post("/login", response_model=MemberTokenResponse | MultiTenantResponse)
async def login(
    data: UserLogin, background_tasks: BackgroundTasks, request: Request
) -> MemberTokenResponse | MultiTenantResponse:
    result = await auth.login_flow(data, background_tasks, request, AuthAudience.MEMBER)
    if isinstance(result, MultiTenantResponse):
        return result
    return MemberTokenResponse.from_session(result)


@router.post(
    "/register/init",
    response_model=MemberRegisterInitResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(throttle_sign_in)],
)
async def register_init(
    data: RegisterInitRequest, background_tasks: BackgroundTasks, request: Request
) -> MemberRegisterInitResponse:
    result = await auth.register_init_flow(data, background_tasks, request, AuthAudience.MEMBER)
    return MemberRegisterInitResponse.from_registration(result)


@router.post("/verify-email", response_model=MemberTokenResponse, dependencies=[Depends(throttle_sign_in)])
async def verify_email(data: VerifyEmailRequest) -> MemberTokenResponse:
    return MemberTokenResponse.from_session(await auth.verify_email_flow(data, AuthAudience.MEMBER))


@router.post(
    "/{provider}/callback",
    response_model=MemberTokenResponse | MultiTenantResponse,
    dependencies=[Depends(throttle_sign_in)],
)
async def oauth_callback(provider: str, data: OAuthCallbackRequest) -> MemberTokenResponse | MultiTenantResponse:
    result = await auth.oauth_callback_flow(provider, data, AuthAudience.MEMBER)
    if isinstance(result, MultiTenantResponse):
        return result
    return MemberTokenResponse.from_session(result)


@router.get("/me", response_model=MemberAuthUser)
async def get_me(current_user: UserRecord = Depends(get_member_user)) -> MemberAuthUser:
    return MemberAuthUser.model_validate(current_user)


@router.patch("/me", response_model=MemberAuthUser)
async def update_me(data: UserUpdate, current_user: UserRecord = Depends(get_current_member)) -> MemberAuthUser:
    user = await auth.update_me_flow(data, current_user, AuthAudience.MEMBER)
    return MemberAuthUser.model_validate(user)


@router.post("/{provider}/bind", response_model=MemberAuthUser)
async def bind_identity(
    provider: str, data: IdentityBindRequest, current_user: UserRecord = Depends(get_current_member)
) -> MemberAuthUser:
    user = await auth.bind_identity_flow(provider, data, current_user, AuthAudience.MEMBER)
    return MemberAuthUser.model_validate(user)


@router.post("/{provider}/unbind", response_model=MemberAuthUser)
async def unbind_identity(
    provider: str, data: IdentityUnbindRequest, current_user: UserRecord = Depends(get_current_member)
) -> MemberAuthUser:
    user = await auth.unbind_identity_flow(provider, data, current_user, AuthAudience.MEMBER)
    return MemberAuthUser.model_validate(user)
