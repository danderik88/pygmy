"""Errors shared by all the modules (no imports, so no cycles)."""


class ToolError(Exception):
    """Message safe to show to the agent."""
