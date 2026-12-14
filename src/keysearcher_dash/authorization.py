"""Shared syntax handling for worker bearer authorization.

Authentication and pre-authentication abuse controls must classify the HTTP
scheme identically. This module parses only the header framing; credential
validation and digesting remain owned by the worker transport.
"""


def bearer_credential(authorization: str) -> str | None:
    """Return the bearer value when the header has the accepted wire syntax."""

    scheme, separator, value = authorization.partition(" ")
    if separator != " " or scheme.lower() != "bearer":
        return None
    return value
