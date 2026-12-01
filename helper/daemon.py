#!/usr/bin/env python3
"""
daemon.py: background watcher that keeps Android's NSD service available
so VRChat's OSC works on the Steam Frame.

Runs as a systemd user service. Its loop:
  1. Wait for the VRChat container to start.
  2. Wait for Android to finish booting.
  3. Make sure `servicediscovery` exists, starting our helper if it doesn't.
  4. Keep checking, and restore the service if it disappears.
"""

import fcntl  # file locking, so only one daemon runs at a time
import json
import os
import pathlib
import signal
import subprocess
import threading
import time

from runtime import CONTAINER, Runtime


def log(event, **details):
    """Print one JSON log line. systemd sends stdout to the journal.

    View with: journalctl --user -u frame-vrchat-tracking
    """
    print(json.dumps(dict(event=event, **details)), flush=True)


class Supervisor:
    """Decides what to do each time the main loop wakes up."""

    def __init__(self):
        self.runtime = Runtime()
        self.ready_id = None     # ID of the container we've already set up
        self.last_health = 0     # last time we verified NSD still exists
        self.last_error = None   # last error message (to avoid log spam)
        self.last_error_at = 0

    def step(self):
        """Do one round of checks. Returns how many seconds to sleep next."""

        # --- Is the VRChat container running? ---
        result = self.runtime.run(
            ["podman", "inspect", "--format", "{{.Id}} {{.State.Running}}", CONTAINER],
            check=False,
            timeout=5,
        )
        fields = result.stdout.split()  # expected: ["<container id>", "true"]

        if len(fields) != 2 or fields[1] != "true":
            # Not running. "no such container" is normal (VRChat isn't open),
            # but any other error is a real problem worth raising.
            if result.returncode and "no such" not in result.stderr.lower():
                raise RuntimeError(
                    result.stderr.strip() or "Cannot inspect the VRChat container."
                )
            if self.ready_id:
                log("vrchat_closed")
                self.ready_id = None  # forget it, so we set up again next launch
            return 30.0  # nothing to watch; check back slowly (events wake us early)

        current_id = fields[0]
        # Use the numeric ID from now on. It identifies this exact container run.
        self.runtime.container = current_id
        now = time.monotonic()

        # --- New container instance: one-time setup ---
        if self.ready_id != current_id:
            # Wait for Android's ActivityManager. Until it's up, the system
            # isn't ready to accept our helper.
            activity = self.runtime.android(["service", "check", "activity"], timeout=3)
            if ": found" not in activity.stdout:
                return 0.15  # Android still booting; try again very soon

            # Was VRChat already running before we got here? If so it may have
            # missed NSD at startup and might need a restart (see note below).
            before = self.runtime.android(
                ["pidof", "com.vrchat.android"], check=False
            ).stdout.strip()

            # Does Android already provide NSD (Lepton 3.0.9+)?
            existing = self.runtime.service_found()
            if not existing:
                self.runtime.start_helper()

            self.ready_id = current_id
            self.last_health = now
            log(
                "discovery_ready",
                source="existing" if existing else "helper",
                before_vrchat=not bool(before),
            )
            if before and not existing:
                log(
                    "restart_note",
                    message="If OSC does not work, fully close and reopen VRChat once.",
                )

        # --- Periodic health check (every 10 seconds) ---
        if now - self.last_health >= 10:
            if not self.runtime.service_found():
                self.runtime.start_helper()
                log("discovery_restored")
            self.last_health = time.monotonic()

        self.last_error = None  # this round succeeded, so reset error tracking
        return 2.0  # fallback polling interval

    def report_error(self, error):
        """Log an error, but don't repeat the same message more than every 30 s."""
        message = str(error)
        now = time.monotonic()
        if message != self.last_error or now - self.last_error_at >= 30:
            log("retry", error=message)
            self.last_error = message
            self.last_error_at = now


class Events:
    """Listens to `podman events` so we react at once when the container
    starts or stops, instead of only polling on a timer."""

    def __init__(self, wake):
        self.wake = wake          # threading.Event that wakes the main loop
        self.process = None       # the `podman events` subprocess
        self.retry_at = 0         # earliest time we may restart it
        self.started_at = 0
        self.failed = False

    def alive(self):
        return self.process is not None and self.process.poll() is None

    def ensure(self):
        """Make sure the event listener is running; restart it if it died."""
        now = time.monotonic()
        if self.alive():
            # Treat it as recovered once it has stayed up for 2 seconds.
            if self.failed and now - self.started_at >= 2:
                log("events_recovered")
                self.failed = False
            return

        # It isn't running. Log the failure once (not on every loop).
        if self.process is not None and not self.failed:
            log(
                "events_unavailable",
                exit_code=self.process.returncode,
                message="Using two-second polling while the event stream is unavailable.",
            )
            self.failed = True

        # Back off: don't retry more often than every 5 seconds.
        if now < self.retry_at:
            return
        self.retry_at = now + 5
        if self.process:
            self.process.wait()  # reap the dead process

        # Only subscribe to lifecycle events for our one container.
        self.process = subprocess.Popen(
            [
                "podman",
                "events",
                "--format=json",
                "--filter", "type=container",
                "--filter", "container=" + CONTAINER,
                "--filter", "event=start",
                "--filter", "event=stop",
                "--filter", "event=died",
                "--filter", "event=remove",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        self.started_at = now

        # A background thread wakes the main loop whenever an event arrives.
        def read(process):
            try:
                for _line in process.stdout:
                    self.wake.set()
            finally:
                process.stdout.close()
                self.wake.set()  # wake once more when the stream ends

        threading.Thread(target=read, args=(self.process,), daemon=True).start()

    def close(self):
        """Stop the `podman events` subprocess on shutdown."""
        if self.process:
            if self.alive():
                self.process.terminate()
                try:
                    self.process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait()


def main():
    # Per-user runtime folder, e.g. /run/user/1000/frame-vrchat-tracking
    runtime_dir = pathlib.Path(os.environ["XDG_RUNTIME_DIR"]) / "frame-vrchat-tracking"
    runtime_dir.mkdir(mode=0o700, exist_ok=True)

    # Single-instance lock: a non-blocking exclusive lock on a file.
    # If another copy holds it, we exit instead of running a duplicate.
    with (runtime_dir / "daemon.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("A Frame VRChat Tracking watcher is already running.")

        wake = threading.Event()      # set() wakes the main loop early
        stopping = threading.Event()  # set() asks the loop to exit

        def stop(_number, _frame):
            """Signal handler: lets systemd stop us cleanly."""
            stopping.set()
            wake.set()

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)

        events = Events(wake)
        supervisor = Supervisor()
        log("watcher_started")

        try:
            while not stopping.is_set():
                wake.clear()
                try:
                    events.ensure()
                    delay = supervisor.step()
                except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
                    # Don't crash on a temporary failure. Log it and retry.
                    supervisor.report_error(error)
                    delay = 1.0
                # No event stream means polling is the only trigger, so cap
                # the sleep at 2 seconds.
                if not events.alive():
                    delay = 2.0
                # Sleep until the delay passes OR an event wakes us early.
                wake.wait(delay)
        finally:
            events.close()
            log("watcher_stopped")


if __name__ == "__main__":
    main()
