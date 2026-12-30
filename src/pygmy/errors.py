"""Errors shared by server.py and the modules split out of it (no imports, so no cycles)."""


class ToolError(Exception):
    """Message safe to show to the agent."""
