"""Find a printer or its link by alias, refusing unknown names in words the user can act on."""
from errors import ToolError


def printer_id(printers, args):
    alias = args.get("printer")
    if alias not in printers:
        raise ToolError("Unknown printer. Valid names: " + ", ".join(sorted(printers)))
    return printers[alias]


def link_of(links, alias):
    if alias not in links:
        raise ToolError(f"Collegamento diretto con {alias} non disponibile")
    return links[alias]
