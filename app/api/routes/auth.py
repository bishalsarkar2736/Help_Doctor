from fastapi import APIRouter, Depends, status, HTTPException, Request, Response, Form

from app.security.auth_cookies import (
    clear_refresh_cookie,
    read_refresh_token,
    set_refresh_cookie,
)
from sqlalchemy.ext.asyncio import AsyncSession
from fastapi.security import OAuth2PasswordRequestForm
from app.security.jwt import get_current_user
from app.models.user import User
from app.schemas.auth import ChangePasswordRequest
from app.services.auth_service import change_password
from app.db.postgres import get_db
from app.schemas.user import UserCreate, UserRead, Token
from app.services.auth_service import (
    register_user,
    authentication_user,
    authenticate_google_user,
    refresh_tokens,
    logout_user,
    forgot_password,
    reset_password,
    send_verification_email,
    resend_verification_email,
    verify_email as verify_email_service,
    verify_email_otp,
    consume_totp_code,
)
from app.schemas.auth import (
    RefreshTokenRequest,
    GoogleLoginRequest,
    LogoutRequest,
    LoginJSONRequest,
    ForgotPasswordRequest,
    ResetPasswordRequest,
    VerifyEmailRequest,
    ResendVerificationRequest,
    MfaCodeRequest,
    VerifyEmailOtpRequest,
)
from app.try_except.exceptions import BadRequestError, UnauthorizedError
from app.security.mfa import (
    generate_secret,
    provisioning_uri,
    qr_data_uri,
)
from app.core.limiter import limiter



router = APIRouter(prefix="/auth", tags=["Authentication"])



# ---------------- REGISTER ----------------

@router.post(
    "/register",
    response_model=UserRead,
    status_code=status.HTTP_201_CREATED,
)
@limiter.limit("5/minute")
async def register(
    request: Request,
    user_in: UserCreate,
    db: AsyncSession = Depends(get_db),
):
    # request is passed so the consent record captures the IP and user
    # agent the acceptance came from.
    return await register_user(db, user_in, request=request)


def _issue_session(response: Response, token: dict) -> dict:
    """Put the refresh token in an httpOnly cookie instead of the response body.

    Returning it in the body would hand it straight to JavaScript, which is
    exactly what this change exists to prevent — a stolen refresh token is an
    account indefinitely, while a stolen access token expires in minutes.
    """
    refresh = token.get("refresh_token")

    if refresh:
        set_refresh_cookie(response, refresh)

    return {**token, "refresh_token": None}


# ---------------- LOGIN (FORM) ----------------

@router.post("/login", response_model=Token)
@limiter.limit("5/minute")
async def login(
    request: Request,
    response: Response,
    form_data: OAuth2PasswordRequestForm = Depends(),
    mfa_code: str | None = Form(default=None),
    db: AsyncSession = Depends(get_db),
):
    token = await authentication_user(
        db=db,
        email=form_data.username,
        password=form_data.password,
        mfa_code=mfa_code,
    )

    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials",
        )

    return _issue_session(response, token)


# ---------------- LOGIN (JSON) ----------------

@router.post("/login-json", response_model=Token)
@limiter.limit("5/minute")
async def login_json(
    request: Request,
    response: Response,
    body: LoginJSONRequest,
    db: AsyncSession = Depends(get_db),
):
    token = await authentication_user(
        db=db,
        email=body.email,
        password=body.password,
        mfa_code=body.mfa_code,
    )

    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials",
        )

    return _issue_session(response, token)


@router.post("/google", response_model=Token)
@limiter.limit("10/minute")
async def google_login(
    request: Request,
    response: Response,
    body: GoogleLoginRequest,
    db: AsyncSession = Depends(get_db),
):
    token = await authenticate_google_user(
        db=db,
        token=body.token,
    )

    return _issue_session(response, token)


@router.post("/change-password")
async def change_password_endpoint(
    body: ChangePasswordRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await change_password(
        db=db,
        user=current_user,
        current_password=body.current_password,
        new_password=body.new_password,
    )


@router.post("/forgot-password")
@limiter.limit("5/minute")
async def forgot_password_endpoint(
    request: Request,
    body: ForgotPasswordRequest,
    db: AsyncSession = Depends(get_db),
):
    return await forgot_password(
        db=db,
        email=body.email,
    )


@router.post("/reset-password")
@limiter.limit("5/minute")
async def reset_password_endpoint(
    request: Request,
    body: ResetPasswordRequest,
    db: AsyncSession = Depends(get_db),
):
    return await reset_password(
        db=db,
        token=body.token,
        new_password=body.new_password,
    )

@router.post("/send-verification")
async def send_verification_endpoint(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return await send_verification_email(
        db=db,
        user=user,
    )


@router.post("/verify-email")
# The token_type filter in verify_email() is what actually stops this endpoint
# being used as an OTP oracle; this limit is defence in depth, and also caps
# blind guessing against the link tokens themselves.
@limiter.limit("10/minute")
async def verify_email_endpoint(
    request: Request,
    payload: VerifyEmailRequest,
    db: AsyncSession = Depends(get_db),
):
    return await verify_email_service(
        db=db,
        token=payload.token,
    )


@router.post("/verify-otp")
# Tight limit: a 6-digit code is brute-forceable, so throttle by IP on top of
# the per-code attempt cap enforced in the service.
@limiter.limit("10/minute")
async def verify_email_otp_endpoint(
    request: Request,
    body: VerifyEmailOtpRequest,
    db: AsyncSession = Depends(get_db),
):
    return await verify_email_otp(
        db=db,
        email=body.email,
        code=body.code,
    )


@router.post("/resend-verification")
@limiter.limit("5/minute")
async def resend_verification_endpoint(
    request: Request,
    body: ResendVerificationRequest,
    db: AsyncSession = Depends(get_db),
):
    return await resend_verification_email(
        db=db,
        email=body.email,
    )

# ---------------- REFRESH TOKEN ----------------

@router.post("/refresh", response_model=Token)
@limiter.limit("10/minute")
async def refresh_token_endpoint(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
    body: RefreshTokenRequest | None = None,
):
    # Cookie first, body as a fallback for sessions issued before the cookie
    # migration. Body is optional so a browser can call this with no payload
    # at all — the credential rides on the cookie.
    supplied = read_refresh_token(request, body.refresh_token if body else None)

    if not supplied:
        raise UnauthorizedError("No refresh token provided")

    token = await refresh_tokens(db, supplied)

    # Rotation: refresh_tokens() revokes the old token and mints a new one, so
    # the cookie MUST be replaced. Leaving the old value would send an
    # already-revoked token on the next call and log the user out.
    return _issue_session(response, token)


# ---------------- LOGOUT ----------------

@router.post("/logout")
async def logout(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
    body: LogoutRequest | None = None,
):
    supplied = read_refresh_token(request, body.refresh_token if body else None)

    # Clear the cookie even when no token was supplied: a browser with a stale
    # or already-revoked cookie must still end up logged out rather than
    # carrying a dead credential around.
    clear_refresh_cookie(response)

    if not supplied:
        return {"message": "Logged out"}

    return await logout_user(db, supplied)


# ---------------- MFA (TOTP) ----------------

@router.post("/mfa/setup")
async def mfa_setup(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if current_user.mfa_enabled:
        raise BadRequestError("MFA is already enabled")

    secret = generate_secret()
    current_user.mfa_secret = secret  # pending until verified by /mfa/enable
    await db.flush()

    uri = provisioning_uri(secret, current_user.email)
    return {
        "secret": secret,
        "otpauth_uri": uri,
        "qr_data_uri": qr_data_uri(uri),
    }


@router.post("/mfa/enable")
@limiter.limit("10/minute")
async def mfa_enable(
    request: Request,
    body: MfaCodeRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if current_user.mfa_enabled:
        raise BadRequestError("MFA is already enabled")
    if not current_user.mfa_secret:
        raise BadRequestError("Start MFA setup first")
    if not await consume_totp_code(
        db,
        current_user.id,
        body.code,
        expected_enabled=False,
    ):
        raise BadRequestError("Invalid code")

    current_user.mfa_enabled = True
    await db.flush()
    return {"mfa_enabled": True}


@router.post("/mfa/disable")
@limiter.limit("10/minute")
async def mfa_disable(
    request: Request,
    body: MfaCodeRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if not current_user.mfa_enabled:
        raise BadRequestError("MFA is not enabled")
    if not await consume_totp_code(
        db,
        current_user.id,
        body.code,
        expected_enabled=True,
    ):
        raise BadRequestError("Invalid code")

    current_user.mfa_enabled = False
    current_user.mfa_secret = None
    await db.flush()
    return {"mfa_enabled": False}






