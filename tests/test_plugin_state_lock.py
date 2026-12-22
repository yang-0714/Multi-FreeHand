import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path


COMMON = Path(__file__).resolve().parents[1] / "plugins" / "_shared"


class PluginStateLockTests(unittest.TestCase):
    def test_concurrent_writers_preserve_both_updates(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "synthetic_plugin.py"
            script.write_text(
                textwrap.dedent(
                    f"""
                    import json
                    import sys
                    import time
                    from pathlib import Path
                    sys.path.insert(0, {str(COMMON)!r})
                    from common import run_domain

                    def execute(op, args, state, ctx):
                        time.sleep(0.15)
                        state.setdefault("values", []).append(args["value"])
                        return state

                    sys.argv = ["synthetic_plugin.py", "add", json.dumps({{"value": sys.argv[1]}})]
                    raise SystemExit(run_domain(
                        "synthetic", Path({str(COMMON.parent / "synthetic")!r}), {{"values": []}}, {{"add": "append"}}, execute
                    ))
                    """
                ),
                encoding="utf-8",
            )
            env = {**os.environ, "MULTI_FREEHAND_HOME": tmp, "MULTI_FREEHAND_AGENT": "agent:test"}
            first = subprocess.Popen([sys.executable, str(script), "first"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            second = subprocess.Popen([sys.executable, str(script), "second"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            first_out, first_err = first.communicate(timeout=10)
            second_out, second_err = second.communicate(timeout=10)
            self.assertEqual(first.returncode, 0, first_err or first_out)
            self.assertEqual(second.returncode, 0, second_err or second_out)
            state = json.loads((Path(tmp) / "states" / "plugins" / "synthetic" / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(sorted(state["values"]), ["first", "second"])


if __name__ == "__main__":
    unittest.main()
