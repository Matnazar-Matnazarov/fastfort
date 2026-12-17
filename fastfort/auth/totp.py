"""Time-based one-time passwords (RFC 6238), from the standard library.

The second factor an authenticator app produces: a six-digit code derived from
a shared secret and the current thirty-second window. Nothing here needs a
dependency -- the algorithm is an HMAC-SHA1 over a counter and a dynamic
truncation, which `hmac` already does -- and adding one for forty lines of
arithmetic would be a supply-chain cost paid by every installation, including
the ones that never turn this on.

Three decisions worth knowing:

*One window either side is accepted.* Phones drift, and a code typed in the
last second of its window arrives in the next one. RFC 6238 recommends at most
one step of tolerance; more widens the guessing target for nothing.

*A code is good once.* `UsedCodes` remembers the last window each account
signed in with and refuses that window or an earlier one, so a code read over a
shoulder cannot be replayed in the ninety seconds it would otherwise stay valid.
It is per process; a deployment with several workers loses only that replay
window between workers, never the factor itself.

*The comparison is constant-time.* `hmac.compare_digest`, for the same reason
the session stamp uses it.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
import time
import unicodedata
from dataclasses import dataclass, field
from urllib.parse import quote, urlencode

__all__ = [
    "DIGITS",
    "PERIOD",
    "UsedCodes",
    "code_at",
    "new_secret",
    "normalise_code",
    "provisioning_uri",
    "qr_svg",
    "verify",
]

#: Every authenticator app's default, and the only values Google Authenticator
#: has ever honoured. A project that changed them would issue secrets half its
#: users' phones silently mis-read.
DIGITS = 6
PERIOD = 30

#: 160 bits, the length RFC 4226 recommends for HMAC-SHA1.
_SECRET_BYTES = 20


def new_secret() -> str:
    """A fresh secret, as the unpadded base32 every authenticator app reads."""
    return base64.b32encode(secrets.token_bytes(_SECRET_BYTES)).decode("ascii").rstrip("=")


def _key(secret: str) -> bytes:
    cleaned = secret.replace(" ", "").upper()
    return base64.b32decode(cleaned + "=" * (-len(cleaned) % 8))


def code_at(secret: str, counter: int) -> str:
    """The code for one thirty-second window, zero-padded to six digits."""
    digest = hmac.new(_key(secret), struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(value % 10**DIGITS).zfill(DIGITS)


def normalise_code(code: str) -> str:
    """What a person typed, without the spaces and dashes apps display.

    Authenticators show "123 456"; a code pasted from one keeps the space.
    Rejecting it would be correct and useless.

    Every decimal digit is read as the one it means, so "١٢٣٤٥٦" from an Arabic
    keyboard is 123456. Up to 1.3.5 this kept anything `isdigit()` accepted and
    compared it as typed: the Arabic-Indic digits failed `compare_digest` with a
    TypeError, which `verify` reads as a wrong code -- so a right code typed on
    the keyboard of one of the admin's own languages could never sign in. And
    `isdigit()` also admits "²", which is a digit to Unicode and no number.
    """
    return "".join(str(unicodedata.decimal(ch)) for ch in code if ch.isdecimal())


def verify(secret: str, code: str, *, now: float | None = None, drift: int = 1) -> int | None:
    """The window `code` belongs to, or None when it matches none of them.

    The window rather than a boolean, so a caller can refuse a replay with
    `UsedCodes`. A malformed secret is a non-match, not an exception: the page
    that asked has nothing better to say than "that code is not right".
    """
    typed = normalise_code(code)
    if len(typed) != DIGITS or not secret:
        return None
    current = int((time.time() if now is None else now) // PERIOD)
    try:
        for counter in range(current - drift, current + drift + 1):
            if hmac.compare_digest(code_at(secret, counter), typed):
                return counter
    except (ValueError, TypeError):
        return None
    return None


def provisioning_uri(secret: str, *, account: str, issuer: str) -> str:
    """The `otpauth://` address a QR code carries.

    The issuer appears twice, in the label and as a parameter, which is what
    the format's own documentation asks for: older apps read one, newer apps
    the other.
    """
    label = quote(f"{issuer}:{account}", safe="@:")
    query = urlencode(
        {"secret": secret, "issuer": issuer, "digits": DIGITS, "period": PERIOD},
        quote_via=quote,
    )
    return f"otpauth://totp/{label}?{query}"


def qr_svg(data: str) -> str:
    """The QR code for `data` as inline SVG, or `""` when `segno` is missing.

    Optional on purpose (`pip install fastfort[totp]`). A QR encoder is the one
    part of this feature that is real work to write, and the page is complete
    without it: the secret is printed beside it for typing in by hand, which
    every authenticator app offers.
    """
    try:
        import segno
    except ImportError:
        return ""
    qr = segno.make(data, error="m")
    # No XML declaration and no fixed size: it is inlined into the page and
    # sized by the stylesheet. Black on the white quiet zone the stylesheet
    # paints, so dark mode still scans: cameras read dark-on-light only.
    return str(qr.svg_inline(scale=4, border=2, dark="#000", light=None, omitsize=True))


@dataclass(slots=True)
class UsedCodes:
    """The last window each account signed in with, so no code works twice."""

    _last: dict[str, int] = field(default_factory=dict)
    #: Bounded so a long-running process does not keep one entry per account
    #: that ever signed in. Past this, the oldest entries go; an evicted entry
    #: only re-opens a replay window that has already closed.
    limit: int = 10_000

    def accept(self, account: str, counter: int) -> bool:
        """Record `counter` for `account`, refusing it if already spent."""
        if counter <= self._last.get(account, -1):
            return False
        self._last.pop(account, None)
        self._last[account] = counter
        while len(self._last) > self.limit:
            self._last.pop(next(iter(self._last)))
        return True
