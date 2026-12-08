"""TOTP-based multi-factor authentication helpers.

Uses pyotp for the standard TOTP algorithm (compatible with Google
Authenticator, Authy, 1Password, etc.) and qrcode to render the enrollment QR.
"""

import base64
import hmac
from datetime import datetime, timezone
from io import BytesIO

import pyotp
import qrcode

ISSUER = "HelpDoctor"


def generate_secret() -> str:
    return pyotp.random_base32()


def provisioning_uri(secret: str, account_name: str) -> str:
    return pyotp.TOTP(secret).provisioning_uri(
        name=account_name,
        issuer_name=ISSUER,
    )


def verify_code(secret: str, code: str) -> bool:
    return matching_totp_counter(secret, code) is not None


def matching_totp_counter(
    secret: str,
    code: str,
    *,
    for_time: datetime | None = None,
) -> int | None:
    """Return the newest counter matching a code within the accepted window."""
    if not secret or not code:
        return None

    totp = pyotp.TOTP(secret)
    submitted_code = code.strip()
    if (
        len(submitted_code) != totp.digits
        or not submitted_code.isascii()
        or not submitted_code.isdigit()
    ):
        return None

    current_counter = totp.timecode(for_time or datetime.now(timezone.utc))
    for offset in (1, 0, -1):
        counter = current_counter + offset
        expected_code = totp.generate_otp(counter)
        if hmac.compare_digest(expected_code, submitted_code):
            return counter

    return None


def qr_data_uri(uri: str) -> str:
    """Return a data: URI PNG of the provisioning URI for inline display."""
    img = qrcode.make(uri)
    buf = BytesIO()
    img.save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode()
    return f"data:image/png;base64,{b64}"
