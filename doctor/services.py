"""
Shows or changes which services doctor watches (DOCTOR_WATCH in .env):

    python3 -m doctor.services                  what is watched, and what else could be
    python3 -m doctor.services add my-app       watch one more (a unit, container:<name>, kernel or *)
    python3 -m doctor.services remove my-app    stop watching one

A change restarts doctor-watch so it takes effect at once; the nightly and
weekly runs read .env each time they start.
"""

import os
import subprocess
import sys

from doctor import config

ENV_FILE = os.path.join(config.HERE, ".env")
SETTING = "DOCTOR_WATCH"


def read_env_lines():
    if not os.path.exists(ENV_FILE):
        return []
    with open(ENV_FILE) as file:
        return file.read().splitlines()


def write_watch(names):
    """Rewrite the DOCTOR_WATCH line in .env, keeping every other line as it is."""
    new_line = f"{SETTING}={','.join(names)}"
    lines = [line for line in read_env_lines() if not line.startswith(SETTING + "=")]
    lines.append(new_line)

    temporary = ENV_FILE + ".tmp"
    with open(temporary, "w") as file:
        file.write("\n".join(lines) + "\n")
    os.chmod(temporary, 0o600)
    os.replace(temporary, ENV_FILE)


def running_units(scope):
    """Names of running services, without ".service". scope: "--user" or "--system"."""
    result = subprocess.run(["systemctl", scope, "list-units", "--type=service", "--state=running",
                             "--no-legend", "--plain"], capture_output=True, text=True)
    names = []
    for line in result.stdout.splitlines():
        unit = line.split(" ", 1)[0]
        names.append(unit.removesuffix(".service"))
    return names


def running_containers():
    try:
        result = subprocess.run(["docker", "ps", "--format", "{{.Names}}"], capture_output=True, text=True)
    except OSError:
        return []
    return ["container:" + name for name in result.stdout.split()]


def show(watched):
    print("Watched:", ", ".join(sorted(watched)) or "(nothing)")
    if "*" in watched:
        return

    print("\nCould also watch:")
    for title, names in (("user services", running_units("--user")),
                         ("system services", running_units("--system")),
                         ("containers", running_containers())):
        others = [name for name in names if name not in watched]
        if others:
            print(f"  {title}: {', '.join(others)}")
    print("\nAdd one with:  python3 -m doctor.services add <name>")


def restart_watcher():
    subprocess.run(["systemctl", "--user", "restart", "doctor-watch"], check=False)


def main(arguments):
    watched = sorted(config.WATCHED)

    if not arguments:
        show(set(watched))
        return 0

    if len(arguments) != 2 or arguments[0] not in ("add", "remove"):
        print(__doc__)
        return 2

    action, name = arguments
    name = name.removesuffix(".service")
    if action == "add" and name not in watched:
        watched.append(name)
    if action == "remove" and name in watched:
        watched.remove(name)

    write_watch(watched)
    restart_watcher()
    print("Now watching:", ", ".join(watched) or "(nothing)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
