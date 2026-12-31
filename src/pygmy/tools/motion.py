"""Moving the axes: home, move, jog, motors off. The planned move and the measured limits are pure code in `motion.py`.

A photo of the plate and a confirm token come first for whatever may touch it. The printers' answers are not awaited:
sent is the outcome.
"""
from core import commands
from core.lookup import link_of, printer_id, read_status
from core.registry import Registry
from core.schema import CONFIRM_RULE, HOME_AXES, HOME_AXES_KLIPPER, KEY, TOKEN, as_text, optional_axes, schema
from errors import ToolError
from moonraker_link import MoonrakerLink
from motion import HOME_FLAG_ENVELOPES, HOME_GCODE, HOME_GCODE_KLIPPER, MOTION_BLOCKED, XY_FEED, Z_FEED, axes_params, mm, parked, plan_move
from tools.camera import shot_parts
from tools.print_start import plate_clear_pending
from tools.printers import envelope_name_of, envelope_of

registry = Registry()


# --- Where the axes are and where they may go ---

def home_gcode(app, alias, axes):
    """The G-code that homes `axes` on this printer."""
    return (HOME_GCODE_KLIPPER if isinstance(app.links.get(alias), MoonrakerLink) else HOME_GCODE)[axes]


def axes_of(app, alias, raw=None):
    """Axes state, reset whenever the link has dropped since it was written. Read the status first."""
    drops = link_of(app.links, alias).drops
    state = app.axes.get(alias)
    if state is None or state["drops"] != drops:
        state = app.axes[alias] = {"homed": False, "pos": dict.fromkeys("xyz"), "drops": drops}
    if raw is None:
        raw = read_status(app.links, alias)
    name = envelope_name_of(app, alias)
    if name == "KLIPPER":
        # The printer knows: homed_axes is "" until G28, and the position is real only when all three are homed.
        axes = raw.get("axes") or {}
        state["homed"] = set("xyz") <= set(axes.get("homed") or "")
        pos = axes.get("pos") or []
        known = state["homed"] and len(pos) >= 3 and None not in pos[:3]
        # pos known from the printer: the first move can name any single axis, Z is not a guess.
        state["pos"] = {axis: round(pos[i], 2) for i, axis in enumerate("xyz")} if known else dict.fromkeys("xyz")
    elif name in HOME_FLAG_ENVELOPES:
        # The printer knows: bits off mean motors released, so the position is lost exactly like on a drop.
        flag = raw.get("home_flag")
        state["homed"] = isinstance(flag, int) and (flag & 7) == 7
        if not state["homed"]:
            state["pos"] = dict.fromkeys("xyz")
    return state


def motion_measured(app, alias):
    return envelope_of(app, alias) is not None


def motion_ready(app, name, alias):
    if not motion_measured(app, alias):
        # The A1's safe pose (X -48) would drive a P1's head into the frame.
        raise ToolError(f"{alias}: movimenti non ancora verificati su questo modello")
    commands.assert_unlocked(app, alias)
    raw = read_status(app.links, alias)
    if raw.get("connected") is not True:
        raise ToolError(f"{alias} non connessa: movimento rifiutato")
    if raw.get("state") in MOTION_BLOCKED or raw.get("state") is None:
        raise ToolError(f"{alias} nello stato {raw.get('state')}: niente movimenti durante una stampa")
    state = axes_of(app, alias, raw)
    if app.clock() < state.get("busy_until", 0):
        raise ToolError("Movimento precedente ancora in corso")
    return state, raw


def plate_unclear(app, alias, raw):
    """The plate is not marked clear: moving X/Y or homing all would touch it."""
    return plate_clear_pending(app, alias)


# --- Home and move, with a photo and a token ---

def run_motion(app, name, args, action, params=None, confirmed=False):
    """Send one homing or move. `params` is None when the token carries it. Sent is the outcome: QoS 0, no echo to wait for."""
    printer_id(app.cfg["printers"], args)
    alias, key = args["printer"], args.get("idempotency_key")
    if not (isinstance(key, str) and 8 <= len(key) <= 128):
        raise ToolError("idempotency_key mancante: stringa di 8-128 caratteri")
    with app.command_lock:
        previous = commands.replay_of(app, key, alias, action, params)
        if previous:
            if previous["outcome"] != "sent":
                raise ToolError(f"{action} su {alias}: {previous['outcome']}, {previous['detail']}")
            return as_text(previous)
        state, raw = motion_ready(app, name, alias)
        if params is None:
            params = commands.consume_token(app, args.get("token"), alias, action)
        plate = plate_unclear(app, alias, raw)
        if action == "home":
            if params["axes"] == "all" and plate:
                raise ToolError("Piatto da liberare: l'azzeramento di Z tocca il piatto. "
                                "Premi Plate is clear o fai solo Home XY")
            lines, after, seconds = [home_gcode(app, alias, params["axes"])], dict.fromkeys("xyz"), 0
        else:
            lines, after, seconds = plan_move(state, params, confirmed, envelope_of(app, alias), plate)
        text = "\n".join(lines)
        sent = link_of(app.links, alias).gcode(text)
        with app.db:
            commands.save(app, key, alias, action, params, "sent" if sent else "not_sent", text)
        if not sent:
            raise ToolError("Comando non partito: nessun reinvio automatico, riprova con una chiave nuova")
        state["pos"] = after
        if action == "home" and params["axes"] == "all":
            state["homed"] = True
        if action == "move":  # one move at a time, until the head has had the time to get there
            state["busy_until"] = app.clock() + seconds + 0.5
        return as_text({"printer": alias, "action": action, "outcome": "sent", "detail": text})


@registry.tool("prepare_home",
               "Prepara l'azzeramento assi con la foto del piatto: giudica la foto prima di confermare. Mai durante una stampa." + CONFIRM_RULE,
               schema(**HOME_AXES),
               control=True)
def tool_prepare_home(app, args):
    pid = printer_id(app.cfg["printers"], args)
    alias, axes = args["printer"], args.get("axes")
    with app.command_lock:
        _, raw = motion_ready(app, "prepare_home", alias)
        if axes not in HOME_GCODE:
            raise ToolError("axes deve essere xy o all")
        if axes == "all" and plate_unclear(app, alias, raw):
            raise ToolError("Piatto da liberare: l'azzeramento di Z tocca il piatto. "
                            "Premi Plate is clear o fai solo Home XY")
        summary = (
            f"Azzeramento {axes} su {alias}: '{home_gcode(app, alias, axes)}'. Claude deve giudicare la foto prima di confermare. "
            "axes='xy' azzera solo X e Y, Z non si muove, il piatto scorre nel telaio e mostra oggetti nascosti. "
            "axes='all' esegue 'G28': Z tasta il piatto, che deve essere libero."
        )
        parts, photo = shot_parts(app, pid)
        return parts + commands.issue_token(app, alias, "home", {"axes": axes}, summary, **photo)


@registry.tool("confirm_home", "Esegue l'azzeramento preparato." + CONFIRM_RULE, schema(**TOKEN, **KEY), control=True)
def tool_confirm_home(app, args):
    return run_motion(app, "confirm_home", args, "home")


@registry.tool("move",
               f"Sposta gli assi in mm assoluti, solo dopo azzeramento completo. Z scende libera solo nella posa sicura X-48 Y256, altrimenti prepare_move e confirm_move.",
               optional_axes(**KEY),
               control=True)
def tool_move(app, args):
    return run_motion(app, "move", args, "move", axes_params(args))


@registry.tool("prepare_move",
               "Prepara un movimento assi con la foto del piatto, anche con discesa di Z." + CONFIRM_RULE,
               optional_axes(),
               control=True)
def tool_prepare_move(app, args):
    pid = printer_id(app.cfg["printers"], args)
    alias, params = args["printer"], axes_params(args)
    with app.command_lock:
        state, raw = motion_ready(app, "prepare_move", alias)
        lines = plan_move(state, params, confirmed=True, env=envelope_of(app, alias),
                          plate=plate_unclear(app, alias, raw))[0]
        summary = f"Movimento su {alias}: {'; '.join(lines)}. Guarda la foto prima di confermare."
        parts, photo = shot_parts(app, pid)
        return parts + commands.issue_token(app, alias, "move", params, summary, **photo)


@registry.tool("confirm_move", "Esegue il movimento preparato." + CONFIRM_RULE, schema(**TOKEN, **KEY), control=True)
def tool_confirm_move(app, args):
    return run_motion(app, "confirm_move", args, "move", confirmed=True)


# --- Klipper: direct jog, home and motors off ---

# Jog: relative moves on a Klipper printer, which reports its own position. The app's buttons.
JOG_FEED = {"x": XY_FEED, "y": XY_FEED, "z": Z_FEED}


@registry.tool("jog",
               "Movimento relativo in mm su una stampante Klipper, un asse alla volta, al massimo 100 mm. Solo con l'asse azzerato.",
               schema(axis={"type": "string", "enum": ["x", "y", "z"]}, distance={"type": "number", "description": "Millimetri, da -100 a 100: positivo avanti/su, negativo indietro/giu'"}, **KEY),
               control=True)
def tool_jog(app, args):
    printer_id(app.cfg["printers"], args)
    alias, key = args["printer"], args.get("idempotency_key")
    axis, distance = args.get("axis"), args.get("distance")
    if envelope_name_of(app, alias) != "KLIPPER":
        raise ToolError("jog solo per stampanti Klipper")
    if axis not in JOG_FEED:
        raise ToolError("axis deve essere x, y o z")
    if type(distance) not in (int, float) or not -100 <= distance <= 100:
        raise ToolError("distance deve essere un numero tra -100 e 100 mm")
    if not (isinstance(key, str) and 8 <= len(key) <= 128):
        raise ToolError("idempotency_key mancante: stringa di 8-128 caratteri")
    params = {"axis": axis, "distance": distance}
    with app.command_lock:
        previous = commands.replay_of(app, key, alias, "jog", params)
        if previous:
            if previous["outcome"] != "sent":
                raise ToolError(f"jog su {alias}: {previous['outcome']}, {previous['detail']}")
            return as_text(previous)
        commands.assert_unlocked(app, alias)
        raw = read_status(app.links, alias)
        if raw.get("connected") is not True:
            raise ToolError(f"{alias} non connessa: movimento rifiutato")
        if raw.get("state") in MOTION_BLOCKED or raw.get("state") is None:
            raise ToolError(f"{alias} nello stato {raw.get('state')}: niente movimenti durante una stampa")
        state = axes_of(app, alias, raw)
        if app.clock() < state.get("busy_until", 0):
            raise ToolError("Movimento precedente ancora in corso")
        live = raw.get("axes") or {}
        if axis not in set(live.get("homed") or ""):
            raise ToolError(f"Asse {axis.upper()} non azzerato: fai Home")
        pos = live.get("pos") or []
        current = pos["xyz".index(axis)] if "xyz".index(axis) < len(pos) else 0
        target = (current if type(current) in (int, float) else 0) + distance
        if axis == "z" and target < 1:
            raise ToolError("Z sotto 1 mm: Pygmy non scende cosi vicino al piatto")
        low, high = envelope_of(app, alias)[axis]
        if not low <= target <= high:
            raise ToolError(f"{axis.upper()} fuori area: il limite e' {low} - {high} mm")
        feed = JOG_FEED[axis]
        text = f"G91\nG1 {axis.upper()}{mm(distance)} F{feed}\nG90"
        sent = link_of(app.links, alias).gcode(text)
        with app.db:
            commands.save(app, key, alias, "jog", params, "sent" if sent else "not_sent", text)
        if not sent:
            raise ToolError("Comando non partito: nessun reinvio automatico, riprova con una chiave nuova")
        state["busy_until"] = app.clock() + abs(distance) / (feed / 60) + 0.5
        return as_text({"printer": alias, "action": "jog", "outcome": "sent", "detail": text})


@registry.tool("home",
               "Azzeramento diretto su una stampante Klipper, senza foto: 'G28 X Y' o 'G28'. Mai durante una stampa.",
               schema(**HOME_AXES_KLIPPER, **KEY),
               control=True)
def tool_home(app, args):
    """Direct homing on a Klipper printer: no photo token, the app's tap is the human yes."""
    printer_id(app.cfg["printers"], args)
    alias, key = args["printer"], args.get("idempotency_key")
    axes = args.get("axes")
    if envelope_name_of(app, alias) != "KLIPPER":
        raise ToolError("home solo per stampanti Klipper")
    if axes not in HOME_GCODE:
        raise ToolError("axes deve essere xy o all")
    params = {"axes": axes}
    with app.command_lock:
        previous = commands.replay_of(app, key, alias, "home", params)
        if previous:
            if previous["outcome"] != "sent":
                raise ToolError(f"home su {alias}: {previous['outcome']}, {previous['detail']}")
            return as_text(previous)
        _, raw = motion_ready(app, "home", alias)
        if axes == "all" and plate_unclear(app, alias, raw):
            raise ToolError("Piatto da liberare: l'azzeramento di Z tocca il piatto. "
                            "Premi Plate is clear o fai solo Home XY")
        text = home_gcode(app, alias, axes)
        sent = link_of(app.links, alias).gcode(text)
        with app.db:
            commands.save(app, key, alias, "home", params, "sent" if sent else "not_sent", text)
        if not sent:
            raise ToolError("Comando non partito: nessun reinvio automatico, riprova con una chiave nuova")
        return as_text({"printer": alias, "action": "home", "outcome": "sent", "detail": text})


@registry.tool("motors_off",
               "Rilascia i motori di una stampante Klipper (M84): la posizione va persa e serve un nuovo Home. Mai durante una stampa.",
               schema(**KEY),
               control=True)
def tool_motors_off(app, args):
    printer_id(app.cfg["printers"], args)
    alias = args["printer"]
    if envelope_name_of(app, alias) != "KLIPPER":
        raise ToolError("motors_off solo per stampanti Klipper")
    def send(_):
        return link_of(app.links, alias).gcode("M84"), "M84"
    return commands.run_direct(app, "motors_off", args, "motors_off", {}, parked, send,
                                 after_sent=lambda name: app.axes.pop(name, None))
