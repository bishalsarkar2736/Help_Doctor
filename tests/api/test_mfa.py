import asyncio
import uuid
from datetime import datetime, timezone

import pyotp
import pytest
from sqlalchemy import delete, select, text

from app.models.user import User, UserRole
from app.security.jwt import hash_password
from app.security.mfa import matching_totp_counter
from app.services.auth_service import authentication_user, consume_totp_code
from app.try_except.exceptions import UnauthorizedError


# ---- enrollment via HTTP (uses the admin token; no password needed) ----

@pytest.mark.asyncio
async def test_mfa_setup_and_enable(client, db, auth_admin):
    auth_admin["user"].hashed_password = hash_password("Str0ngPass1")
    res = await client.post("/auth/mfa/setup", headers=auth_admin["headers"])
    assert res.status_code == 200, res.text
    body = res.json()
    secret = body["secret"]
    assert body["otpauth_uri"].startswith("otpauth://")
    assert body["qr_data_uri"].startswith("data:image/png;base64,")

    code = pyotp.TOTP(secret).now()
    res = await client.post(
        "/auth/mfa/enable", json={"code": code}, headers=auth_admin["headers"]
    )
    assert res.status_code == 200, res.text
    assert res.json()["mfa_enabled"] is True

    await db.refresh(auth_admin["user"])
    assert auth_admin["user"].mfa_enabled is True
    assert auth_admin["user"].mfa_last_totp_counter is not None

    with pytest.raises(UnauthorizedError, match="Invalid MFA code"):
        await authentication_user(
            db,
            auth_admin["user"].email,
            "Str0ngPass1",
            mfa_code=code,
        )


@pytest.mark.asyncio
async def test_mfa_enable_rejects_bad_code(client, auth_admin):
    await client.post("/auth/mfa/setup", headers=auth_admin["headers"])
    res = await client.post(
        "/auth/mfa/enable", json={"code": "000000"}, headers=auth_admin["headers"]
    )
    assert res.status_code == 400


@pytest.mark.asyncio
async def test_mfa_disable_consumes_code_in_same_transaction(
    client, db, auth_admin
):
    user = auth_admin["user"]
    secret = pyotp.random_base32()
    user.mfa_enabled = True
    user.mfa_secret = secret
    await db.flush()
    code = pyotp.TOTP(secret).now()

    res = await client.post(
        "/auth/mfa/disable",
        json={"code": code},
        headers=auth_admin["headers"],
    )

    assert res.status_code == 200, res.text
    await db.refresh(user)
    assert user.mfa_enabled is False
    assert user.mfa_secret is None
    assert user.mfa_last_totp_counter is not None


# ---- login enforcement (service level: real password hash) ----

async def _mfa_user(db):
    secret = pyotp.random_base32()
    user = User(
        email=f"mfa-{uuid.uuid4()}@t.com",
        full_name="MFA Staff",
        hashed_password=hash_password("Str0ngPass1"),
        role=UserRole.DOCTOR,
        is_active=True,
        is_email_verified=True,
        mfa_enabled=True,
        mfa_secret=secret,
    )
    db.add(user)
    await db.flush()
    return user, secret


@pytest.mark.asyncio
async def test_login_requires_mfa_code(db):
    user, _secret = await _mfa_user(db)
    with pytest.raises(UnauthorizedError, match="MFA_REQUIRED"):
        await authentication_user(db, user.email, "Str0ngPass1", mfa_code=None)


@pytest.mark.asyncio
async def test_login_rejects_wrong_mfa_code(db):
    user, _secret = await _mfa_user(db)
    with pytest.raises(UnauthorizedError, match="Invalid MFA code"):
        await authentication_user(db, user.email, "Str0ngPass1", mfa_code="000000")


@pytest.mark.asyncio
async def test_login_succeeds_with_correct_mfa_code(db):
    user, secret = await _mfa_user(db)
    code = pyotp.TOTP(secret).now()
    tokens = await authentication_user(db, user.email, "Str0ngPass1", mfa_code=code)
    assert tokens is not None


@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_matching_totp_counter_identifies_each_window_step(offset):
    secret = "JBSWY3DPEHPK3PXP"
    totp = pyotp.TOTP(secret)
    for_time = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    current_counter = totp.timecode(for_time)
    expected_counter = current_counter + offset
    code = totp.generate_otp(expected_counter)

    assert (
        matching_totp_counter(secret, code, for_time=for_time)
        == expected_counter
    )


@pytest.mark.asyncio
async def test_login_rejects_replayed_mfa_code(db):
    user, secret = await _mfa_user(db)
    code = pyotp.TOTP(secret).now()

    await authentication_user(db, user.email, "Str0ngPass1", mfa_code=code)
    with pytest.raises(UnauthorizedError, match="Invalid MFA code"):
        await authentication_user(
            db,
            user.email,
            "Str0ngPass1",
            mfa_code=code,
        )


@pytest.mark.asyncio
async def test_consumed_totp_counter_is_rejected(db):
    user, secret = await _mfa_user(db)
    totp = pyotp.TOTP(secret)
    code = totp.now()
    counter = matching_totp_counter(secret, code)
    assert counter is not None

    user.mfa_last_totp_counter = counter
    await db.flush()

    assert not await consume_totp_code(
        db,
        user.id,
        code,
        expected_enabled=True,
    )


@pytest.mark.asyncio
async def test_invalid_totp_code_does_not_advance_counter(db):
    user, _secret = await _mfa_user(db)

    assert not await consume_totp_code(
        db,
        user.id,
        "not-a-code",
        expected_enabled=True,
    )
    assert user.mfa_last_totp_counter is None


@pytest.mark.asyncio
async def test_concurrent_totp_reuse_allows_only_one_session(
    async_session_factory,
):
    setup_session = async_session_factory()
    user, secret = _mfa_user_data()
    setup_session.add(user)
    await setup_session.commit()
    user_id = user.id
    await setup_session.close()

    first_session = async_session_factory()
    second_session = async_session_factory()
    observer_session = async_session_factory()
    second_task = None

    try:
        first_pid = await first_session.scalar(text("SELECT pg_backend_pid()"))
        await first_session.scalar(
            select(User)
            .where(User.id == user_id)
            .with_for_update()
        )
        second_pid = await second_session.scalar(text("SELECT pg_backend_pid()"))
        code = pyotp.TOTP(secret).now()
        second_task = asyncio.create_task(
            consume_totp_code(
                second_session,
                user_id,
                code,
                expected_enabled=True,
            )
        )

        async def wait_for_lock_contention():
            while True:
                blockers = await observer_session.scalar(
                    text("SELECT pg_blocking_pids(:pid)"),
                    {"pid": second_pid},
                )
                if blockers:
                    return blockers
                await asyncio.sleep(0.01)

        blockers = await asyncio.wait_for(
            wait_for_lock_contention(),
            timeout=5,
        )
        assert first_pid in blockers

        first_succeeded = await consume_totp_code(
            first_session,
            user_id,
            code,
            expected_enabled=True,
        )
        await first_session.commit()
        second_succeeded = await asyncio.wait_for(second_task, timeout=5)

        assert first_succeeded
        assert not second_succeeded
    finally:
        await first_session.rollback()
        if second_task is not None and not second_task.done():
            second_task.cancel()
            await asyncio.gather(second_task, return_exceptions=True)
        await second_session.rollback()
        await observer_session.rollback()
        await first_session.close()
        await second_session.close()
        await observer_session.close()

        cleanup_session = async_session_factory()
        await cleanup_session.execute(delete(User).where(User.id == user_id))
        await cleanup_session.commit()
        await cleanup_session.close()


def _mfa_user_data():
    secret = pyotp.random_base32()
    return (
        User(
            email=f"mfa-{uuid.uuid4()}@t.com",
            full_name="MFA Staff",
            hashed_password=hash_password("Str0ngPass1"),
            role=UserRole.DOCTOR,
            is_active=True,
            is_email_verified=True,
            mfa_enabled=True,
            mfa_secret=secret,
        ),
        secret,
    )
