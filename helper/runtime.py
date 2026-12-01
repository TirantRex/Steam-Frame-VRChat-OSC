"""
runtime.py: talks to the Android container that runs VRChat on the Steam Frame.

Steam Frame runs Android apps inside a podman container. This file wraps the
commands needed to:
  * run commands inside that container,
  * check whether Android's "servicediscovery" (NSD) service exists,
  * start or stop our replacement NSD helper (the Java .jar), which is what
    lets VRChat's OSC work.

It can also be run directly as `python3 runtime.py stop-helper` (uninstall.sh
does this to clean up).
"""

import pathlib
import shlex  # safely splits and quotes shell-style strings
import subprocess
import sys
import time

# Name of the podman container that Steam creates for VRChat.
CONTAINER = "lepton-steamlaunch-438100"

# Where our helper files live INSIDE the Android container.
ANDROID_DIR = "/data/local/tmp/frame-nsd-helper"

# Fully qualified Java class that contains main() in FrameNsdHelper.java.
CLASS = "local.frame.nsd.FrameNsdHelper"

# Folder this script lives in. frame-nsd-helper.jar sits next to it.
HERE = pathlib.Path(__file__).resolve().parent


class Runtime:
    def __init__(self):
        # Container name, or later its numeric ID. daemon.py swaps in the ID
        # so we always talk to the exact container instance that is running.
        self.container = CONTAINER

    # ------------------------------------------------------------------
    # Low-level command helpers
    # ------------------------------------------------------------------
    @staticmethod
    def run(args, check=True, timeout=8):
        """Run a command on the headset (the SteamOS side) and return the result.

        check=True  -> raise RuntimeError if the command fails.
        check=False -> return the result anyway; the caller inspects it.
        """
        # For `podman exec`, turn off podman's events backend. This avoids
        # extra event logging and noise when we run many short commands.
        if args[:2] == ["podman", "exec"]:
            args = [args[0], "--events-backend=none"] + args[1:]
        result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        if check and result.returncode:
            raise RuntimeError(
                (result.stderr or result.stdout or "Command failed").strip()
            )
        return result

    def android(self, args, **kwargs):
        """Run a command INSIDE the Android container (podman exec)."""
        return self.run(["podman", "exec", self.container] + args, **kwargs)

    def read_file(self, path):
        """Read a text file inside the Android container; empty string if missing."""
        return self.android(["cat", path], check=False).stdout

    # ------------------------------------------------------------------
    # NSD helper management (the part that makes OSC work)
    # ------------------------------------------------------------------
    def owned_helper(self):
        """Return the PID of OUR helper process, or None if it isn't running.

        We only trust the PID if its command line really belongs to our helper.
        Otherwise a recycled PID could make us kill an unrelated process.
        """
        pid = self.read_file(ANDROID_DIR + "/helper.pid").strip()
        if not pid.isdigit() or int(pid) < 2:
            return None
        # /proc/<pid>/cmdline separates arguments with NUL characters.
        args = self.read_file("/proc/" + pid + "/cmdline").split("\0")
        if CLASS not in args and "frame-nsd-helper" not in args:
            return None
        return pid

    def service_found(self):
        """True if Android already has a 'servicediscovery' (NSD) service.

        `service check` prints '...: found' when the service is registered.
        """
        return (
            ": found" in self.android(["service", "check", "servicediscovery"]).stdout
        )

    def start_helper(self):
        """Start the Java helper that registers its own NSD service."""
        # If NSD already exists (Lepton 3.0.9+), there is nothing to do.
        if self.service_found():
            return

        # Clear out any stale helper and its old files.
        self.stop_helper()
        self.android(["mkdir", "-p", ANDROID_DIR])
        self.android(
            ["rm", "-f", ANDROID_DIR + "/helper.log", ANDROID_DIR + "/helper.pid"]
        )

        # Copy the compiled helper (.jar) from the headset into the container.
        self.run(
            [
                "podman",
                "cp",
                str(HERE / "frame-nsd-helper.jar"),
                self.container + ":" + ANDROID_DIR + "/frame-nsd-helper.jar",
            ]
        )

        # Android sets up its environment in /init.environ.rc, using lines
        # like:  export NAME value
        # We copy those variables so our Java process behaves like a real
        # Android system process.
        environment = {}
        for number, line in enumerate(
            self.read_file("/init.environ.rc").splitlines(), 1
        ):
            try:
                fields = shlex.split(line)
            except ValueError as error:
                raise RuntimeError(
                    f"Invalid quoting in /init.environ.rc line {number}: {error}"
                ) from error
            if len(fields) == 3 and fields[0] == "export":
                environment[fields[1]] = fields[2]

        # SYSTEMSERVERCLASSPATH lists the jars that contain Android's system
        # classes, including NsdService. Without it we can't build the service.
        if not environment.get("SYSTEMSERVERCLASSPATH"):
            raise RuntimeError(
                "Android runtime environment is not ready or is unsupported."
            )

        # Put our jar FIRST on the classpath, then Android's system classes.
        environment["CLASSPATH"] = (
            ANDROID_DIR + "/frame-nsd-helper.jar:" + environment["SYSTEMSERVERCLASSPATH"]
        )

        # Build: podman exec --detach --env K=V ... <container> sh -c "<script>"
        # --detach lets the helper keep running after this command returns.
        command = ["podman", "exec", "--detach"]
        for key, value in environment.items():
            command += ["--env", key + "=" + value]
        command += [self.container]

        # app_process64 is Android's tool for launching a Java main() class.
        java = [
            "/system/bin/app_process64",
            "/system/bin",
            "--nice-name=frame-nsd-helper",  # process name shown in `ps`
            CLASS,
        ]

        # The shell script writes its own PID to helper.pid, then `exec`
        # replaces the shell with Java, so that PID becomes the helper's PID.
        # Output goes to helper.log so we can look for the READY marker.
        script = "echo $$ > " + ANDROID_DIR + "/helper.pid; exec "
        script += " ".join(shlex.quote(arg) for arg in java)
        script += " > " + ANDROID_DIR + "/helper.log 2>&1"
        self.run(command + ["/system/bin/sh", "-c", script])

        # Wait up to 8 seconds for the helper to say it is ready.
        log = ""
        started = time.monotonic()
        seen_helper = False
        while time.monotonic() - started < 8:
            log = self.read_file(ANDROID_DIR + "/helper.log")
            # Success: helper printed READY and Android now lists the service.
            if "READY:" in log and self.service_found():
                return
            if self.owned_helper():
                seen_helper = True
            elif seen_helper or time.monotonic() - started >= 1:
                # The helper process is gone. Either someone else registered
                # NSD in the meantime (fine), or the helper crashed (error).
                if self.service_found():
                    return
                raise RuntimeError(
                    "Android NSD helper exited during startup. " + log[-2000:].strip()
                )
            time.sleep(0.25)

        # Timed out: kill the helper and report the last bit of its log.
        self.stop_helper()
        raise RuntimeError("Android NSD helper did not become ready. " + log[-2000:])

    def stop_helper(self):
        """Politely stop our helper (SIGTERM) and wait up to ~2 seconds."""
        pid = self.owned_helper()
        if pid:
            self.android(["kill", "-TERM", pid], check=False)
            for _ in range(20):
                if self.owned_helper() != pid:
                    break
                time.sleep(0.1)
            if self.owned_helper() == pid:
                raise RuntimeError("Android NSD helper did not stop.")

    def cleanup_helper(self):
        """Stop the helper and delete its files. Used by uninstall.sh."""
        result = self.run(
            ["podman", "inspect", "--format", "{{.State.Running}}", self.container],
            check=False,
        )
        if result.returncode:
            # Container doesn't exist: nothing to clean up.
            if "no such" in result.stderr.lower():
                return
            raise RuntimeError(
                result.stderr.strip() or "Cannot inspect the VRChat container."
            )
        # Container exists but isn't running: its files are already gone.
        if result.stdout.strip() != "true":
            return
        self.stop_helper()
        self.android(
            ["rm", "-f"]
            + [
                ANDROID_DIR + "/" + name
                for name in ("frame-nsd-helper.jar", "helper.log", "helper.pid")
            ]
        )
        self.android(["rmdir", ANDROID_DIR], check=False)


# Command-line entry point: `python3 runtime.py stop-helper`
if __name__ == "__main__":
    runtime = Runtime()
    try:
        if sys.argv[1:] == ["stop-helper"]:
            runtime.cleanup_helper()
        else:
            raise RuntimeError("Use stop-helper.")
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
