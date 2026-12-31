"""JSON-RPC, the MCP side of the server: one message in, one answer out."""
import json
import urllib.parse

from core.schema import as_text
from errors import ToolError

DEFAULT_PROTOCOL = "2025-06-18"


def visible_tools(app):
    return {name: tool for name, tool in app.tools.items() if app.cfg.get("control") or not tool[3]}


def rpc_result(req_id, result):
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def rpc_error(req_id, code, message):
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def call_tool(app, req_id, params):
    entry = visible_tools(app).get(params.get("name"))
    if entry is None and getattr(app.app_call, "on", False):
        entry = app.app_tools.get(params.get("name"))
    if entry is None:
        return rpc_error(req_id, -32602, "Tool sconosciuto")
    args = params.get("arguments")
    required = entry[2].get("required", ["printer"])  # app tools declare no schema but do take printer
    if not isinstance(args, dict) or ("printer" in required and not isinstance(args.get("printer"), str)):
        return rpc_error(req_id, -32602, "Argomento printer mancante")
    try:
        return rpc_result(req_id, {"content": entry[0](args), "isError": False})
    except ToolError as err:
        return rpc_result(req_id, {"content": as_text({"errore": str(err)}), "isError": True})


def dispatch(app, msg):
    """Return the JSON-RPC response, or None for a notification."""
    if not isinstance(msg, dict) or not isinstance(msg.get("method"), str):
        return rpc_error(None, -32600, "Richiesta non valida")
    if "id" not in msg:
        return None
    req_id, method = msg["id"], msg["method"]
    params = msg.get("params")
    params = params if isinstance(params, dict) else {}
    if method == "initialize":
        return rpc_result(req_id, {
            "protocolVersion": params.get("protocolVersion", DEFAULT_PROTOCOL),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "pygmy-mcp", "version": "0.3.0"},
        })
    if method == "ping":
        return rpc_result(req_id, {})
    if method == "tools/list":
        tools = [{"name": n, "description": t[1], "inputSchema": t[2]} for n, t in visible_tools(app).items()]
        return rpc_result(req_id, {"tools": tools})
    if method == "tools/call":
        return call_tool(app, req_id, params)
    return rpc_error(req_id, -32601, "Metodo non supportato")


def parse_model_put(path):
    """Split /model/<printer>/<file name>[?engine=&slot=&choices=]; no query keeps the plain upload (?draft=1: routes.put_model)."""
    raw_path, _, query = path.partition("?")
    alias, _, name = urllib.parse.unquote(raw_path.removeprefix("/model/")).partition("/")
    q = urllib.parse.parse_qs(query)
    engine = (q.get("engine") or [None])[0]
    slot = (q.get("slot") or [None])[0]
    choices = (q.get("choices") or [None])[0]
    if choices is not None:
        try:
            choices = json.loads(choices)
        except ValueError:
            raise ToolError("choices deve essere un oggetto") from None
        if not isinstance(choices, dict):
            raise ToolError("choices deve essere un oggetto")
    return alias, name, engine, slot, choices
