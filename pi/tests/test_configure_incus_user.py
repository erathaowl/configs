"""Exercise the mapping setup without a daemon or host account changes."""

import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "configure-incus-user.sh"


@unittest.skipUnless(shutil.which("flock"), "flock is required")
class ConfigureIncusUserTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.state_path = self.root / "instance.json"
        self.log_path = self.root / "calls.jsonl"
        self.subuid = self.root / "subuid"
        self.subgid = self.root / "subgid"
        self.subuid.write_text("root:100000:65536\nroot:1001:1\n", encoding="utf-8")
        self.subgid.write_text("root:100000:65536\nroot:2001:1\n", encoding="utf-8")
        self.state = {
            "type": "container",
            "status": "Stopped",
            "config": {},
            "expanded_config": {},
            "expanded_devices": {
                "root": {"type": "disk", "path": "/", "pool": "pi-storage"},
                "pi-auth": {"type": "disk", "shift": "true"},
            },
        }
        self.env = os.environ.copy()
        self.env.pop("SUDO_UID", None)
        self.env.update({
            "PATH": str(self.bin),
            "HOME": str(self.root / "home"),
            "XDG_STATE_HOME": str(self.root / "state"),
            "XDG_RUNTIME_DIR": str(self.root / "runtime"),
            "PI_TEST_UID": "1001",
            "PI_TEST_GID": "2001",
            "PI_TEST_STATE": str(self.state_path),
            "PI_TEST_LOG": str(self.log_path),
        })
        for name in ("mkdir", "flock", "awk", "mktemp", "date"):
            (self.bin / name).symlink_to(shutil.which(name))
        (self.bin / "python3").symlink_to(sys.executable)
        self.write_command("id", """
import os
import sys
print(os.environ["PI_TEST_UID" if sys.argv[1] == "-u" else "PI_TEST_GID"])
""")
        for name in ("newuidmap", "newgidmap"):
            self.write_command(name, "pass\n")
        self.write_command("incus", """
import json
import os
from pathlib import Path
import sys

args = sys.argv[1:]
with open(os.environ["PI_TEST_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\\n")
state_path = Path(os.environ["PI_TEST_STATE"])
state = json.loads(state_path.read_text(encoding="utf-8"))
if args == ["query", "local:/1.0/instances/pi-sandbox"]:
    print(json.dumps(state))
elif args == ["config", "show", "local:pi-sandbox"]:
    print("config: {}\\ndevices: {}\\nprofiles: [default]")
elif args[:4] == ["config", "set", "local:pi-sandbox", "raw.idmap"]:
    state["config"]["raw.idmap"] = args[4]
    state["expanded_config"]["raw.idmap"] = args[4]
    state_path.write_text(json.dumps(state), encoding="utf-8")
else:
    raise SystemExit("Unexpected Incus command: " + repr(args))
""")
        # Substitute only host allocation paths so tests never touch /etc.
        self.script = self.root / "configure.sh"
        script = SCRIPT.read_text(encoding="utf-8")
        script = script.replace("subuid_file=/etc/subuid", "subuid_file=" + shlex.quote(str(self.subuid)))
        script = script.replace("subgid_file=/etc/subgid", "subgid_file=" + shlex.quote(str(self.subgid)))
        self.script.write_text(script, encoding="utf-8")

    def write_command(self, name, content):
        path = self.bin / name
        path.write_text("#!" + sys.executable + "\n" + content, encoding="utf-8")
        path.chmod(0o755)

    def run_setup(self):
        self.state_path.write_text(json.dumps(self.state), encoding="utf-8")
        return subprocess.run(
            [shutil.which("bash"), str(self.script)],
            env=self.env,
            text=True,
            capture_output=True,
            check=False,
        )

    def calls(self):
        if not self.log_path.exists():
            return []
        return [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines()]

    def assert_rejected(self, expected):
        result = self.run_setup()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(expected, result.stderr)
        self.assertFalse(any(call[:2] == ["config", "set"] for call in self.calls()))
        self.assertFalse((self.root / "state").exists())

    def test_configures_separate_uid_gid_and_backs_up_once(self):
        result = self.run_setup()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            ["config", "set", "local:pi-sandbox", "raw.idmap", "uid 1001 0\ngid 2001 0"],
            self.calls(),
        )
        backups = list((self.root / "state").glob("pi-incus/*/pi-sandbox.yaml"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].stat().st_mode & 0o777, 0o600)
        self.assertIn(str(backups[0]), result.stdout)
        self.assertFalse(any("device" in call for call in self.calls()))

        self.state = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.log_path.unlink()
        result = self.run_setup()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("already maps", result.stdout)
        self.assertEqual(self.calls(), [["query", "local:/1.0/instances/pi-sandbox"]])
        self.assertEqual(list((self.root / "state").glob("pi-incus/*/pi-sandbox.yaml")), backups)

    def test_rejects_running_instance(self):
        self.state["status"] = "Running"
        self.assert_rejected("close all Pi sessions")

    def test_rejects_remaining_inherited_workspace_mounts(self):
        self.state["expanded_devices"]["piw-project-abcde"] = {"type": "disk"}
        self.assert_rejected("project mounts remain")

    def test_rejects_legacy_workspace_device(self):
        self.state["expanded_devices"]["workspace"] = {"type": "disk", "path": "/workspace"}
        self.assert_rejected("legacy workspace device")

    def test_rejects_privileged_profile(self):
        self.state["expanded_config"]["security.privileged"] = "true"
        self.assert_rejected("must remain unprivileged")

    def test_rejects_conflicting_mapping(self):
        self.state["config"]["raw.idmap"] = "uid 1002 0\ngid 2002 0"
        self.state["expanded_config"] = self.state["config"].copy()
        self.assert_rejected("different mapping")

    def test_rejects_inherited_mapping(self):
        self.state["expanded_config"]["raw.idmap"] = "uid 1001 0\ngid 2001 0"
        self.assert_rejected("inherited from a profile")

    def test_rejects_unshifted_credentials(self):
        self.state["expanded_devices"]["pi-auth"]["shift"] = "false"
        self.assert_rejected("must retain shift=true")

    def test_reports_only_missing_subordinate_id(self):
        self.subgid.write_text("root:100000:65536\n", encoding="utf-8")
        self.assert_rejected("sudo usermod --add-subgids 2001-2001 root")
        self.assertEqual(self.subgid.read_text(encoding="utf-8"), "root:100000:65536\n")

    def test_rejects_missing_base_allocation(self):
        self.subuid.write_text("root:1001:1\n", encoding="utf-8")
        self.assert_rejected("existing root allocation of at least 65536")

    def test_rejects_incomplete_shadow_setup(self):
        (self.bin / "newgidmap").unlink()
        self.assert_rejected("incomplete subordinate-ID setup")

    def test_supports_host_without_shadow_setup(self):
        self.subuid.unlink()
        self.subgid.unlink()
        (self.bin / "newuidmap").unlink()
        (self.bin / "newgidmap").unlink()
        result = self.run_setup()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_rejects_root(self):
        self.env["PI_TEST_UID"] = "0"
        self.assert_rejected("regular host user")
        self.assertEqual(self.calls(), [])

    def test_rejects_root_group(self):
        self.env["PI_TEST_GID"] = "0"
        self.assert_rejected("regular host user")

    def test_rejects_sudo(self):
        self.env["SUDO_UID"] = "1001"
        self.assert_rejected("without sudo")


if __name__ == "__main__":
    unittest.main()
