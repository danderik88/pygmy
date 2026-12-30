"""Motion math for Home and Move: the per-model envelopes, the planned move (pure). Sending commands stays in server.py."""
import math

from errors import ToolError


# Where the head and bed may go, per model, measured on the real printer with the user watching.
# safe: an XY with nothing under the nozzle, where Z may go down without asking (None: always ask).
# keep_out: (x0, y0, x1, y1) the head must never enter nor cross. first: the first move after homing.
ENVELOPES = {
    # A1, 2026-11-10: head at the left end stop, bed fully forward, nothing under the gantry.
    "A1": {"x": (-48, 256), "y": (0, 256), "z": (0, 256), "safe": {"x": -48, "y": 256}, "keep_out": None,
           "first": {"x": -48, "y": 256, "z": 10}},
    # P1S (Alpha), 2026-11-12: X/Y 0-256 free, the bed bottoms out past Z 250 (noise at 256). The front-left
    # 18x28 corner (Bambu's bed_exclude_area) is the filament cutter: the head hit the wall there. 2 mm margin.
    # The bed is always under the nozzle, so every Z descent asks. P1P has the same frame.
    "P1": {"x": (0, 256), "y": (0, 256), "z": (0, 250), "safe": None, "keep_out": (0, 0, 20, 30),
           "first": {"x": 128, "y": 128, "z": 10},
           # The bed moves in Z (CoreXY): the app names the buttons after the bed.
           "bed_z": True},
    # A1 mini, 2026-11-13: Orca profile 180x180x180, no bed_exclude_area, bed slinger.
    "A1M": {"x": (0, 180), "y": (0, 180), "z": (0, 180), "safe": None, "keep_out": None,
            "first": {"x": 90, "y": 90, "z": 10}},
    # H2D, 2026-11-30, from Bambu Studio's "Bambu Lab H2D 0.4 nozzle" profile, no test on the printer:
    # extruder_printable_area left 0-325, right 25-350 (Y 0-320), heights 320/325. X is the span both nozzles
    # reach and Z the lower height, so a move is safe whichever nozzle is active. wrapping_exclude_area
    # (145-256, 310-326) is kept out with a 2 mm margin. CoreXY: the bed moves in Z and is always under the nozzle.
    # ponytail: profile-derived; Expert stays locked (not in TESTED_MODELS) until PYGMY_EXPERT_MODELS=O1D on a real H2D.
    "H2D": {"x": (25, 325), "y": (0, 320), "z": (0, 320), "safe": None, "keep_out": (143, 308, 258, 320),
            "first": {"x": 175, "y": 160, "z": 10}, "bed_z": True},
}


MODEL_ENVELOPE = {"N2S": "A1", "N1": "A1M", "C11": "P1", "C12": "P1", "O1D": "H2D"}


# Envelopes whose home_flag bits (X, Y, Z) are verified: there homed comes from the printer, not from Pygmy.
HOME_FLAG_ENVELOPES = {"P1"}


MOTION_BLOCKED = ("RUNNING", "PAUSE", "PREPARE", "SLICING")


HOME_GCODE = {"xy": "G28 X", "all": "G28"}


HOME_GCODE_KLIPPER = {"xy": "G28 X Y", "all": "G28"}  # `G28 X` alone is the Bambu quirk, not Klipper


# Feed rates, mm/min: the move duration the busy guard waits for follows from these.
XY_FEED, Z_FEED = 3000, 600


def crosses(start, end, box):
    """True if the straight XY move start -> end touches box (x0, y0, x1, y1) (Liang-Barsky)."""
    (x0, y0), (x1, y1) = start, end
    t0, t1, dx, dy = 0.0, 1.0, x1 - x0, y1 - y0
    for p, q in ((-dx, x0 - box[0]), (dx, box[2] - x0), (-dy, y0 - box[1]), (dy, box[3] - y0)):
        if p == 0:
            if q < 0:
                return False
        else:
            t = q / p
            if p < 0:
                t0 = max(t0, t)
            else:
                t1 = min(t1, t)
            if t0 > t1:
                return False
    return True


def mm(value):
    return f"{value:.3f}".rstrip("0").rstrip(".")


def plan_move(state, args, confirmed, env=None, plate=False):
    """G-code lines, the position after them and the seconds they take. Order: Z up, then X/Y, then Z down."""
    if not state["homed"]:
        raise ToolError("Assi non azzerati: fai prima prepare_home con axes='all'")
    target = {}
    for axis in "xyz":
        low, high = env[axis]
        value = args.get(axis)
        if value is None:
            continue
        if type(value) not in (int, float) or not low <= value <= high:
            raise ToolError(f"{axis} deve essere un numero tra {low} e {high} mm")
        target[axis] = value
    if not target:
        raise ToolError("Indica almeno un asse: x, y o z")
    if target.get("z", 1) < 1:
        raise ToolError("Z sotto 1 mm: Pygmy non scende così vicino al piatto")
    pos = state["pos"]
    if None in pos.values() and len(target) < 3:
        raise ToolError("Posizione non nota: il primo movimento dopo l'azzeramento deve dare x, y e z")
    after = {**pos, **target}
    z, current = target.get("z"), pos["z"]
    # Unknown Z (first move after homing): move Z first, and still require confirmation.
    up = z is not None and (current is None or z > current)
    down = z is not None and current is not None and z < current
    if current is None and not confirmed:
        raise ToolError("Primo movimento dopo l'azzeramento: Z non nota, usa prepare_move e confirm_move")
    moves_xy = "x" in target or "y" in target
    # X/Y run at the raised Z when Z goes up first, else at the current Z (also on the first move, Z unknown).
    if moves_xy and ((z if up else current) is None or (z if up else current) < 10):
        raise ToolError("Alza Z ad almeno 10 mm prima di muovere X/Y")
    if moves_xy and plate and not confirmed:
        raise ToolError("Piatto non liberato: muovere X/Y richiede prepare_move e confirm_move")
    box = env["keep_out"]
    if box:
        start = (pos["x"], pos["y"]) if None not in (pos["x"], pos["y"]) else None
        # Unknown start = just homed, head at the centre: from there no straight move reaches the corner box
        # without ending in it, so the end point is enough.
        if crosses(start or (after["x"], after["y"]), (after["x"], after["y"]), box):
            raise ToolError("Movimento nella zona del taglierino (angolo davanti a sinistra): rifiutato")
    safe = env["safe"]
    if down and not confirmed and (safe is None or (after["x"], after["y"]) != (safe["x"], safe["y"])):
        raise ToolError("Discesa di Z fuori dalla posa sicura: usa prepare_move e confirm_move")
    lines = ["G90", "G21"] + ([f"G1 Z{mm(z)} F600"] if up else [])
    xy = " ".join(f"{axis.upper()}{mm(target[axis])}" for axis in "xy" if axis in target)
    lines += ([f"G1 {xy} F3000"] if xy else []) + ([f"G1 Z{mm(z)} F600"] if down else [])
    xy_len = math.hypot(after["x"] - pos["x"], after["y"] - pos["y"]) if None not in (pos["x"], pos["y"]) else 0
    z_len = abs(after["z"] - pos["z"]) if None not in (pos["z"], after["z"]) else 0
    return lines, after, xy_len / (XY_FEED / 60) + z_len / (Z_FEED / 60)


def axes_params(args):
    return {axis: args[axis] for axis in "xyz" if args.get(axis) is not None}


def parked(s):
    """A state in which the printer is not moving: the opposite of MOTION_BLOCKED."""
    return s is not None and s not in MOTION_BLOCKED
