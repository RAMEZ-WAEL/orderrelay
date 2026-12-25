"""Processor limits and waiting in tools/orderrelay.py. Runs with plain Python: python3 -m unittest discover -s tests/tools"""
import importlib.util
import os
import re
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("orderrelay", ROOT / "tools/orderrelay.py")
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)


class TestProcessorLimits(unittest.TestCase):
    def limits(self, docker, wanted=None, host=8):
        """The limits on a machine where `docker info` prints this number of processors."""
        environment = {} if wanted is None else {"ORDERRELAY_CPUS": wanted}
        answer = subprocess.CompletedProcess([], 0 if docker else 1, docker, "")
        tool.cpu_limits.cache_clear()
        self.addCleanup(tool.cpu_limits.cache_clear)
        with patch.dict(os.environ, environment), patch.object(tool.subprocess, "run", return_value=answer), \
                patch.object(tool.os, "cpu_count", return_value=host):
            if wanted is None:
                os.environ.pop("ORDERRELAY_CPUS", None)
            found = tool.cpu_limits()
        return [found[f"ORDERRELAY_CPUS_{size}"] for size in ("LARGE", "MEDIUM", "SMALL")] + [found["ORDERRELAY_BROWSERS"]]

    def test_limits_fit_the_processors_docker_has(self):
        self.assertEqual(self.limits("16\n"), ["4", "2", "1", "3"])
        self.assertEqual(self.limits("4\n"), ["4", "2", "1", "3"])
        self.assertEqual(self.limits("2\n"), ["2", "2", "1", "2"])
        self.assertEqual(self.limits("1\n"), ["1", "1", "1", "1"])

    def test_docker_counts_and_the_host_only_when_docker_is_silent(self):
        self.assertEqual(self.limits("2\n", host=16)[0], "2")  # Docker may run in a smaller virtual machine
        for silent in ("", "0", "unknown"):
            self.assertEqual(self.limits(silent, host=3)[0], "3", silent)

    def test_override_lowers_the_limits_and_never_raises_them(self):
        self.assertEqual(self.limits("16", "2"), ["2", "2", "1", "2"])
        self.assertEqual(self.limits("16", "1.5"), ["1.5", "1.5", "1", "1"])
        self.assertEqual(self.limits("16", "0.5"), ["0.5", "0.5", "0.5", "1"])
        self.assertEqual(self.limits("2", "64"), ["2", "2", "1", "2"])
        self.assertEqual(self.limits("4", ""), ["4", "2", "1", "3"])  # empty means not set

    def test_invalid_overrides_are_refused(self):
        for wrong in ("many", "0", "-2", "0.01", "nan", "inf", "2,5", "2 cpus"):
            with self.subTest(wrong), self.assertRaisesRegex(tool.Failure, "ORDERRELAY_CPUS"):
                self.limits("16", wrong)

    def test_test_groups_never_outnumber_the_processors(self):
        self.assertEqual([tool.parallel_groups(n) for n in (0.5, 1, 1.5, 2, 4, 64)], [1, 1, 1, 2, 4, len(tool.SHARDS)])


class TestFilesUseTheLimits(unittest.TestCase):
    def test_no_compose_file_fixes_a_number_of_processors(self):
        for name in ("compose.yml", "compose.unit.yml"):
            text = (ROOT / "deploy" / name).read_text()
            found = re.findall(r"^\s+cpus: *(\S+)", text, re.M)
            self.assertTrue(found, name)
            for value in found:
                self.assertRegex(value, r"^\$\{ORDERRELAY_CPUS_(LARGE|MEDIUM|SMALL):-1\}$", name)
            self.assertEqual(len(re.findall(r"^\s+mem_limit: ", text, re.M)), len(found), f"{name}: memory is limited too")

    def test_actions_are_pinned_to_commits(self):
        used = re.findall(r"uses: (\S+)", (ROOT / ".github/workflows/ci.yml").read_text())
        self.assertTrue(used)
        for action in used:
            self.assertRegex(action, r"^[\w-]+/[\w-]+@[0-9a-f]{40}$")


class TestWaiting(unittest.TestCase):
    def start(self, program):
        return subprocess.Popen([sys.executable, "-c", program], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)

    def test_a_finished_process_returns_its_output(self):
        process = self.start("print(input()[::-1])")
        self.assertEqual(tool.finish(process, "Echo", 30, "relay\n")[0], "yaler\n")
        self.assertEqual(process.returncode, 0)

    def test_a_process_without_an_end_is_stopped(self):
        started, process = time.monotonic(), self.start("import time; time.sleep(600)")
        with self.assertRaisesRegex(tool.Failure, "Sleeper did not finish within 0.5 seconds"):
            tool.finish(process, "Sleeper", 0.5)
        self.assertIsNotNone(process.poll(), "nothing is left running")
        self.assertLess(time.monotonic() - started, 30)


if __name__ == "__main__":
    unittest.main()
