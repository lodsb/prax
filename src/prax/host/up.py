"""``prax up``: the processes prax keeps alive on this host.

prax owns its process model; the operating system's only job is to start
one process at login and start it again if it vanishes. ``run:`` in
``prax.yaml`` says which of prax's roles this host runs and with what::

    run:
      llama-server: {model: server-35b}    # the models: entry, with its serve: block
      reranker:     {model: ranker}        # optional: a second server, a cross-encoder
      door:         {host: 0.0.0.0, port: 8000}
      worker:       {interval: 20, nightly: "03:00"}

The supervisor starts them in that order with real health gates (the
worker once the door answers, with patience for a model server loading
for a minute), restarts what dies with a capped backoff, stops them in
reverse order, and writes each one's output to ``<data dir>/logs/<name>.log``
(rotated on every start, ten kept) and its own lines to ``up.log``. It
has no port and no state: a pid file and a status file under
``<data dir>/run/``, and a command queue (one file per command,
``run/commands/``) the ``prax up --stop`` and ``--restart`` commands
write, which is what works the same on every platform. Children get no
console on Windows and a session of their own
elsewhere, so no terminal window can end them; on Windows they are also
in a job object that ends them if the supervisor itself is killed.

The timed passes are not here: ``maintain`` and ``backup`` run on the
door's own clock (``schedule:``, ``prax.host.schedule``) and the nightly
backlog pass is the worker's (``nightly:`` above). What is left for an
operating system is one login entry, which ``prax.host.autostart`` writes.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from prax import catalog, config
from prax.host import hostinfo, lease, readers
from prax.wall import strength

# the roles and the processes, from where they are defined: a caller may
# still write ``up.<name>`` for any of them
from .process import (  # noqa: F401
    COMMANDS,
    COMMITS,
    KEEP_LOGS,
    LOADS,
    PIDFILE,
    STATUS,
    SWAPS,
    _alive,
    _await_state,
    _clear_commands,
    _commands_sent,
    _JobObject,
    _now,
    _spawn_kwargs,
    command,
    descendants,
    end_leftovers,
    healthy,
    logs_dir,
    restart,
    rotate,
    run_dir,
    running_pid,
    start,
    status,
    stop,
    swap,
    unswap,
)
from .roles import (  # noqa: F401
    CACHE_RAM_MB,
    DOOR_PATIENCE,
    GROUP_KEYS,
    MARKER_PORT,
    MARKER_VRAM_MB,
    OCR_CACHE_RAM_MB,
    ROLE_KEYS,
    ROLES,
    SERVE_KEYS,
    SERVER_KEYS,
    SERVER_PATIENCE,
    SWAP_WHEN,
    Role,
    UpError,
    _grouped,
    _health_of,
    _python,
    _s,
    _swap_setting,
    environment,
    llama_argv,
    llama_binary,
    marker_role,
    model_path,
    ocr_role,
    prax_command,
    roles,
)

BACKOFF = (1, 2, 4, 8, 16, 32, 60)  # seconds before a restart, per failure in a row
STABLE_SECONDS = 300  # a process that lived this long starts the backoff over
STOP_GRACE = 10.0  # seconds a process gets to end on its own
TICK = 1.0
BACK_WHEN = ("idle", "never")  # when the group goes back to what held it
GROUP_QUIET = 90.0  # seconds of no work for the borrower before it goes back
DEMAND_SECONDS = 20.0  # how often the supervisor asks the door what waits
LOADS_KEPT = 5  # load times kept per role; the status says their median
# commit a loading role must leave free by default (Windows, where commit
# is enforced; ``host.commit_reserve_mb`` in prax.yaml says another:
# on 2026-10-06 the 27B beside marker left 628 MB, and a page file of twice
# the RAM is what keeps the desktop alive past that)
COMMIT_RESERVE_MB = 4096
SWAPS_KEPT = 5000  # swap lines kept (a busy day makes a few dozen)
IDLE_POLL = 30.0  # how often an idle-watched server's /metrics is read
LEASE_SECONDS = 5.0  # how often a waiting lease is asked after (gpu status)
BLOCKED_SECONDS = 300.0  # a wait this long beside unleased memory is said
KEEPER_RETRY = 30.0  # seconds before a role's keeper that failed tries again
# a leased role whose gpu run found no card (nvidia-smi does not answer: a
# driver upgraded under the loaded module, 2026-12-04, 182 restarts in 17 h)
# tries again this often, not on the restart backoff
CARD_SECONDS = 300.0
TREE_SECONDS = 10.0  # how often a running role's process tree is taken
STATUS_TRIES = 25  # replaces of the status file, 20 ms apart, while a reader holds it


class Supervisor:
    """Keeps the roles alive until told to stop. ``run()`` blocks in the
    calling thread (the one that gets the signals); ``say`` gets each
    event as a line, the log file gets them all."""

    def __init__(
        self,
        roles_: list[Role],
        *,
        data_dir: Path,
        say: Callable[[str], None] | None = None,
        tick: float = TICK,
        backoff: tuple[int, ...] = BACKOFF,
        stable: float = STABLE_SECONDS,
        grace: float = STOP_GRACE,
        cwd: Path | None = None,
        rebuild: Callable[[], list[Role]] | None = None,
    ) -> None:
        self.roles = roles_
        # the roles as prax.yaml says now (``roles.roles``): a role starts
        # with the command the file gives at its start, not at the
        # supervisor's (2026-11-30: a model's serve.thinking reached its
        # server only through a restart of the whole supervisor)
        self.rebuild = rebuild
        self.data_dir = data_dir
        self.logs = logs_dir(data_dir)
        self.run_dir = run_dir(data_dir)
        self.say = say
        self.tick = tick
        self.backoff = backoff
        self.stable = stable
        self.grace = grace
        self.cwd = cwd or config.REPO_ROOT
        self.stopping = threading.Event()
        self.lock = threading.Lock()
        self._status_lock = threading.Lock()  # the status file, one writer
        self.procs: dict[str, subprocess.Popen[bytes]] = {}
        self.state: dict[str, dict[str, Any]] = {
            r.name: {
                "state": "waiting",
                "pid": None,
                "since": None,
                "restarts": 0,
                "exit": None,
                "next": None,
                # what the status says of it for the plan and the Jobs view:
                # the roles that move with it, its load time before one is
                # measured, and where its venv differs from its lock
                "with": list(r.companions),
                "load_guess_s": r.load_guess_s,
                "drift": list(r.drift),
            }
            for r in roles_
        }
        self.restart_now: set[str] = set()
        self.paused: set[str] = set()  # roles told to stop until told to start
        # the roles a person stopped (``--stop <role>``): neither the door's
        # demand nor its plan starts one again, only ``--start``, a restart
        # or a swap a person asks for. Without it a model server that had
        # gone idle was only marked paused and the next step that wanted
        # it loaded it again (2026-10-12: the card asked for an experiment)
        self.held: set[str] = set()
        # a group's resource on loan: who has it, who had it, when it goes
        # back (``_groups``). Empty until a swap is asked for
        self.groups: dict[str, dict[str, Any]] = {}
        self.demand: dict[str, Any] = {}  # what the door says waits, per role
        self.now: dict[str, Any] = {}  # the roles a person said do it now for
        self.ask_holds = False  # an ask keeps the card where it is …
        self.ask_roles: set[str] = set()  # … with the roles that answer them
        self._unbuilt: str | None = None  # why prax.yaml did not build, said
        self.asking: set[str] = set()  # roles an ask waits on or holds
        self.card_said = False  # "the card does not answer" said, until it does
        self.plan: list[dict[str, Any]] = []  # the door's plan: what goes next
        self._demand_at = 0.0
        # servers stopped for being quiet (``idle_minutes``), and per
        # watched server the last activity count, when it last moved and
        # when /metrics was last read
        self.idled: set[str] = set()
        self._activity: dict[str, dict[str, Any]] = {}
        # how long each role took from start to ready, the last few: what a
        # swap costs (stage AI), kept across runs of the supervisor
        self.loads: dict[str, list[float]] = self._read_loads()
        # each role's peak committed memory as measured (its job object),
        # kept across runs: what it needs of commit when it loads next
        self.commits: dict[str, int] = self._read_commits()
        for name, fields in self.state.items():
            fields["load_s"] = self.load_seconds(name)
        self.started = _now()
        self.jobs: dict[str, _JobObject] = {}  # Windows: one per role, its tree
        # elsewhere each role's tree as last seen, pid to start time: what
        # it started in sessions of their own outlives it otherwise
        self.trees: dict[str, dict[int, str]] = {}
        self.paused.update(r.name for r in roles_ if r.on_demand)
        self._drift_said: set[str] = set()  # said once a run, at its first start
        self._broker_said = False  # host.broker without a gpu command, said once
        self._problems_said: set[str] = set()  # the catalog's, each said once
        # what is wrong with the token the door is started with, read again
        # at each start of it (wall.strength; prax up --status shows it)
        self.token_warning = strength.weakness(
            environment(self.data_dir).get("PRAX_TOKEN")
        )
        self.log = logging.getLogger("prax.up")
        self._threads: list[threading.Thread] = []

    # -- words

    def _say(self, text: str) -> None:
        self.log.info(text)
        if self.say:
            self.say(f"{time.strftime('%H:%M:%S')} {text}")

    def _say_problems(self) -> None:
        """What prax.yaml says that cannot work (``catalog.problems``), each
        said once a run: a step whose model no role serves waits for
        nothing, and nothing else would tell."""
        try:
            problems = catalog.current().problems
        except Exception as exc:  # noqa: BLE001 - the roles' own build says more
            problems = (f"does not read: {exc}",)
        for p in problems:
            if p not in self._problems_said:
                self._problems_said.add(p)
                self._say(f"prax.yaml: {p}")

    def _set(self, name: str, **fields: Any) -> None:
        with self.lock:
            self.state[name].update(fields)
        self._write_status()

    def _write_status(self) -> None:
        with self.lock:
            snapshot = {
                "pid": os.getpid(),
                "started": self.started,
                "updated": _now(),
                "data_dir": str(self.data_dir),
                "roles": {r.name: dict(self.state[r.name]) for r in self.roles},
                "groups": self._group_status(),
                "waiting": dict(self.demand),
                "token_warning": self.token_warning,
            }
        path = self.run_dir / STATUS
        # one writer at a time and a temporary file of each thread's own:
        # the heartbeat and a role's thread wrote one shared .tmp at once
        # and a reader then saw half a file (the review of 2026-10-04)
        tmp = path.with_name(f"{path.name}.{threading.get_ident()}.tmp")
        with self._status_lock, contextlib.suppress(OSError):
            tmp.write_text(json.dumps(snapshot, indent=1), encoding="utf-8")
            # on Windows a replace fails while a reader (--status, the tray)
            # has the file open, and the change was lost until the next
            # heartbeat (CI's Windows job, 2026-10-10 and -17): try again
            for attempt in range(STATUS_TRIES):
                try:
                    tmp.replace(path)
                    break
                except PermissionError:
                    if attempt == STATUS_TRIES - 1:
                        raise
                    time.sleep(0.02)

    # -- one role

    def _gate(self, role: Role) -> None:
        """Wait for the role this one comes after, up to its patience, or
        until this one is told to stay down."""
        if not role.after:
            return
        deadline = time.monotonic() + role.patience
        said = False
        while not self.stopping.is_set() and role.name not in self.paused:
            with self.lock:
                up = self.state.get(role.after, {}).get("state") == "up"
            if up:
                return
            if time.monotonic() > deadline:
                self._say(
                    f"{role.name}: starting without waiting longer for {role.after}"
                )
                return
            if not said:
                self._say(f"{role.name}: waiting for {role.after}")
                said = True
            self.stopping.wait(self.tick)

    def _trim_own_logs(self, role: Role) -> None:
        """The files the role's process writes itself, cut to their last
        lines while it is not running (``readers.trim_log``): surya's
        server log grew 78 MB in one night and was never rotated."""
        for pattern in role.own_logs:
            path = Path(pattern).expanduser()
            with contextlib.suppress(OSError):
                gave = readers.trim_log(path)
                if gave:
                    self._say(f"{role.name}: {path.name} trimmed by {gave >> 20} MB")

    def _start(self, role: Role) -> subprocess.Popen[bytes] | None:
        self._trim_own_logs(role)
        if role.drift and role.name not in self._drift_said:
            self._drift_said.add(role.name)
            shown = "; ".join(role.drift[:5])
            more = f" and {len(role.drift) - 5} more" if len(role.drift) > 5 else ""
            self._say(
                f"{role.name}: its venv differs from its lock: {shown}{more}"
                " (prax up --lock, once the upgrade is measured)"
            )
        argv = self._leased_argv(role) or role.argv
        log_path = rotate(self.logs, role.name)
        env = environment(self.data_dir)
        env.update(role.env)
        if role.name == "door":
            self.token_warning = strength.weakness(env.get("PRAX_TOKEN"))
        try:
            log = open(log_path, "ab")  # noqa: SIM115 - the child owns it
        except OSError as exc:
            self._say(f"{role.name}: cannot open {log_path}: {exc}")
            return None
        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                cwd=str(self.run_dir if role.scratch else self.cwd),
                env=env,
                **_spawn_kwargs(),
            )
        except OSError as exc:
            self._say(f"{role.name}: cannot start {role.argv[0]}: {exc}")
            return None
        finally:
            log.close()
        job = self.jobs.get(role.name) or _JobObject()
        self.jobs[role.name] = job
        if not job.assign(proc) and sys.platform == "win32":
            self._say(
                f"{role.name}: not in the job object (survives a killed supervisor)"
            )
        with self.lock:
            self.procs[role.name] = proc
            self.trees[role.name] = {}
        self._set(
            role.name,
            state="starting" if role.health else "up",
            pid=proc.pid,
            since=_now(),
            next=None,
        )  # `exit` stays: the last one, until the next
        self._say(f"{role.name}: started (pid {proc.pid})")
        return proc

    def _leased_argv(self, role: Role) -> list[str] | None:
        """The role's command under a lease of the card's broker, when
        ``host.broker`` asks for one and the role takes the card
        (``prax.host.lease``); None otherwise."""
        if not lease.wanted():
            return None
        if not lease.available():
            if not self._broker_said:
                self._broker_said = True
                self._say(
                    "host.broker: no gpu command (uv tool install"
                    " git+https://github.com/lodsb/gpulease, or"
                    " host.broker_command); the card's roles start without a lease"
                )
            return None
        return lease.argv(role)

    def _current(self, role: Role) -> Role:
        """The role as ``prax.yaml`` says now, for its next start: its
        command, environment and what it needs, read again. A file that no
        longer builds keeps the role as it was, said once; a role the file
        no longer names keeps its old command (adding or removing a role
        is a restart of the supervisor)."""
        if self.rebuild is None:
            return role
        try:
            fresh = {r.name: r for r in self.rebuild()}
        except Exception as exc:  # noqa: BLE001 - the old command still runs
            # said once a fault, not at every start of every role (review
            # of 2026-12-05, H6); said again once the file built
            if str(exc) != self._unbuilt:
                self._unbuilt = str(exc)
                self._say(f"roles start as before; prax.yaml does not build: {exc}")
            return role
        self._unbuilt = None
        self._say_problems()
        new = fresh.get(role.name)
        if new is None or new == role:
            return role
        if (new.argv, new.env) != (role.argv, role.env):
            self._say(f"{role.name}: starts with its command as prax.yaml says now")
        with self.lock:
            self.roles = [new if r.name == role.name else r for r in self.roles]
        return new

    def _backoff(
        self,
        name: str,
        immediate: bool,
        failures: int,
        lived: float,
        leased_exit: int | None,
    ) -> tuple[int, int, str | None]:
        """The failures counted, the seconds before the next start, and why
        the card does not answer when that is what stopped the role.
        ``leased_exit`` is the exit code of a role started under a lease."""
        if immediate:
            return 0, 0, None
        failures = 1 if lived >= self.stable else failures + 1
        delay = self.backoff[min(failures, len(self.backoff)) - 1]
        card = None
        if leased_exit == lease.NO_LEASE:
            card = self._card_down(name)
            if card is not None:
                delay = max(delay, int(CARD_SECONDS))
        return failures, delay, card

    def _card_down(self, name: str) -> str | None:
        """A leased role's ``gpu run`` gave up without a lease (exit 75):
        why, when the card itself does not answer, said once until it does
        (the role then tries again every ``CARD_SECONDS``); else None."""
        why = lease.card_trouble()
        if why is None:
            self.card_said = False
            return None
        if not self.card_said:
            self.card_said = True
            self._say(
                f"{name}: the card does not answer ({why}); every role on it"
                f" tries again every {CARD_SECONDS:.0f} s. A driver upgraded under"
                " the loaded module needs a reboot"
            )
        return why

    def _lease_priority(self, name: str, pid: int, now: str) -> str:
        """The priority of the role's lease, changed when an ask began or
        stopped waiting on its server or holding it: ``interactive`` while
        it does, so a batch job elsewhere on the host does not have the
        server stopped under a person's question, and the host's again
        after (AY 3)."""
        want = lease.priority_for(name in self.asking)
        if want == now or not lease.set_priority(pid, want):
            return now  # unchanged, or its gpu run has no lease yet: again later
        why = "an ask waits on it or holds it" if want != lease.priority() else "no ask"
        self._say(f"{name}: its lease at {want} ({why})")
        return want

    def _keep_guarded(self, role: Role) -> None:
        """A role's keeper, which never ends while the supervisor runs. A
        fault in it is said, the child it lost track of is ended, and it
        starts over after ``KEEPER_RETRY``. On 2026-12-13 a supervisor
        older than the code read a prax.yaml naming the music pack's new
        section and refused it in ``_start`` (``lease.wanted``): the door's
        keeper died, the door stayed down and ``--start`` answered "not
        stopped", until the supervisor itself was restarted."""
        while not self.stopping.is_set():
            try:
                self._keep(role)
                return
            except Exception as exc:  # noqa: BLE001 - said, and kept again
                hint = (
                    "; a prax.yaml newer than this supervisor (since"
                    f" {self.started}) needs it restarted: prax up --stop, then"
                    " prax up (a login entry's service starts it itself)"
                    if isinstance(exc, config.ConfigError)
                    else ""
                )
                self._say(
                    f"{role.name}: its keeper failed: {type(exc).__name__}: {exc}"
                    f"{hint}; again in {KEEPER_RETRY:.0f} s"
                )
                # each on its own: a child that would not end still leaves
                # the role shown down (the review of 2026-12-13)
                with contextlib.suppress(Exception):
                    self._end_running(role.name)
                with contextlib.suppress(Exception):
                    self._set(role.name, state="down", pid=None, next=None)
                self.stopping.wait(KEEPER_RETRY)

    def _keep(self, role: Role) -> None:
        failures = 0
        while not self.stopping.is_set():
            if role.name in self.paused:
                state = "idle" if role.name in self.idled else "paused"
                self._set(role.name, state=state, pid=None, next=None)
                while role.name in self.paused and not self.stopping.wait(self.tick):
                    pass
                failures = 0
                continue
            self._gate(role)
            if self.stopping.is_set():
                break
            if role.name in self.paused:
                continue  # stopped while it waited: a swap, or a person
            role = self._current(role)
            proc = self._start(role)
            began = time.monotonic()
            under_lease = False
            if proc is not None:
                ready = role.health is None
                leased = under_lease = self._leased_argv(role) is not None
                tree_at = time.monotonic() + 2 * self.tick
                lease_at = began_wait = prio_at = time.monotonic()
                blocked_said = False
                # the lease's priority as gpu run asked it; raised while an
                # ask waits on the server or holds it (_lease_priority)
                prio = lease.priority() if leased else None
                while proc.poll() is None:
                    if time.monotonic() >= tree_at:
                        self._remember_tree(role.name, proc)
                        tree_at = time.monotonic() + TREE_SECONDS
                    if leased and not ready and time.monotonic() >= lease_at:
                        # its gpu run waits for the card: say so, and count
                        # its load time from the grant
                        lease_at = time.monotonic() + LEASE_SECONDS
                        waits, others = lease.waiting(proc.pid)
                        if waits:
                            if self.state[role.name].get("waits") is None:
                                self._set(role.name, waits="the card")
                                self._say(
                                    f"{role.name}: waits for the card (gpu status)"
                                )
                            if (
                                others
                                and not blocked_said
                                and time.monotonic() - began_wait > BLOCKED_SECONDS
                            ):
                                blocked_said = True
                                held = ", ".join(
                                    f"pid {pid} ({mb} MiB)" for pid, mb in others
                                )
                                self._set(
                                    role.name,
                                    waits=f"the card, held without a lease by {held}",
                                )
                                self._say(
                                    f"{role.name}: waits on the card's memory that"
                                    f" no lease holds: {held}"
                                )
                            began = time.monotonic()
                        elif waits is False:
                            leased = False
                            self._set(role.name, waits=None)
                    if prio is not None and time.monotonic() >= prio_at:
                        prio_at = time.monotonic() + LEASE_SECONDS
                        prio = self._lease_priority(role.name, proc.pid, prio)
                    if not ready and healthy(role.health or ""):
                        ready = True
                        took = time.monotonic() - began
                        # answering, it has the card: a wait said before
                        # the grant was seen is over (the review of 12-05)
                        self._set(role.name, state="up", waits=None)
                        self._say(f"{role.name}: up ({took:.0f} s from start)")
                        self._loaded(role, proc, took)
                    if self.stopping.wait(self.tick):
                        break
                if proc.poll() is not None:
                    self._end_leftovers(role.name)
                if self.stopping.is_set():
                    break
                code = proc.returncode
                lived = time.monotonic() - began
                self._trim_own_logs(role)
            else:
                code, lived = None, 0.0
            immediate = role.name in self.restart_now
            self.restart_now.discard(role.name)
            failures, delay, card = self._backoff(
                role.name, immediate, failures, lived, code if under_lease else None
            )
            with self.lock:
                self.state[role.name]["restarts"] += 1
            self._set(
                role.name,
                state="down",
                pid=None,
                waits=f"the card, which does not answer ({card})" if card else None,
                exit=code,
                next=_now() if not delay else None,
            )
            what = (
                "asked to restart"
                if immediate
                else f"exited with {code} after {lived:.0f} s"
                if proc
                else "did not start"
            )
            self._say(f"{role.name}: {what}; restart in {delay} s")
            if self.stopping.wait(delay):
                break

    # -- all of them

    def _control(self) -> None:
        """Every command queued since the last tick, in order: the files
        of the commands directory by name (a timestamp, the sender's
        pid, a counter), each read and removed; a file still under its
        temporary name is not there yet."""
        queue = self.run_dir / COMMANDS
        try:
            names = sorted(n for n in os.listdir(queue) if n.endswith(".json"))
        except OSError:
            return
        for name in names:
            path = queue / name
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:
                continue
            with contextlib.suppress(OSError):
                path.unlink()
            try:
                what = json.loads(text)
            except ValueError:
                continue
            self._command(what)

    def _command(self, what: dict[str, Any]) -> None:
        cmd = what.get("cmd")
        name = what.get("name")
        if cmd == "stop" and name not in (None, "", "all"):
            self._stop_role(str(name))
        elif cmd == "stop":
            self._say("asked to stop")
            self.stopping.set()
        elif cmd == "start":
            self._start_roles(
                list(self.paused)
                if name in (None, "", "all")
                else self._party(str(name))
            )
        elif cmd == "swap":
            self._swap(
                str(what.get("to") or ""),
                str(what.get("back_when") or "idle"),
                why="asked for",
                person=True,
            )
        elif cmd == "unswap":
            groups = (
                list(self.groups)
                if what.get("group") in (None, "", "all")
                else [str(what["group"])]
            )
            for group in groups:
                self._unswap(group, "asked for")
        elif cmd == "restart":
            self._restart_roles(
                [r.name for r in self.roles]
                if name in (None, "", "all")
                else [str(name)]
            )

    # -- a role's state: the transitions, each said once
    #
    # Four sets say it, and they are not exclusive: ``paused`` is any role
    # told to stay down, ``held`` the ones a person stopped and ``idled``
    # the ones stopped for being quiet (both are paused too), and
    # ``restart_now`` a restart asked for, read once by the role's loop.
    # Each change of them is one of the methods below (structure review
    # finding 23: they were 22 hand-written adds and discards, and one
    # that marked a role paused but not held started it again, 2026-10-12)

    def _end_running(self, name: str) -> None:
        """End the role's process when it has one that runs."""
        proc = self.procs.get(name)
        if proc is not None and proc.poll() is None:
            self._end(name, proc)

    def _hold(self, name: str) -> None:
        """Stopped by a person: down until a person starts it."""
        self.paused.add(name)
        self.held.add(name)
        self.idled.discard(name)  # stopped by a person, not for quiet

    def _release(self, name: str) -> None:
        """Started by a person: none of the reasons to stay down holds."""
        self.idled.discard(name)
        self.paused.discard(name)
        self.held.discard(name)

    def _quieted(self, name: str) -> None:
        """Stopped for being quiet, until work asks for it."""
        self.idled.add(name)
        self.paused.add(name)

    def _wake(self, name: str) -> None:
        """Back from quiet or from a loan; a person's hold stays."""
        self.idled.discard(name)
        self.paused.discard(name)

    def _pause(self, name: str) -> None:
        """Down for a swap: the card lent to another, or given back."""
        self.paused.add(name)

    def _lend_to(self, name: str) -> None:
        """The borrower of a swap and its companions: up, whatever held
        them, and no restart pending."""
        self.paused.discard(name)
        self.held.discard(name)
        self.restart_now.discard(name)

    def _stop_role(self, name: str) -> None:
        """A role, and the companions that move with it, stopped until a
        person starts them again."""
        if name not in self.state:
            self._say(f"no role named {name}")
            return
        for one in self._party(name):
            self._say(f"{one}: asked to stop until started again")
            self._hold(one)
            self._end_running(one)

    def _start_roles(self, names: list[str]) -> None:
        for one in names:
            role = next((r for r in self.roles if r.name == one), None)
            if role is None:
                self._say(f"no role named {one}")
            elif one in self.paused and self._crowded(role):
                # it does not fit beside the group's holder: a start is a
                # swap (2026-11-29: Strata started beside the 27B and
                # crashed five times on the full card)
                self._say(f"{one}: asked to start; its group is held, so a swap")
                self._swap(one, "idle", why="asked to start", person=True)
            elif one in self.paused:
                self._say(f"{one}: asked to start")
                self._release(one)
            else:
                self._say(f"{one}: not stopped")

    def _restart_roles(self, names: list[str]) -> None:
        for name in names:
            if name not in self.state:
                self._say(f"no role named {name}")
                continue
            self._release(name)  # a restart of a paused role starts it
            self.restart_now.add(name)
            self._end_running(name)

    # -- a model server that has loaded, and one that has been quiet

    def _read_commits(self) -> dict[str, int]:
        with contextlib.suppress(OSError, ValueError, AttributeError):
            got = json.loads((self.run_dir / COMMITS).read_text(encoding="utf-8"))
            return {str(name): int(mb) for name, mb in got.items()}
        return {}

    def _note_commits(self) -> None:
        """Each running role's peak commit, read off its job object, kept
        where it grew (``run/commit.json``)."""
        grew = False
        for name, job in list(self.jobs.items()):
            peak = job.peak_commit_mb()
            if peak and peak > self.commits.get(name, 0):
                self.commits[name] = peak
                grew = True
        if grew:
            with contextlib.suppress(OSError):
                self.run_dir.mkdir(parents=True, exist_ok=True)
                (self.run_dir / COMMITS).write_text(
                    json.dumps(self.commits), encoding="utf-8"
                )

    def _commit_need(self, role: Role) -> int:
        """What a role will commit when it runs: as measured here, else its
        manifest's number, else its card and its RAM together."""
        measured = self.commits.get(role.name)
        if measured:
            return measured
        if role.needs_commit_mb:
            return role.needs_commit_mb
        return (role.needs_vram_mb or 0) + (role.needs_ram_mb or 0)

    def _read_loads(self) -> dict[str, list[float]]:
        with contextlib.suppress(OSError, ValueError, AttributeError):
            got = json.loads((self.run_dir / LOADS).read_text(encoding="utf-8"))
            return {
                str(name): [float(x) for x in seconds][-LOADS_KEPT:]
                for name, seconds in got.items()
            }
        return {}

    def load_seconds(self, name: str) -> float | None:
        """The role's typical load time, start to ready: the median of the
        last few, or None before the first."""
        seconds = sorted(self.loads.get(name) or [])
        return seconds[len(seconds) // 2] if seconds else None

    def _note_load(self, name: str, seconds: float) -> None:
        kept = [*self.loads.get(name, []), round(seconds, 1)][-LOADS_KEPT:]
        self.loads[name] = kept
        with contextlib.suppress(OSError):
            self.run_dir.mkdir(parents=True, exist_ok=True)
            (self.run_dir / LOADS).write_text(json.dumps(self.loads), encoding="utf-8")
        self._set(name, load_s=self.load_seconds(name))

    def _loaded(
        self, role: Role, proc: subprocess.Popen[bytes], took: float | None = None
    ) -> None:
        """A server has answered its first health check: its load time is
        noted (``took``, start to ready), its quiet is counted from now,
        and its working set is trimmed (``trim``)."""
        if took is not None:
            self._note_load(role.name, took)
        self._activity[role.name] = {
            "count": None,
            "moved": time.monotonic(),
            "read": 0.0,
        }
        if not role.trim:
            return
        held = hostinfo.trim_working_set(proc.pid)
        if held is not None:
            self._say(f"{role.name}: working set trimmed ({held} MB before)")

    def _server_activity(self, role: Role) -> float | None:
        """How much the server has done so far (decode calls, and one for
        each request in flight), from its /metrics; None when it does not
        answer."""
        try:
            with urllib.request.urlopen(role.metrics or "", timeout=3) as r:
                text = r.read().decode("utf-8", "replace")
        except (urllib.error.URLError, OSError, ValueError):
            return None
        done = busy = 0.0
        if text.lstrip().startswith("{"):  # Strata's: JSON, not Prometheus
            try:
                got = json.loads(text)
                done = float((got.get("totals") or {}).get("requests") or 0)
                live = got.get("live") or {}
                state = live.get("state")
                busy = float(state in ("reading", "generating")) + float(
                    live.get("queued") or 0
                )
            except (ValueError, TypeError, AttributeError):
                return None
            return done + busy * 1e12 if busy else done
        for line in text.splitlines():
            name, _, value = line.partition(" ")
            with contextlib.suppress(ValueError):
                if name == "llamacpp:n_decode_total":
                    done = float(value)
                elif name == "llamacpp:requests_processing":
                    busy = float(value)
        return done + busy * 1e12 if busy else done  # in flight: always moved

    def _idle(self) -> None:
        """Every tick: a server with ``idle_minutes`` that has done nothing
        for that long is stopped and marked idle; an idle one whose work
        the door says waits (a worker's "not yet", an ask that found it
        gone) is started again. Loading takes minutes, so the quiet time
        is the hysteresis: the server stays until it has been unused for
        as long again."""
        watched = [r for r in self.roles if r.idle_minutes > 0]
        if not watched:
            return
        self._ask_demand()
        now = time.monotonic()
        for role in watched:
            name = role.name
            if name in self.idled:
                if int(self.demand.get(name, 0) or 0) > 0:
                    loan = self._lent_away(role)
                    if loan is not None:
                        # its card is on loan: it waits for it and comes back
                        # with it, rather than loading beside the borrower
                        # (2026-10-02: llama-server reloaded three minutes into
                        # marker's turn, both models on the card and in RAM)
                        if name not in loan["was_up"]:
                            loan["was_up"].append(name)
                            self._say(
                                f"{name}: work waits for it; after {loan['holder']}"
                            )
                        continue
                    if self._crowded(role):
                        continue  # the card is another member's: a swap, by the plan
                    self._say(f"{name}: work waits for it; loading again")
                    self._wake(name)
                continue
            with self.lock:
                up = self.state[name]["state"] == "up"
            seen = self._activity.get(name)
            if not up or name in self.paused or seen is None:
                continue
            if any(name in loan.get("was_up", ()) for loan in self.groups.values()):
                continue
            if any(
                loan.get("holder") == name and loan.get("back_when") == "never"
                for loan in self.groups.values()
            ):
                continue  # held until --unswap: a person uses it outside the door
            if now - seen["read"] < IDLE_POLL:
                continue
            seen["read"] = now
            count = self._server_activity(role)
            if count is None:
                continue
            if count != seen["count"]:
                seen["count"], seen["moved"] = count, now
                continue
            quiet = now - seen["moved"]
            if quiet >= role.idle_minutes * 60:
                self._say(
                    f"{name}: nothing for {quiet / 60:.0f} min; stopped until"
                    " work asks for it"
                )
                self._quieted(name)
                self._end_running(name)

    # -- the groups: roles that compete for one resource (the card)

    def _group_status(self) -> dict[str, Any]:
        """Every group ``run:`` declares, whether or not its resource is on
        loan: the members and what each wants of it, and the loan when
        there is one. A group only listed while borrowed would leave the
        Jobs view with nothing to offer until the first swap."""
        out: dict[str, Any] = {}
        for role in self.roles:
            if not role.group:
                continue
            group = out.setdefault(
                role.group,
                {
                    "members": [],
                    "needs_vram_mb": {},
                    "holder": None,
                    "was_up": [],
                    "back_when": None,
                    "fits": None,
                    "since": None,
                },
            )
            group["members"].append(role.name)
            group["needs_vram_mb"][role.name] = role.needs_vram_mb
            if role.companions:
                group.setdefault("with", {})[role.name] = list(role.companions)
        for name, loan in self.groups.items():
            group = out.setdefault(name, {"members": []})
            group.update({k: v for k, v in loan.items() if k != "quiet_since"})
        return out

    def _members(self, group: str) -> list[Role]:
        return [r for r in self.roles if r.group == group]

    def _party(self, name: str) -> list[str]:
        """The role and the companions that move with it (marker and its
        OCR server): what starts, stops and takes the card together."""
        role = next((r for r in self.roles if r.name == name), None)
        if role is None:
            return [name]
        return [name, *(c for c in role.companions if c in self.state)]

    def _fits(self, role: Role) -> bool:
        """Whether the role and its companions can have what they need of
        the card beside what is on it now, and of RAM when they say. Without
        a number for the card, no: the swap is what the group is for, and a
        wrong yes wedges two servers on one card. A RAM figure the host
        cannot check does not refuse; one it can, does (2026-10-02: marker
        and the 35B together ran the machine out of memory). On Windows the
        commit the party will take must leave ``host.commit_reserve_mb``
        (``COMMIT_RESERVE_MB``, 4 GB) free:
        a server's VRAM is charged to commit there, and on 2026-10-06 the
        27B fit beside marker on the card and left 628 MB."""
        party = [r for r in self.roles if r.name in self._party(role.name)]
        if any(r.needs_vram_mb is None for r in party):
            return False
        want = sum(r.needs_vram_mb or 0 for r in party)
        free = hostinfo.vram_free_mb()
        if free is not None:
            free -= self._loading_mb({r.name for r in party})
        if free is None or free < want:
            return False
        memory = hostinfo.memory()
        ram = sum(r.needs_ram_mb or 0 for r in party)
        ram_free = memory.get("ram_free_mb")
        if ram and ram_free is not None and ram_free < ram:
            return False
        commit_free = memory.get("commit_free_mb")
        if sys.platform != "win32" or commit_free is None:
            return True  # elsewhere commit is overcommitted, not a wall
        with self.lock:
            down = [
                r
                for r in party
                if self.state[r.name]["state"] not in ("up", "starting")
            ]
        need = sum(self._commit_need(r) for r in down)
        reserve = config.number(
            "host.commit_reserve_mb", "PRAX_COMMIT_RESERVE_MB", COMMIT_RESERVE_MB
        )
        return commit_free - need >= reserve

    def _loading_mb(self, besides: set[str]) -> int:
        """What the roles still starting will take of the card: a server
        that has not loaded yet holds little of it, so the card's free
        memory alone overstates the room (2026-12-05: after a boot Strata,
        23.5 GB, was let in beside the 27B while it loaded, and its lease
        then waited behind the 27B's 14.9 GB for ever). So does one that is
        about to start: not told to stay down, and not up. A holder woken by
        a give-back was in neither state for a moment, and a swap asked for
        then let the borrower in beside it (2026-12-27). A role half loaded
        is counted whole: a no costs a swap, a wrong yes a wedged card."""
        with self.lock:
            starting = {
                n
                for n, s in self.state.items()
                if s["state"] == "starting"
                or (s["state"] not in ("up", "stopped") and n not in self.paused)
            } - besides
        return sum(r.needs_vram_mb or 0 for r in self.roles if r.name in starting)

    def _swap(
        self, to: str, back_when: str = "idle", why: str = "", *, person: bool = False
    ) -> None:
        """Give the group's resource to ``to``: the members that hold it
        stop (unless it fits beside them), and go back when the door says
        no work is left for the borrower (``idle``) or never. A ``person``'s
        loan is not the plan's to end: only a person's "do it now" or
        ``--unswap`` does (``_follow_plan``)."""
        role = next((r for r in self.roles if r.name == to), None)
        if role is not None and role.companion_of in self.state:
            to = str(role.companion_of)  # a companion moves with its role
            role = next((r for r in self.roles if r.name == to), None)
        if role is None or not role.group:
            self._say(f"{to}: not a role of a group (run.{to}.group)")
            return
        if back_when not in BACK_WHEN:
            self._say(f"swap: back_when must be one of {', '.join(BACK_WHEN)}")
            return
        group = role.group
        members = self._members(group)
        party = self._party(to)
        was_up = [
            r.name for r in members if r.name not in party and r.name not in self.paused
        ]
        fits = self._fits(role)
        if not fits:
            for name in was_up:
                self._pause(name)
                self._end_running(name)
        self.groups[group] = {
            "holder": to,
            "was_up": was_up,
            "back_when": back_when,
            "since": _now(),
            "fits": fits,
            "quiet_since": None,
            "person": person,
        }
        for one in party:  # the borrower and its companions
            self._lend_to(one)
        how = "beside" if fits else "instead of"
        others = ", ".join(was_up) or "nothing"
        self._say(f"{group}: {to} takes it {how} {others} (back when {back_when})")
        self._record_swap("swap", group, to, was_up, why, fits=fits)
        self._write_status()

    def _crowded(self, role: Role) -> bool:
        """Whether another member of the role's group is up and the role
        does not fit beside it: loading it then is a swap, which is the
        plan's to make (two chat servers in one group, stage AK)."""
        if not role.group:
            return False
        party = self._party(role.name)
        with self.lock:
            others = [
                r.name
                for r in self._members(role.group)
                if r.name not in party
                and self.state[r.name]["state"] in ("up", "starting")
            ]
        return bool(others) and not self._fits(role)

    def _lent_away(self, role: Role) -> dict[str, Any] | None:
        """The loan of the role's group to another role, if there is one,
        whether the borrower took the card beside the others or instead of
        them. A loan that fit was measured with this role idle and off the
        card: on 2026-10-06 the 27B loaded beside marker that way, its 17
        GB fitting the card and its 18 GB of commit leaving the machine
        1.7 GB."""
        if not role.group:
            return None
        loan = self.groups.get(role.group)
        if loan is None or loan.get("holder") == role.name:
            return None
        return loan

    def _unswap(self, group: str, why: str) -> None:
        """The group's resource back to what held it: the borrower stops
        if it was not up before, and the others start again."""
        loan = self.groups.pop(group, None)
        if loan is None:
            return
        holder = str(loan["holder"])
        role = next((r for r in self.roles if r.name == holder), None)
        if role is not None and (role.on_demand or holder not in loan["was_up"]):
            for one in self._party(holder):
                self._pause(one)
                self._end_running(one)
        for name in loan["was_up"]:
            if name in self.held:
                continue  # stopped by a person while it was lent away
            self._wake(name)  # one that waited, idle, for the card
        back = ", ".join(loan["was_up"]) or "nothing"
        self._say(f"{group}: {holder} gives it back to {back} ({why})")
        self._record_swap("back", group, holder, list(loan["was_up"]), why)
        self._write_status()

    def _record_swap(
        self,
        kind: str,
        group: str,
        role: str,
        others: list[str],
        why: str,
        *,
        fits: bool | None = None,
    ) -> None:
        """One line in ``run/swaps.jsonl`` a swap or a give-back: when,
        which group, the role that takes the card (or gives it back), the
        others, and why (a person, the plan's reason, nothing left).
        What the card plan is measured by (stage AI; the quality review's
        finding 20: a line of prose in the log was all there was). The
        last ``SWAPS_KEPT`` lines are kept."""
        line: dict[str, Any] = {
            "at": _now(),
            "kind": kind,
            "group": group,
            "role": role,
            "others": others,
            "why": why or None,
        }
        if fits is not None:
            line["fits"] = fits
        path = self.run_dir / SWAPS
        with contextlib.suppress(OSError):
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(line) + "\n")
            if path.stat().st_size > SWAPS_KEPT * 300:
                kept = path.read_text(encoding="utf-8").splitlines()[-SWAPS_KEPT:]
                path.write_text("\n".join(kept) + "\n", encoding="utf-8")

    def _door_url(self) -> str | None:
        role = next((r for r in self.roles if r.name == "door"), None)
        if role is None or not role.health:
            return None
        return role.health.rsplit("/health", 1)[0]

    def _ask_demand(self) -> None:
        """What the door says waits, per role (``GET /work/demand``): one
        ask every ``DEMAND_SECONDS``. A door that is down or refuses says
        nothing, and a group on loan then falls back to its quiet time."""
        now = time.monotonic()
        if now - self._demand_at < DEMAND_SECONDS:
            return
        self._demand_at = now
        url = self._door_url()
        if not url:
            return
        token = environment(self.data_dir).get("PRAX_TOKEN", "")
        req = urllib.request.Request(f"{url}/work/demand?plan=true")
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                said = json.loads(r.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, ValueError):
            said = {}
        self.demand = said.get("roles") or {}
        self.now = said.get("now") or {}
        self.ask_holds = bool(said.get("ask_holds"))
        self.ask_roles = set(said.get("ask_roles") or [])
        self.asking = set(said.get("asking") or [])
        self.plan = [
            row
            for row in (said.get("plan") or {}).get("groups") or []
            if row.get("decision") == "next"
        ]

    def _groups(self) -> None:
        """Every tick: the door's plan is followed (``_follow_plan``), and a
        group whose borrower has nothing left to do gives the resource
        back."""
        if not any(r.group for r in self.roles):
            return
        self._ask_demand()
        self._follow_plan()
        for group, loan in list(self.groups.items()):
            if loan["back_when"] != "idle":
                continue
            waiting = int(self.demand.get(str(loan["holder"]), 0) or 0)
            if waiting or (self.ask_holds and loan["holder"] in self.ask_roles):
                loan["quiet_since"] = None
                continue
            since = loan["quiet_since"]
            if since is None:
                loan["quiet_since"] = time.monotonic()
            elif time.monotonic() - since >= GROUP_QUIET:
                self._unswap(group, "nothing left waiting")

    def _follow_plan(self) -> None:
        """The door's plan (``GET /work/plan``, in its demand): the first
        group it says goes next gets its role the card, by a swap, or by
        the loan ending when the card was lent away from that role. A role
        with ``swap: auto`` follows the plan by itself; any other only for
        a person's "do it now", or an ask that waits for it. While an ask
        holds the card only the role that answers it may take it; the door
        keeps a "do it now" standing, so the next look does the rest."""
        for row in self.plan:
            name = str(row.get("role") or "")
            if self.ask_holds and name not in self.ask_roles:
                continue
            role = next((r for r in self.roles if r.name == name), None)
            if role is None or not role.group:
                continue
            asked = name in self.now or row.get("action") == "ask"
            if role.swap != "auto" and not asked:
                continue
            if name in self.held:
                continue  # a person stopped it; the plan waits for --start
            loan = self.groups.get(role.group)
            if loan is not None and loan.get("person") and name not in self.now:
                continue  # a person gave the card; the plan waits for --unswap
            # the first group this look may follow is the plan's: once it is
            # served, the rows after it change nothing. In the night window
            # every group is next, and a look that went on to the second
            # undid the first each tick (2026-12-15, two servers started and
            # ended some twenty times in 48 s)
            if loan is None:
                if name in self.paused:
                    self._swap(
                        name, "idle", why=f"the plan: {row.get('why') or 'next'}"
                    )
                return  # lent to it, or its role has the card already
            if loan["holder"] == name:
                return  # on loan to it already
            if name in loan["was_up"]:
                self._unswap(role.group, f"the plan: {row.get('why') or 'next'}")
                return

    def _end(self, name: str, proc: subprocess.Popen[bytes]) -> None:
        """End a role's process and whatever it started: the job on
        Windows, the session elsewhere (children were started in one of
        their own), then the process itself for good measure."""
        self._remember_tree(name, proc)
        job = self.jobs.get(name)
        if job is not None and job.terminate():
            pass
        elif sys.platform != "win32":
            with contextlib.suppress(OSError, ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
        with contextlib.suppress(OSError):
            proc.terminate()
        try:
            proc.wait(timeout=self.grace)
        except subprocess.TimeoutExpired:
            self._say(f"{name}: still running after {self.grace:g} s, killed")
            with contextlib.suppress(OSError):
                proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=5)
        self._end_leftovers(name)

    def _remember_tree(self, name: str, proc: subprocess.Popen[bytes]) -> None:
        """Add what runs below the role's process now to what it is known
        to have started (``process.descendants``)."""
        if proc.poll() is None:
            self.trees[name] = {
                **self.trees.get(name, {}),
                **descendants(proc.pid, max_age=self.tick),
            }

    def _end_leftovers(self, name: str) -> None:
        """End what the role started and left running when it ended: a
        child in a session of its own is out of reach of the group's TERM
        (marker's surya servers held 1.8 GB of the card for a day after
        marker, 2026-12-03)."""
        ended = end_leftovers(self.trees.pop(name, {}), grace=self.grace)
        if ended:
            pids = ", ".join(str(pid) for pid in ended)
            self._say(f"{name}: ended {len(ended)} it left running (pid {pids})")

    def _stop_all(self) -> None:
        for role in reversed(self.roles):
            proc = self.procs.get(role.name)
            if proc is not None and proc.poll() is None:
                self._say(f"{role.name}: stopping (pid {proc.pid})")
                self._end(role.name, proc)
            self._set(role.name, state="stopped", pid=None)
        for t in self._threads:
            t.join(timeout=5)

    def run(self) -> int:
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.logs.mkdir(parents=True, exist_ok=True)
        (self.run_dir / PIDFILE).write_text(
            f"{os.getpid()} {self.started}\n", encoding="utf-8"
        )
        _clear_commands(self.run_dir)

        def on_signal(signum: int, _frame: Any) -> None:
            self._say(f"signal {signum}")
            self.stopping.set()

        for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
            if hasattr(signal, name):
                with contextlib.suppress(ValueError, OSError):  # not the main thread
                    signal.signal(getattr(signal, name), on_signal)
        names = ", ".join(r.name for r in self.roles)
        self._say(f"prax up: {names} (pid {os.getpid()}, store {self.data_dir})")
        self._say_problems()
        self._threads = [
            threading.Thread(
                target=self._keep_guarded, args=(r,), name=f"up-{r.name}", daemon=True
            )
            for r in self.roles
        ]
        for t in self._threads:
            t.start()
        try:
            ticks = 0
            while not self.stopping.is_set():
                self._control()
                self._groups()
                self._idle()
                ticks += 1
                if ticks % 10 == 0:  # a heartbeat; every change writes it anyway
                    self._note_commits()
                    self._write_status()
                self.stopping.wait(self.tick)
        except KeyboardInterrupt:
            self.stopping.set()
        finally:
            self._stop_all()
            self._write_status()
            with contextlib.suppress(OSError):
                (self.run_dir / PIDFILE).unlink()
            _clear_commands(self.run_dir)
            self._say("prax up: stopped")
        return 0


def attach_log(data_dir: Path) -> None:
    """The supervisor's own lines into ``logs/up.log``."""
    logs = logs_dir(data_dir)
    logs.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(logs / "up.log", encoding="utf-8")
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%dT%H:%M:%S")
    )
    logger = logging.getLogger("prax.up")
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)


def detach(data_dir: Path, args: list[str]) -> int:
    """Start ``prax up <args>`` as a process of its own — no console on
    Windows, a session of its own elsewhere, its output in ``up.log`` —
    and return its pid."""
    logs = logs_dir(data_dir)
    logs.mkdir(parents=True, exist_ok=True)
    run_dir(data_dir).mkdir(parents=True, exist_ok=True)
    argv = prax_command("up", "--data-dir", str(data_dir), *args)
    env = environment(data_dir)
    with open(logs / "up.log", "ab") as log:
        kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": log,
            "stderr": subprocess.STDOUT,
            "cwd": str(config.REPO_ROOT),
            "env": env,
        }
        try:
            proc = subprocess.Popen(argv, **kwargs, **_spawn_kwargs(detached=True))
        except OSError:
            if sys.platform != "win32":
                raise
            # a terminal that forbids leaving its job: stay in it, still no console
            proc = subprocess.Popen(argv, **kwargs, **_spawn_kwargs())
    return proc.pid
