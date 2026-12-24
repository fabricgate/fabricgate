"""Validated settings of the local bridge (``fabricgate bridge``).

Everything the command line supplies is checked here, before a socket is opened:
the upstream Jupyter URL, its credentials, the local port and the browser origins
that may talk to the bridge.
"""

from __future__ import annotations

import ipaddress
import math
import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from fabricgate.client.errors import FailureKind

DEFAULT_ALLOWED_ORIGIN = "https://fabricgate.dev"
DEFAULT_TIMEOUT = 30.0
PROTOCOL = "fabricgate-bridge/v1"

_DEFAULT_PORTS = {"http": 80, "https": 443}
_LOOPBACK_ORIGIN_HOSTS = frozenset({"localhost", "127.0.0.1"})
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOSTNAME = re.compile(rf"{_LABEL}(?:\.{_LABEL})*")
# Segments of letters, digits and . _ ~ - ; "." and ".." are not segments.
_BASE_PATH = re.compile(r"(?:/(?!\.{1,2}(?:/|$))[A-Za-z0-9._~-]+)*")
# Printable ASCII without space: safe to place in a request header as is.
_HEADER_SAFE = re.compile(r"[!-~]+")


class BridgeError(Exception):
    """A bridge failure, tagged with the failure kind the CLI maps to an exit code."""

    def __init__(self, message: str, kind: FailureKind) -> None:
        super().__init__(message)
        self.kind = kind


class BridgeConfigError(BridgeError):
    """A setting was refused before the bridge started (``FailureKind.INVALID``)."""

    def __init__(self, message: str) -> None:
        super().__init__(message, FailureKind.INVALID)


def _has_unsafe_chars(value: str) -> bool:
    return any(ch.isspace() or not ch.isprintable() for ch in value)


def _valid_host(host: str) -> bool:
    if ":" in host:  # an IPv6 literal (urlsplit removed the brackets)
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            return False
        return True
    return len(host) <= 253 and _HOSTNAME.fullmatch(host) is not None


def _authority(scheme: str, host: str, port: int) -> str:
    shown = f"[{host}]" if ":" in host else host
    return shown if port == _DEFAULT_PORTS[scheme] else f"{shown}:{port}"


@dataclass(frozen=True)
class Target:
    """The upstream Jupyter server: scheme, host, port and an optional base path."""

    scheme: str
    host: str
    port: int
    base_path: str = ""

    @property
    def secure(self) -> bool:
        return self.scheme == "https"

    @property
    def authority(self) -> str:
        """``host[:port]`` as sent in the upstream ``Host`` header (the default port is left out)."""
        return _authority(self.scheme, self.host, self.port)

    @property
    def origin(self) -> str:
        return f"{self.scheme}://{self.authority}"

    @property
    def base_url(self) -> str:
        return f"{self.origin}{self.base_path}"


def parse_target(url: str) -> Target:
    """Return the :class:`Target` for *url*, or raise :class:`BridgeConfigError`.

    Accepted: ``http://`` or ``https://``, a host, an optional port and an optional
    base path. Refused: any other scheme, a user name or password in the URL, a
    query or fragment, and whitespace or control characters anywhere.
    """
    if not url or _has_unsafe_chars(url):
        raise BridgeConfigError("--target must be a URL without whitespace or control characters")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise BridgeConfigError("--target is not a valid URL") from None
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS:
        raise BridgeConfigError("--target must start with http:// or https://")
    if "@" in parts.netloc:
        raise BridgeConfigError("--target must not contain credentials; use --token or --password")
    if "?" in url or "#" in url:
        raise BridgeConfigError("--target must not have a query or fragment")
    host = parts.hostname
    if not host or not _valid_host(host):
        raise BridgeConfigError("--target must name a valid host")
    if port == 0:
        raise BridgeConfigError("--target port must be between 1 and 65535")
    base_path = parts.path.rstrip("/")
    if _BASE_PATH.fullmatch(base_path) is None:
        raise BridgeConfigError("--target path may only contain letters, digits and . _ ~ - segments")
    return Target(scheme=scheme, host=host, port=port or _DEFAULT_PORTS[scheme], base_path=base_path)


def parse_allowed_origin(value: str) -> str:
    """Return *value* as the exact ``Origin`` a browser would send, or raise :class:`BridgeConfigError`.

    Accepted: ``https://host[:port]``, and ``http://localhost[:port]`` or
    ``http://127.0.0.1[:port]``. Refused: ``*``, ``null``, a path (a trailing ``/``
    included), a query, a fragment and credentials. The host is lowercased and a
    default port is dropped, as browsers serialize an origin.
    """
    shown = value if value.isprintable() else "(unprintable)"
    problem = f"--allow-origin {shown!r}"
    if not value or _has_unsafe_chars(value) or "*" in value or value.lower() == "null":
        raise BridgeConfigError(f"{problem}: must be one exact origin, not a wildcard or null")
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise BridgeConfigError(f"{problem}: not a valid origin") from None
    scheme = parts.scheme.lower()
    host = parts.hostname
    if scheme not in _DEFAULT_PORTS or not host or ":" in host or not _valid_host(host):
        raise BridgeConfigError(f"{problem}: must be https://host[:port] or a loopback http origin")
    if "@" in parts.netloc or parts.path or "?" in value or "#" in value:
        raise BridgeConfigError(f"{problem}: must not have credentials, a path, a query or a fragment")
    if scheme == "http" and host not in _LOOPBACK_ORIGIN_HOSTS:
        raise BridgeConfigError(f"{problem}: http is only allowed for localhost and 127.0.0.1")
    if port == 0:
        raise BridgeConfigError(f"{problem}: port must be between 1 and 65535")
    return f"{scheme}://{_authority(scheme, host, port or _DEFAULT_PORTS[scheme])}"


@dataclass(frozen=True)
class BridgeConfig:
    """Settings of one bridge process. The credentials are kept out of ``repr()``."""

    target: Target
    allowed_origins: tuple[str, ...] = (DEFAULT_ALLOWED_ORIGIN,)
    token: str | None = field(default=None, repr=False)
    password: str | None = field(default=None, repr=False)
    port: int = 0
    timeout: float = DEFAULT_TIMEOUT


def build_config(
    *,
    target: str,
    token: str | None = None,
    password: str | None = None,
    port: int = 0,
    allow_origins: tuple[str, ...] | list[str] = (),
    timeout: float = DEFAULT_TIMEOUT,
) -> BridgeConfig:
    """Validate the command-line values and return the :class:`BridgeConfig`.

    Raises :class:`BridgeConfigError` for the first value that is refused. An empty
    *token* or *password* counts as not given; an empty *allow_origins* means the
    default origin.
    """
    token = token or None
    password = password or None
    if token is not None and password is not None:
        raise BridgeConfigError("--token and --password cannot be used together")
    if token is not None and _HEADER_SAFE.fullmatch(token) is None:
        raise BridgeConfigError("--token must be printable ASCII without spaces")
    if password is not None and any(not ch.isprintable() for ch in password):
        raise BridgeConfigError("--password must not contain control characters")
    if not 0 <= port <= 65535:
        raise BridgeConfigError("--port must be 0 (any free port) or between 1 and 65535")
    if not math.isfinite(timeout) or timeout <= 0:
        raise BridgeConfigError("--timeout must be a positive number of seconds")
    origins = tuple(dict.fromkeys(parse_allowed_origin(origin) for origin in allow_origins))
    return BridgeConfig(
        target=parse_target(target),
        allowed_origins=origins or (DEFAULT_ALLOWED_ORIGIN,),
        token=token,
        password=password,
        port=port,
        timeout=timeout,
    )
