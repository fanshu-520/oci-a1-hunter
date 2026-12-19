"""Check the GitHub/VPS handoff without a token, OCI credentials or network."""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from textwrap import dedent


FLOW = (Path(__file__).resolve().parents[1] / ".github/workflows/hunt.yml").read_text(encoding="utf-8")
GATE = FLOW.split("id: workflow\n", 1)[1].split("      - name:", 1)[0]


class WriterGateTest(unittest.TestCase):
    def test_live_steps_depend_on_gate_but_dry_run_and_tests_do_not(self):
        self.assertLess(FLOW.index("run: make check"), FLOW.index("id: workflow"))
        self.assertIn("HUNTER_OWNER: ${{ vars.HUNTER_OWNER }}", GATE)
        self.assertIn("if: github.event_name == 'schedule' || !inputs.dry_run", GATE)
        hunt, handoff = FLOW.split("id: hunt\n", 1)[1].split("id: handoff\n")
        self.assertIn("if: (github.event_name == 'workflow_dispatch' && inputs.dry_run) "
                      "|| steps.workflow.outputs.active == 'true'", hunt)
        self.assertIn("steps.workflow.outputs.active == 'true' &&", handoff)
        self.assertIn("steps.hunt.outputs.continue_hunt == 'true'", handoff)
        self.assertNotIn("secrets.OCI_", FLOW.split("id: hunt\n", 1)[0])

    @unittest.skipUnless(shutil.which("bash"), "workflow runs under Bash on Linux")
    def test_only_explicit_github_owner_and_active_workflow_can_write(self):
        # Run the actual step with shell builtins only. No executable gh or sleep.
        script = ('sleep() { :; }\n'
                  'gh() { echo queried >> "$PROBE"; echo "$FLOW_STATE"; }\n'
                  + dedent(GATE.split("run: |\n", 1)[1]))
        for owner, state in [(v, "active") for v in (None, "", "vps", "GITHUB", "github ", "github")] + [
            ("github", "disabled_manually")
        ]:
            with self.subTest(owner=owner, state=state), tempfile.TemporaryDirectory() as folder:
                env = {"PATH": folder, "GITHUB_OUTPUT": "output", "GITHUB_STEP_SUMMARY": "summary",
                       "PROBE": "probe", "FLOW_STATE": state, "GITHUB_REPOSITORY": "test/example"}
                if owner is not None:
                    env["HUNTER_OWNER"] = owner
                subprocess.run([shutil.which("bash"), "-eo", "pipefail", "-c", script],
                               check=True, env=env, cwd=folder, timeout=5)
                self.assertEqual((Path(folder) / "probe").exists(), owner == "github")
                output = Path(folder) / "output"
                if owner == "github" and state == "active":
                    self.assertEqual(output.read_text().strip(), "active=true")
                else:
                    self.assertFalse(output.exists())
                    self.assertTrue((Path(folder) / "summary").is_file())
