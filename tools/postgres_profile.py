"""Explicit PostgreSQL tooling profile for live qualification processes."""
import os


def options():
    value = os.environ.get("RAMSQL_POSTGRES_COMPAT")
    if value is None:
        return []
    if value not in ("16", "18"):
        raise ValueError("RAMSQL_POSTGRES_COMPAT must be 16 or 18")
    return ["--postgres-compat", value]
