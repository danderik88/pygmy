"""The tool registry: `@tool(...)` on a function declares an MCP tool, `build_tables()` makes the lookup tables.

A `tools/*.py` module owns a Registry and its functions take the App first: `fn(app, args)`. A server takes the
module in with `include()`, which binds them to its own App, so a module never imports the server.
"""
import functools


def bind(fn, get_app):
    """`fn(app, ...)` as `fn(...)`. The app is looked up at each call, because the test kit swaps it."""
    @functools.wraps(fn)
    def bound(*args, **kwargs):
        return fn(get_app(), *args, **kwargs)
    return bound


class Registry:
    """The tools of one module. The tests load server.py under two module names, so each server owns its own."""

    def __init__(self):
        self._agent, self._app = {}, {}

    def tool(self, name, description, schema=None, control=False, app_only=False):
        """Register the decorated function, unchanged. Stack it to serve one function to agents and to the app.

        control: agents see it only in control mode. app_only: never listed, reached only with the app header.
        """
        table = self._app if app_only else self._agent
        if schema is None and not app_only:
            raise ValueError(f"tool {name}: agents need a schema")

        def register(fn):
            if name in table:
                raise ValueError(f"tool {name} is already registered")
            table[name] = (fn, description, {} if schema is None else schema, control)
            return fn
        return register

    def include(self, other, get_app):
        """Take in the tools of a `tools/*.py` module, bound to this server's App; `other` is left as it is."""
        bound = {}  # one wrapper per function: a tool in both tables stays the same function
        for mine, theirs in ((self._agent, other._agent), (self._app, other._app)):
            for name, (fn, *rest) in theirs.items():
                if name in mine:
                    raise ValueError(f"tool {name} is already registered")
                mine[name] = (bound.setdefault(fn, bind(fn, get_app)), *rest)

    def build_tables(self, order=(), app_order=()):
        """(TOOLS, APP_TOOLS), each `name -> (fn, description, schema, control)`: `order` first, then the rest as declared."""
        return _ordered(self._agent, order), _ordered(self._app, app_order)


def _ordered(table, order):
    unknown = [name for name in order if name not in table]
    if unknown:
        raise ValueError(f"ordered but not registered: {', '.join(unknown)}")
    return {name: table[name] for name in (*order, *table)}
