"""Stable error categories for diagnostics and future UI notifications."""

from __future__ import annotations


__all__ = [
    "AuthenticationError",
    "CameraError",
    "DependencyError",
    "KobraError",
    "NetworkError",
    "PayloadError",
    "classify_error",
]


class KobraError(Exception):
    """Base class for expected application failures."""


class DependencyError(KobraError):
    """An optional runtime dependency is unavailable."""


class AuthenticationError(KobraError):
    """A credential or token was rejected."""


class NetworkError(KobraError):
    """A transport or connection operation failed."""


class PayloadError(KobraError):
    """A remote payload could not be normalized safely."""


class CameraError(KobraError):
    """The local camera process or frame stream failed."""


def classify_error(error: BaseException, *, cloud: bool = False) -> KobraError:
    """Map adapter exceptions to stable application-level categories."""
    if isinstance(error, KobraError):
        return error
    if isinstance(error, (OSError, TimeoutError)):
        return NetworkError(str(error))
    if cloud and "token" in str(error).lower():
        return AuthenticationError(str(error))
    return KobraError(str(error))
