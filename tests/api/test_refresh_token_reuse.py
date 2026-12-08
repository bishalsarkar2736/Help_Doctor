"""A superseded refresh token coming back ends its family.

Rotation already limited a stolen token's life to the owner's next refresh. It
did not NOTICE. Whoever lost that race saw a failed refresh, signed in again,
and the theft left no trace — the attacker simply tried again later.

Presenting an already-revoked token is the only evidence available, because a
client that rotates correctly never sends a superseded one twice. Which party
is the thief cannot be told apart from here, so both are made to
reauthenticate: the attacker cannot, the owner can.

TWO THINGS IT MUST NOT DO
Revoke more than the compromised login. Families are per-login, so a theft on
one device leaves the others alone.

Fire on an ordinary race. Two browser tabs waking together each hold the same
cookie and each refresh once, and the loser presents a token revoked moments
earlier. Signing someone out for using the product normally would make this
worse than the problem.
"""

import asyncio
import logging
from datetime import timedelta
from uuid import uuid4

import pyotp
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, select

from app.core.limiter import limiter
from app.core.security import create_refresh_token
from app.core.time import utc_now
import app.db.postgres as postgres_db
from app.main import create_app
from app.models.refresh_token import RefreshToken
from app.models.refresh_token_family import RefreshTokenFamily
from app.models.user import User, UserRole
from app.security.auth_cookies import REFRESH_COOKIE_NAME
from app.security.jwt import hash_password
from app.security.tokens import hash_token
from app.services.auth_service import (
    REUSE_RACE_GRACE,
    authentication_user,
    refresh_tokens,
)
from app.try_except.exceptions import UnauthorizedError


@pytest.fixture(autouse=True)
def _reset_limiter():
    limiter.reset()
    yield
    limiter.reset()


@pytest.fixture
async def account(db):
    user = User(
        email="reuse-subject@example.com",
        full_name="Reuse Subject",
        hashed_password=hash_password("Correct-Horse-9"),
        role=UserRole.PATIENT,
        is_active=True,
        is_email_verified=True,
    )
    db.add(user)
    await db.flush()
    await db.commit()

    return {"user": user, "password": "Correct-Horse-9"}


async def _login(client, account) -> str:
    res = await client.post(
        "/auth/login-json",
        json={"email": account["user"].email, "password": account["password"]},
    )
    assert res.status_code == 200, res.text

    token = client.cookies.get(REFRESH_COOKIE_NAME)
    client.cookies.clear()

    assert token
    return token


async def _refresh(client, token):
    client.cookies.clear()
    res = await client.post("/auth/refresh", json={"refresh_token": token})
    new = client.cookies.get(REFRESH_COOKIE_NAME)
    client.cookies.clear()
    return res, new


async def _age_revocation(db, token: str, delta: timedelta):
    """Move a revocation back in time, past the race window."""
    row = await db.scalar(
        select(RefreshToken).where(
            RefreshToken.token_hash == hash_token(token)
        )
    )
    row.revoked_at = utc_now() - delta
    await db.commit()
    return row


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_replaying_an_old_token_kills_the_current_one(
    client, db, account
):
    """The scenario: a thief copied the token, the owner refreshed first.

    Before this, the thief's replay simply failed and the owner carried on
    unaware. Now the replay ends the chain, so the stolen copy is worthless and
    the owner is asked to sign in again.
    """
    stolen = await _login(client, account)

    ok, current = await _refresh(client, stolen)
    assert ok.status_code == 200, ok.text
    assert current

    await _age_revocation(db, stolen, timedelta(minutes=5))

    replay, _ = await _refresh(client, stolen)
    assert replay.status_code == 401, "the superseded token was accepted"

    # The token the owner is holding is now dead too — that is the point.
    after, _ = await _refresh(client, current)
    assert after.status_code == 401, (
        "the live token survived a detected reuse of its own family"
    )


@pytest.mark.asyncio
async def test_the_whole_family_is_revoked_not_just_one_token(
    client, db, account
):
    stolen = await _login(client, account)

    ok, _ = await _refresh(client, stolen)
    assert ok.status_code == 200

    family = (
        await db.scalar(
            select(RefreshToken.family_id).where(
                RefreshToken.token_hash == hash_token(stolen)
            )
        )
    )

    await _age_revocation(db, stolen, timedelta(minutes=5))
    await _refresh(client, stolen)

    live = await db.scalar(
        select(func.count(RefreshToken.id)).where(
            RefreshToken.family_id == family,
            RefreshToken.revoked.is_(False),
        )
    )

    assert live == 0
    family_row = await db.get(RefreshTokenFamily, family)
    assert family_row.revoked_at is not None


@pytest.mark.asyncio
async def test_other_logins_are_untouched(client, db, account):
    """Proportionality. Being robbed on one device must not sign someone out
    of the workstation they are treating a patient at."""
    phone = await _login(client, account)
    workstation = await _login(client, account)

    ok, _ = await _refresh(client, phone)
    assert ok.status_code == 200

    await _age_revocation(db, phone, timedelta(minutes=5))
    await _refresh(client, phone)

    still_working, _ = await _refresh(client, workstation)

    assert still_working.status_code == 200, (
        "a theft on one device revoked an unrelated login"
    )


# ---------------------------------------------------------------------------
# What must NOT trigger it
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_two_tabs_racing_does_not_sign_the_user_out(
    client, db, account
):
    """The false positive that would make this worse than the problem.

    Both tabs hold the same cookie and both refresh. The loser presents a
    token revoked a moment ago, which is a race rather than a theft, so the
    winner's session survives.
    """
    shared = await _login(client, account)

    first, winner = await _refresh(client, shared)
    assert first.status_code == 200

    family_id = await db.scalar(
        select(RefreshToken.family_id).where(
            RefreshToken.token_hash == hash_token(shared)
        )
    )

    # The second tab, immediately after — revoked_at is left as it is.
    loser, _ = await _refresh(client, shared)
    assert loser.status_code == 401, "the replay should still be refused"

    survives, _ = await _refresh(client, winner)

    assert survives.status_code == 200, (
        "a two-tab race revoked the user's live session"
    )
    family = await db.get(RefreshTokenFamily, family_id)
    assert family.revoked_at is None


@pytest.mark.asyncio
async def test_an_invented_token_does_not_revoke_anything(client, db, account):
    """A string that was never a token says nothing about anybody."""
    live = await _login(client, account)

    bogus, _ = await _refresh(client, "not-a-real-token")
    assert bogus.status_code == 401

    ok, _ = await _refresh(client, live)

    assert ok.status_code == 200, "an invented token revoked a real session"


@pytest.mark.asyncio
async def test_an_expired_token_is_not_treated_as_reuse(client, db, account):
    """A session ending on schedule is not evidence of anything.

    The lookup that finds nothing filters on expiry as well as revocation, so
    without this distinction every naturally expired token would read as a
    replay.
    """
    first = await _login(client, account)
    second = await _login(client, account)

    row = await db.scalar(
        select(RefreshToken).where(
            RefreshToken.token_hash == hash_token(first)
        )
    )
    row.expires_at = utc_now() - timedelta(days=1)
    await db.commit()

    expired, _ = await _refresh(client, first)
    assert expired.status_code == 401

    ok, _ = await _refresh(client, second)

    assert ok.status_code == 200, "an expired token was treated as a theft"


@pytest.mark.asyncio
async def test_expired_revoked_token_does_not_revoke_its_family(
    client, db, account
):
    original = await _login(client, account)

    rotated, successor = await _refresh(client, original)
    assert rotated.status_code == 200
    assert successor

    original_row = await _age_revocation(
        db,
        original,
        timedelta(minutes=5),
    )
    family_id = original_row.family_id
    original_row.expires_at = utc_now() - timedelta(days=1)
    await db.commit()

    replay, _ = await _refresh(client, original)

    assert replay.status_code == 401
    family = await db.get(RefreshTokenFamily, family_id)
    assert family.revoked_at is None

    successor_refresh, _ = await _refresh(client, successor)
    assert successor_refresh.status_code == 200


@pytest.mark.asyncio
async def test_confirmed_reuse_persists_revocation_before_401(
    async_session_factory,
    monkeypatch,
):
    monkeypatch.setattr(
        postgres_db,
        "AsyncSessionLocal",
        async_session_factory,
    )
    api = create_app()

    original_token = create_refresh_token()
    successor_token = create_refresh_token()
    family_id = str(uuid4())
    expires_at = utc_now() + timedelta(days=30)
    user_id = None

    try:
        async with async_session_factory() as setup_db:
            user = User(
                email=f"reuse-persist-{uuid4()}@example.com",
                full_name="Reuse Persistence",
                role=UserRole.PATIENT,
                is_active=True,
                is_email_verified=True,
            )
            setup_db.add(user)
            await setup_db.flush()
            user_id = user.id

            family = RefreshTokenFamily(
                id=family_id,
                user_id=user_id,
                expires_at=expires_at,
            )
            setup_db.add(family)
            await setup_db.flush()
            setup_db.add_all(
                [
                    RefreshToken(
                        token_hash=hash_token(original_token),
                        user_id=user_id,
                        family_id=family_id,
                        family=family,
                        expires_at=expires_at,
                        revoked=True,
                        revoked_at=utc_now() - timedelta(minutes=5),
                    ),
                    RefreshToken(
                        token_hash=hash_token(successor_token),
                        user_id=user_id,
                        family_id=family_id,
                        family=family,
                        expires_at=expires_at,
                        revoked=False,
                    ),
                ]
            )
            await setup_db.commit()

        async with AsyncClient(
            transport=ASGITransport(app=api),
            base_url="http://testserver",
        ) as api_client:
            replay = await api_client.post(
                "/auth/refresh",
                json={"refresh_token": original_token},
            )
            assert replay.status_code == 401

            async with async_session_factory() as verify_db:
                family_after_replay = await verify_db.get(
                    RefreshTokenFamily,
                    family_id,
                )
                successor_after_replay = await verify_db.scalar(
                    select(RefreshToken).where(
                        RefreshToken.token_hash == hash_token(successor_token)
                    )
                )

            assert family_after_replay is not None
            assert family_after_replay.revoked_at is not None
            assert successor_after_replay is not None
            assert successor_after_replay.revoked is True

            successor_replay = await api_client.post(
                "/auth/refresh",
                json={"refresh_token": successor_token},
            )
            assert successor_replay.status_code == 401
    finally:
        if user_id is not None:
            async with async_session_factory() as cleanup_db:
                await cleanup_db.execute(
                    delete(RefreshToken).where(
                        RefreshToken.user_id == user_id
                    )
                )
                await cleanup_db.execute(
                    delete(RefreshTokenFamily).where(
                        RefreshToken.user_id == user_id
                    )
                )
                await cleanup_db.execute(
                    delete(User).where(User.id == user_id)
                )
                await cleanup_db.commit()


@pytest.mark.asyncio
async def test_production_get_db_rolls_back_ordinary_unauthorized(
    async_session_factory,
    monkeypatch,
):
    monkeypatch.setattr(
        postgres_db,
        "AsyncSessionLocal",
        async_session_factory,
    )
    email = f"rollback-ordinary-{uuid4()}@example.com"
    dependency = postgres_db.get_db()

    session = await dependency.__anext__()
    try:
        session.add(
            User(
                email=email,
                full_name="Rollback Probe",
                role=UserRole.PATIENT,
                is_active=True,
                is_email_verified=True,
            )
        )
        await session.flush()

        with pytest.raises(UnauthorizedError):
            await dependency.athrow(
                UnauthorizedError("ordinary authentication failure")
            )
    finally:
        await dependency.aclose()

    async with async_session_factory() as verify_db:
        row = await verify_db.scalar(
            select(User.id).where(User.email == email)
        )
    assert row is None


@pytest.mark.asyncio
async def test_concurrent_refresh_attempts_rotate_original_once(
    async_session_factory,
    caplog,
):
    original_token = create_refresh_token()
    family_id = str(uuid4())
    expires_at = utc_now() + timedelta(days=30)
    user_id = None

    async with async_session_factory() as setup_db:
        user = User(
            email=f"concurrent-refresh-{uuid4()}@example.com",
            full_name="Concurrent Refresh",
            role=UserRole.PATIENT,
            is_active=True,
            is_email_verified=True,
        )
        setup_db.add(user)
        await setup_db.flush()
        user_id = user.id

        family = RefreshTokenFamily(
            id=family_id,
            user_id=user_id,
            expires_at=expires_at,
        )
        setup_db.add(family)
        await setup_db.flush()
        setup_db.add(
            RefreshToken(
                token_hash=hash_token(original_token),
                user_id=user_id,
                family_id=family_id,
                family=family,
                expires_at=expires_at,
            )
        )
        await setup_db.commit()

    ready_count = 0
    both_sessions_ready = asyncio.Event()
    start_requests = asyncio.Event()

    async def attempt_refresh():
        nonlocal ready_count
        async with async_session_factory() as session:
            ready_count += 1
            if ready_count == 2:
                both_sessions_ready.set()
            await start_requests.wait()

            try:
                result = await refresh_tokens(session, original_token)
                await session.commit()
                return result
            except UnauthorizedError:
                await session.rollback()
                return None

    tasks = [
        asyncio.create_task(attempt_refresh()),
        asyncio.create_task(attempt_refresh()),
    ]

    try:
        await asyncio.wait_for(both_sessions_ready.wait(), timeout=5)
        start_requests.set()
        with caplog.at_level(
            logging.INFO,
            logger="app.services.auth_service",
        ):
            results = await asyncio.gather(*tasks)

        successors = [result for result in results if result is not None]
        denied = [result for result in results if result is None]
        assert len(successors) == 1
        assert len(denied) == 1
        assert "refresh_token_replay_within_grace" in caplog.text

        async with async_session_factory() as verify_db:
            family = await verify_db.get(RefreshTokenFamily, family_id)
            original = await verify_db.scalar(
                select(RefreshToken).where(
                    RefreshToken.token_hash == hash_token(original_token)
                )
            )
            total_tokens = await verify_db.scalar(
                select(func.count(RefreshToken.id)).where(
                    RefreshToken.family_id == family_id
                )
            )
            active_tokens = await verify_db.scalar(
                select(func.count(RefreshToken.id)).where(
                    RefreshToken.family_id == family_id,
                    RefreshToken.revoked.is_(False),
                )
            )
            successor = await verify_db.scalar(
                select(RefreshToken).where(
                    RefreshToken.token_hash
                    == hash_token(successors[0]["refresh_token"])
                )
            )

        assert family.revoked_at is None
        assert original.revoked is True
        assert original.revoked_at is not None
        assert utc_now() - original.revoked_at < REUSE_RACE_GRACE
        assert total_tokens == 2
        assert active_tokens == 1
        assert successor is not None
        assert successor.revoked is False
    finally:
        start_requests.set()
        await asyncio.gather(*tasks, return_exceptions=True)

        async with async_session_factory() as cleanup_db:
            await cleanup_db.execute(
                delete(RefreshToken).where(RefreshToken.user_id == user_id)
            )
            await cleanup_db.execute(
                delete(RefreshTokenFamily).where(
                    RefreshTokenFamily.user_id == user_id
                )
            )
            await cleanup_db.execute(delete(User).where(User.id == user_id))
            await cleanup_db.commit()


# ---------------------------------------------------------------------------
# Families
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_login_persists_family_for_the_token_owner(client, db, account):
    token = await _login(client, account)

    refresh = await db.scalar(
        select(RefreshToken).where(
            RefreshToken.token_hash == hash_token(token)
        )
    )
    family = await db.get(RefreshTokenFamily, refresh.family_id)

    assert family is not None
    assert family.user_id == account["user"].id
    assert family.expires_at == refresh.expires_at
    assert family.mfa_verified_at is None


@pytest.mark.asyncio
async def test_mfa_login_records_the_verified_proof_time(db):
    secret = pyotp.random_base32()
    user = User(
        email=f"mfa-session-{uuid4()}@example.com",
        full_name="MFA Session",
        hashed_password=hash_password("Correct-Horse-9"),
        role=UserRole.DOCTOR,
        is_active=True,
        is_email_verified=True,
        mfa_enabled=True,
        mfa_secret=secret,
    )
    db.add(user)
    await db.flush()

    tokens = await authentication_user(
        db,
        user.email,
        "Correct-Horse-9",
        mfa_code=pyotp.TOTP(secret).now(),
    )
    refresh = await db.scalar(
        select(RefreshToken).where(
            RefreshToken.token_hash == hash_token(tokens["refresh_token"])
        )
    )
    family = await db.get(RefreshTokenFamily, refresh.family_id)

    assert family.mfa_verified_at is not None


@pytest.mark.asyncio
async def test_rotation_keeps_family_expiry_and_mfa_proof(
    client, db, account
):
    token = await _login(client, account)

    original = await db.scalar(
        select(RefreshToken).where(
            RefreshToken.token_hash == hash_token(token)
        )
    )
    family = await db.get(RefreshTokenFamily, original.family_id)
    proof_time = utc_now() - timedelta(minutes=5)
    family.mfa_verified_at = proof_time
    await db.commit()

    ok, rotated = await _refresh(client, token)
    assert ok.status_code == 200

    successor = await db.scalar(
        select(RefreshToken).where(
            RefreshToken.token_hash == hash_token(rotated)
        )
    )
    await db.refresh(family)

    assert successor.family_id == original.family_id
    assert family.expires_at == successor.expires_at
    assert family.mfa_verified_at == proof_time


@pytest.mark.parametrize("invalid_state", ["revoked", "expired"])
@pytest.mark.asyncio
async def test_refresh_rejects_revoked_or_expired_family(
    client,
    db,
    account,
    invalid_state,
):
    token = await _login(client, account)
    refresh = await db.scalar(
        select(RefreshToken).where(
            RefreshToken.token_hash == hash_token(token)
        )
    )
    family = await db.get(RefreshTokenFamily, refresh.family_id)

    if invalid_state == "revoked":
        family.revoked_at = utc_now()
    else:
        family.expires_at = utc_now() - timedelta(seconds=1)
    await db.commit()

    response, _ = await _refresh(client, token)

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_each_login_starts_its_own_family(client, db, account):
    first = await _login(client, account)
    second = await _login(client, account)

    families = set(
        (
            await db.scalars(
                select(RefreshToken.family_id).where(
                    RefreshToken.token_hash.in_(
                        [hash_token(first), hash_token(second)]
                    )
                )
            )
        ).all()
    )

    assert len(families) == 2
