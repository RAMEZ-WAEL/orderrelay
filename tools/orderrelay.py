#!/usr/bin/env python3
"""OrderRelay command line: isolated stacks, demo scenarios and verification. Standard library only."""
import argparse
import ast
import functools
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import zipfile
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOCAL = ROOT / ".local"
CACHE = LOCAL / "cache"
WOOCOMMERCE = (
    "https://downloads.wordpress.org/plugin/woocommerce.11.4.1.zip",
    "6070f03b539574e8f74e1fecbe46f310f8319bdc5b75e67f2c080c1f0834b478",
)
# Linters
RUFF = "ghcr.io/astral-sh/ruff:0.17.8@sha256:49a800f3cfca89f992186078528dc5b8d331c25256b215b598dabcaa982f98fb"
NODE = "node:22-alpine@sha256:fe4f6d74e20370acb04ad889077d14d0f64a9c8ea6a42bc60cddf1e844699914"
ACTIONLINT = "rhysd/actionlint:1.7.7@sha256:887a259a5a534f3c4f36cb02dca341673c6089431057242cdc931e9f133147e9"
# Test classes that run side by side, each group in its own copy of one freshly installed database.
SHARDS = (
    ("TestServices", "TestImport", "TestReview", "TestWebhook"),
    ("TestMappingRecovery", "TestOutbound", "TestReconcile", "TestAccess", "TestSequences"),
    ("TestWorkload",),
    ("TestConcurrency",),  # commits for real, so it never shares a database
)
PREFERRED_PORTS = {"demo": (28069, 28080), "test": (28169, 28180)}
MIN_FREE_MEMORY_MB, MIN_FREE_DISK_GB = 3000, 8
CPU_SIZES = {"LARGE": 4, "MEDIUM": 2, "SMALL": 1}  # wanted; smaller machines get less, see cpu_limits()
STEP_LIMIT, TEST_LIMIT = 3600, 1200  # seconds one command, one group of tests or one scenario may take
MAX_ORDERS = 1000  # of one measurement; it shares the machine with other work
SERVICES = ("odoo", "store", "store-scheduler", "gateway")


class Failure(Exception):
    """An expected problem, reported without a traceback."""


STARTED = time.monotonic()


def say(message):
    print(f"[{time.monotonic() - STARTED:4.0f}s] {message}", flush=True)


def port_is_free(port):
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


@functools.lru_cache(maxsize=1)
def cpu_limits():
    """Processor limits for the Compose files. Docker refuses a limit above the number of processors it has."""
    counted = subprocess.run(["docker", "info", "--format", "{{.NCPU}}"], capture_output=True, text=True, check=False,
                             timeout=60).stdout.strip()
    available = float(counted) if counted.isdigit() and int(counted) else float(os.cpu_count() or 1)
    try:
        ceiling = float(os.environ.get("ORDERRELAY_CPUS") or available)
    except ValueError:
        ceiling = 0
    if not 0.1 <= ceiling < float("inf"):
        raise Failure("ORDERRELAY_CPUS is the most processors one service may use, for example 1.5")
    ceiling = min(ceiling, available)
    limits = {f"ORDERRELAY_CPUS_{size}": f"{min(wanted, ceiling):g}" for size, wanted in CPU_SIZES.items()}
    return {**limits, "ORDERRELAY_BROWSERS": str(min(3, parallel_groups(ceiling)))}


def parallel_groups(processors):
    """Test groups to run side by side: one per processor, and never more than there are."""
    return max(1, min(len(SHARDS), int(processors)))


def finish(process, what, limit=STEP_LIMIT, text=None):
    """Wait for a process and return its output. One that takes too long is stopped and reported, not waited for."""
    try:
        return process.communicate(text, timeout=limit)
    except subprocess.TimeoutExpired:
        process.terminate()  # docker compose passes this on to the container
        try:
            process.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
        raise Failure(f"{what} did not finish within {limit} seconds and was stopped") from None


class Stack:
    """One Compose project, unique to this directory and mode, with persisted ports and secrets."""

    def __init__(self, mode, compose_file="deploy/compose.yml"):
        self.mode = mode
        self.compose_file = ROOT / compose_file
        self.local = LOCAL / mode
        self.env_file = self.local / "stack.env"
        digest = hashlib.sha256(str(ROOT).encode()).hexdigest()[:8]
        self.project = f"orderrelay-{digest}-{mode}"

    # -- configuration -------------------------------------------------------------------------
    @property
    def settings(self):
        if not self.env_file.exists():
            raise Failure(f"The {self.mode} stack is not set up yet. Run `make demo` first.")
        lines = self.env_file.read_text().splitlines()
        return dict(line.split("=", 1) for line in lines if "=" in line)

    def configure(self):
        for folder in (self.local / "tls", self.local / "evidence", CACHE):
            folder.mkdir(parents=True, exist_ok=True)
        # Written by the runner container, which has a different user id.
        (self.local / "evidence").chmod(0o777)
        if self.env_file.exists():
            return
        ports = []
        for port in PREFERRED_PORTS[self.mode]:
            if self.mode == "test":
                # The gateway takes its ports minutes from now. Copies started together must not choose the same ones.
                port += int(self.project.split("-")[1], 16) % 500 * 2
            while not port_is_free(port) or port in ports:
                port += 1
            ports.append(port)
        token = secrets.token_hex
        values = {
            "COMPOSE_PROJECT_NAME": self.project,
            "ORDERRELAY_MODE": self.mode,
            "ORDERRELAY_LOCAL": self.local,
            "HOST_USER": f"{os.getuid()}:{os.getgid()}",
            "ORDERRELAY_CACHE": CACHE,
            "ODOO_PORT": ports[0],
            "STORE_PORT": ports[1],
            "ODOO_DB_PASSWORD": token(16),
            "STORE_DB_PASSWORD": token(16),
            "ODOO_ADMIN_PASSWORD": token(8),
            "STORE_ADMIN_PASSWORD": token(8),
            "PERSONA_PASSWORD": token(8),
            "RELAY_INTAKE_KEY": token(16),
            "RELAY_WEBHOOK_SECRET": token(32),
            "RELAY_API_KEY": f"ck_{token(20)}",
            "RELAY_API_SECRET": f"cs_{token(20)}",
            "TOOLS_API_KEY": f"ck_{token(20)}",
            "TOOLS_API_SECRET": f"cs_{token(20)}",
        }
        self.env_file.touch(mode=0o600)
        self.env_file.write_text("".join(f"{k}={v}\n" for k, v in values.items()))

    # -- docker --------------------------------------------------------------------------------
    def compose(self, *args, capture=False, check=True, stdin=None, limit=STEP_LIMIT):
        # A minimal environment: COMPOSE_* or DATABASE_URL inherited from another project is ignored.
        env = {k: os.environ[k] for k in ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONFIG", "TERM") if k in os.environ}
        env |= cpu_limits()
        command = ["docker", "compose", "--project-name", self.project, "--env-file", str(self.env_file),
                   "-f", str(self.compose_file), *args]
        process = subprocess.Popen(command, env=env, text=True,
                                   stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                                   stdout=subprocess.PIPE if capture else None,
                                   stderr=subprocess.PIPE if capture else None)
        output, errors = finish(process, f"docker compose {' '.join(args[:4])}", limit, stdin)
        result = subprocess.CompletedProcess(command, process.returncode, output, errors)
        if check and result.returncode:
            detail = f"\n{(result.stderr or result.stdout)[-3000:]}" if capture else ""
            raise Failure(f"docker compose {' '.join(args[:4])} failed ({result.returncode}){detail}")
        return result

    def running(self):
        if not self.env_file.exists():
            return set()
        out = self.compose("ps", "--status", "running", "--services", capture=True, check=False).stdout
        return set(out.split())

    def require_running(self):
        missing = set(SERVICES) - self.running()
        if missing:
            raise Failure(f"Not running in the {self.mode} stack: {', '.join(sorted(missing))}. Run `make demo`.")

    def wp(self, *args, capture=False, check=True):
        return self.compose("run", "--rm", "--no-deps", "-T", "store-cli", "wp", *args, capture=capture, check=check)

    def odoo_shell(self, script, **variables):
        """Run a repository script in `odoo shell`; variables travel in the program text, not in argv."""
        program = f"PARAMS = {variables!r}\n" + (ROOT / script).read_text()
        result = self.compose(
            "run", "--rm", "--no-deps", "-T", "odoo", "odoo", "shell", "-d", "orderrelay",
            "--no-http", "--log-level=warn", "--shell-interface=python",
            stdin=f"exec(compile({program!r}, {script!r}, 'exec'))\n", capture=True)
        if "Traceback" in result.stderr or "RESULT " not in result.stdout:
            raise Failure(f"{script} failed:\n{result.stderr[-3000:]}{result.stdout[-500:]}")
        return json.loads(result.stdout.split("RESULT ", 1)[1].splitlines()[0])

    # -- lifecycle -----------------------------------------------------------------------------
    def bring_up(self):
        self.configure()
        fetch_woocommerce()
        if not (self.local / "tls/server.key").exists():
            say("Creating a project-local certificate authority")
            subprocess.run(
                ["docker", "run", "--rm", "--network", "none", "--user", f"{os.getuid()}:{os.getgid()}",
                 "-v", f"{ROOT / 'deploy/tls'}:/src:ro", "-v", f"{self.local / 'tls'}:/out",
                 "--entrypoint", "python3", odoo_image(), "/src/generate.py", "/out"], check=True)
        say(f"Starting databases and store ({self.project})")
        self.compose("up", "-d", "--wait", "--quiet-pull", "odoo-db", "store-db", "store")
        # New volumes belong to root; the web server and the scheduler both write captures as uid 33.
        # Faults are written by the scenario runner, which has yet another user id.
        self.compose("exec", "-T", "store", "sh", "-c",
                     "chown 33:33 /var/orderrelay/captures && chmod 1777 /var/orderrelay/faults")
        installed = self.odoo_module_installed()
        say("Updating the Odoo module" if installed else "Installing Odoo with the OrderRelay module")
        if installed:
            self.compose("stop", "odoo", capture=True)
        odoo = self.start_process(
            "run", "--rm", "--no-deps", "-T", "odoo", "odoo", "-d", "orderrelay",
            "-u" if installed else "-i", "order_relay", "--without-demo", "--stop-after-init", "--log-level=warn")
        say("Preparing WordPress and WooCommerce")
        seed = self.bootstrap_store()
        finish(odoo, "Installing the Odoo module")
        if odoo.returncode:
            raise Failure("The Odoo module could not be installed; see the output above.")
        say("Seeding the Odoo company, warehouse, catalogue and users")
        summary = self.odoo_shell("deploy/odoo/bootstrap.py", seed=seed, **{
            key: self.settings[key] for key in (
                "ODOO_ADMIN_PASSWORD", "PERSONA_PASSWORD", "RELAY_INTAKE_KEY", "RELAY_WEBHOOK_SECRET",
                "RELAY_API_KEY", "RELAY_API_SECRET", "STORE_PORT")})
        self.compose("up", "-d", "--wait", *SERVICES)
        self.compose("exec", "-T", "gateway", "nginx", "-s", "reload", capture=True)
        say("Confirming the webhook handshake from the store")
        hooks = ",".join(str(int(hook)) for hook in seed["webhooks"].values())
        self.wp("eval", f"foreach ([{hooks}] as $id) {{ $r = (new WC_Webhook($id))->deliver_ping(); "
                        "if (is_wp_error($r)) { WP_CLI::error($r); } }")
        return {"store": seed, "odoo": summary}

    def start_process(self, *args, output=None):
        env = {k: os.environ[k] for k in ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONFIG") if k in os.environ}
        env |= cpu_limits()
        return subprocess.Popen(
            ["docker", "compose", "--project-name", self.project, "--env-file", str(self.env_file),
             "-f", str(self.compose_file), *args], env=env, stdin=subprocess.DEVNULL, stdout=output,
            stderr=subprocess.STDOUT if output else None, text=True)

    def sql(self, query):
        """Plain output from Odoo's database, also while Odoo is down. Empty when there is no row or no table yet."""
        return self.compose("exec", "-T", "odoo-db", "psql", "-U", "odoo", "-d", "orderrelay", "-tAc", query,
                            capture=True, check=False).stdout.strip()

    def odoo_module_installed(self):
        return self.sql("SELECT 1 FROM ir_module_module WHERE name='order_relay' AND state='installed'") == "1"

    def bootstrap_store(self):
        output = self.compose("run", "--rm", "--no-deps", "-T", "--entrypoint", "sh", "store-cli",
                              "/scripts/bootstrap.sh", capture=True).stdout
        return json.loads(output.strip().splitlines()[-1])

    def live(self, script, *args, limit=TEST_LIMIT):
        return self.compose("run", "--rm", "--no-deps", "-T", "runner", script, *args, check=False, limit=limit).returncode

    def stop(self):
        if self.env_file.exists():
            self.compose("--profile", "tools", "stop")

    def destroy(self):
        """Remove this stack's containers, volumes and generated files. Never touches another project."""
        if self.env_file.exists():
            self.compose("--profile", "tools", "down", "--volumes", "--remove-orphans", capture=True)
        if self.local.exists():
            shutil.rmtree(self.local)


def odoo_image():
    for line in (ROOT / "deploy/compose.yml").read_text().splitlines():
        if line.strip().startswith("image: odoo:"):
            return line.split("image:", 1)[1].strip()
    raise Failure("No Odoo image in deploy/compose.yml")


def fetch_woocommerce():
    url, expected = WOOCOMMERCE
    target = CACHE / url.rsplit("/", 1)[1]
    if not target.exists():
        say("Downloading WooCommerce 11.4.1 from wordpress.org")
        with urllib.request.urlopen(url, timeout=120) as response:  # noqa: S310 - constant https URL
            data = response.read()
        partial = target.with_suffix(".part")
        partial.write_bytes(data)
        partial.rename(target)
    if hashlib.sha256(target.read_bytes()).hexdigest() != expected:
        target.unlink()
        raise Failure("The WooCommerce archive does not match its pinned checksum; it was discarded.")
    target.chmod(0o644)


# -- commands ----------------------------------------------------------------------------------
def doctor(args):
    problems = []

    def check(label, ok, detail, required=True):
        print(f"  {'ok  ' if ok else 'FAIL' if required else 'warn'}  {label}: {detail}")
        if required and not ok:
            problems.append(label)

    def version(*command):
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return result.stdout.strip() if result.returncode == 0 else None

    print("OrderRelay environment check (read-only)")
    check("Python", sys.version_info >= (3, 9), sys.version.split()[0])
    engine = version("docker", "version", "--format", "{{.Server.Version}}")
    check("Docker engine", bool(engine), engine or "not reachable")
    compose = version("docker", "compose", "version", "--short")
    check("Docker Compose v2", bool(compose), compose or "missing")
    stack = Stack(args.mode)
    if stack.env_file.exists():
        ports, up = [int(stack.settings[k]) for k in ("ODOO_PORT", "STORE_PORT")], bool(stack.running())
    else:
        ports, up = PREFERRED_PORTS[args.mode], False
    for port in ports:
        free = port_is_free(port)
        check(f"Port {port}", up or free or not stack.env_file.exists(),
              "in use by this stack" if up else "free" if free else "busy" if stack.env_file.exists()
              else "busy, the next free port will be used")
    available = available_memory_mb()
    check("Available memory", up or available is None or available >= MIN_FREE_MEMORY_MB,
          "not measurable on this platform" if available is None else f"{available} MB (needs {MIN_FREE_MEMORY_MB})", required=False)
    disk = shutil.disk_usage(ROOT).free // 2**30
    check("Free disk", disk >= MIN_FREE_DISK_GB, f"{disk} GB (needs {MIN_FREE_DISK_GB} on first run)")
    if engine:
        print(f"  info  Processors for one service: at most {cpu_limits()['ORDERRELAY_CPUS_LARGE']} (lower this with ORDERRELAY_CPUS)")
    print(f"  info  Compose project: {stack.project}")
    if problems:
        raise Failure(f"Not ready: {', '.join(problems)}")


def demo(args):
    stack = Stack(args.mode)
    started = time.monotonic()
    summary = stack.bring_up()
    if stack.live("blocked.py"):
        raise Failure("The walkthrough order could not be prepared")
    versions = summary["store"]["versions"]
    settings = stack.settings
    print(f"""
OrderRelay is ready ({time.monotonic() - started:.0f}s)
  Odoo    http://127.0.0.1:{settings['ODOO_PORT']}/odoo      (Odoo {summary['odoo']['version']})
  Store   http://127.0.0.1:{settings['STORE_PORT']}/wp-admin  (WooCommerce {versions['woocommerce']}, WordPress {versions['wordpress']})
  Local-only sign-in details:  make credentials
  Next:  make replay   or   make recover""")


def credentials(args):
    settings = Stack(args.mode).settings
    print(f"""Generated for this machine only (stored in {Stack(args.mode).env_file}, mode 0600)
  Odoo   http://127.0.0.1:{settings['ODOO_PORT']}/odoo
         viewer | operator | supervisor | warehouse    password {settings['PERSONA_PASSWORD']}
         admin                                         password {settings['ODOO_ADMIN_PASSWORD']}
  Store  http://127.0.0.1:{settings['STORE_PORT']}/wp-admin
         store-admin                                   password {settings['STORE_ADMIN_PASSWORD']}""")


def scenario(script):
    def run(args):
        stack = Stack(args.mode)
        stack.require_running()
        code = stack.live(script)
        if code:
            raise Failure(f"{script} reported a divergence (exit {code})")
    return run


def discover_tests():
    """{class: number of test methods}, read from the source so that a skipped file cannot go unnoticed."""
    found = {}
    for path in sorted((ROOT / "addons/order_relay/tests").glob("test_*.py")):
        for node in ast.parse(path.read_text()).body:
            if isinstance(node, ast.ClassDef):
                found[node.name] = sum(
                    isinstance(item, ast.FunctionDef) and item.name.startswith("test_") for item in node.body)
    return found


class AddonStack(Stack):
    """PostgreSQL and Odoo without a store, for work on disposable databases copied from a fresh installation."""

    def __init__(self):
        super().__init__("unit", "deploy/compose.unit.yml")
        self.logs = self.local / "logs"

    def odoo(self, database, name, *options, addons=None):
        log = (self.logs / f"{name}.log").open("w")
        mount = ["-v", f"{addons}:/mnt/extra-addons:ro"] if addons else []
        return self.start_process("run", "--rm", "-T", *mount, "odoo", "odoo", "-d", database, "--stop-after-init",
                                  "--without-demo", "--http-interface=127.0.0.1", *options, output=log)

    def install(self, database, name, *options, **mount):
        process = self.odoo(database, name, *options, "--log-level=warn", **mount)
        finish(process, f"Odoo ({name})", TEST_LIMIT)
        if process.returncode:
            raise Failure(f"Odoo failed:\n{(self.logs / f'{name}.log').read_text()[-3000:]}")

    def new_database(self, name, template=None):
        for statement in (f"DROP DATABASE IF EXISTS {name} WITH (FORCE)",
                          f"CREATE DATABASE {name} TEMPLATE {template}" if template else ""):
            if statement:
                self.compose("exec", "-T", "db", "psql", "-U", "odoo", "-d", "postgres", "-qc", statement, capture=True)

    def program(self, database, script, addons=None, **params):
        """Run a script of tools/bench in `odoo shell` and return the result it prints."""
        source = f"PARAMS = {params!r}\n" + (ROOT / "tools/bench" / script).read_text()
        mount = ["-v", f"{addons}:/mnt/extra-addons:ro"] if addons else []
        result = self.compose(
            "run", "--rm", "-T", *mount, "odoo", "odoo", "shell", "-d", database, "--no-http", "--log-level=critical",
            "--shell-interface=python", stdin=f"exec(compile({source!r}, {script!r}, 'exec'), globals())\n",
            capture=True, check=False)
        if "RESULT " not in result.stdout:
            raise Failure(f"{script} failed:\n{(result.stdout + result.stderr)[-3000:]}")
        return json.loads(result.stdout.split("RESULT ", 1)[1].splitlines()[0])

    @contextmanager
    def ready(self, keep=False):
        """A running database server with one fresh installation called relay_base."""
        self.logs.mkdir(parents=True, exist_ok=True)
        self.env_file.write_text(f"COMPOSE_PROJECT_NAME={self.project}\n")
        try:
            if not (keep and "db" in self.running()):
                self.compose("down", "--volumes", capture=True)
                self.compose("up", "-d", "--wait", "db", capture=True)
                say("Installing the addon in an empty database, without demo data")
                self.install("relay_base", "install", "-i", "order_relay")
            yield self
        finally:
            if not keep:
                self.compose("--profile", "tools", "down", "--volumes", capture=True, check=False)


def test_tools():
    """The tests of this file. They need neither Docker nor Odoo."""
    folder = ROOT / "tests/tools"
    expected = sum(path.read_text().count("\n    def test_") for path in folder.glob("test_*.py"))
    result = subprocess.run([sys.executable, "-B", "-m", "unittest", "discover", "-s", str(folder)],
                            capture_output=True, text=True, check=False, timeout=TEST_LIMIT)
    ran = re.search(r"^Ran (\d+) tests?", result.stderr, re.M)
    if result.returncode or not expected or not ran or int(ran[1]) != expected:
        raise Failure(f"Tests of the tools:\n{result.stderr[-3000:]}")
    say(f"Tools: {ran[1]} of {expected} tests passed")


def unit_tests(args):
    """Fresh install, then the addon's tests in parallel databases. Fails on any gap in what was run."""
    test_tools()
    discovered = discover_tests()
    if not discovered or set(discovered) != {name for shard in SHARDS for name in shard}:
        raise Failure(f"SHARDS does not match the test classes found: {sorted(discovered)}")
    with AddonStack().ready(keep=args.reuse) as stack:
        logs = stack.logs
        parallel = parallel_groups(float(cpu_limits()["ORDERRELAY_CPUS_LARGE"]))
        say(f"Running {sum(discovered.values())} tests in {len(SHARDS)} databases, {parallel} at a time")
        total, failed, groups = 0, [], list(enumerate(SHARDS, 1))
        for first in range(0, len(groups), parallel):
            runs = []
            for number, shard in groups[first:first + parallel]:
                stack.new_database(f"relay_shard_{number}", template="relay_base")
                tags = ",".join(f"/order_relay:{name}" for name in shard)
                runs.append((number, shard, stack.odoo(
                    f"relay_shard_{number}", f"shard-{number}", "-u", "order_relay", "--test-tags", tags)))
            for number, shard, process in runs:
                try:
                    finish(process, f"Test group {number}", TEST_LIMIT)
                except Failure as failure:  # counts as failed; the others still have to be waited for
                    print(f"  {failure}")
                code = process.returncode
                text = (logs / f"shard-{number}.log").read_text()
                summary = re.search(r"(\d+) failed, (\d+) error\(s\) of (\d+) tests", text)
                ran = int(summary[3]) if summary else 0
                expected = sum(discovered[name] for name in shard)
                total += ran
                ok = code == 0 and summary and summary[1] == summary[2] == "0" and ran == expected
                print(f"  {'ok  ' if ok else 'FAIL'}  {', '.join(shard)}: {ran} of {expected} tests ran")
                for line in re.findall(r"WORKLOAD .*", text):
                    print(f"        {line}")
                if not ok:
                    failed.append(number)
                    blocks = re.findall(r"^\S+ \S+ \d+ ERROR .*(?:\n(?!\d{4}-).*)*", text, re.M)
                    print("\n".join(block[-1800:] for block in blocks[:args.show]) or text[-3000:])
        say(f"{total} tests ran")
        if failed:
            raise Failure(f"Failing groups: {failed}. Full logs: {logs}")
        return total


def save_result(name, result):
    target = LOCAL / "measurements" / f"{name}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(result, indent=2) + "\n")
    print("\n".join(f"  {key}: {value}" for key, value in result.items()))
    say(f"Saved in {target}")


def available_memory_mb():
    try:
        meminfo = dict(line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines())
        return int(meminfo["MemAvailable"].split()[0]) // 1024
    except (OSError, KeyError):
        return None  # not measurable on this platform


def require_resources():
    """Refuse heavy work on a machine without room for it."""
    memory, disk = available_memory_mb(), shutil.disk_usage(ROOT).free // 2**30
    if disk < MIN_FREE_DISK_GB or (memory is not None and memory < MIN_FREE_MEMORY_MB):
        raise Failure(f"Too little room for this: {memory} MB memory and {disk} GB disk are free, "
                      f"{MIN_FREE_MEMORY_MB} MB and {MIN_FREE_DISK_GB} GB are needed")


def order_count(text):
    count = int(text)
    if not 1 <= count <= MAX_ORDERS:
        raise argparse.ArgumentTypeError(f"between 1 and {MAX_ORDERS}")
    return count


def workload(args):
    """Many orders against the in-memory store: measures Odoo, PostgreSQL and the addon, not WooCommerce."""
    require_resources()
    with AddonStack().ready(keep=args.reuse) as stack:
        say(f"{args.orders} orders, {args.orders * 5} notifications, store answers in {args.answer_ms} ms")
        stack.new_database("relay_workload", template="relay_base")
        result = stack.program("relay_workload", "workload.py", orders=args.orders, answer_ms=args.answer_ms)
        save_result(f"workload_{args.orders}", result)
        if not result["passed"]:
            raise Failure("The records are not consistent; see checks")


def upgrade(args):
    """Install an older release, fill it, update it to this version, and compare what people see."""
    with AddonStack().ready(keep=args.reuse) as stack, tempfile.TemporaryDirectory(dir=stack.local) as folder:
        zipfile.ZipFile(args.previous).extractall(folder)
        manifest = next(Path(folder).rglob("order_relay/__manifest__.py"))
        old, new = (ast.literal_eval(path.read_text())["version"]
                    for path in (manifest, ROOT / "addons/order_relay/__manifest__.py"))
        say(f"Installing {old} and creating orders in every state")
        stack.new_database("relay_upgrade")
        stack.install("relay_upgrade", "previous", "-i", "order_relay", addons=manifest.parent.parent)
        before = stack.program("relay_upgrade", "upgrade.py", addons=manifest.parent.parent, phase="seed")
        say(f"Updating to {new}")
        stack.install("relay_upgrade", "upgrade", "-u", "order_relay")
        after = stack.program("relay_upgrade", "upgrade.py", phase="check")
        changed = [key for key, value in before["picture"].items() if after["picture"].get(key) != value]
        save_result("upgrade", {"from": old, "to": new, "orders": len(before["picture"]), "changed": changed,
                                "issues": after["issues"], "then": after["then"]})
        if changed or not after["carried_on"]:
            raise Failure(f"Changed by the update: {changed or 'nothing'}; work on old orders ended as {after['then']}")


def lint(args):
    """Static checks with pinned tools, each in a container without network access."""
    mount = ["docker", "run", "--rm", "--network", "none", "-v", f"{ROOT}:/src:ro", "-w", "/src"]
    php = [str(p.relative_to(ROOT)) for p in sorted((ROOT / "deploy/store").rglob("*.php"))]
    scripts = [str(p.relative_to(ROOT)) for p in sorted((ROOT / "addons").rglob("*.js"))]
    checks = {
        "ruff": [*mount, RUFF, "check", "--no-cache", "."],
        "php": [*mount, "--entrypoint", "sh", "wordpress:cli-2.12.0-php8.4", "-c",
                " && ".join(f"php -l {p}" for p in php)],
        "javascript": [*mount, "--entrypoint", "sh", NODE, "-c", " && ".join(
            f"node --input-type=module --check < {p}" for p in scripts)],
        "xml": [*mount, "--entrypoint", "python3", odoo_image(), "-c",
                "import pathlib; from lxml import etree; files = list(pathlib.Path('addons').rglob('*.xml')); "
                "[etree.parse(str(f)) for f in files]; print(len(files), 'XML files parse')"],
        "workflow": [*mount, ACTIONLINT],
    }
    running = {name: subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
               for name, command in checks.items()}
    failed = []
    for name, process in running.items():
        output = finish(process, name, TEST_LIMIT)[0]
        print(f"  {'FAIL' if process.returncode else 'ok  '}  {name}")
        if process.returncode:
            failed.append(name)
            print(output[-3000:])
    if failed:
        raise Failure(f"Lint failed: {', '.join(failed)}")


def live_commands(script):
    """Names in the script's own `commands = {...}` table, read from its source."""
    for node in ast.walk(ast.parse((ROOT / "tools/live" / script).read_text())):
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "commands":
            return [key.value for key in node.value.keys]
    raise Failure(f"{script} has no table of commands")


class Checks:
    """Results of one run, by check."""

    def __init__(self, stack):
        self.stack = stack
        self.results = {}
        self.started = set()  # (script, command)

    def record(self, check, evidence, passed, detail=""):
        self.results.setdefault(check, []).append({"evidence": evidence, "passed": bool(passed), "detail": detail})
        print(f"  {'PASS' if passed else 'FAIL'}  {check}  {evidence}{': ' + detail if detail else ''}", flush=True)

    def live(self, *checks):
        """Run (check, evidence, script, arguments...) side by side and return each last line."""
        self.started |= {tuple(command[:2]) for _, _, *command in checks}
        processes = [self.stack.start_process(
            "run", "--rm", "--no-deps", "-T", "runner", *command, output=subprocess.PIPE) for _, _, *command in checks]
        last_lines = []
        for (check, evidence, *_), process in zip(checks, processes, strict=True):
            try:
                output = finish(process, evidence, TEST_LIMIT)[0].strip()
            except Failure as failure:  # counts as failed; the others still have to be waited for
                output = str(failure)
            last_lines.append(output.splitlines()[-1].strip() if output else "")
            if process.returncode:
                print(output[-3000:])
            # Every scenario ends by saying what it saw. Silence means that it did not run.
            self.record(check, evidence, process.returncode == 0 and last_lines[-1], last_lines[-1][:240])
        return last_lines

    def require_commands(self, *scripts):
        """Every command the live scripts offer must have been started, so a new one cannot be forgotten here."""
        missing = {(script, name) for script in scripts for name in live_commands(script)} - self.started
        if missing:
            raise Failure(f"Live scenarios that did not run: {sorted(' '.join(item) for item in missing)}")

    def failed(self):
        return sorted(check for check, items in self.results.items() if not all(item["passed"] for item in items))


def break_things(checks):
    """Kill the worker, break the store and its network, deliver in parts: all on the real systems (A03 to A08)."""
    stack = checks.stack
    say("Killing Odoo while it completes a store order")
    container = stack.compose("ps", "--quiet", "odoo", capture=True).stdout.strip()
    for _ in range(3):
        [prepared] = checks.live(("A08", "live, update in progress", "failures.py", "death-start"))
        order, product = (prepared.split() + ["", ""])[:2]
        subprocess.run(["docker", "kill", "--signal", "KILL", container], capture_output=True, check=True)
        # Odoo waits 15 seconds for an answer. On a very busy machine the kill can come later than that, and then this
        # was only a lost answer. The database tells: an update that was cut off has recorded neither result nor error.
        cut_off = order in stack.sql(
            "SELECT r.external_id FROM relay_outbound o JOIN relay_order r ON r.id = o.order_id "
            "WHERE o.state = 'pending' AND o.attempts = 1 AND o.last_error IS NULL").split()
        if cut_off:
            break
        say(f"Order {order}: the first attempt had ended before the kill. Again with a new order")
        stack.compose("up", "-d", "--wait", "odoo", capture=True)
    code = stack.compose("ps", "--all", "--format", "{{.ExitCode}}", "odoo", capture=True).stdout.strip()
    checks.record("A08", "live, Odoo killed in the middle of the update", code == "137" and cut_off, f"exit code {code}")
    [unheard] = checks.live(("A03", "live, order sold while Odoo is dead", "notifications.py", "lost", product))
    stack.compose("up", "-d", "--wait", "odoo", capture=True)

    say("Waiting for the dead worker's real lease, and running the other failures meanwhile")
    # None of these starts a store check, because a check looks at every order and would disturb the others.
    *_, waiting = checks.live(
        ("A08", "live, worker death", "failures.py", "death-finish", order),
        ("A03", "live, late and out of order", "notifications.py", "late", unheard),
        ("A08", "live, lost answer", "failures.py", "lost-answer"),
        ("A08", "live, store answers HTTP 503", "failures.py", "store-down"),
        ("A08", "live, retry limit", "failures.py", "retry-limit"),
        ("A08", "live, refused update", "failures.py", "refused"),
        ("A08", "live, connection dropped", "failures.py", "dropped"),
        ("A08", "live, wrong answers to an import", "failures.py", "unexpected-import"),
        ("A08", "live, wrong answers to an update", "failures.py", "unexpected-update"),
        ("A07", "live, partial then full delivery", "fulfillment.py", "partial"),
        ("A07", "live, cancelled in the store after import", "fulfillment.py", "cancelled"),
        ("A07", "live, returned before the update", "fulfillment.py", "returned"),
        ("A07", "live, two independent problems", "fulfillment.py", "independent"),
        ("A07", "live, partial refund after import", "fulfillment.py", "refunded"),
        ("A06", "live, approval of an outdated preview", "checks.py", "stale"),
        ("A05", "live, order to ship during a store outage", "notifications.py", "outage-import"))

    say("Taking the store's API down while its background queue keeps sending notifications")
    stack.compose("pause", "store-scheduler", capture=True)
    try:
        [new] = checks.live(("A05", "live, order nobody can read", "notifications.py", "outage-order", waiting))
        stack.compose("stop", "store", capture=True)
    finally:
        stack.compose("unpause", "store-scheduler", capture=True)
    checks.live(("A05", "live, store unreachable", "notifications.py", "outage-wait", waiting, new))
    stack.compose("up", "-d", "--wait", "store", capture=True)
    # One after the other: a check asked for while one is running joins it, and would miss orders placed since it began.
    say("Store back: one check must settle what was given up")
    checks.live(("A05", "live recovery after the store outage", "notifications.py", "outage-finish", waiting, new))
    say("Everything at once for eight more orders")
    checks.live(("A04", "live, simultaneous notifications, approvals and check", "notifications.py", "burst"))


def failures(args):
    """Only the failure scenarios, on the test stack a `verify --keep` left behind."""
    stack = Stack("test")
    stack.require_running()
    checks = Checks(stack)
    break_things(checks)
    # `verify` runs these scripts completely; here only the failure scenarios are due.
    checks.require_commands("failures.py", "fulfillment.py", "notifications.py")
    if checks.failed():
        raise Failure(f"failed: {checks.failed()}")
    say("All failure scenarios passed")


def load(args):
    """Many orders in the real store of the running test stack, with the use of memory and processor."""
    require_resources()
    stack = Stack("test")
    stack.require_running()
    peaks, stop = {}, threading.Event()

    def watch():
        while not stop.is_set():
            output = subprocess.run(["docker", "stats", "--no-stream", "--format", "{{json .}}",
                                     *(f"{stack.project}-{name}-1" for name in SERVICES)],
                                    capture_output=True, text=True, check=False).stdout
            for item in map(json.loads, output.splitlines()):
                memory, unit = re.match(r"([\d.]+)([KMG])iB", item["MemUsage"]).groups()
                now = (float(item["CPUPerc"].rstrip("%")), float(memory) * {"K": 1 / 1024, "M": 1, "G": 1024}[unit])
                name = item["Name"].removeprefix(f"{stack.project}-").removesuffix("-1")
                peaks[name] = [round(max(pair)) for pair in zip(now, peaks.get(name, (0, 0)), strict=True)]

    watcher = threading.Thread(target=watch)
    watcher.start()
    try:
        say(f"{args.orders} orders in the real store")
        code = stack.live("load.py", str(args.orders), limit=300 + 10 * args.orders)
    finally:
        stop.set()
        watcher.join()
    if code:
        raise Failure(f"load.py reported a divergence (exit {code})")
    result = json.loads((stack.local / f"evidence/load_{args.orders}.json").read_text())
    save_result(f"load_{args.orders}", {**result, "peak_cpu_percent_and_memory_mb": peaks})


def verify(args):
    """Every required check in fresh, disposable stacks. Any failure or omission is fatal."""
    stack = Stack("test")
    checks = Checks(stack)
    results, record, live = checks.results, checks.record, checks.live

    require_resources()
    # One heavy part after the other: this shares the machine with other work.
    unit = subprocess.run([sys.executable, __file__, "test"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False)
    output = unit.stdout
    print(output)
    ran = re.search(r"^\[.*\] (\d+) tests ran$", output, re.M)  # the total, not one group
    discovered = sum(discover_tests().values())
    unit_ok = unit.returncode == 0 and ran and int(ran[1]) == discovered
    for check in ("A03", "A04", "A05", "A06", "A07", "A08", "A09", "A10"):
        record(check, "addon tests, in-memory store", unit_ok, f"{ran[1] if ran else 0} of {discovered} ran")
    tools = re.search(r"Tools: .* tests passed", output)
    record("Tools", "limits and waiting", tools, tools[0] if tools else "")
    workload = re.search(r"WORKLOAD .*", output)
    record("Workload", "simulator, not live throughput", unit_ok and workload, workload[0] if workload else "")

    say("Removing the previous test stack, then installing from nothing")
    stack.destroy()
    stack.bring_up()
    if stack.live("blocked.py"):
        raise Failure("The walkthrough order could not be prepared")
    say("Live scenarios against the real store")
    live(("A02", "one real order end to end", "first_order.py"),
         ("A03", "live, ten notifications and a late replay", "replay.py"),
         ("A10", "live boundaries", "checks.py", "boundaries"))
    live(("A09", "live paging", "checks.py", "paging"))  # alone: it changes the page size and the checkpoint
    say("Taking Odoo down while the store keeps selling")
    stack.compose("stop", "odoo", capture=True)
    [order] = live(("A05", "order placed during an outage", "checks.py", "outage-order"))
    stack.compose("up", "-d", "--wait", "odoo", capture=True)
    live(("A05", "live recovery after the outage", "checks.py", "outage-recover", order))
    break_things(checks)

    say("Updating the module and bootstrapping a second time")
    [before] = live(("A01", "state before", "checks.py", "state"))
    stack.bring_up()
    stack.live("blocked.py")
    [after] = live(("A01", "state after", "checks.py", "state"))
    checks.require_commands("checks.py", "failures.py", "fulfillment.py", "notifications.py")
    record("A01", "bindings, subscriptions and seeds unchanged", before == after and
           json.loads(after)["topics"] == ["order.created", "order.updated"])

    say("Browser")
    if subprocess.run(["docker", "build", "-q", "-t", f"{stack.project}-browser", str(ROOT / "deploy/browser")],
                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False, timeout=STEP_LIMIT).returncode:
        raise Failure("The browser image could not be built")
    browser = stack.compose("run", "--rm", "--no-deps", "-T", "browser", capture=True, check=False, limit=TEST_LIMIT).stdout
    passed = re.search(r"(\d+) passed", browser)
    wanted = (ROOT / "tests/e2e/test_order_exceptions.py").read_text().count("\ndef test_")
    browser_ok = passed and int(passed[1]) == wanted and "failed" not in browser and "skipped" not in browser
    if not browser_ok:
        print(browser[-4000:])
    for check in ("A05", "A06", "A11"):
        record(check, "browser on the live systems", browser_ok, f"{passed[1] if passed else 0} of {wanted} passed")
    required = {f"A{n:02}" for n in range(1, 12)} | {"Workload", "Tools"}
    missing, failed = sorted(required - results.keys()), checks.failed()
    report = LOCAL / "verification.json"
    report.write_text(json.dumps({
        "source_sha256": source_hash(), "finished_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "seconds": round(time.monotonic() - STARTED), "results": results}, indent=2) + "\n")
    evidence = LOCAL / "evidence"
    shutil.rmtree(evidence, ignore_errors=True)
    shutil.copytree(stack.local / "evidence", evidence)
    if not args.keep:
        stack.destroy()
    say(f"Source {source_hash()[:16]}, report {report}")
    if missing or failed:
        raise Failure(f"failed: {failed or 'none'}; not run: {missing or 'none'}")
    print("All required checks passed. A12 (the packaged archive) is separate: make package")


def source_files():
    """Files that make up the public source: tracked or new, never ignored."""
    listing = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-co", "--exclude-standard", "-z"],
                             capture_output=True, text=True)
    if listing.returncode == 0 and (ROOT / ".git").exists():
        names = [n for n in listing.stdout.split("\0") if n and (ROOT / n).is_file()]
    else:  # extracted from the archive
        names = [str(p.relative_to(ROOT)) for p in ROOT.rglob("*")
                 if p.is_file() and not {".local", "__pycache__"} & set(p.relative_to(ROOT).parts)]
    return sorted(names)


def source_hash():
    """One hash over tested source. Documentation and pictures may change without a new test run."""
    digest = hashlib.sha256()
    for name in source_files():
        if not name.startswith("docs/") and not name.endswith(".md"):
            digest.update(name.encode() + b"\0" + hashlib.sha256((ROOT / name).read_bytes()).digest())
    return digest.hexdigest()


def package(args):
    """Build the source archive, then prove it works from a new directory with new ports and volumes (A12)."""
    require_resources()
    git = ["git", "-C", str(ROOT)]
    if subprocess.run([*git, "status", "--porcelain"], capture_output=True, text=True, check=True).stdout:
        raise Failure("Commit the work first: the archive is built from a clean revision")
    revision = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    archive = output / "orderrelay.zip"
    subprocess.run([*git, "archive", "--format=zip", "--prefix=orderrelay/", "-o", str(archive), revision], check=True)
    known_secrets = [value for path in LOCAL.glob("*/stack.env") for line in path.read_text().splitlines()
                     for key, _, value in [line.partition("=")] if key.endswith(("_PASSWORD", "_KEY", "_SECRET"))]
    with zipfile.ZipFile(archive) as bundle:
        names = [name for name in bundle.namelist() if not name.endswith("/")]
        for name in names:
            if re.search(r"PROGRESS|ODOO_ORDERRELAY|/private/|/\.local/|/\.git/|\.(env|log|pem|key|sql|dump)$", name):
                raise Failure(f"{name} must not be published")
            data = bundle.read(name)
            if any(secret.encode() in data for secret in known_secrets):
                raise Failure(f"{name} contains a generated local secret")
        checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
        (output / "orderrelay.zip.sha256").write_text(f"{checksum}  orderrelay.zip\n")
        say(f"{len(names)} files, {archive.stat().st_size // 1024} KiB, sha256 {checksum}")
        workdir = Path(tempfile.mkdtemp(prefix="archive-check-", dir=output))
        bundle.extractall(workdir)
    source = workdir / "orderrelay"
    results = []
    try:
        for command in ("doctor", "demo", "replay", "recover", "verify", "stop"):
            say(f"make {command}, in the extracted copy")
            started = time.monotonic()
            with (workdir / f"{command}.log").open("w") as log:
                code = subprocess.run(["make", command], cwd=source, stdout=log, stderr=subprocess.STDOUT, check=False).returncode
            results.append({"command": f"make {command}", "exit": code, "seconds": round(time.monotonic() - started)})
            if code:
                raise Failure(f"make {command} failed:\n{(workdir / f'{command}.log').read_text()[-4000:]}")
    finally:
        report = source / ".local/verification.json"
        (output / "release-receipt.json").write_text(json.dumps({
            "check": "A12", "passed": len(results) == 6 and not any(item["exit"] for item in results),
            "archive_sha256": checksum, "revision": revision, "source_sha256": source_hash(),
            "finished_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "commands": results,
            "verification_inside_the_copy": json.loads(report.read_text()) if report.exists() else None}, indent=2) + "\n")
        subprocess.run(["make", "remove"], cwd=source, capture_output=True, check=False)
    shutil.rmtree(workdir)
    say(f"A12 passed. Receipt: {output / 'release-receipt.json'}")


def remove(args):
    """Delete this directory's own stacks, including their data. With --mode only that one."""
    modes = [args.only_mode] if args.only_mode else list(PREFERRED_PORTS)
    for mode in modes:
        Stack(mode).destroy()
    print(f"Removed containers, volumes and generated secrets: {', '.join(modes)}. Other projects are untouched.")


def stop(args):
    Stack(args.mode).stop()
    print(f"Stopped the {args.mode} stack. Its data is kept; `make demo` starts it again.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=sorted(PREFERRED_PORTS), help="demo unless stated; remove takes both")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, function in {
        "doctor": doctor, "demo": demo, "credentials": credentials, "stop": stop,
        "replay": scenario("replay.py"), "recover": scenario("recover.py"), "failures": failures, "lint": lint,
        "remove": remove,
    }.items():
        commands.add_parser(name).set_defaults(function=function)
    test = commands.add_parser("test", help="run the addon's tests in a disposable stack")
    test.add_argument("--reuse", action="store_true", help="keep the installed database between runs")
    test.add_argument("--show", type=int, default=5, help="failures to print per group")
    test.set_defaults(function=unit_tests)
    full = commands.add_parser("verify", help="run every required check in fresh stacks")
    full.add_argument("--keep", action="store_true", help="leave the test stack running afterwards")
    full.set_defaults(function=verify)
    synthetic = commands.add_parser("workload", help="measure many orders against an in-memory store")
    synthetic.add_argument("--answer-ms", type=int, default=20, help="answer time of the in-memory store")
    synthetic.set_defaults(function=workload)
    live_load = commands.add_parser("load", help="measure many orders in the real store of the running test stack")
    live_load.set_defaults(function=load)
    for command in (synthetic, live_load):
        command.add_argument("--orders", type=order_count, default=100, help=f"at most {MAX_ORDERS}")
    update = commands.add_parser("upgrade", help="update a filled database of an older release to this version")
    update.add_argument("--from", dest="previous", required=True, metavar="ZIP", help="archive of the older release")
    update.set_defaults(function=upgrade)
    for command in (synthetic, update):
        command.add_argument("--reuse", action="store_true", help="keep the installed database between runs")
    release = commands.add_parser("package", help="build the source archive and test it from a new directory")
    release.add_argument("--output", default=str(LOCAL / "release"))
    release.set_defaults(function=package)
    args = parser.parse_args()
    args.only_mode, args.mode = args.mode, args.mode or os.environ.get("ORDERRELAY_MODE", "demo")
    try:
        args.function(args)
    except Failure as failure:
        print(f"\nerror: {failure}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
