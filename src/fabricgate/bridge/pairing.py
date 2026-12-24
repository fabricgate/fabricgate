"""Pairing code, browser session token and single-use WebSocket tickets.

All three are compared in constant time. The pairing code works once; after it is
used, or after ``MAX_PAIRING_FAILURES`` wrong codes, the bridge must be restarted
to pair again.
"""

from __future__ import annotations

import hmac
import secrets
import time
from collections.abc import Callable
from enum import StrEnum

MAX_PAIRING_FAILURES = 5
TICKET_TTL_SECONDS = 30
MAX_PENDING_TICKETS = 32

# 32 symbols without the look-alikes 0/O and 1/I: 8 of them carry 40 bits.
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_CODE_LENGTH = 8


class PairingRefusal(StrEnum):
    INVALID_CODE = "invalid_code"
    ALREADY_PAIRED = "already_paired"
    LOCKED = "pairing_locked"


class PairingRefusedError(Exception):
    def __init__(self, reason: PairingRefusal) -> None:
        super().__init__(reason.value)
        self.reason = reason


def _equal(left: str, right: str) -> bool:
    # JSON can carry a lone surrogate ("\ud800"), which plain UTF-8 refuses to encode.
    return hmac.compare_digest(left.encode("utf-8", "surrogatepass"), right.encode("utf-8", "surrogatepass"))


def _generate_code() -> str:
    symbols = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(_CODE_LENGTH))
    return f"{symbols[:4]}-{symbols[4:]}"


class PairingState:
    """The secrets of one bridge process. *clock* is a monotonic clock in seconds."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._code: str | None = _generate_code()
        self._failures = 0
        self._session_token: str | None = None
        self._tickets: dict[str, tuple[str, float]] = {}

    @property
    def code(self) -> str | None:
        """The pairing code to show the user once, or ``None`` after it was used."""
        return self._code

    @property
    def paired(self) -> bool:
        return self._session_token is not None

    def pair(self, candidate: str) -> str:
        """Exchange the pairing code for the session token, or raise :class:`PairingRefusedError`.

        Letter case, surrounding whitespace and the hyphen in *candidate* are ignored.
        """
        if self._session_token is not None or self._code is None:
            raise PairingRefusedError(PairingRefusal.ALREADY_PAIRED)
        if self._failures >= MAX_PAIRING_FAILURES:
            raise PairingRefusedError(PairingRefusal.LOCKED)
        normalized = candidate.strip().upper().replace("-", "")
        if not _equal(normalized, self._code.replace("-", "")):
            self._failures += 1
            raise PairingRefusedError(PairingRefusal.INVALID_CODE)
        self._code = None
        self._session_token = secrets.token_urlsafe(32)
        return self._session_token

    def check_authorization(self, header: str | None) -> bool:
        """Whether *header* is ``Bearer <session token>``."""
        if header is None or self._session_token is None:
            return False
        scheme, _, credentials = header.partition(" ")
        return scheme.lower() == "bearer" and _equal(credentials.strip(), self._session_token)

    def issue_ticket(self, kernel_id: str) -> str:
        """Return a ticket that opens one WebSocket to *kernel_id* within ``TICKET_TTL_SECONDS``."""
        now = self._clock()
        self._tickets = {t: entry for t, entry in self._tickets.items() if entry[1] > now}
        while len(self._tickets) >= MAX_PENDING_TICKETS:
            del self._tickets[next(iter(self._tickets))]  # the oldest
        ticket = secrets.token_urlsafe(32)
        self._tickets[ticket] = (kernel_id, now + TICKET_TTL_SECONDS)
        return ticket

    def consume_ticket(self, ticket: str, kernel_id: str) -> bool:
        """Use up *ticket*; return whether it was issued for *kernel_id* and has not expired.

        A ticket presented for the wrong kernel or too late is used up as well.
        """
        found: str | None = None
        for known in self._tickets:
            if _equal(known, ticket):
                found = known
        if found is None:
            return False
        ticket_kernel, expires_at = self._tickets.pop(found)
        return _equal(ticket_kernel, kernel_id) and self._clock() <= expires_at
