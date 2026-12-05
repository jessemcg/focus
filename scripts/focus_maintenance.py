#!/usr/bin/env python3
"""Focus source maintenance. Stdlib only; never imports the GUI or reads documents.

Every destructive path is derived independently, then compared to a private receipt.
No package cleanup is inferred from dependency names or run with autoremove.
"""
from __future__ import annotations

import argparse
import contextlib
import ctypes
import fcntl
import hashlib
import json
import os
import platform
import re
import select
import shlex
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

SCHEMA = 1
INSTALL_STAGES = 8
INSTALL_SUCCESS = "Focus is installed. Open it from your applications menu."
REPOSITORY = "https://github.com/jessemcg/focus"
UV_VERSION = "0.11.8"
APP_ID = "com.mcglaw.Focus"
MARKER = ".focus-install.json"
PACKAGES = {
    "apt": ("git", "curl", "ca-certificates", "python3", "build-essential", "pkg-config",
            "python3-dev", "libgirepository-2.0-dev", "libcairo2-dev", "gir1.2-gtk-4.0",
            "gir1.2-adw-1", "gir1.2-gdkpixbuf-2.0", "gir1.2-vte-3.91", "libvte-2.91-gtk4-0",
            "desktop-file-utils", "hicolor-icon-theme", "xdg-utils"),
    "dnf": ("git", "curl", "ca-certificates", "python3", "gcc", "pkgconf-pkg-config",
            "python3-devel", "glib2-devel", "gobject-introspection-devel", "cairo-devel", "cairo-gobject-devel",
            "gtk4", "libadwaita", "gdk-pixbuf2", "vte291-gtk4", "desktop-file-utils",
            "hicolor-icon-theme", "xdg-utils"),
}


class MaintenanceError(RuntimeError):
    pass


def styled_terminal(stream) -> bool:
    return (stream.isatty() and os.environ.get("TERM", "dumb") != "dumb"
            and "NO_COLOR" not in os.environ)


def terminal_symbols(stream) -> bool:
    try:
        "✓✗→●!━─".encode(stream.encoding or "ascii")
        return True
    except (UnicodeError, LookupError):
        return False


def status_text(kind: str, message: str, stream) -> str:
    """Append-only styling: no cursor tricks, hidden output or fake time estimates."""
    if not styled_terminal(stream):
        return f"[{kind}] {message}"
    colors = {"CHECK": "36", "OK": "32", "ACTION": "34", "WAIT": "33",
              "WARN": "33", "FAIL": "31", "INFO": "36"}
    symbols = {"CHECK": "●", "OK": "✓", "ACTION": "→", "WAIT": "→",
               "WARN": "!", "FAIL": "✗", "INFO": "●"}
    unicode = terminal_symbols(stream)
    label = f"{symbols.get(kind, '●')} {kind}" if unicode else kind
    text = f"\033[1;{colors.get(kind, '36')}m{label}\033[0m  {message}"
    stage = re.match(rf"(\d+)/{INSTALL_STAGES}\s", message) if kind == "CHECK" else None
    complete = kind == "OK" and message == INSTALL_SUCCESS
    if stage or complete:
        # Filled cells mean stages passed, not elapsed time or download percentage.
        done = INSTALL_STAGES if complete else max(0, min(INSTALL_STAGES - 1, int(stage.group(1)) - 1))
        filled, empty = ("━", "─") if unicode else ("#", "-")
        bar = filled * done + empty * (INSTALL_STAGES - done)
        text = f"\n\033[36m[{bar}]\033[0m {done}/{INSTALL_STAGES} stages passed\n{text}"
    return text


def say(kind: str, message: str) -> None:
    print(status_text(kind, message, sys.stdout), flush=True)


def welcome() -> None:
    if styled_terminal(sys.stdout):
        print("\n\033[1;36mFocus\033[0m  \033[1mLet's get you set up.\033[0m\n"
              "We'll install Focus first. Optional Pi setup comes afterward.\n",
              flush=True)


def approve(message: str, exact: str = "yes") -> None:
    try:
        # Text update mode requires seeking; terminals are not seekable.
        with open("/dev/tty", "r") as reader, open("/dev/tty", "w") as writer:
            prompt = f"Type {exact!r} to continue: " if exact else "Press Enter to continue, or Ctrl+C to cancel: "
            writer.write(status_text("WAIT", message, writer) + "\n" + prompt); writer.flush()
            line = reader.readline()
            if not line:
                raise MaintenanceError("Canceled; previous changes were not rolled back")
            value = line.strip()
    except OSError as exc:
        raise MaintenanceError("No controlling terminal; explicit approval required") from exc
    if value != exact:
        raise MaintenanceError("Canceled; previous changes were not rolled back")


def execute(command: list[str], *, env: dict | None = None, cwd: Path | None = None,
            capture: bool = False, check: bool = True, announce: bool = True) -> subprocess.CompletedProcess:
    if announce:
        say("ACTION" if not capture else "CHECK", shlex.join(str(c) for c in command))
    result = subprocess.run(command, env=env, cwd=cwd, capture_output=capture, text=True,
                            check=False, timeout=120 if capture else None)
    if check and result.returncode:
        raise MaintenanceError(f"Command failed ({result.returncode}): {shlex.join(command)}")
    return result


def safe_path(path: Path, *, home: Path | None = None) -> Path:
    """Do not canonicalize away a malicious symlink. Inspect every existing ancestor."""
    path = Path(os.path.abspath(path.expanduser()))
    if path == Path(path.anchor) or path == Path.home() or any(c in str(path) for c in "\n\r\0"):
        raise MaintenanceError(f"Unsafe destination: {path}")
    for part in reversed((path, *path.parents)):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode):
            raise MaintenanceError(f"Symlinked ownership path: {part}")
        if part == path and info.st_uid != os.getuid():
            raise MaintenanceError(f"Foreign ownership: {part}")
        if part != path and not stat.S_ISDIR(info.st_mode):
            raise MaintenanceError(f"Non-directory ancestor: {part}")
        if info.st_uid not in (0, os.getuid()) or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX):
            raise MaintenanceError(f"Untrusted writable ancestor: {part}")
    if home is not None and home not in path.parents:
        raise MaintenanceError(f"Ownership root must be machine-local below HOME: {path}")
    return path


def atomic_json(path: Path, data: dict) -> None:
    safe_path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".focus-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w") as out:
            json.dump(data, out, indent=2, sort_keys=True); out.write("\n"); out.flush(); os.fsync(out.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def private_json(path: Path) -> dict:
    safe_path(path)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_nlink != 1:
        raise MaintenanceError(f"Nonprivate or nonregular receipt: {path}")
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise MaintenanceError(f"Malformed ownership record: {path}") from exc
    if not isinstance(data, dict):
        raise MaintenanceError("Ownership record is not an object")
    return data


def layout(source: Path, *, home: Path | None = None, environ: dict | None = None) -> dict[str, Path]:
    env = os.environ if environ is None else environ
    home = (home or Path.home()).absolute()
    data = Path(env.get("XDG_DATA_HOME", str(home / ".local/share")))
    state = Path(env.get("XDG_STATE_HOME", str(home / ".local/state")))
    config = Path(env.get("XDG_CONFIG_HOME", str(home / ".config")))
    cache = Path(env.get("XDG_CACHE_HOME", str(home / ".cache")))
    paths = {"source": source, "environment": home / ".local/share/uv/project-envs/Focus",
             "python": home / ".local/share/uv/project-python/Focus", "tools": home / ".local/share/focus/tools",
             "config": config / "focus", "state": state / "focus", "maintenance": data / "focus/installer",
             "cache": cache / "focus", "command": home / ".local/bin/focus",
             "uninstall_command": home / ".local/bin/focus-uninstall",
             "desktop": data / f"applications/{APP_ID}.desktop",
             "svg": data / f"icons/hicolor/scalable/apps/{APP_ID}.svg",
             "symbolic": data / f"icons/hicolor/scalable/apps/{APP_ID}-symbolic.svg",
             "png": data / f"icons/hicolor/512x512/apps/{APP_ID}.png"}
    result = {key: safe_path(value, home=None if key == "source" else home) for key, value in paths.items()}
    if len(set(result.values())) != len(result):
        raise MaintenanceError("Overlapping destinations")
    for key, path in result.items():
        for other, candidate in result.items():
            if key != other and path in candidate.parents:
                raise MaintenanceError(f"Nested destinations: {key}, {other}")
    # Broad source roots must never be recursively purgeable (e.g. ~/.local).
    for root in (data, state, config, cache, home / ".local", home / "Dropbox"):
        if result["source"] == root or result["source"] in root.parents:
            raise MaintenanceError("Source destination contains an ownership or document root")
    if home / "Dropbox" in result["environment"].parents:
        raise MaintenanceError("Runtime cannot be synchronized")
    return result


def detect_platform(release: dict[str, str] | None = None, arch: str | None = None,
                    immutable: bool | None = None) -> str:
    if release is None:
        release = platform.freedesktop_os_release()
    if immutable is None:
        immutable = Path("/run/ostree-booted").exists() or Path("/sysroot/ostree").exists()
    identities = {release.get("ID", ""), release.get("VARIANT_ID", ""), *release.get("ID_LIKE", "").split()}
    if immutable or identities.intersection({"bazzite", "silverblue", "kinoite", "coreos"}):
        raise MaintenanceError("Immutable/rpm-ostree provisioning is unsupported; no layering or reboot")
    if (arch or platform.machine()) not in {"x86_64", "aarch64"}:
        raise MaintenanceError("Only x86_64 and aarch64 are supported")
    if "ubuntu" in identities:
        version = release.get("UBUNTU_VERSION_ID", release.get("VERSION_ID", ""))
        if version not in {"24.04", "26.04"}:
            codename = release.get("UBUNTU_CODENAME", "")
            if release.get("ID") == "ubuntu" or codename not in {"noble", "resolute"}:
                raise MaintenanceError("Ubuntu base must be 24.04 or 26.04")
        return "apt"
    if "fedora" in identities:
        version = release.get("FEDORA_VERSION_ID", release.get("VERSION_ID", ""))
        if version not in {"43", "44"}:
            raise MaintenanceError("Fedora base must be 43 or 44")
        return "dnf"
    raise MaintenanceError("Unsupported distribution/base; requires mutable Ubuntu or Fedora")


class Packages:
    def __init__(self, family: str):
        self.family = family

    def snapshot(self) -> set[str]:
        cmd = (["dpkg-query", "-W", "-f=${binary:Package}\t${db:Status-Status}\n"] if self.family == "apt"
               else ["rpm", "-qa", "--qf", "%{NAME}\n"])
        output = execute(cmd, capture=True).stdout
        if self.family == "apt":
            return {line.split("\t")[0].split(":")[0] for line in output.splitlines() if line.endswith("\tinstalled")}
        return set(output.splitlines())

    def missing(self) -> list[str]:
        installed = self.snapshot()
        return [name for name in PACKAGES[self.family] if name not in installed]

    def preview(self, names: list[str], *, remove: bool = False) -> str:
        if self.family == "apt":
            for name in names:
                candidate = execute(["apt-cache", "policy", name], capture=True).stdout
                if not remove and ("Candidate: (none)" in candidate or "Candidate:" not in candidate):
                    raise MaintenanceError(f"Official repositories do not provide {name}. Enable required official components explicitly before reinstalling")
            command = ["apt-get", "--simulate", "remove" if remove else "install", *names]
        else:
            command = ["dnf", "--assumeno", "remove" if remove else "install", *names]
        result = execute(command, capture=True, check=False)
        print(result.stdout)
        if self.family == "apt" and result.returncode:
            raise MaintenanceError("Package preview failed (availability/lock); no packages changed")
        if self.family == "dnf" and (result.returncode not in (0, 1) or
                any(term in (result.stdout + result.stderr) for term in ("No match for argument", "Unable to find", "Failed to", "Error:"))):
            raise MaintenanceError("dnf transaction unavailable; no packages changed")
        removals = self.removals(result.stdout)
        if not remove and removals:
            raise MaintenanceError(f"Refusing dependency transaction that removes packages: {removals}")
        if remove and not removals.issubset(set(names)):
            raise MaintenanceError("Removal would affect unrelated packages; automated cleanup refused")
        return result.stdout

    def removals(self, output: str) -> set[str]:
        if self.family == "apt":
            return {m.group(1).split(":")[0] for m in re.finditer(r"^Remv (\S+)", output, re.M)}
        # dnf tables change across releases. Unknown tables fail closed for removals.
        removal_lines = re.search(r"(?:Removing:|Removing dependent packages:)(.*?)(?:Transaction Summary|$)", output, re.S)
        if removal_lines:
            return {line.split()[0] for line in removal_lines.group(1).splitlines()
                    if line.strip() and not line.endswith(":")}
        return set()

    def install(self, names: list[str]) -> None:
        if not names:
            say("OK", "Native packages already installed"); return
        self.preview(names)
        approve("Install the previewed native dependencies. sudo may ask separately.", "")
        execute(["sudo", "apt-get" if self.family == "apt" else "dnf", "install", *names])

    def cleanup(self, introduced: list[str]) -> None:
        names = sorted(set(introduced) & self.snapshot())
        if not names:
            return
        say("WARN", f"Shared native packages retained by default: {', '.join(names)}")
        approve("Preview optional removal of ONLY introduced packages? Decline to retain")
        preview = self.preview(names, remove=True)
        if not self.removals(preview):
            raise MaintenanceError("Cannot establish bounded removal set; clean up manually")
        approve("Remove the previewed introduced packages? They may now serve other apps")
        execute(["sudo", "apt-get" if self.family == "apt" else "dnf", "remove", *names])


def native_meets(library: str, minimum: str) -> bool:
    if library == "girepository-2.0":
        return execute(["pkg-config", f"--atleast-version={minimum}", library], capture=True, check=False).returncode == 0
    soname, prefix = {"gtk4": ("libgtk-4.so.1", "gtk"), "libadwaita-1": ("libadwaita-1.so.0", "adw")}[library]
    try:
        native = ctypes.CDLL(soname)
        version = tuple(getattr(native, f"{prefix}_get_{component}_version")() for component in ("major", "minor", "micro"))
        return version >= tuple(int(n) for n in minimum.split("."))
    except (OSError, AttributeError):
        return False


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fingerprint(source: Path) -> str:
    return hashlib.sha256(b"".join((source / name).read_bytes() for name in ("pyproject.toml", "uv.lock"))).hexdigest()


def python_environment(paths: dict[str, Path]) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items()
           if not key.startswith("UV_") and key not in {"VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME", "PYTHONUSERBASE", "PYTHONSTARTUP", "CONDA_PREFIX"}}
    env.update(UV_PROJECT_ENVIRONMENT=str(paths["environment"]), UV_PYTHON_INSTALL_DIR=str(paths["python"]),
               UV_CACHE_DIR=str(paths["cache"] / "uv"))
    return env


def marker(path: Path, installation: str, source: Path) -> None:
    atomic_json(path / MARKER, {"schema": SCHEMA, "installation_id": installation, "source": str(source)})


def bound(path: Path, installation: str, source: Path) -> None:
    value = private_json(path / MARKER)
    if value != {"schema": SCHEMA, "installation_id": installation, "source": str(source)}:
        raise MaintenanceError(f"Resource belongs to another checkout/installation: {path}")


@contextlib.contextmanager
def lock(state: Path, *, shared: bool = False):
    safe_path(state); state.mkdir(mode=0o700, parents=True, exist_ok=True)
    if state.stat().st_mode & 0o077:
        raise MaintenanceError("Maintenance state directory must be private (0700)")
    target = state / "maintenance.lock"; safe_path(target)
    fd = os.open(target, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if (info.st_uid != os.getuid() or info.st_nlink != 1
                or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077
                or info.st_size != 0):
            raise MaintenanceError("Unsafe lock file")
        try:
            fcntl.flock(fd, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise MaintenanceError("Another Focus maintenance operation is running") from exc
        yield fd
    finally:
        os.close(fd)


def validate_receipt(data: dict, paths: dict[str, Path]) -> None:
    if data.get("schema") != SCHEMA or not re.fullmatch(r"[0-9a-f]{32}", str(data.get("installation_id", ""))):
        raise MaintenanceError("Unknown/malformed receipt version or identity")
    if data.get("phase") not in {"preflight", "native", "source", "environment", "pi", "desktop", "complete", "uninstalled"}:
        raise MaintenanceError("Unknown installation phase")
    if not isinstance(data.get("tool_versions", {}), dict) or not isinstance(data.get("config_created", False), bool):
        raise MaintenanceError("Malformed installation metadata")
    if "source_ref" in data and not re.fullmatch(r"main|[0-9a-f]{40}", str(data["source_ref"])):
        raise MaintenanceError("Malformed source ref")
    if data.get("paths") != {k: str(v) for k, v in paths.items()}:
        raise MaintenanceError("Receipt destinations disagree with independently derived paths")
    if not isinstance(data.get("files"), dict) or not isinstance(data.get("created"), list):
        raise MaintenanceError("Malformed resource ownership")
    previous = data.get("previous_files", {})
    if not isinstance(previous, dict) or any(key not in data["files"] or not re.fullmatch(r"[0-9a-f]{64}", str(value)) for key, value in previous.items()):
        raise MaintenanceError("Malformed pending file ownership")
    if not all(isinstance(name, str) for name in data["created"]):
        raise MaintenanceError("Malformed created resources")
    allowed = set(paths) - {"source", "state", "config"}
    if not set(data["created"]).issubset(allowed | {"source"}):
        raise MaintenanceError("Unknown owned resource")
    for name, value in data["files"].items():
        if name not in {"command", "uninstall_command", "desktop", "svg", "symbolic", "png", "engine"} or not re.fullmatch(r"[0-9a-f]{64}", str(value)):
            raise MaintenanceError("Malformed file ownership")
    introduced = data.get("introduced_pi_resources", [])
    agent = data.get("pi_agent_dir", str(Path.home() / ".pi/agent"))
    if not isinstance(agent, str) or not Path(agent).is_absolute():
        raise MaintenanceError("Malformed Pi directory")
    node = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local/share"))) / "pi-node"
    allowed_pi = {str(Path(agent) / "install"), str(Path(agent) / "bin/pi"), str(node)}
    if not isinstance(introduced, list) or not all(isinstance(path, str) for path in introduced) or not set(introduced).issubset(allowed_pi):
        raise MaintenanceError("Malformed Pi/Node ownership delta")
    packages = data.get("introduced_packages", [])
    if not isinstance(packages, list) or any(not isinstance(p, str) or not re.fullmatch(r"[a-zA-Z0-9+_.-]+", p) for p in packages):
        raise MaintenanceError("Malformed package delta")


def receipt_paths(data: dict) -> dict[str, Path]:
    raw = data.get("paths", {})
    if not isinstance(raw, dict) or not isinstance(raw.get("source"), str):
        raise MaintenanceError("Malformed source path")
    paths = layout(Path(raw["source"]))
    validate_receipt(data, paths)
    return paths


def verify_environment(paths: dict[str, Path], installation: str | None = None) -> dict:
    source = paths["source"]; environment = paths["environment"]
    safe_path(source); safe_path(environment)
    binding = private_json(environment / MARKER)
    if binding.get("source") != str(source) or (installation and binding.get("installation_id") != installation):
        raise MaintenanceError("Environment is associated with another checkout")
    contract = private_json(environment / "focus-env.json")
    if contract.get("fingerprint") != fingerprint(source):
        raise MaintenanceError("Dependencies changed; explicitly run scripts/focus-env sync")
    python = environment / "bin/python"
    # uv's interpreter symlinks are expected; ownership roots, not internal links, are forbidden.
    base = python.resolve(strict=True)
    if paths["python"] not in base.parents:
        raise MaintenanceError("Interpreter is outside Focus's private managed Python store")
    result = execute([str(python), "-I", "-c",
        "import sys; assert sys.version_info[:2] == (3,13); assert sys.prefix != sys.base_prefix"], capture=True, announce=False)
    if result.returncode:
        raise MaintenanceError("Invalid interpreter binding")
    return contract


def locate_uv(paths: dict[str, Path], data: dict, save) -> str:
    candidate = shutil.which("uv")
    if candidate:
        result = execute([candidate, "--version"], capture=True, check=False)
        numbers = tuple(int(n) for n in re.findall(r"\d+", result.stdout)[:3])
        if result.returncode == 0 and numbers >= (0, 11, 8):
            data["tool_versions"]["uv"] = result.stdout.strip(); save(); return candidate
    private = paths["tools"] / "uv"
    if private.exists():
        return str(private)
    with tempfile.TemporaryDirectory(prefix="focus-uv-") as temp:
        script = Path(temp) / "install.sh"
        execute(["curl", "-fL", "--proto", "=https", "--tlsv1.2", f"https://astral.sh/uv/{UV_VERSION}/install.sh", "-o", str(script)])
        env = python_environment(paths); env["UV_UNMANAGED_INSTALL"] = str(paths["tools"])
        execute(["sh", str(script)], env=env)
    marker(paths["tools"], data["installation_id"], paths["source"])
    data["tool_versions"]["uv"] = UV_VERSION; save()
    return str(private)


def synchronize(paths: dict[str, Path], data: dict, save, *, dev: bool = False) -> None:
    for name in ("environment", "python", "tools", "cache"):
        path = paths[name]
        if path.exists():
            bound(path, data["installation_id"], paths["source"])
        else:
            # Ownership published BEFORE external commands, including interrupted provisioning.
            path.mkdir(mode=0o700, parents=True); marker(path, data["installation_id"], paths["source"])
            data["created"].append(name); save()
    uv = locate_uv(paths, data, save)
    env = python_environment(paths)
    execute([uv, "python", "install", "--no-bin", "3.13"], env=env)
    command = [uv, "sync", "--project", str(paths["source"]), "--python", "3.13", "--managed-python",
               "--locked", "--no-default-groups"]
    if dev:
        command += ["--group", "dev"]
    if not (paths["environment"] / "bin/python").exists():
        execute([uv, "venv", "--allow-existing", "--python", "3.13", "--managed-python", str(paths["environment"])], env=env)
    execute(command, env=env)
    marker(paths["environment"], data["installation_id"], paths["source"])
    atomic_json(paths["environment"] / "focus-env.json", {"schema": 1, "source": str(paths["source"]),
                "fingerprint": fingerprint(paths["source"]), "dev": dev})
    data["dependency_fingerprint"] = fingerprint(paths["source"]); save()
    verify_environment(paths, data["installation_id"])


def shell_value(value: Path | str) -> str:
    return shlex.quote(str(value))


def desktop_value(value: Path | str) -> str:
    # Desktop Entry uses a first escaping pass before Exec's quoted-argument parser.
    text = "".join(("\\" * 4 if char == "\\" else "\\" * 2 + char if char in '\"`$'
                    else "%%" if char == "%" else char) for char in str(value))
    return '"' + text + '"'


def render(template: str, values: dict[str, str]) -> bytes:
    for name, value in values.items():
        template = template.replace("@" + name + "@", value)
    if re.search(r"@[A-Z_]+@", template):
        raise MaintenanceError("Unresolved template variable")
    return template.encode()


def owned_file(key: str, target: Path, content: bytes, data: dict, save, mode: int = 0o644) -> None:
    safe_path(target)
    if target.exists():
        expected = data["files"].get(key)
        previous = data.get("previous_files", {}).get(key)
        if not expected or digest(target) not in {expected, previous}:
            raise MaintenanceError(f"Collision/modified owned file: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    # Record intent/hash before publication so a crash after replacement is resumable.
    if target.exists():
        data.setdefault("previous_files", {})[key] = digest(target)
    data["files"][key] = hashlib.sha256(content).hexdigest(); save()
    fd, temporary = tempfile.mkstemp(prefix=".focus-", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content); stream.flush(); os.fsync(stream.fileno())
        os.chmod(temporary, mode); os.replace(temporary, target)
    finally:
        Path(temporary).unlink(missing_ok=True)


def desktop_environment(paths: dict[str, Path], data: dict) -> dict[str, str]:
    env = {key: os.environ[key] for key in ("HOME", "USER", "LOGNAME", "LANG", "TERM", "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY",
           "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR", "XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME") if key in os.environ}
    env.update(PATH="/usr/local/bin:/usr/bin:/bin", FOCUS_CONFIG_DIR=str(paths["config"]), PI_RUN_METRICS_ENABLED="0")
    if data.get("pi_agent_dir"):
        env["PI_CODING_AGENT_DIR"] = data["pi_agent_dir"]
    return env


def integration_files(paths, data, payload):
    source = paths["source"]; templates = payload / "scripts/desktop"
    result = {}
    values = {"ENGINE": shell_value(paths["maintenance"] / "focus_maintenance.py"),
              "CONFIG": shell_value(paths["config"]), "SOURCE": shell_value(source),
              "PI_AGENT_DIR": shell_value(data.get("pi_agent_dir", str(Path.home() / ".pi/agent"))),
              "COMMAND_EXEC": desktop_value(paths["command"]), "ICON": str(paths["svg"]).replace("\\", "\\\\")}
    for key, name, mode in (("command", "focus.sh.in", 0o755), ("uninstall_command", "focus-uninstall.sh.in", 0o755),
                            ("desktop", "com.mcglaw.Focus.desktop.in", 0o644)):
        result[key] = (render((templates / name).read_text(), values), mode)
    for key, asset in (("svg", "focus.svg"), ("symbolic", "focus-symbolic.svg"), ("png", "focus.png")):
        result[key] = ((payload / asset).read_bytes(), 0o644)
    return result


def integration(paths: dict[str, Path], data: dict, save) -> None:
    for key, (content, mode) in integration_files(paths, data, paths["source"]).items():
        owned_file(key, paths[key], content, data, save, mode)
    execute(["desktop-file-validate", str(paths["desktop"])])
    refresh_caches(paths)


def refresh_caches(paths: dict[str, Path], *, quiet=False) -> None:
    for command in (["update-desktop-database", str(paths["desktop"].parent)],
                    ["gtk-update-icon-cache", "--force", "--ignore-theme-index", str(paths["svg"].parents[2])]):
        if shutil.which(command[0]):
            if quiet:
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
            else:
                execute(command, check=False)


def active_processes(paths: dict[str, Path]) -> list[int]:
    active = []
    for directory in Path("/proc").glob("[0-9]*"):
        pid = int(directory.name)
        if pid == os.getpid():
            continue
        try:
            if directory.stat().st_uid != os.getuid():
                continue
            cmd = (directory / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
            env = (directory / "environ").read_bytes().split(b"\0")
            is_focus = (str(paths["environment"]) in cmd and "focus" in cmd) or any(
                entry.startswith(b"FOCUS_AGENT_CASE_ROOT=") or entry == f"FOCUS_CONFIG_DIR={paths['config']}".encode() for entry in env)
            if is_focus:
                active.append(pid)
        except (OSError, ValueError):
            continue
    return active


def source_changes(source: Path) -> list[str]:
    if not (source / ".git").is_dir():
        return ["Missing or unfamiliar Git checkout"]
    status = execute(["git", "-C", str(source), "status", "--porcelain", "--untracked-files=all", "--ignored"], capture=True).stdout
    changes = [line for line in status.splitlines() if line[3:] != MARKER]
    branches = execute(["git", "-C", str(source), "for-each-ref", "--format=%(refname)", "refs/heads"], capture=True).stdout.splitlines()
    changes.extend(f"Local branch: {branch}" for branch in branches if branch != "refs/heads/focus-install")
    commits = execute(["git", "-C", str(source), "rev-list", "--branches", "--not", "--remotes"], capture=True).stdout.strip()
    if commits:
        changes.append("Local commits not represented by remote refs")
    return changes


def remove_tree(path: Path) -> None:
    safe_path(path)
    if path.exists():
        protected = {"text_pages", "text_record", "saved-answers", "case_name.txt", "source_map.json"}
        for directory, subdirs, names in os.walk(path, followlinks=False):
            if protected.intersection(subdirs) or protected.intersection(names):
                raise MaintenanceError(f"User record/document layout detected; never purge: {directory}")
        # Python rmtree is fd-relative/symlink-attack-resistant on supported Linux.
        if not shutil.rmtree.avoids_symlink_attacks:
            raise MaintenanceError("Safe recursive deletion unavailable")
        shutil.rmtree(path)


def uninstall(args) -> int:
    state = safe_path(Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state"))) / "focus")
    if not (state / "receipt.json").exists():
        raise MaintenanceError("No Focus receipt; nothing removed")
    with lock(state):
        pending_update(state)
        data = private_json(state / "receipt.json"); paths = receipt_paths(data)
        running = active_processes(paths)
        if running:
            raise MaintenanceError(f"Close Focus and embedded sessions first (PIDs {running}); no process killed")
        trees = [name for name in ("environment", "python", "tools", "cache") if name in data["created"]]
        for name in trees:
            if paths[name].exists():
                bound(paths[name], data["installation_id"], paths["source"])
        files = {key: paths[key] if key != "engine" else paths["maintenance"] / "focus_maintenance.py" for key in data["files"]}
        for key, path in files.items():
            safe_path(path)
            if path.exists() and digest(path) not in {data["files"][key], data.get("previous_files", {}).get(key)}:
                raise MaintenanceError(f"Owned file changed; refusing removal: {path}")
        for name in trees:
            say("ACTION", f"Remove owned tree: {paths[name]}")
        for key, path in files.items():
            if key != "engine" or args.purge:
                say("ACTION", f"Remove owned file: {path}")
        for name in ("source", "config", "maintenance", "state"):
            say("ACTION" if args.purge else "OK", f"{'Offer purge of' if args.purge else 'Retain'}: {paths[name]}")
        if args.purge and "source" in data["created"] and paths["source"].exists():
            bound(paths["source"], data["installation_id"], paths["source"])
            say("WARN", f"Source changes (including ignored additions): {source_changes(paths['source'])}")
        if args.cleanup_packages:
            packages = Packages(data["package_family"])
            names = sorted(set(data.get("introduced_packages", [])) & packages.snapshot())
            if names:
                packages.preview(names, remove=True)
            else:
                say("OK", "No introduced native packages remain to remove")
        else:
            say("WARN", f"Retain shared native dependencies: {data.get('introduced_packages', [])}")
        say("OK", "Case bundles, bookmarks, source records, saved answers and Pi credentials are never removed")
        say("WARN", f"Pi/Node introduced resources {'require separate cleanup consent' if args.cleanup_pi else 'retained separately'}: {data.get('introduced_pi_resources', [])}")
        if args.dry_run:
            return 0
        approve("Apply the normal removal preview? Source and settings still retained")
        for key, path in files.items():
            if key != "engine":
                path.unlink(missing_ok=True)
        for name in trees:
            remove_tree(paths[name])
        data["phase"] = "uninstalled"; atomic_json(state / "receipt.json", data)
        refresh_caches(paths)
        # Source, settings, and maintenance have independent, path-specific consent.
        if args.purge:
            if "source" in data["created"] and paths["source"].exists():
                bound(paths["source"], data["installation_id"], paths["source"])
                changes = source_changes(paths["source"])
                say("WARN", f"Source changes (including ignored additions): {changes}")
                approve("Delete installer-created Git checkout, including ALL listed changes?", str(paths["source"]))
                remove_tree(paths["source"])
            if paths["config"].exists():
                if not data.get("config_created"):
                    say("WARN", "Pre-existing settings retained; installer does not own them")
                else:
                    bound(paths["config"], data["installation_id"], paths["source"])
                    approve("Delete Focus settings? Not any referenced case documents", str(paths["config"]))
                    remove_tree(paths["config"])
            if args.cleanup_pi:
                say("WARN", "Pi/Node may serve unrelated work. Credential/session stores will remain")
                introduced = data.get("introduced_pi_resources", [])
                agent = Path(data.get("pi_agent_dir", str(Path.home() / ".pi/agent")))
                if str(agent / "install") in introduced:
                    approve("Run Pi's supported official uninstaller (choose uninstall in its menu)?")
                    # No transcript capture, no guessed npm/rm command.
                    with tempfile.TemporaryDirectory(prefix="focus-pi-remove-") as temp:
                        script = Path(temp) / "install.sh"
                        execute(["curl", "-fL", "https://pi.dev/install.sh", "-o", str(script)])
                        env = desktop_environment(paths, data); env["PATH"] = str(agent / "bin") + ":" + env["PATH"]
                        with open("/dev/tty", "r+b", buffering=0) as tty:
                            subprocess.run(["sh", str(script)], env=env, cwd=temp, stdin=tty, stdout=tty, stderr=tty, check=True)
                node_root = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local/share"))) / "pi-node"
                if str(node_root) in introduced and node_root.exists():
                    safe_path(node_root, home=Path.home())
                    approve("Delete installer-introduced Node runtime? It may now serve unrelated coding work", str(node_root))
                    # The normal process guard covers Focus; shared Node has its own guard.
                    for proc in Path("/proc").glob("[0-9]*/exe"):
                        try:
                            if node_root in proc.resolve().parents:
                                raise MaintenanceError("A shared Node process is running; close it manually first")
                        except OSError:
                            continue
                    remove_tree(node_root)
                else:
                    say("OK", "Pre-existing Node retained")
            # Keep curl/system Python available until supported Pi cleanup finishes.
            if args.cleanup_packages:
                Packages(data["package_family"]).cleanup(data.get("introduced_packages", []))
            approve("Delete maintenance utilities, receipt and private logs?", str(paths["state"]))
            if (paths["maintenance"] / MARKER).exists():
                bound(paths["maintenance"], data["installation_id"], paths["source"])
                remove_tree(paths["maintenance"])
            remove_tree(paths["state"])
        say("OK", "Focus removal finished; retained shared dependencies/documents were not touched")
    return 0


def continue_pi_install() -> bool:
    """Optional after-success prompt: EOF, skip and Ctrl+C all leave Focus ready."""
    try:
        with open("/dev/tty", "r") as reader, open("/dev/tty", "w") as writer:
            writer.write("Press Enter to install Pi, or type skip to finish: ")
            writer.flush()
            answer = reader.readline()
            return bool(answer) and not answer.strip()
    except (OSError, KeyboardInterrupt):
        return False


def install_optional_pi(env: dict[str, str]) -> None:
    """Run the official installer only after Focus has finished; no GUI handoff."""
    with tempfile.TemporaryDirectory(prefix="focus-optional-pi-") as directory:
        script = Path(directory) / "install.sh"
        execute(["curl", "--fail", "--location", "--proto", "=https", "--tlsv1.2",
                 "https://pi.dev/install.sh", "--output", str(script)], env=env, announce=False)
        with open("/dev/tty", "r+b", buffering=0) as tty:
            subprocess.run(["sh", str(script)], cwd=directory, env=env,
                           stdin=tty, stdout=tty, stderr=tty, check=True)


def offer_pi_install(paths: dict[str, Path], data: dict, save, env: dict[str, str]) -> None:
    python = str(paths["environment"] / "bin/python")
    found = execute([python, "-c", "from focus.setup_pi import find_pi; print(find_pi())"],
                    env=env, capture=True, announce=False).stdout.strip()
    if found:
        say("OK", "Pi is already installed.")
    else:
        say("INFO", "For AI features, install Pi next. This is optional.")
    print("In Pi, use /login to enter an API key or sign in.\n"
          "Then choose an available model in Focus Settings.", flush=True)
    if found:
        return
    if not continue_pi_install():
        say("OK", "Pi skipped. You can install it later.")
        return
    pi_root = Path(data["pi_agent_dir"])
    node_root = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local/share"))) / "pi-node"
    candidates = [pi_root / "install", pi_root / "bin/pi", node_root]
    previous = data.setdefault("pi_preexisting", {str(path): path.exists() or path.is_symlink() for path in candidates})
    save()
    say("ACTION", "Starting the Pi installer...")
    try:
        install_optional_pi(env)
    finally:
        data["introduced_pi_resources"] = sorted(set(data.get("introduced_pi_resources", [])) |
                                                  {path for path, existed in previous.items() if not existed and Path(path).exists()})
        save()  # Ownership only; never turn the completed receipt back into 'pi'.
    say("OK", "Pi installer finished.")
    print("Next: use /login in Pi, then choose a model in Focus Settings.", flush=True)


def install(args) -> int:
    if os.getuid() == 0:
        raise MaintenanceError("Run as the desktop user, not root; sudo is only for approved native transactions")
    welcome()
    say("CHECK", "1/8 Platform, permissions and destinations")
    family = detect_platform()
    source = Path(args.source_dir or Path.home() / "Focus")
    paths = layout(source)
    receipt = paths["state"] / "receipt.json"
    say("CHECK", "2/8 Proposed changes (no Focus binary package, no sibling projects)")
    for name, path in paths.items():
        print(f"  {name}: {path}")
    if any(getattr(args, name, None) for name in ("login", "provider", "model", "thinking", "approve_verification")):
        say("INFO", "AI onboarding options no longer run during installation. Use Pi /login and Focus Settings afterward.")
    pending_update(paths["state"])
    if args.dry_run:
        if receipt.exists():
            data = private_json(receipt); validate_receipt(data, paths)
        else:
            for name in ("source", "environment", "python", "tools", "maintenance", "command", "uninstall_command", "desktop", "svg", "symbolic", "png"):
                if paths[name].exists():
                    raise MaintenanceError(f"Unowned destination already exists: {paths[name]}")
        Packages(family).preview(Packages(family).missing())
        say("OK", "Dry-run only; Pi is optional and not required to install Focus")
        return 0
    if not receipt.exists():
        for name in ("source", "environment", "python", "tools", "cache", "maintenance", "command", "uninstall_command", "desktop", "svg", "symbolic", "png"):
            if paths[name].exists():
                raise MaintenanceError(f"Unowned destination already exists: {paths[name]}")
    with lock(paths["state"]):
        pending_update(paths["state"])
        if receipt.exists():
            data = private_json(receipt); validate_receipt(data, paths)
            if not args.repair:
                engine = shlex.quote(str(paths["maintenance"] / "focus_maintenance.py"))
                raise MaintenanceError(f"Previous installation found. For a fresh install, run /usr/bin/python3 -I {engine} uninstall --purge and then run Install again.")
        else:
            for name in ("source", "environment", "python", "tools", "cache", "maintenance", "command", "uninstall_command", "desktop", "svg", "symbolic", "png"):
                if paths[name].exists():
                    raise MaintenanceError(f"Unowned destination already exists: {paths[name]}")
            # A canceled first approval leaves only our empty lock, not a receipt.
            # Reuse its inode under the lock; unlinking it could split concurrency.
            if any(path.name != "maintenance.lock" for path in paths["state"].iterdir()):
                raise MaintenanceError("Unowned nonempty maintenance state; refusing takeover")
            approve("Continue with these paths. Dependency installation has a separate confirmation. Pi is optional.", "")
            ref = os.environ.get("FOCUS_INSTALL_REF") or "main"
            if not re.fullmatch(r"main|[0-9a-f]{40}", ref):
                raise MaintenanceError("Source ref must be main or a full commit")
            data = {"schema": SCHEMA, "installation_id": uuid.uuid4().hex, "phase": "preflight",
                    "paths": {key: str(value) for key, value in paths.items()}, "source_ref": ref,
                    "created": [], "files": {}, "tool_versions": {}, "package_family": family,
                    "introduced_packages": os.environ.get("FOCUS_BOOTSTRAP_PACKAGES", "").split(), "config_created": not paths["config"].exists(),
                    "pi_agent_dir": os.environ.get("PI_CODING_AGENT_DIR", str(Path.home() / ".pi/agent"))}
        def save():
            atomic_json(receipt, data)
        def stage(name: str):
            data["phase"] = name; save()
            log = paths["state"] / "maintenance.log"
            safe_path(log)
            fd = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w") as stream:
                stream.write(f"{int(time.time())} phase={name}\n")
        save()
        # Install durable maintenance BEFORE packages/source/auth so partial failure
        # is uninstallable even if the downloaded bootstrap disappears.
        if not paths["maintenance"].exists():
            paths["maintenance"].mkdir(parents=True, mode=0o700)
            marker(paths["maintenance"], data["installation_id"], paths["source"])
            data["created"].append("maintenance"); save()
        bound(paths["maintenance"], data["installation_id"], paths["source"])
        owned_file("engine", paths["maintenance"] / "focus_maintenance.py", Path(__file__).read_bytes(), data, save, 0o755)
        partial_uninstall = ("#!/bin/sh\n# Installed maintenance works even when the source is missing.\n"
                             f"exec /usr/bin/python3 -I {shell_value(paths['maintenance'] / 'focus_maintenance.py')} uninstall \"$@\"\n")
        owned_file("uninstall_command", paths["uninstall_command"], partial_uninstall.encode(), data, save, 0o755)
        try:
            say("CHECK", "3/8 Native dependencies")
            stage("native")
            packages = Packages(family)
            before = set(data.get("packages_before", packages.snapshot()))
            data["packages_before"] = sorted(before); save()
            try:
                needed = set(packages.missing())
                abi_packages = {"apt": {"girepository-2.0": "libgirepository-2.0-dev", "gtk4": "gir1.2-gtk-4.0", "libadwaita-1": "gir1.2-adw-1"},
                                "dnf": {"girepository-2.0": "glib2-devel", "gtk4": "gtk4", "libadwaita-1": "libadwaita"}}
                if shutil.which("pkg-config"):
                    for library, minimum in (("girepository-2.0", "2.80"), ("gtk4", "4.12"), ("libadwaita-1", "1.4")):
                        if not native_meets(library, minimum):
                            needed.add(abi_packages[family][library])
                packages.install(sorted(needed))
            finally:
                data["introduced_packages"] = sorted(set(data.get("introduced_packages", [])) | (packages.snapshot() - before)); save()
            # Explicit ABI checks catch installed-but-insufficient native libraries.
            for library, minimum in (("girepository-2.0", "2.80"), ("gtk4", "4.12"), ("libadwaita-1", "1.4")):
                if not native_meets(library, minimum):
                    raise MaintenanceError(f"Native {library} requires {minimum}+. No blanket upgrade; correct official repositories before reinstalling")
            say("CHECK", "4/8 Editable Git source")
            stage("source")
            if paths["source"].exists():
                bound(paths["source"], data["installation_id"], paths["source"])
                if not (paths["source"] / ".git").exists():
                    raise MaintenanceError("Incomplete source destination; inspect before retry; no reset/clean")
            else:
                paths["source"].parent.mkdir(parents=True, exist_ok=True)
                with tempfile.TemporaryDirectory(prefix=".focus-clone-", dir=paths["source"].parent) as temp:
                    clone = Path(temp) / "source"
                    execute(["git", "clone", REPOSITORY, str(clone)])
                    execute(["git", "-C", str(clone), "switch", "--create", "focus-install",
                             "origin/main" if data["source_ref"] == "main" else data["source_ref"]])
                    marker(clone, data["installation_id"], paths["source"])
                    data["created"].append("source"); save()
                    os.rename(clone, paths["source"])
            revision = execute(["git", "-C", str(paths["source"]), "rev-parse", "HEAD"], capture=True).stdout.strip()
            data["source_revision"] = revision; save(); say("OK", f"Actual source commit: {revision}")
            for asset in ("uv.lock", "scripts/focus_maintenance.py", "focus/agent_resources/SYSTEM.md"):
                if not (paths["source"] / asset).is_file():
                    raise MaintenanceError(f"Installation revision lacks {asset}")
            # Keep uninstall usable before any Pi/authentication work, even if source disappears.
            if not paths["maintenance"].exists():
                paths["maintenance"].mkdir(parents=True, mode=0o700)
                marker(paths["maintenance"], data["installation_id"], paths["source"])
                data["created"].append("maintenance"); save()
            bound(paths["maintenance"], data["installation_id"], paths["source"])
            owned_file("engine", paths["maintenance"] / "focus_maintenance.py", Path(__file__).read_bytes(), data, save, 0o755)
            values = {"ENGINE": shell_value(paths["maintenance"] / "focus_maintenance.py")}
            owned_file("uninstall_command", paths["uninstall_command"], render(
                (paths["source"] / "scripts/desktop/focus-uninstall.sh.in").read_text(), values), data, save, 0o755)
            say("CHECK", "5/8 uv and managed Python; 6/8 locked editable dependencies")
            stage("environment"); synchronize(paths, data, save)
            env = desktop_environment(paths, data)
            if data.get("config_created") and not paths["config"].exists():
                paths["config"].mkdir(parents=True, mode=0o700)
                marker(paths["config"], data["installation_id"], paths["source"])
            python = str(paths["environment"] / "bin/python")
            execute([python, "-c", "from focus.native_check import check_native; import sys; sys.exit(not check_native()['ok'])"], env=env)
            version = execute([python, "--version"], env=env, capture=True)
            data["tool_versions"]["python"] = version.stdout.strip(); save()
            say("CHECK", "7/8 Desktop entry, existing icons and commands")
            stage("desktop"); integration(paths, data, save)
            say("CHECK", "8/8 Final Focus checks (no Pi or AI account required)")
            verify_environment(paths, data["installation_id"])
            execute(["/bin/sh", "-n", str(paths["command"])], env=env, capture=True)
            execute([str(paths["environment"] / "bin/focus"), "--help"], env=env, capture=True)
            stage("complete")
            say("OK", INSTALL_SUCCESS)
        except (Exception, KeyboardInterrupt):
            say("FAIL", f"Incomplete at {data['phase']}; owned changes retained, credentials not rolled back")
            print(f"Before reinstalling: /usr/bin/python3 -I {shlex.quote(str(paths['maintenance'] / 'focus_maintenance.py'))} uninstall --purge\n"
                  f"Receipt: {receipt}")
            raise
        # Focus is already complete. Optional third-party work must never change
        # that result or require resuming the Focus install.
        try:
            offer_pi_install(paths, data, save, env)
        except (Exception, KeyboardInterrupt) as exc:
            say("WARN", f"Pi setup stopped: {exc}. Focus remains installed.")
    return 0


def run_environment(args) -> int:
    state = update_state()
    pending_update(state)
    if args.operation == "sync" and "--dev" in args.arguments:
        args.dev = True
        args.arguments.remove("--dev")
    with lock(state, shared=args.operation != "sync") as lease:
        pending_update(state)
        receipt = state / "receipt.json"
        data = private_json(receipt); paths = receipt_paths(data)
        if args.project and safe_path(Path(args.project)) != paths["source"]:
            raise MaintenanceError("Helper checkout differs from receipt-bound source")
        if data["phase"] != "complete":
            raise MaintenanceError("Installation is incomplete or removed; uninstall and install again")
        if args.operation == "sync":
            if active_processes(paths):
                raise MaintenanceError("Close the app and child processes before syncing")
            synchronize(paths, data, lambda: atomic_json(receipt, data), dev=args.dev)
            return 0
        verify_environment(paths, data["installation_id"])
        if args.operation == "check":
            say("OK", "Environment bound, dependency contract current; no provisioning")
            return 0
        return exec_environment(args, paths, data, lease)


def exec_environment(args, paths, data, lease) -> int:
    command = list(args.arguments)
    if command and command[0] == "--":
        command.pop(0)
    if not command:
        command = ["focus"]
    name = command[0]
    if Path(name).name != name or not (paths["environment"] / "bin" / name).is_file():
        raise MaintenanceError("Run selects an installed environment command by name")
    executable = paths["environment"] / "bin" / name
    env = desktop_environment(paths, data)
    env.update(UV_PROJECT_ENVIRONMENT=str(paths["environment"]),
               UV_PYTHON_INSTALL_DIR=str(paths["python"]), UV_CACHE_DIR=str(paths["cache"] / "uv"),
               UV_NO_SYNC="1", UV_PYTHON_DOWNLOADS="never", UV_OFFLINE="1")
    os.chdir(paths["source"])
    env["FOCUS_PUBLIC_LEASE"] = str(paths["state"] / "maintenance.lock")
    # Avoid timestamp-based bytecode from the pre-update checkout or runtime.
    env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONPYCACHEPREFIX=str(paths["cache"] / "public-pycache"))
    os.set_inheritable(lease, True)
    os.execve(executable, [str(executable), *command[1:]], env)
    return 0


# Public editable updates. This section uses only the system Python standard
# library; the downloaded bootstrap and installed engine are standalone files.
UPDATE_BRANCH = "focus-install"
UPDATE_ENGINE = "focus_maintenance.py"
UPDATE_FILES = frozenset({"command", "uninstall_command", "desktop", "svg", "symbolic", "png", "engine"})
UPDATE_REF = "refs/heads/main"
UPDATE_JOURNAL = "update.json"
UPDATE_ERRORS = (MaintenanceError, OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError)


def update_state() -> Path:
    return safe_path(Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "focus")


def pending_update(state: Path) -> None:
    journal = state / UPDATE_JOURNAL
    if journal.exists() or journal.is_symlink():
        raise MaintenanceError("An update was interrupted. Close the app and run --resume-update from the installer.")


def update_hash(path: Path, *, executable: bool = False) -> str:
    safe_path(path)
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
            or info.st_mode & 0o022 or (executable and not info.st_mode & 0o100)):
        raise MaintenanceError("An installer-owned file was replaced or has unsafe permissions.")
    return digest(path)


def update_owned(paths, key):
    target = paths["maintenance"] / UPDATE_ENGINE if key == "engine" else paths[key]
    return update_hash(target, executable=key in {"engine", "command", "uninstall_command"})


def update_receipt():
    data = private_json(update_state() / "receipt.json")
    paths = receipt_paths(data)
    if data["phase"] != "complete" or not UPDATE_FILES <= data["files"].keys():
        raise MaintenanceError("The public installation is incomplete. Finish installation before updating.")
    if data.get("computer_use_journal"):
        raise MaintenanceError("Finish pending Computer Use maintenance before updating.")
    if data.get("source_ref") != "main":
        raise MaintenanceError("This installation is pinned, not following official main.")
    if not re.fullmatch(r"[0-9a-f]{40}", data.get("source_revision", "")):
        raise MaintenanceError("The installation has no valid recorded revision.")
    for key in ("source", "environment", "python", "cache", "tools", "maintenance"):
        if key not in data["created"]:
            raise MaintenanceError("The receipt does not own the complete installation.")
        bound(paths[key], data["installation_id"], paths["source"])
    if paths["source"] in (paths["environment"], paths["state"]):
        raise MaintenanceError("The installation paths are not independent.")
    return paths, data


def update_binding(paths, args):
    if args.project is not None:
        if Path(args.project) != paths["source"] or Path(args.prefix or "") != paths["environment"]:
            raise MaintenanceError("The running app does not belong to the public installation.")
        if Path(__file__).resolve() != paths["maintenance"] / UPDATE_ENGINE:
            raise MaintenanceError("Run the installed maintenance engine.")


def update_git(cwd, *argv, limit=4 * 1024 * 1024, timeout=20, transport="file", code=0, lease=None,
               message="Git could not verify this checkout. No source changes were accepted."):
    # Ignore caller, user and system Git settings. Worktree-local settings are
    # independently allowlisted before running commands in the live checkout.
    env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "HOME": str(cwd),
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/bin/false", "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_REPLACE_OBJECTS": "1", "GIT_ATTR_NOSYSTEM": "1",
           "GIT_CEILING_DIRECTORIES": str(cwd.parent)}
    command = ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "-c", "credential.helper=",
               "-c", "http.followRedirects=false", "-c", "core.attributesFile=/dev/null", "-c", "protocol.allow=never", "-c",
               f"protocol.{transport}.allow=always", *argv]
    deadline = time.monotonic() + timeout
    with subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, start_new_session=True,
                          pass_fds=() if lease is None else (lease,)) as process:
        result = bytearray()
        try:
            while True:
                left = deadline - time.monotonic()
                if left <= 0 or not select.select([process.stdout], [], [], left)[0]:
                    raise MaintenanceError(message)
                chunk = os.read(process.stdout.fileno(), 65536)
                if not chunk:
                    break
                result.extend(chunk)
                if len(result) > limit:
                    raise MaintenanceError(message)
            if process.wait(timeout=max(0, deadline - time.monotonic())) != code:
                raise MaintenanceError(message)
        except subprocess.TimeoutExpired:
            raise MaintenanceError(message) from None
        finally:
            if process.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
    return bytes(result)


def update_checkout(source: Path, revisions, *, stage=False):
    gitdir = source / ".git"
    if gitdir.is_symlink() or not gitdir.is_dir():
        raise MaintenanceError("This is not the installer’s Git checkout.")
    for name in ("MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_START", "rebase-merge",
                 "rebase-apply", "sequencer", "index.lock", "commondir", "config.worktree", "shallow",
                 "objects/info/alternates", "info/grafts", "info/attributes"):
        if os.path.lexists(gitdir / name):
            raise MaintenanceError("Finish the Git operation or remove unsupported checkout customization before updating.")
    for name in ("objects", "objects/pack", "refs", "refs/heads", "refs/remotes"):
        safe_path(gitdir / name)
    for name in ("HEAD", "index", "config"):
        update_hash(gitdir / name)
    fields = update_git(source, "config", "--local", "--no-includes", "--null", "--list", limit=16384)
    allowed = re.compile(rb"(?:core\.(?:repositoryformatversion|filemode|bare|logallrefupdates)|"
                         rb"remote\.origin\.(?:url|fetch)|branch\.[^.]+\.(?:remote|merge)|user\.(?:name|email))\Z")
    settings = {}
    for item in fields.rstrip(b"\0").split(b"\0"):
        key, sep, value = item.partition(b"\n")
        if not sep or not allowed.fullmatch(key) or key in settings:
            raise MaintenanceError("Custom Git configuration prevents a safe automatic update.")
        settings[key] = value
    if settings.get(b"core.filemode") != b"true" or settings.get(b"core.bare") != b"false":
        raise MaintenanceError("The checkout’s Git settings are not compatible with automatic updates.")
    if stage and any(not key.startswith(b"core.") for key in settings):
        raise MaintenanceError("The staged checkout was customized.")
    if not stage:
        origin = settings.get(b"remote.origin.url")
        if origin not in {REPOSITORY.encode(), (REPOSITORY.rstrip("/") + ".git").encode()}:
            raise MaintenanceError("The checkout does not use the official origin.")
        if update_git(source, "symbolic-ref", "-q", "HEAD", message="Restore the installer branch before updating.").strip() != f"refs/heads/{UPDATE_BRANCH}".encode():
            raise MaintenanceError("Switch back to the installer branch before updating.")
    head = update_git(source, "rev-parse", "HEAD", limit=128).decode("ascii").strip()
    if head not in revisions:
        raise MaintenanceError("The checkout is not at the recorded revision (local commits or an unexpected Git change).")
    if any(not entry.startswith(b"H ") for entry in update_git(source, "ls-files", "-v", "-z").split(b"\0") if entry):
        raise MaintenanceError("Git index flags prevent a reliable cleanliness check.")
    dirty = update_git(source, "status", "--porcelain=v1", "-z", "--untracked-files=normal", "--ignore-submodules=none")
    allowed_dirty = {b"", b"?? " + os.fsencode(MARKER)} if not stage else {b""}
    if set(dirty.split(b"\0")) - allowed_dirty:
        raise MaintenanceError("The checkout has staged, edited, or untracked files. Keep them and update manually.")
    return head


def update_tip(neutral: Path) -> str:
    result = update_git(neutral, "ls-remote", "--exit-code", "--refs", REPOSITORY, UPDATE_REF,
                        transport="https" if REPOSITORY.startswith("https://") else "file", limit=256,
                        message="Couldn’t check GitHub. Check your connection and try again.")
    tip, _, ref = result.partition(b"\t")
    if not re.fullmatch(rb"[0-9a-f]{40}", tip) or ref != UPDATE_REF.encode() + b"\n":
        raise MaintenanceError("GitHub did not return official main.")
    return tip.decode("ascii")


def update_tree(candidate, revision):
    entries = {}
    for entry in update_git(candidate, "ls-tree", "-r", "-z", revision).split(b"\0"):
        if not entry:
            continue
        metadata, name = entry.split(b"\t", 1)
        entries[os.fsdecode(name)] = metadata.split(b" ", 1)[0]
    return entries


def update_collisions(source, candidate, base, target):
    before, after = (update_tree(candidate, revision) for revision in (base, target))
    if any(MARKER in Path(name).parts or ".venv" in Path(name).parts or mode not in {b"100644", b"100755"}
           for name, mode in after.items()):
        raise MaintenanceError("The incoming revision contains unsupported links, modules, or installer paths.")
    for name in after.keys() - before.keys():
        parts = Path(name).parts
        for i in range(1, len(parts) + 1):
            relative = Path(*parts[:i]); live = source / relative
            if relative.as_posix() in before:
                break  # A tracked file being replaced; cleanliness was already checked.
            try:
                kind = live.lstat().st_mode
            except FileNotFoundError:
                break
            if i == len(parts) or not stat.S_ISDIR(kind):
                raise MaintenanceError("Incoming source would overwrite a local or ignored path. Preserve it and update manually.")


def update_candidate(work, paths, base, target):
    candidate = work / "source"
    candidate.mkdir(mode=0o700)
    update_git(candidate, "init", "--quiet", "--template=")
    update_git(candidate, "fetch", "--quiet", "--no-tags", "--no-auto-maintenance", REPOSITORY,
               UPDATE_REF, timeout=100, transport="https" if REPOSITORY.startswith("https://") else "file",
               message="Couldn’t download official main. Check your connection and try again.")
    if update_git(candidate, "rev-parse", "FETCH_HEAD", limit=128).strip() != target.encode():
        raise MaintenanceError("Official main changed while checking. Check again before updating.")
    update_git(candidate, "merge-base", "--is-ancestor", base, target,
               message="Official main is not a fast-forward from the installed revision.")
    update_collisions(paths["source"], candidate, base, target)
    update_git(candidate, "checkout", "--quiet", "--detach", target)
    if not all((candidate / name).is_file() for name in ("pyproject.toml", "uv.lock", f"scripts/{UPDATE_ENGINE}")):
        raise MaintenanceError("The candidate is missing installer or dependency files.")
    return candidate


def update_old(paths, data):
    base = data["source_revision"]
    for key in UPDATE_FILES:
        if update_owned(paths, key) != data["files"][key]:
            raise MaintenanceError(f"The installed {key.replace('_', ' ')} was modified. No update was applied.")
    update_checkout(paths["source"], {base})
    contract = verify_environment(paths, data["installation_id"])
    if (contract.get("source") != str(paths["source"]) or contract.get("schema") != 1
            or not isinstance(contract.get("dev"), bool)
            or data.get("dependency_fingerprint") != contract["fingerprint"]):
        raise MaintenanceError("The installed dependency contract changed. No update was applied.")
    return contract


def update_probe(command, *, cwd, env, timeout=30, message, lease=None):
    try:
        subprocess.run([str(arg) for arg in command], cwd=cwd, env=env, check=True, timeout=timeout,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       pass_fds=() if lease is None else (lease,))
    except (OSError, subprocess.SubprocessError):
        raise MaintenanceError(message) from None


def update_uv(paths):
    for name in (paths["tools"] / "uv", shutil.which("uv"), Path.home() / ".local/bin/uv"):
        if not name or not os.access(name, os.X_OK):
            continue
        uv = Path(name).resolve()
        try:
            result = subprocess.run([str(uv), "--version"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, timeout=5, check=True)
        except (OSError, subprocess.SubprocessError):
            continue
        match = re.match(rb"uv (\d+)\.(\d+)\.(\d+)\b", result.stdout)
        if match and tuple(map(int, match.groups())) >= (0, 11, 8):
            return uv
    raise MaintenanceError("A compatible uv (0.11.8 or newer) is required. Install it explicitly and check again.")


def update_interpreter(paths):
    original = (paths["environment"] / "bin/python").resolve(strict=True)
    if paths["python"] not in original.parents:
        raise MaintenanceError("The bound managed Python was changed. Repair it before retrying.")
    return original


def update_sync(paths, source, environment, dev, *, offline, interpreter=None, lease=None):
    original = update_interpreter(paths) if interpreter is None else safe_path(Path(interpreter))
    if paths["python"] not in original.parents or not os.access(original, os.X_OK):
        raise MaintenanceError("The bound managed Python was changed. Repair it before retrying.")
    uv = update_uv(paths)
    env = {"PATH": "/usr/bin:/bin", "HOME": str(source.parent), "LANG": "C.UTF-8",
           "UV_PROJECT_ENVIRONMENT": str(environment), "UV_CACHE_DIR": str(paths["cache"] / "uv"),
           "UV_PYTHON_INSTALL_DIR": str(paths["python"]), "UV_PYTHON_DOWNLOADS": "never"}
    command = [uv, "--no-config", "sync", "--project", source, "--python", original, "--managed-python",
               "--locked", "--no-default-groups"]
    if dev:
        command += ["--group", "dev"]
    if offline:
        command += ["--offline"]
        env["HOME"] = str(paths["state"])
    update_probe(command, cwd=source, env=env, timeout=900, lease=lease,
                 message="Locked dependency sync failed. Check uv, disk space and the documented native build prerequisites.")


def update_smoke(source, python, workspace, *, staged=False):
    # Do not inherit app paths, credentials, display or session bus. -B avoids
    # touching the live checkout during a check. Import the candidate explicitly
    # when reusing the existing editable runtime.
    home = workspace / "smoke-home"
    home.mkdir(mode=0o700, exist_ok=True)
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8",
           **{f"XDG_{kind}_HOME": str(home / kind.lower()) for kind in ("CONFIG", "CACHE", "DATA", "STATE")}}
    no_cache = [python, "-B", "-X", f"pycache_prefix={workspace / 'smoke-bytecode'}"]
    update_probe([*no_cache, "-c", "from focus.native_check import check_native; "
                  "raise SystemExit(not check_native()['ok'])"], cwd=source, env=env,
                 message="The candidate’s GTK/native check failed. Check the documented native prerequisites.")
    update_probe([*no_cache, *([] if staged else ["-I"]), "-c", "from focus import __file__ as package; "
                  "from pathlib import Path; assert Path(package).resolve().parent.parent == Path.cwd()"],
                 cwd=source, env=env, message="The runtime does not select the prepared source.")
    command = ([*no_cache, "-c", "from focus.cli import main; raise SystemExit(main())"] if staged
               else [*no_cache, python.with_name("focus")])
    update_probe([*command, "--help"], cwd=source, env=env, message="The app command failed its --help smoke test.")


def update_prepare(paths, data, work, base, target):
    contract = update_old(paths, data)
    if data["source_revision"] != base or not re.fullmatch(r"[0-9a-f]{40}", target) or base == target:
        raise MaintenanceError("The approved update no longer matches the installation. Check again.")
    candidate = update_candidate(work, paths, base, target)
    new_fingerprint = fingerprint(candidate)
    changed = new_fingerprint != contract["fingerprint"]
    runtime = work / "environment" if changed else paths["environment"]
    interpreter = str(update_interpreter(paths)) if changed else None
    if changed:
        update_sync(paths, candidate, runtime, contract["dev"], offline=False, interpreter=interpreter)
    update_smoke(candidate, runtime / "bin/python", work, staged=True)
    payload = update_payload(paths, data, candidate)
    desktop = work / "candidate.desktop"
    desktop.write_bytes(payload["desktop"][0])
    launcher = work / "candidate.sh"
    launcher.write_bytes(payload["command"][0])
    update_probe(["/bin/sh", "-n", launcher], cwd=work, env={"PATH": "/usr/bin:/bin"},
                 message="The candidate launcher is not valid.")
    update_probe(["/usr/bin/desktop-file-validate", desktop], cwd=work, env={"PATH": "/usr/bin:/bin"},
                 message="The candidate’s desktop entry is not valid.")
    return runtime, {"schema": 1, "installation_id": data["installation_id"], "base": base, "target": target,
                     "old_fingerprint": contract["fingerprint"], "fingerprint": new_fingerprint, "dev": contract["dev"],
                     "managed_python": interpreter,
                     "old_files": {key: data["files"][key] for key in UPDATE_FILES}, "phase": "prepared",
                     "files": {key: hashlib.sha256(value[0]).hexdigest() for key, value in payload.items()},
                     "work": work.name}


def update_payload(paths, data, candidate):
    files = integration_files(paths, data, candidate)
    files["engine"] = ((candidate / "scripts" / UPDATE_ENGINE).read_bytes(), 0o755)
    return files


def update_publish(target, content, mode):
    safe_path(target)
    fd, name = tempfile.mkstemp(dir=target.parent, prefix=".update-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content); stream.flush(); os.fchmod(stream.fileno(), mode); os.fsync(stream.fileno())
        os.replace(name, target)
        update_fsync(target.parent)
    finally:
        Path(name).unlink(missing_ok=True)


def update_fsync(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def update_journal(paths, plan, phase):
    plan["phase"] = phase
    atomic_json(paths["state"] / UPDATE_JOURNAL, plan)
    update_fsync(paths["state"])


def update_apply(paths, plan, lease, *, presenter_pid=None):
    pending_update(paths["state"])
    paths, data = update_receipt()
    if any(pid != presenter_pid for pid in active_processes(paths)):
        raise MaintenanceError("Close other app instances and their child processes before updating.")
    contract = update_old(paths, data)
    if (data["source_revision"] != plan["base"] or data["installation_id"] != plan["installation_id"]
            or contract["fingerprint"] != plan["old_fingerprint"] or contract["dev"] != plan["dev"]
            or (plan["managed_python"] is not None and str(update_interpreter(paths)) != plan["managed_python"])
            or any(data["files"][key] != plan["old_files"][key] for key in UPDATE_FILES)):
        raise MaintenanceError("The installation changed after preparation. Check again.")
    update_collisions(paths["source"], paths["state"] / plan["work"] / "source", plan["base"], plan["target"])
    update_journal(paths, plan, "prepared")
    update_continue(paths, data, plan, lease, presenter_pid=presenter_pid)


def update_continue(paths, data, plan, lease, *, presenter_pid=None):
    # This function runs only under the exclusive lease. Validate both sides of
    # each atomic publication so the same journal can resume after a crash.
    phase = plan["phase"]
    phases = ("prepared", "engine", "source", "runtime", "integration", "receipt")
    base, target = plan["base"], plan["target"]
    if (plan.get("schema") != 1 or phase not in phases or plan["installation_id"] != data["installation_id"]
            or not re.fullmatch(r"update-[a-z0-9_]+", plan["work"])
            or not all(re.fullmatch(r"[a-f0-9]{40}", rev) for rev in (base, target)) or base == target
            or not all(re.fullmatch(r"[a-f0-9]{64}", plan[key]) for key in ("old_fingerprint", "fingerprint"))
            or not isinstance(plan["dev"], bool) or any(set(plan[key]) != UPDATE_FILES for key in ("old_files", "files"))):
        raise MaintenanceError("Unrecognized update journal. No recovery changes made.")
    changed = plan["old_fingerprint"] != plan["fingerprint"]
    if changed:
        interpreter = Path(plan["managed_python"])
        if not interpreter.is_absolute() or paths["python"] not in interpreter.parents:
            raise MaintenanceError("The update journal does not select the bound managed Python.")
    work = safe_path(paths["state"] / plan["work"])
    candidate = safe_path(work / "source")
    update_checkout(candidate, {target}, stage=True)
    payload = update_payload(paths, data, candidate)
    if (fingerprint(candidate) != plan["fingerprint"]
            or {key: hashlib.sha256(value[0]).hexdigest() for key, value in payload.items()} != plan["files"]):
        raise MaintenanceError("The prepared update changed; recovery stopped.")
    index = phases.index(phase)
    old_meta = data["source_revision"] == base and data["dependency_fingerprint"] == plan["old_fingerprint"]
    new_meta = data["source_revision"] == target and data["dependency_fingerprint"] == plan["fingerprint"]
    if not old_meta and not (phase == "receipt" and new_meta):
        raise MaintenanceError("The installed receipt changed; recovery stopped.")
    for key in UPDATE_FILES:
        old, new = (plan[field][key] for field in ("old_files", "files"))
        if index == 5 or key == "engine" and index >= 2:
            acceptable = {new}
        elif index == 4 or key == "engine" and index == 1:
            acceptable = {old, new}
        else:
            acceptable = {old}
        if update_owned(paths, key) not in acceptable or data["files"][key] != (new if new_meta else old):
            raise MaintenanceError("An owned file was changed outside this update; recovery stopped.")
    head = update_checkout(paths["source"], {base, target} if index >= 2 else {base})
    if (index > 2 and head != target or fingerprint(paths["source"]) !=
            plan["old_fingerprint" if head == base else "fingerprint"]):
        raise MaintenanceError("The checkout changed outside this update; recovery stopped.")
    if any(pid != presenter_pid for pid in active_processes(paths)):
        raise MaintenanceError("Close other app instances and their child processes before updating.")
    contract_path = paths["environment"] / "focus-env.json"
    contract = private_json(contract_path)
    expected = {"schema": 1, "source": str(paths["source"]), "dev": plan["dev"]}
    fingerprints = (("fingerprint",) if index > 3 else ("old_fingerprint", "fingerprint") if index == 3
                    else ("old_fingerprint",))
    if contract not in [{**expected, "fingerprint": plan[key]} for key in fingerprints]:
        raise MaintenanceError("The installed runtime contract changed; recovery stopped.")
    if index <= 1:
        # Legacy launchers must see an update-aware engine before any source or
        # runtime mutation. The bytes are from the exact approved official tip.
        update_journal(paths, plan, "engine")
        content, mode = payload["engine"]
        if update_owned(paths, "engine") != plan["files"]["engine"]:
            update_publish(paths["maintenance"] / UPDATE_ENGINE, content, mode)
    if head == base:
        update_collisions(paths["source"], candidate, base, target)
        update_journal(paths, plan, "source")
        update_git(paths["source"], "fetch", "--quiet", "--no-write-fetch-head", "--no-tags",
                   "--no-auto-maintenance", str(candidate), target, timeout=90, lease=lease)
        update_git(paths["source"], "-c", "core.fsync=all", "merge", "--ff-only", "--no-overwrite-ignore",
                   "--no-autostash", target, lease=lease, message="Git refused the fast-forward. Preserve any local files before resuming.")
        update_checkout(paths["source"], {target})
    # Record the same verified upstream tip for Git/uninstall. Preserve any
    # preexisting origin/main that is already past, or not related to, target.
    remote_ref = "refs/remotes/origin/main"
    source = paths["source"]
    try:
        previous_tip = update_git(source, "show-ref", "--hash", "--verify", remote_ref, limit=128).decode().strip()
        update_git(source, "merge-base", "--is-ancestor", previous_tip, target)
    except MaintenanceError:
        pass
    else:
        if previous_tip != target:
            update_git(source, "update-ref", remote_ref, target, previous_tip, lease=lease)
    if index <= 3:
        update_journal(paths, plan, "runtime")
        if changed:
            update_sync(paths, paths["source"], paths["environment"], plan["dev"], offline=True,
                        interpreter=interpreter, lease=lease)
            atomic_json(contract_path, {**expected, "fingerprint": plan["fingerprint"]})
    verify_environment(paths, data["installation_id"])
    update_smoke(paths["source"], paths["environment"] / "bin/python", work)
    if index < 5:
        update_journal(paths, plan, "integration")
    for key, (content, mode) in payload.items():
        if update_owned(paths, key) not in {plan["old_files"][key], plan["files"][key]}:
            raise MaintenanceError("An owned integration file changed; recovery stopped.")
        if update_owned(paths, key) != plan["files"][key]:
            update_publish(paths[key] if key != "engine" else paths["maintenance"] / UPDATE_ENGINE, content, mode)
    update_probe(["/bin/sh", "-n", paths["command"]], cwd=work, env={"PATH": "/usr/bin:/bin"},
                 message="The installed launcher did not pass validation.")
    refresh_caches(paths, quiet=True)
    update_journal(paths, plan, "receipt")
    data["files"].update(plan["files"])
    for key in UPDATE_FILES:
        data.get("previous_files", {}).pop(key, None)
    data.update(source_revision=target, dependency_fingerprint=plan["fingerprint"])
    atomic_json(paths["state"] / "receipt.json", data)
    update_fsync(paths["state"])
    (paths["state"] / UPDATE_JOURNAL).unlink()
    update_fsync(paths["state"])


def update_wire(stream, **data):
    stream.write(json.dumps(data, ensure_ascii=True).encode() + b"\n"); stream.flush()


def update_worker(args, paths, data, work, plan, runtime):
    # The foreground mode is used by the CLI/bootstrap. The detached GTK mode
    # has a socket from the registering app and refuses to update without commit.
    if args.socket is None:
        with lock(paths["state"]) as lease:
            update_apply(paths, plan, lease)
        return
    with socket.socket(fileno=os.dup(args.socket)) as channel:
        parent, uid, _ = struct.unpack("3i", channel.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid != os.getuid() or parent <= 1:
            raise MaintenanceError("Could not verify the requesting application.")
        # A pidfd ties shutdown to the exact requesting process, not a recycled PID.
        fd = os.pidfd_open(parent)
        try:
            channel.settimeout(25)
            channel.sendall(b'{"status":"ready"}\n')
            with channel.makefile("rb") as reader:
                token = reader.readline(16)
            if token != b"commit\n":
                return
            env = {key: value for key, value in desktop_environment(paths, data).items()
                   if key in {"HOME", "PATH", "LANG", "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR"}}
            with subprocess.Popen([str(runtime / "bin/python"), "-I", "-B", str(Path(__file__).resolve()),
                                   "update-presenter"], stdin=subprocess.PIPE, env=env, cwd=work) as presenter:
                try:
                    if not select.select([fd], [], [], 15)[0]:
                        raise MaintenanceError("The original app did not close. No update was applied.")
                    with lock(paths["state"]) as lease:
                        update_apply(paths, plan, lease, presenter_pid=presenter.pid)
                    with lock(paths["state"], shared=True):
                        paths, data = update_receipt()
                        if update_owned(paths, "command") != data["files"]["command"]:
                            raise MaintenanceError("The launcher changed after the update. Verify it before opening the app.")
                        subprocess.Popen([str(paths["command"])], cwd=Path.home(),
                                         env=desktop_environment(paths, data), stdin=subprocess.DEVNULL,
                                         start_new_session=True, close_fds=True)
                except UPDATE_ERRORS as exc:
                    recovery = paths["state"] / UPDATE_JOURNAL
                    message = str(exc) if isinstance(exc, MaintenanceError) else "Could not complete the update."
                    if recovery.exists():
                        message += "\n\nResume in a terminal:\n" + shlex.join(
                            ["/usr/bin/python3", "-I", str(paths["maintenance"] / UPDATE_ENGINE), "resume-update"])
                    else:
                        try:
                            with lock(paths["state"], shared=True):
                                pending_update(paths["state"])
                                owned_paths, receipt = update_receipt()
                                launchable = update_owned(owned_paths, "command") == receipt["files"]["command"]
                        except UPDATE_ERRORS:
                            launchable = False
                        if launchable:
                            message += "\n\nReopen the app from your applications menu to try again."
                    update_wire(presenter.stdin, message=message, success=False)
                else:
                    update_wire(presenter.stdin, message="Update complete. Reopening…", success=True)
                finally:
                    presenter.stdin.close()
        finally:
            os.close(fd)


def update_presenter():
    # Uses the prepared environment when the live environment will be resynced.
    import threading
    import gi
    gi.require_version("Gtk", "4.0")
    from gi.repository import Gio, GLib, Gtk

    app = Gtk.Application(flags=Gio.ApplicationFlags.NON_UNIQUE)

    def activate(_):
        window = Gtk.ApplicationWindow(application=app, title="Focus Update", default_width=460)
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        for side in ("top", "bottom", "start", "end"):
            body.set_property("margin-" + side, 20)
        label = Gtk.Label(label="Installing the prepared update…", wrap=True, selectable=True)
        close = Gtk.Button(label="Close", visible=False)
        close.connect("clicked", lambda *_: app.quit())
        body.append(label); body.append(close); window.set_child(body)
        window.connect("close-request", lambda *_: not close.get_visible())

        def done(result):
            label.set_label(result["message"])
            close.set_visible(True)
            if result.get("success"):
                GLib.timeout_add(1500, lambda: (app.quit(), False)[1])
            return False

        def read_result():
            try:
                result = json.loads(sys.stdin.buffer.readline(16384))
            except (OSError, ValueError):
                result = {"message": "Update interrupted. If the app won’t open, run the installer with --resume-update."}
            GLib.idle_add(done, result)

        window.present()
        threading.Thread(target=read_result, daemon=True).start()

    app.connect("activate", activate)
    return app.run([])


def source_update(args):
    if args.action == "update-presenter":
        return update_presenter()
    state = update_state()
    work = None
    try:
        if args.action == "resume-update":
            if not os.path.lexists(state / UPDATE_JOURNAL):
                raise MaintenanceError("There is no interrupted update to resume.")
            with lock(state) as lease:
                paths, data = update_receipt()
                plan = private_json(state / UPDATE_JOURNAL)
                update_continue(paths, data, plan, lease)
                work = state / plan["work"]
            print(json.dumps({"status": "updated", "message": "Update complete. Reopen the app normally."}))
            return 0
        pending_update(state)
        paths, data = update_receipt()
        update_binding(paths, args)
        base = data["source_revision"]
        if args.action in {"check", "bootstrap-update"}:
            with lock(state, shared=True), tempfile.TemporaryDirectory(prefix="check-", dir=state) as neutral:
                pending_update(state)
                paths, data = update_receipt()
                update_old(paths, data)
                base = data["source_revision"]
                target = update_tip(Path(neutral))
                if target == base:
                    print(json.dumps({"status": "current", "message": "You’re up to date."}))
                    return 0
                if args.action == "check":
                    candidate = update_candidate(Path(neutral), paths, base, target)
                    update_payload(paths, data, candidate)
                    if fingerprint(candidate) != data["dependency_fingerprint"]:
                        update_uv(paths)
                    print(json.dumps({"status": "available", "base": base, "target": target}))
                    return 0
        else:
            base, target = args.base, args.target
        work = Path(tempfile.mkdtemp(prefix="update-", dir=state))
        with lock(state, shared=True):
            pending_update(state)
            paths, data = update_receipt()
            update_binding(paths, args)
            if args.action == "bootstrap-update" and active_processes(paths):
                raise MaintenanceError("Close the app and its child processes before running --update.")
            runtime, plan = update_prepare(paths, data, work, base, target)
        update_worker(args, paths, data, work, plan, runtime)
        if args.socket is None:
            print(json.dumps({"status": "updated", "message": "Update complete. Reopen the app normally."}))
        return 0
    except UPDATE_ERRORS as exc:
        message = str(exc) if isinstance(exc, MaintenanceError) else "Could not verify or prepare the update. No settings were changed."
        if (state / UPDATE_JOURNAL).exists():
            message += " Use --resume-update to continue the interrupted update."
        result = {"status": "error", "message": message}
        if getattr(args, "socket", None) is not None:
            try:
                os.write(args.socket, json.dumps(result).encode() + b"\n")
            except OSError:
                pass
        else:
            print(json.dumps(result))
        return 1
    finally:
        if work and not (state / UPDATE_JOURNAL).exists():
            shutil.rmtree(work, ignore_errors=True)


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__)
    sub = result.add_subparsers(dest="action", required=True)
    install_parser = sub.add_parser("install", allow_abbrev=False)
    for name in ("source-dir", "payload-root", "provider", "model", "thinking"):
        install_parser.add_argument("--" + name)
    for name in ("dry-run", "repair", "login", "approve-verification"):
        install_parser.add_argument("--" + name, action="store_true")
    route = install_parser.add_mutually_exclusive_group()
    route.add_argument("--update", action="store_true")
    route.add_argument("--resume-update", action="store_true")
    removal = sub.add_parser("uninstall")
    for name in ("dry-run", "purge", "cleanup-packages", "cleanup-pi"):
        removal.add_argument("--" + name, action="store_true")
    helper = sub.add_parser("env")
    helper.add_argument("--project")
    helper.add_argument("operation", choices=("check", "sync", "run"))
    helper.add_argument("--dev", action="store_true")
    helper.add_argument("arguments", nargs=argparse.REMAINDER)
    for action in ("check", "apply", "resume-update", "update-presenter"):
        update = sub.add_parser(action)
        if action in {"check", "apply"}:
            update.add_argument("--project")
            update.add_argument("--prefix")
        if action == "apply":
            update.add_argument("base")
            update.add_argument("target")
            update.add_argument("--socket", type=int)
    return result


def main(argv=None) -> int:
    os.umask(0o077)
    args = parser().parse_args(argv)
    try:
        if args.action == "install":
            if args.update or args.resume_update:
                if os.getuid() == 0 or args.repair or args.dry_run:
                    raise MaintenanceError("Update requires the desktop user and cannot be combined with repair or dry-run options.")
                if args.source_dir and safe_path(Path(args.source_dir)) != update_receipt()[0]["source"]:
                    raise MaintenanceError("Source directory differs from the recorded public installation.")
                return source_update(argparse.Namespace(action="resume-update" if args.resume_update else "bootstrap-update",
                                                       project=None, prefix=None, socket=None))
            return install(args)
        if args.action in {"check", "apply", "resume-update", "update-presenter"}:
            if os.getuid() == 0:
                raise MaintenanceError("Run update maintenance as the desktop user, not root.")
            return source_update(args)
        if args.action == "uninstall":
            if (args.cleanup_packages or args.cleanup_pi) and not args.purge:
                raise MaintenanceError("Shared dependency cleanup requires --purge and its separate confirmations")
            if os.getuid() == 0:
                raise MaintenanceError("Run uninstall as the desktop user")
            return uninstall(args)
        return run_environment(args)
    except (MaintenanceError, OSError, ValueError, subprocess.SubprocessError, KeyboardInterrupt) as exc:
        say("FAIL", str(exc)); return 1


if __name__ == "__main__":
    raise SystemExit(main())
