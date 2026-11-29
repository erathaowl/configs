"""Check launcher behavior with stateful Incus commands and real shell processes."""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest


MODULE = Path(__file__).resolve().parents[1] / "modules" / "pi.sh"
ZSH = shutil.which("zsh")
BASH = shutil.which("bash")

INCUS_MOCK = r'''
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import time

root = Path(os.environ["PI_TEST_ROOT"])
state_path = root / "instance.json"
args = sys.argv[1:]

@contextmanager
def locked_state():
    with (root / "mock.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = json.loads(state_path.read_text())
        yield state
        temporary = root / ("instance." + str(os.getpid()))
        temporary.write_text(json.dumps(state))
        temporary.replace(state_path)

code, output, action = 0, "", None
with locked_state() as state:
    with (root / "calls.jsonl").open("a") as log:
        log.write(json.dumps(args) + "\n")
    if args[:1] == ["info"]:
        output = "Status: " + state["status"] + "\n"
    elif args[:1] == ["start"]:
        if state["status"] != "STOPPED" or state.get("starting"):
            code, output = 9, "Concurrent or duplicate start\n"
        else:
            state["starting"] = True
            action = "start"
    elif args[:1] == ["stop"]:
        if any(name.startswith("piw-") for name in state["devices"]):
            code, output = 9, "Stop attempted while a project is mounted\n"
        else:
            state["stopping"] = True
            (root / "stop-entered").touch()
            action = "stop"
    elif args[:3] == ["config", "device", "list"]:
        output = "\n".join(state["devices"]) + "\n"
    elif args[:3] == ["config", "device", "remove"]:
        if os.environ.get("PI_TEST_REMOVE_FAIL") == "1":
            code = 9
        elif args[4] not in state["devices"]:
            code = 1
        else:
            del state["devices"][args[4]]
    elif args[:3] == ["config", "device", "add"]:
        if state["status"] != "RUNNING" or state.get("stopping"):
            code, output = 9, "Mount attempted during start/stop\n"
        elif args[4] in state["devices"]:
            code = 1
        else:
            state["devices"][args[4]] = dict(value.split("=", 1) for value in args[6:])
    elif args[:1] == ["exec"]:
        split = args.index("--")
        command = args[split + 1:]
        if command[:2] == ["sh", "-c"] and "/proc/self/" in command[2]:
            output = "uid {}\ngid {}\n".format(state["actual_uid"], state["actual_gid"])
        else:
            cwd = args[args.index("--cwd") + 1]
            if cwd == "/workspace":
                directory = str(root / "list-workspace")
            else:
                directory = next(device["source"] for device in state["devices"].values()
                                 if device.get("path") == cwd)
            action = (command, directory)
    else:
        code, output = 9, "Unexpected Incus command: " + repr(args)

if action in ("start", "stop"):
    time.sleep(float(os.environ.get("PI_TEST_TRANSITION_DELAY", "0")))
    with locked_state() as state:
        state["status"] = "RUNNING" if action == "start" else "STOPPED"
        state.pop("starting" if action == "start" else "stopping", None)
elif isinstance(action, tuple):
    command, directory = action
    environment = os.environ.copy()
    environment.update(HOME="/root", USER="root", PI_TEST_GUEST="1")
    code = subprocess.run(command, cwd=directory, env=environment, check=False).returncode

sys.stdout.write(output)
sys.exit(code)
'''

PI_MOCK = r'''
import json
import os
from pathlib import Path
import sys
import time

root = Path(os.environ["PI_TEST_ROOT"])
with (root / "pi-calls.jsonl").open("a") as log:
    log.write(json.dumps({"args": sys.argv[1:], "cwd": os.getcwd(),
                          "home": os.environ["HOME"], "user": os.environ["USER"]}) + "\n")
if os.environ.get("PI_TEST_BLOCK") == "1":
    name = os.environ["PI_TEST_SESSION"]
    (root / (name + ".ready")).touch()
    deadline = time.monotonic() + 10
    while not (root / (name + ".release")).exists():
        if time.monotonic() >= deadline:
            raise SystemExit("Test session release timed out")
        time.sleep(0.01)
if sys.argv[1:2] == ["list"]:
    print("User packages:\n  npm:example\n    /packages/example")
sys.exit(int(os.environ.get("PI_TEST_EXIT", "0")))
'''


@unittest.skipUnless(ZSH and BASH and shutil.which("flock"), "Bash, Zsh and flock are required")
class PiIncusTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.project = self.root / "first project"
        self.project.mkdir()
        (self.root / "list-workspace").mkdir()
        self.env = os.environ.copy()
        self.env.pop("SUDO_UID", None)
        self.env.update({
            "PATH": str(self.bin) + os.pathsep + os.environ["PATH"],
            "HOME": str(self.root / "home"),
            "XDG_RUNTIME_DIR": str(self.root / "runtime"),
            "PI_TEST_ROOT": str(self.root),
            "PI_TEST_UID": "1001",
            "PI_TEST_GID": "2001",
        })
        self.state = {"status": "STOPPED", "devices": {}, "actual_uid": 1001, "actual_gid": 2001}
        self.save_state()
        self.write_command("incus", INCUS_MOCK)
        self.write_command("pi", PI_MOCK)
        self.write_command("id", '''
import os
import sys
print("0" if os.environ.get("PI_TEST_GUEST") else
      os.environ["PI_TEST_UID" if sys.argv[1] == "-u" else "PI_TEST_GID"])
''')

    def write_command(self, name, content):
        path = self.bin / name
        path.write_text("#!" + sys.executable + "\n" + content, encoding="utf-8")
        path.chmod(0o755)

    def save_state(self):
        (self.root / "instance.json").write_text(json.dumps(self.state), encoding="utf-8")

    def read_state(self):
        return json.loads((self.root / "instance.json").read_text(encoding="utf-8"))

    def calls(self, filename="calls.jsonl"):
        path = self.root / filename
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def command(self, args):
        return [ZSH, "-f", "-c", 'source "$1"; shift; pi-sandbox-incus-shared "$@"', "_", str(MODULE), *args]

    def run_pi(self, *args, env=None):
        return subprocess.run(self.command(args), cwd=self.project, env=env or self.env,
                              text=True, capture_output=True, check=False, timeout=10)

    def start_pi(self, name, project):
        environment = self.env | {"PI_TEST_BLOCK": "1", "PI_TEST_SESSION": name,
                                  "PI_TEST_TRANSITION_DELAY": "0.15"}
        process = subprocess.Popen(self.command([]), cwd=project, env=environment,
                                   text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   start_new_session=True)
        self.addCleanup(self.stop_process, process)
        return process

    @staticmethod
    def stop_process(process):
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
        process.communicate(timeout=5)

    def wait_marker(self, name, process):
        deadline = time.monotonic() + 5
        while not (self.root / name).exists():
            if process.poll() is not None:
                self.fail("Session exited before marker: " + repr(process.communicate()))
            if time.monotonic() >= deadline:
                self.fail("Timed out waiting for " + name)
            time.sleep(0.01)

    def device_name(self):
        source = str(self.project.resolve())
        safe_name = re.sub(r"[^a-zA-Z0-9_.-]", "-", self.project.name)
        return "piw-" + safe_name + "-" + hashlib.sha256(source.encode()).hexdigest()[:5]

    def test_normal_pi_preserves_arguments_status_and_unshifted_mount(self):
        arguments = ["--model", "a model", "$(literal)", "line\nbreak"]
        result = self.run_pi(*arguments, env=self.env | {"PI_TEST_EXIT": "7"})
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual(self.calls("pi-calls.jsonl")[0]["args"], arguments)
        self.assertEqual(self.calls("pi-calls.jsonl")[0]["home"], "/root")
        mount = next(call for call in self.calls() if call[:3] == ["config", "device", "add"])
        self.assertIn("shift=false", mount)
        self.assertNotIn("chown", " ".join(" ".join(call) for call in self.calls()))
        self.assertEqual(self.read_state()["status"], "STOPPED")
        self.assertEqual(self.read_state()["devices"], {})

    def test_shell_uses_root_and_forwards_arguments(self):
        result = self.run_pi("shell", "-c", 'printf "%s:%s:%s" "$(id -u)" "$HOME" "$1"; exit 6', "_", "with spaces")
        self.assertEqual(result.returncode, 6, result.stderr)
        self.assertIn("0:/root:with spaces", result.stdout)
        execution = next(call for call in self.calls() if "--cwd" in call)
        self.assertEqual(execution[execution.index("--") + 1], "bash")

    def test_list_formats_packages_and_uses_root_state(self):
        result = self.run_pi("list", "--no-approve")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("npm:example", result.stdout)
        self.assertIn("/packages/example", result.stdout)
        call = self.calls("pi-calls.jsonl")[0]
        self.assertEqual(call["args"], ["list", "--no-approve"])
        self.assertEqual(call["home"], "/root")
        self.assertEqual(call["cwd"], str(self.root / "list-workspace"))

    def test_list_propagates_pi_failure(self):
        result = self.run_pi("list", env=self.env | {"PI_TEST_EXIT": "12"})
        self.assertEqual(result.returncode, 12, result.stderr)
        self.assertEqual(self.read_state()["status"], "STOPPED")

    def test_pending_config_cannot_bypass_actual_mapping_check(self):
        self.state.update(actual_uid=100000, actual_gid=100000,
                          pending_raw_idmap="uid 1001 0\ngid 2001 0")
        self.save_state()
        result = self.run_pi()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not mapped", result.stderr)
        self.assertFalse(any(call[:3] == ["config", "device", "add"] for call in self.calls()))
        self.assertEqual(self.calls("pi-calls.jsonl"), [])

    def test_stopped_orphan_mount_is_recovered(self):
        self.state["devices"][self.device_name()] = {"path": "/old", "shift": "true"}
        self.save_state()
        result = self.run_pi()
        self.assertEqual(result.returncode, 0, result.stderr)
        removals = [call for call in self.calls() if call[:3] == ["config", "device", "remove"]]
        self.assertEqual(len(removals), 2)

    def test_running_project_is_preserved(self):
        self.state["status"] = "RUNNING"
        self.state["devices"][self.device_name()] = {"path": "/existing"}
        self.save_state()
        result = self.run_pi()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("already mounted", result.stderr)
        self.assertEqual(self.read_state()["devices"], self.state["devices"])

    def test_force_remove_does_not_start_or_execute(self):
        self.state["devices"][self.device_name()] = {"path": "/old"}
        self.save_state()
        result = self.run_pi("force-remove", self.device_name()[4:])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(), [["config", "device", "remove", "local:pi-sandbox", self.device_name()]])

    def test_cleanup_failure_keeps_instance_running(self):
        result = self.run_pi(env=self.env | {"PI_TEST_REMOVE_FAIL": "1"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("workspace remains mounted", result.stderr)
        self.assertEqual(self.read_state()["status"], "RUNNING")
        self.assertFalse(any(call[0] == "stop" for call in self.calls()))

    def test_root_and_sudo_are_rejected_before_incus(self):
        for changes in ({"PI_TEST_UID": "0"}, {"PI_TEST_GID": "0"}, {"SUDO_UID": "1001"}):
            with self.subTest(changes=changes):
                result = self.run_pi(env=self.env | changes)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("regular host user", result.stderr)
        self.assertEqual(self.calls(), [])

    def test_module_can_be_sourced_in_bash(self):
        result = subprocess.run([BASH, "-c", 'source "$1"; declare -F pi-sandbox-docker; ! declare -F pi-sandbox-incus-shared',
                                 "_", str(MODULE)], env=self.env, text=True, capture_output=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(), [])

    def test_parallel_projects_keep_instance_until_last_exit(self):
        second_project = self.root / "second"
        second_project.mkdir()
        first = self.start_pi("first", self.project)
        second = self.start_pi("second", second_project)
        self.wait_marker("first.ready", first)
        self.wait_marker("second.ready", second)
        self.assertEqual(len(self.read_state()["devices"]), 2)
        self.assertEqual(sum(call[0] == "start" for call in self.calls()), 1)

        (self.root / "first.release").touch()
        first_output, first_errors = first.communicate(timeout=5)
        self.assertEqual(first.returncode, 0, first_errors)
        self.assertIn("still running", first_output)
        self.assertEqual(self.read_state()["status"], "RUNNING")
        self.assertEqual(len(self.read_state()["devices"]), 1)
        self.assertIsNone(second.poll())

        (self.root / "second.release").touch()
        _, second_errors = second.communicate(timeout=5)
        self.assertEqual(second.returncode, 0, second_errors)
        self.assertEqual(self.read_state()["status"], "STOPPED")
        self.assertEqual(self.read_state()["devices"], {})
        self.assertEqual(sum(call[0] == "stop" for call in self.calls()), 1)

    def test_new_launch_waits_for_last_session_stop(self):
        first = self.start_pi("first", self.project)
        self.wait_marker("first.ready", first)
        (self.root / "first.release").touch()
        self.wait_marker("stop-entered", first)
        second_project = self.root / "second"
        second_project.mkdir()
        second = self.start_pi("second", second_project)
        self.wait_marker("second.ready", second)
        _, first_errors = first.communicate(timeout=5)
        self.assertEqual(first.returncode, 0, first_errors)
        self.assertEqual(self.read_state()["status"], "RUNNING")
        self.assertEqual(sum(call[0] == "start" for call in self.calls()), 2)
        (self.root / "second.release").touch()
        _, second_errors = second.communicate(timeout=5)
        self.assertEqual(second.returncode, 0, second_errors)
        self.assertEqual(self.read_state()["status"], "STOPPED")

    def test_terminated_session_cleans_up_without_stopping_other_project(self):
        second_project = self.root / "second"
        second_project.mkdir()
        first = self.start_pi("first", self.project)
        second = self.start_pi("second", second_project)
        self.wait_marker("first.ready", first)
        self.wait_marker("second.ready", second)
        os.killpg(first.pid, signal.SIGTERM)
        first.communicate(timeout=5)
        self.assertNotEqual(first.returncode, 0)
        self.assertEqual(self.read_state()["status"], "RUNNING")
        self.assertEqual(len(self.read_state()["devices"]), 1)
        self.assertIsNone(second.poll())
        (self.root / "second.release").touch()
        _, errors = second.communicate(timeout=5)
        self.assertEqual(second.returncode, 0, errors)
        self.assertEqual(self.read_state()["status"], "STOPPED")


if __name__ == "__main__":
    unittest.main()
