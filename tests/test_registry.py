"""Tools register themselves with @tool; the tables, their order and who sees what stay fixed."""
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from testkit import ROOT, installed, make_app, server  # noqa: E402
from core.registry import Registry  # noqa: E402
from core.tool_order import APP_TOOL_ORDER, TOOL_ORDER  # noqa: E402
from tools import status  # noqa: E402

OPEN_TOOLS = ["status", "list_printers", "printer_info", "camera_snapshot", "plate_photo", "hms_diagnose", "error_log",
              "print_objects", "ready_files", "printer_files", "queue_list", "print_requests"]


def listed(control):
    with installed(make_app(cfg={"printers": {}, "tokens": {}, "control": control})):
        reply = server.dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    return reply["result"]["tools"]


class RegistryTest(unittest.TestCase):
    def setUp(self):
        self.registry = Registry()

    def add(self, name, **options):
        return self.registry.tool(name, "text", {"type": "object"}, **options)(lambda args: name)

    def test_include_binds_to_the_current_app(self):
        """Two servers take in the same tools module, each with its own App (the tests load server.py twice)."""
        module, other = Registry(), Registry()
        module.tool("x", "text", {"type": "object"}, control=True)(lambda app, args: (app, args))
        module.tool("x", "", app_only=True)(lambda app, args: app)
        current = ["first"]
        self.registry.include(module, lambda: current[0])
        other.include(module, lambda: "second")
        tools, app_tools = self.registry.build_tables()
        self.assertEqual(tools["x"][1:], ("text", {"type": "object"}, True))
        self.assertEqual((tools["x"][0]("a"), app_tools["x"][0]("a")), (("first", "a"), "first"))
        current[0] = "swapped"
        self.assertEqual(app_tools["x"][0]("a"), "swapped")
        self.assertEqual(other.build_tables()[1]["x"][0]("a"), "second")
        with self.assertRaisesRegex(ValueError, "x is already registered"):
            self.registry.include(module, lambda: None)

    def test_the_function_comes_back_unchanged(self):
        def fn(args):
            return args
        self.assertIs(self.registry.tool("a", "text", {"type": "object"}, control=True)(fn), fn)
        self.assertEqual(self.registry.build_tables(), ({"a": (fn, "text", {"type": "object"}, True)}, {}))

    def test_duplicate_names_raise_when_registered(self):
        self.add("a")
        with self.assertRaisesRegex(ValueError, "a is already registered"):
            self.add("a")
        self.add("a", app_only=True)  # the same name may serve the app with another entry
        with self.assertRaisesRegex(ValueError, "a is already registered"):
            self.add("a", app_only=True)

    def test_order_first_then_declaration(self):
        for name in ("new1", "b", "a", "new2"):
            self.add(name)
        self.assertEqual(list(self.registry.build_tables(("a", "b"))[0]), ["a", "b", "new1", "new2"])

    def test_an_ordered_name_must_exist(self):
        with self.assertRaisesRegex(ValueError, "gone"):
            self.registry.build_tables(("gone",))

    def test_an_agent_tool_needs_a_schema(self):
        with self.assertRaisesRegex(ValueError, "needs? a schema"):
            self.registry.tool("a", "text")
        self.registry.tool("a", "", app_only=True)(print)
        self.assertEqual(self.registry.build_tables()[1]["a"][2], {})


class ServerToolsTest(unittest.TestCase):
    def test_control_on_lists_every_agent_tool_in_order(self):
        names = [t["name"] for t in listed(True)]
        self.assertEqual(names, list(server.TOOLS))
        self.assertEqual(names[:len(TOOL_ORDER)], list(TOOL_ORDER))
        self.assertEqual(names[:4], ["status", "list_printers", "orca_cloud", "printer_info"])
        self.assertGreaterEqual(len(names), 66)

    def test_control_off_hides_control_tools(self):
        self.assertEqual([t["name"] for t in listed(False)], OPEN_TOOLS)

    def test_app_only_tools_are_never_listed(self):
        self.assertEqual(list(server.APP_TOOLS)[:len(APP_TOOL_ORDER)], list(APP_TOOL_ORDER))
        self.assertEqual(set(server.APP_TOOLS) & {t["name"] for t in listed(True)}, {"orca_cloud", "ams_dry"})  # in both tables

    def test_entries_keep_their_shape(self):
        self.assertIs(server.TOOLS["status"][0].__wrapped__, status.tool_status)
        self.assertIs(server.APP_TOOLS["ams_dry"][0], server.TOOLS["ams_dry"][0])
        for name, (fn, description, schema, control) in server.TOOLS.items():
            self.assertTrue(callable(fn) and description and type(control) is bool, name)
            self.assertEqual(schema["type"], "object", name)



class LayoutTest(unittest.TestCase):
    """The Docker image copies src/pygmy/ to /app and runs /app/server.py: packages must import from there."""

    def test_server_imports_from_a_flat_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "app"
            shutil.copytree(ROOT / "src" / "pygmy", app, ignore=shutil.ignore_patterns("__pycache__"))
            names = ("core.commands", "core.db", "core.runtime", "tools.accessories", "tools.camera", "tools.devices", "tools.filament", "tools.motion", "tools.options", "tools.orca", "tools.power", "tools.print_send", "tools.print_start", "tools.printers", "tools.requests", "tools.spaghetti", "ha.bridge",
                     "pygmy_http.auth", "pygmy_http.handler", "pygmy_http.pairing", "pygmy_http.routes", "pygmy_http.rpc")
            code = (f"import runpy, sys; s = runpy.run_path('app/server.py'); a = s['APP']; print(len(a.tools), len(a.app_tools), "
                    f"*(sys.modules[name].__file__ for name in {names}))")
            run = subprocess.run([sys.executable, "-c", code], cwd=tmp, capture_output=True, text=True, timeout=60)
            self.assertEqual(run.returncode, 0, run.stderr)
            tools, app_tools, *files = run.stdout.split()
            self.assertEqual((int(tools), int(app_tools)), (len(server.TOOLS), len(server.APP_TOOLS)))
            self.assertEqual([Path(f).resolve() for f in files],
                             [(app / f"{name.replace('.', '/')}.py").resolve() for name in names])

    def test_split_modules_never_import_the_server(self):
        for folder in ("core", "ha", "pygmy_http", "tools"):
            for path in (ROOT / "src" / "pygmy" / folder).glob("*.py"):
                self.assertIsNone(re.search(r"^\s*(from|import) (pygmy|server)\b", path.read_text(), re.M), path.name)


if __name__ == "__main__":
    unittest.main()
