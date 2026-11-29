"""A stand-in for the template's backup lease program (``system/scripts/backup_lease.py``), as program text.

Test-only. ``install_fake_leasing_workspace`` in ``testing.py`` writes it into a fake workspace's
checkout, where a stub ``mngr exec`` runs it as its own process, so its prints and its exit codes
are what the desktop's backup programs read. The ``exclude`` list in ``apps/minds/pyproject.toml``
names this file to keep it out of the shipped app.
"""

from typing import Final

# The lease a test has someone hold, whichever workspace is asked.
FAKE_LEASE_FILE_NAME: Final[str] = "fake-backup-lease.json"
# Every exec the fake workspace was sent, one line each.
FAKE_EXEC_LOG_NAME: Final[str] = "fake-exec.log"
# One line of output for each command next run under ``hold``, printed in the command's place.
FAKE_HELD_ANSWERS_NAME: Final[str] = "fake-held-answers.txt"
# One command that is run in the checkout when it is sent as it is, where any other such command is only logged.
FAKE_REAL_COMMAND_NAME: Final[str] = "fake-real-command.txt"
# Names the workspace a command was sent to: one directory stands in for every workspace, so the lease a
# program takes is kept under the address it was reached by.
FAKE_LEASE_ADDRESS_ENV: Final[str] = "FAKE_LEASE_ADDRESS"

# Takes the template program's commands and answers with its exit codes. A command run under ``hold`` is run
# for real unless answers are queued for held commands.
FAKE_BACKUP_LEASE_PROGRAM_SOURCE: Final[str] = r"""
import json, os, subprocess, sys, time

arguments = sys.argv[1:]
action = arguments[0]
holder = arguments[arguments.index("--holder") + 1] if "--holder" in arguments else ""
held_command = arguments[arguments.index("--") + 1 :] if "--" in arguments else []
own_arguments = arguments[: arguments.index("--")] if "--" in arguments else arguments
suffix = " -- true" if held_command == ["true"] else (" -- <command>" if held_command else "")
own_lease_path = "fake-backup-lease." + os.environ["FAKE_LEASE_ADDRESS"].replace("/", "_") + ".json"
with open("fake-exec.log", "a") as log:
    log.write("lease " + " ".join(own_arguments) + suffix + "\n")


def current():
    for lease_path in (own_lease_path, "fake-backup-lease.json"):
        try:
            with open(lease_path) as lease_file:
                lease = json.load(lease_file)
        except OSError:
            continue
        if lease["expires_at"] > time.time():
            return lease
    return None


def write(taken_at):
    lease = {"holder": holder, "taken_at": taken_at, "expires_at": time.time() + 600.0}
    with open(own_lease_path, "w") as lease_file:
        json.dump(lease, lease_file)
    return lease


lease = current()
if action == "take":
    if lease is not None:
        print(json.dumps(lease))
        sys.exit(75)
    print(json.dumps(write(time.time())))
elif action == "release":
    if lease is not None and lease["holder"] == holder:
        os.remove(own_lease_path)
    print("null")
elif action == "read":
    print(json.dumps(lease))
elif action == "hold":
    if lease is not None and lease["holder"] != holder:
        print(json.dumps(lease))
        sys.exit(75)
    write(lease["taken_at"] if lease is not None else time.time())
    answers = []
    if held_command != ["true"] and os.path.exists("fake-held-answers.txt"):
        with open("fake-held-answers.txt") as answers_file:
            answers = answers_file.read().splitlines()
    if answers:
        with open("fake-held-answers.txt", "w") as answers_file:
            answers_file.write("\n".join(answers[1:]))
        print(answers[0])
        exit_code = 0
    else:
        sys.stdout.flush()
        exit_code = subprocess.call(held_command)
    if "--keep" in arguments:
        write(current()["taken_at"])
    else:
        os.remove(own_lease_path)
    sys.exit(exit_code)
else:
    sys.exit(2)
"""
