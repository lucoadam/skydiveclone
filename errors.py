"""Shared error types for the direct-command fast path."""

from __future__ import annotations


class AgentError(RuntimeError):
    """Error raised by a model loop or task runner."""


class DirectError(Exception):
    """A direct command matched but could not be completed safely."""


class LabelError(DirectError):
    """A visible-label lookup failed or was ambiguous."""
