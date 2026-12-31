"""Find a printer or its link by alias, refusing unknown names in words the user can act on."""
from errors import ToolError
from moonraker_link import MoonrakerLink


def printer_id(printers, args):
    alias = args.get("printer")
    if alias not in printers:
        raise ToolError("Unknown printer. Valid names: " + ", ".join(sorted(printers)))
    return printers[alias]


def alias_of(printers, pid):
    return next(alias for alias, known in printers.items() if known == pid)


def link_of(links, alias):
    if alias not in links:
        raise ToolError(f"Collegamento diretto con {alias} non disponibile")
    return links[alias]


def read_status(links, alias):
    """What the printer reports now."""
    return link_of(links, alias).snapshot()


def is_bambu(links, alias):
    return not isinstance(links.get(alias), MoonrakerLink)  # no link yet (or in tests): not Klipper
