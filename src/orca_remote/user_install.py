"""Transactional, user-only installation of the generated Orca distribution.

This module never installs OS dependencies or changes another user's session.
Orca approval goes through its CLI; Speech Dispatcher keeps its local modules.
"""

from __future__ import annotations

import argparse
import base64
import fcntl
import functools
import glob
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from . import __version__
from .profile_restore import DEFAULT_APPLICATION_ID
from .transport import xrdp_library_path

PACKAGE = "orca_remote_control"
SESSION_PACKAGE = "orca_remote_session"
PACKAGES = (PACKAGE, SESSION_PACKAGE)
DEFAULT_PROGRAM = "orca"
MAX_PROGRAMS = 8
BEGIN = "# BEGIN orca-remote (managed)\n"
END = "# END orca-remote (managed)\n"
MAX_FILE = 4 * 1024 * 1024
MAX_TOTAL = 32 * 1024 * 1024


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_file(path: Path) -> bytes | None:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE:
            raise ValueError(f"Unsichere oder zu große Datei: {path}")
        data = stream.read(MAX_FILE + 1)
        if len(data) > MAX_FILE:
            raise ValueError(f"Zu große Datei: {path}")
        return data


def check_parents(path: Path) -> None:
    """Reject writable or redirected ancestors below the user's home."""
    home = Path.home().resolve()
    if not path.is_absolute() or ".." in path.parts or not path.is_relative_to(home):
        raise ValueError("Installationspfade müssen im eigenen Home-Verzeichnis liegen")
    for parent in reversed(path.parents):
        if (parent == home or parent.is_relative_to(home)) and (
            parent.exists() or parent.is_symlink()
        ):
            info = parent.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise ValueError(f"Unsicheres Installationsverzeichnis: {parent}")


def atomic_write(path: Path, data: bytes | None, mode: int = 0o600) -> None:
    check_parents(path)
    if path.is_symlink():
        raise ValueError(f"Symbolischer Link wird nicht überschrieben: {path}")
    if path.exists() and path.stat().st_uid != os.getuid():
        raise ValueError(f"Fremde Datei wird nicht überschrieben: {path}")
    if data is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix=".orca-remote-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def without_block(text: str) -> str:
    if BEGIN not in text and END not in text:
        return text
    if text.count(BEGIN) != 1 or text.count(END) != 1:
        raise ValueError("Beschädigter orca-remote-Konfigurationsabschnitt")
    start, rest = text.split(BEGIN)
    _, tail = rest.split(END)
    return start + tail


def config_lines(text: str) -> list[list[str]]:
    return [words for line in text.splitlines() if (words := shlex.split(line, comments=True))]


def has_explicit_modules(path: Path, seen: set[Path] | None = None) -> bool:
    """Follow bounded official dotconf Includes, including standard client globbing."""
    seen = set() if seen is None else seen
    path = path.resolve()
    if path in seen:
        return False
    if len(seen) >= 128:
        raise ValueError("Zu viele Speech-Dispatcher-Includes")
    seen.add(path)
    data = read_file(path)
    if data is None:
        raise FileNotFoundError(path)
    explicit = False
    for words in config_lines(without_block(data.decode())):
        if words[0].lower() == "addmodule":
            if len(words) > 1 and words[1] == "orca-remote":
                raise ValueError("Nicht verwalteter orca-remote-Moduleintrag vorhanden")
            explicit = True
        if words[0].lower() == "include":
            if len(words) != 2:
                raise ValueError("Unbekannte Speech-Dispatcher-Include-Syntax")
            # Speech Dispatcher sets dotconf's include root to /etc/speech-dispatcher.
            include = Path(words[1])
            pattern = (
                str(include)
                if include.is_absolute()
                else str(Path("/etc/speech-dispatcher") / include)
            )
            for child in sorted(glob.glob(pattern)):
                explicit = has_explicit_modules(Path(child), seen) or explicit
    return explicit


@dataclass(frozen=True)
class Orca:
    """One Orca build: its launcher, user data directory and settings.

    A build with another program name, such as one installed next to the
    distribution's Orca, keeps its user files and settings under that name.
    """

    program: str = DEFAULT_PROGRAM
    directory: str = "orca"
    application_id: str = DEFAULT_APPLICATION_ID
    # Compiled GSettings schemas of a build that keeps them out of the system directory.
    schema_directory: str | None = None


@dataclass(frozen=True)
class Layout:
    data: Path
    config: Path
    state: Path
    global_config: Path = Path("/etc/speech-dispatcher/speechd.conf")
    # User data directories of the Orca builds installed for, below `data`.
    directories: tuple[str, ...] = ("orca",)

    @classmethod
    def current(cls, directories: tuple[str, ...] = ("orca",)) -> Layout:
        home = Path.home()
        data, config, state = (
            Path(os.environ.get(name, str(default))).absolute()
            for name, default in (
                ("XDG_DATA_HOME", home / ".local/share"),
                ("XDG_CONFIG_HOME", home / ".config"),
                ("XDG_STATE_HOME", home / ".local/state"),
            )
        )
        return cls(data, config, state, directories=directories)

    def extension(self, directory: str, name: str) -> Path:
        return self.data / directory / "extensions" / name

    @property
    def package(self) -> Path:
        """The control package whose backend the Speech Dispatcher wrapper starts."""
        return self.extension(self.directories[0], PACKAGE)

    @property
    def session_package(self) -> Path:
        return self.extension(self.directories[0], SESSION_PACKAGE)

    @property
    def packages(self) -> tuple[Path, ...]:
        return tuple(
            self.extension(directory, name) for directory in self.directories for name in PACKAGES
        )

    @property
    def wrapper(self) -> Path:
        # Speech Dispatcher 0.12.1 constructs user_data_dir/../libexec/... .
        return self.data.parent / "libexec/speech-dispatcher-modules/sd_orca-remote"

    @property
    def speech_config(self) -> Path:
        return self.config / "speech-dispatcher/speechd.conf"

    @property
    def receipt(self) -> Path:
        return self.state / "orca-remote/install.json"


def approve(remove: bool = False, orcas: Sequence[Orca] = (Orca(),)) -> None:
    # Orca's revoke fails for an extension that is not approved, for example
    # after the user revoked it in Orca's preferences. Removal runs while the
    # package is still present, so approving it first makes revoking idempotent.
    # Orca refuses to approve a package that is not there, such as one an
    # earlier release did not install.
    actions = ["--approve-extension", "--revoke-extension"] if remove else ["--approve-extension"]
    layout = Layout.current()
    for orca in orcas:
        for name in PACKAGES:
            if not layout.extension(orca.directory, name).is_dir():
                continue
            for action in actions:
                subprocess.run(
                    [orca.program, action, name],
                    check=True,
                    timeout=30,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )


def snapshot(path: Path) -> tuple[bytes | None, int]:
    data = read_file(path)
    return data, stat.S_IMODE(path.stat().st_mode) if data is not None else 0o600


def record(data: bytes | None, mode: int) -> dict[str, str | int | None]:
    return {"original": base64.b64encode(data).decode() if data is not None else None, "mode": mode}


class Installer:
    def __init__(self, layout: Layout, approval: Callable[[bool], None] = approve) -> None:
        self.layout = layout
        self.approval = approval
        self.profile_cleanup: Callable[[], Callable[[], None]] | None = None
        # Launcher names of the Orca builds of layout.directories, kept in the receipt.
        self.programs: tuple[str, ...] = (DEFAULT_PROGRAM,)

    def _load(self) -> dict[str, object] | None:
        check_parents(self.layout.receipt)
        data = read_file(self.layout.receipt)
        if data is None:
            return None
        info = self.layout.receipt.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Installationsbeleg ist nicht privat")
        result = json.loads(data)
        if not isinstance(result, dict) or result.get("schema") != 1:
            raise ValueError("Unbekannter Installationsbeleg")
        return result

    def recorded_programs(self) -> tuple[str, ...] | None:
        """Launcher names of the installation, None without one."""
        receipt = self._load()
        if receipt is None:
            return None
        # Receipts written before other Orca builds could be chosen name none.
        programs = receipt.get("programs", [DEFAULT_PROGRAM])
        if (
            not isinstance(programs, list)
            or not 0 < len(programs) <= MAX_PROGRAMS
            or len(set(programs)) != len(programs)
            or not all(isinstance(name, str) and valid_program(name) for name in programs)
        ):
            raise ValueError("Ungültige Orca-Programme im Installationsbeleg")
        return tuple(programs)

    def install(self, source: Path) -> None:
        layout = self.layout
        old = self._load()
        managed = self._managed(old) if old is not None else {}
        # A rolled-back first installation can leave empty directory scaffolding.
        # Preserve the refusal of unowned files and links, including directory links.
        # This also holds for the directory of an Orca build added to an installation.
        if any(
            package.exists()
            and not any(Path(name).is_relative_to(package) for name in managed)
            and any(path.is_symlink() or not path.is_dir() for path in package.rglob("*"))
            for package in layout.packages
        ):
            raise ValueError(
                "Unverwaltetes Orca-Paket vorhanden; zuerst außerhalb extensions sichern"
            )
        pending: dict[Path, tuple[bytes | None, int]] = {}
        # The client-role package sits next to the control package in the payload.
        sources = [
            (package_source, layout.extension(directory, name))
            for directory in layout.directories
            for name, package_source in (
                (PACKAGE, source),
                (SESSION_PACKAGE, source.parent / SESSION_PACKAGE),
            )
        ]
        for package_source, target in sources:
            if not (package_source / "__init__.py").is_file():
                raise ValueError("Unvollständiges oder zu großes Orca-Paket")
            for path in sorted(package_source.rglob("*")):
                if path.is_symlink():
                    raise ValueError("Symbolischer Link im Installationspaket")
                if (
                    "__pycache__" in path.relative_to(package_source).parts
                    or path.suffix == ".pyc"
                ):
                    continue
                if path.is_file():
                    data = read_file(path)
                    assert data is not None
                    pending[target / path.relative_to(package_source)] = (data, 0o600)
        if len(pending) > 1024:
            raise ValueError("Unvollständiges oder zu großes Orca-Paket")
        backend = layout.package / "_backend"
        wrapper = (
            "#!/usr/bin/python3\nimport sys\n"
            f"sys.path.insert(0, {str(backend)!r})\n"
            "from orca_remote.module import main\nmain()\n"
        ).encode()
        pending[layout.wrapper] = wrapper, 0o700
        originals: dict[str, dict[str, str | int | None]] = {}
        retired: set[Path] = set()
        if old is not None:
            originals = managed
            for name, entry in originals.items():
                path = Path(name)
                if digest(read_file(path) or b"") != entry["installed"]:
                    raise ValueError(f"Geänderte Add-on-Datei bleibt erhalten: {path}")
                if path not in pending:
                    original = entry["original"]
                    mode = entry["mode"]
                    assert isinstance(original, str) or original is None
                    assert isinstance(mode, int)
                    pending[path] = (
                        base64.b64decode(original, validate=True) if original is not None else None,
                        mode,
                    )
                    retired.add(path)
        for path in pending:
            check_parents(path)
            if str(path) not in originals:
                originals[str(path)] = record(*snapshot(path))
        config_before, config_mode = snapshot(layout.speech_config)
        effective = layout.speech_config if config_before is not None else layout.global_config
        explicit = has_explicit_modules(effective)
        config_base = config_before if config_before is not None else read_file(effective)
        assert config_base is not None
        clean = without_block(config_base.decode())
        if explicit:
            if clean and not clean.endswith("\n"):
                clean += "\n"
            # JSON string quoting is the dotconf quoted-string grammar, not a shell command.
            addition = (
                f'AddModule "orca-remote" {json.dumps(str(layout.wrapper), ensure_ascii=False)}\n'
            )
            pending[layout.speech_config] = (clean + BEGIN + addition + END).encode(), config_mode
        elif config_before is not None and BEGIN in config_before.decode():
            pending[layout.speech_config] = clean.encode(), config_mode
        config_origin = (
            old.get("config_origin") if old is not None else record(config_before, config_mode)
        )
        config_seed = old.get("config_seed") if old is not None else digest(clean.encode())
        entries: dict[str, dict[str, str | int | None]] = {}
        for name, entry in originals.items():
            data = pending[Path(name)][0]
            if data is not None and Path(name) not in retired:
                entries[name] = {**entry, "installed": digest(data)}
        receipt = {
            "schema": 1,
            "version": __version__,
            "programs": list(self.programs),
            "files": entries,
            "config_origin": config_origin,
            "config_seed": config_seed,
        }
        encoded_receipt = json.dumps(receipt, sort_keys=True, indent=2).encode()
        if len(encoded_receipt) > MAX_FILE:
            raise ValueError("Installationsbeleg einschließlich Sicherungen zu groß")
        pending[layout.receipt] = encoded_receipt, 0o600
        self._transaction(pending, remove=False, was_installed=old is not None)

    def _managed(self, receipt: Mapping[str, object]) -> dict[str, dict[str, str | int | None]]:
        files = receipt.get("files")
        if not isinstance(files, dict) or len(files) > 1025:
            raise ValueError("Ungültiger Installationsbeleg")
        result: dict[str, dict[str, str | int | None]] = {}
        for name, entry in files.items():
            path = Path(name)
            if (
                not any(path.is_relative_to(package) for package in self.layout.packages)
                and path != self.layout.wrapper
                or not isinstance(entry, dict)
                or not isinstance(entry.get("mode"), int)
                or not isinstance(entry.get("installed"), str)
                or entry.get("original") is not None
                and not isinstance(entry["original"], str)
            ):
                raise ValueError("Ungültiger Installationspfad im Beleg")
            # Older bootstraps accidentally included their import caches. These
            # are interpreter state, not managed payload. Only migrate caches of
            # a recorded source module, with no pre-installation user original.
            if (
                path.parent.name == "__pycache__"
                and path.suffix == ".pyc"
                and entry.get("original") is None
                and str(path.parent.parent / (path.name.split(".")[0] + ".py")) in files
            ):
                continue
            result[name] = entry
        return result

    def uninstall(self) -> None:
        receipt = self._load()
        if receipt is None:
            print("Orca Remote ist nicht durch diesen Installer installiert.")
            return
        pending: dict[Path, tuple[bytes | None, int]] = {}
        for name, entry in self._managed(receipt).items():
            path = Path(name)
            data = read_file(path)
            if data is not None and digest(data) != entry["installed"]:
                raise ValueError(f"Geänderte Add-on-Datei bleibt erhalten: {path}")
            original = entry["original"]
            mode = entry["mode"]
            assert isinstance(mode, int)
            assert isinstance(original, str) or original is None
            pending[path] = (
                base64.b64decode(original, validate=True) if original is not None else None,
                mode,
            )
        config, mode = snapshot(self.layout.speech_config)
        if config is not None and BEGIN in config.decode():
            clean = without_block(config.decode()).encode()
            origin = receipt.get("config_origin")
            if not isinstance(origin, dict):
                raise ValueError("Ungültiger Konfigurationsbeleg")
            if digest(clean) == receipt.get("config_seed"):
                original = origin.get("original")
                if not isinstance(original, str) and original is not None:
                    raise ValueError("Ungültige gesicherte Konfiguration")
                pending[self.layout.speech_config] = (
                    base64.b64decode(original, validate=True) if original is not None else None,
                    mode,
                )
            else:
                pending[self.layout.speech_config] = clean, mode
        pending[self.layout.receipt] = None, 0o600
        self._transaction(pending, remove=True, was_installed=True)
        # Remove only interpreter caches for our own installed modules. User-created
        # files remain untouched; remote synthesizer profiles were restored above.
        for name in self._managed(receipt):
            source = Path(name)
            if source.suffix == ".py" and any(
                source.is_relative_to(package) for package in self.layout.packages
            ):
                caches = source.parent / "__pycache__"
                # Interpreters create this directory with their own umask; Speech
                # Dispatcher starts our module with umask 007. Its private parent
                # directories are checked, the directory itself only for ownership.
                check_parents(caches)
                try:
                    info = caches.lstat()
                except FileNotFoundError:
                    continue
                if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
                    continue
                for cache in caches.glob(source.stem + ".*.pyc"):
                    info = cache.lstat()
                    if stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid():
                        cache.unlink()
        for package in self.layout.packages:
            if package.is_dir():
                for path in sorted(package.rglob("*"), reverse=True):
                    if path.is_dir() and not path.is_symlink():
                        try:
                            path.rmdir()
                        except OSError:
                            pass
                try:
                    package.rmdir()
                except OSError:
                    pass

    def _transaction(
        self, pending: Mapping[Path, tuple[bytes | None, int]], *, remove: bool, was_installed: bool
    ) -> None:
        before = {path: snapshot(path) for path in pending}
        written: list[Path] = []
        undo_profiles: Callable[[], None] | None = None
        try:
            if sum(len(value[0] or b"") for value in pending.values()) > MAX_TOTAL:
                raise ValueError("Installationsdaten zu groß")
            if remove:
                self.approval(True)
                if self.profile_cleanup is not None:
                    undo_profiles = self.profile_cleanup()
            for path, (data, mode) in pending.items():
                atomic_write(path, data, mode)
                written.append(path)
            if not remove:
                self.approval(False)
        except BaseException:
            for path in reversed(written):
                atomic_write(path, *before[path])
            if undo_profiles is not None:
                undo_profiles()
            if was_installed:
                self.approval(False)
            raise


def orca_version(output: str) -> str | None:
    """Return the version from `orca --version`, e.g. "51.2" or "52.alpha".

    A build with its own display name reports it between "Orca" and "version".
    """
    match = re.search(r"\bOrca(?: [^\s,:]+){0,3} version ([^\s,]+)", output)
    return match[1] if match else None


def verified_orca(version: str | None) -> bool:
    """Orca releases whose extension API this package was exercised against.

    52.alpha is the GNOME Orca main development state; a later 52 pre-release
    or release needs its own verification before it is accepted here.
    """
    return version is not None and re.fullmatch(r"51\.\d+(\.\d+)?|52\.alpha", version) is not None


CLIENT_ROLE_PROBE = (
    "import inspect, sys; sys.path.insert(1, sys.argv[1]) if sys.argv[1] else None; "
    "from orca.command import KeyboardCommand; "
    "sys.exit(0 if 'available_in_sleep_mode' in inspect.signature(KeyboardCommand).parameters "
    "else 3)"
)
UNSUPPORTED_CLIENT_ROLE = (
    "Hinweis: Dieses Orca kann keine Remotesitzungen öffnen; ihm fehlen die Erweiterungen "
    "der Erweiterungsschnittstelle aus der Installationsanleitung. Verbindungen von "
    "anderen Computern zu diesem Computer funktionieren trotzdem."
)


def orca_launcher(text: str) -> tuple[str, str] | None:
    """Interpreter and module directory from the `orca` launcher script."""
    shebang = re.match(r"#!(/\S+)", text)
    path = re.search(r'^sys\.path\.insert\(1, "([^"\n]+)"\)$', text, re.MULTILINE)
    if shebang is None:
        return None
    return shebang[1], path[1] if path else ""


def valid_program(name: str) -> bool:
    return re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}", name) is not None


def launcher_parts(program: str) -> tuple[str, str] | None:
    """Interpreter and module directory of an Orca launcher on PATH."""
    launcher = shutil.which(program)
    if launcher is None:
        return None
    try:
        with open(launcher, encoding="utf-8") as file:
            return orca_launcher(file.read(65536))
    except (OSError, UnicodeDecodeError):
        return None


PLATFORM_PROBE = (
    "import json, sys; sys.path.insert(1, sys.argv[1]) if sys.argv[1] else None; "
    "from orca import orca_platform as p; "
    "print(json.dumps({'package': getattr(p, 'package', 'orca'), "
    f"'application_id': getattr(p, 'application_id', {DEFAULT_APPLICATION_ID!r}), "
    "'datadir': getattr(p, 'datadir', '')}))"
)


def identify(program: str) -> Orca:
    """Ask the Orca build behind a launcher where it keeps user files and settings."""
    if not valid_program(program):
        raise ValueError(f"Ungültiger Name eines Orca-Programms: {program}")
    values: object = None
    parts = launcher_parts(program)
    if parts is not None:
        try:
            result = subprocess.run(
                [parts[0], "-I", "-c", PLATFORM_PROBE, parts[1]],
                check=True,
                timeout=15,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
            )
            values = json.loads(result.stdout)
        except (OSError, ValueError, subprocess.SubprocessError):
            values = None
    if not isinstance(values, dict):
        if program == DEFAULT_PROGRAM:
            # A launcher of another shape is still the distribution's Orca.
            return Orca()
        raise RuntimeError(f"Orca-Programm nicht gefunden oder nicht erkannt: {program}")
    directory, application_id, datadir = (
        values.get(key) for key in ("package", "application_id", "datadir")
    )
    if (
        not isinstance(directory, str)
        or not valid_program(directory)
        or not isinstance(application_id, str)
        or re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*(\.[A-Za-z0-9_-]+){1,8}", application_id) is None
        or not isinstance(datadir, str)
    ):
        raise RuntimeError(f"Unerwartete Angaben des Orca-Programms: {program}")
    schemas = None
    if application_id != DEFAULT_APPLICATION_ID:
        if not Path(datadir).is_absolute():
            raise RuntimeError(f"Unerwartete Angaben des Orca-Programms: {program}")
        schemas = str(Path(datadir) / "glib-2.0/schemas")
    return Orca(program, directory, application_id, schemas)


def selected_programs(
    requested: Sequence[str] | None, recorded: tuple[str, ...] | None
) -> tuple[str, ...]:
    """Programs of this run: those of the installation first, then added ones."""
    if not requested:
        return recorded or (DEFAULT_PROGRAM,)
    for name in requested:
        if not valid_program(name):
            raise ValueError(f"Ungültiger Name eines Orca-Programms: {name}")
    missing = [name for name in recorded or () if name not in requested]
    if missing:
        raise ValueError(
            f"Orca Remote ist auch für {', '.join(missing)} installiert; "
            "zum Entfernen zuerst --uninstall ausführen"
        )
    programs = tuple(dict.fromkeys((*(recorded or ()), *requested)))
    if len(programs) > MAX_PROGRAMS:
        raise ValueError("Zu viele Orca-Programme")
    return programs


def identify_all(programs: Sequence[str]) -> tuple[Orca, ...]:
    orcas = tuple(identify(program) for program in programs)
    if len({orca.directory for orca in orcas}) != len(orcas):
        raise ValueError("Mehrere Orca-Programme verwenden dasselbe Benutzerverzeichnis")
    return orcas


def restore_orca_profiles(orcas: Sequence[Orca]) -> Callable[[], None]:
    """Restore the profiles of every build; undo all of them if one fails."""
    from .profile_restore import restore_user_profiles

    undo: list[Callable[[], None]] = []

    def rollback() -> None:
        for step in reversed(undo):
            step()

    try:
        for orca in orcas:
            undo.append(restore_user_profiles(orca.application_id, orca.schema_directory))
    except BaseException:
        rollback()
        raise
    return rollback


def client_role_supported(program: str = DEFAULT_PROGRAM) -> bool | None:
    """Whether an Orca on PATH can run sessions (None: could not be determined)."""
    parts = launcher_parts(program)
    if parts is None:
        return None
    try:
        result = subprocess.run(
            [parts[0], "-I", "-c", CLIENT_ROLE_PROBE, parts[1]],
            check=False,
            timeout=15,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return {0: True, 3: False}.get(result.returncode)


def report_client_role(orcas: Sequence[Orca] = (Orca(),)) -> None:
    for orca in orcas:
        supported = client_role_supported(orca.program)
        # With one distribution Orca the texts name no program.
        prefix = "Hinweis" if orcas == (Orca(),) else f"Hinweis zu {orca.program}"
        if supported is False:
            print(UNSUPPORTED_CLIENT_ROLE.replace("Hinweis", prefix, 1))
        elif supported is None:
            print(f"{prefix}: Ob dieses Orca Remotesitzungen öffnen kann, ließ sich nicht prüfen.")


def prerequisites(orcas: Sequence[Orca] = (Orca(),)) -> None:
    if sys.version_info < (3, 11) or platform.machine() != "x86_64":
        raise RuntimeError("Dieses Paket benötigt Python ≥ 3.11 und Linux x86_64")
    for orca in orcas:
        result = subprocess.run(
            [orca.program, "--version"], check=True, capture_output=True, text=True, timeout=15
        )
        version = orca_version(result.stdout + result.stderr)
        if not verified_orca(version):
            raise RuntimeError(
                f"Nicht geprüfte Systemversion: {orca.program} {version or 'unbekannt'} "
                "(geprüft: 51.x, 52.alpha)"
            )
    for command, expected in (
        (["speech-dispatcher", "--version"], "0.12."),
        (["brltty", "--version"], "6.9.1"),
    ):
        result = subprocess.run(command, check=True, capture_output=True, text=True, timeout=15)
        output = result.stdout + result.stderr
        if expected not in output:
            raise RuntimeError(f"Nicht geprüfte Systemversion: {command[0]} (benötigt {expected})")
    if not Path("/usr/lib64/brltty/libbrlttyxa2.so").is_file():
        raise RuntimeError("Systempaket brltty-driver-at-spi2 fehlt")
    if not xrdp_library_path().is_file():
        raise RuntimeError("XRDP-Bibliothek libxrdpapi fehlt")
    subprocess.run(
        ["/usr/bin/python3", "-c", "import brlapi"],
        check=True,
        timeout=15,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def main(source: Path) -> int:
    parser = argparse.ArgumentParser(
        description="Orca Remote: Installation nur für diesen Benutzer"
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--check", action="store_true", help="Systemvoraussetzungen prüfen")
    action.add_argument("--uninstall", action="store_true", help="Eigene Installation zurücknehmen")
    parser.add_argument(
        "--orca",
        action="append",
        metavar="PROGRAMM",
        help="Orca-Programm, für das installiert wird, etwa ein neben Orca installierter "
        "Build mit eigenem Namen; mehrfach angeben, um für mehrere zu installieren "
        "(Vorgabe: die Programme der vorhandenen Installation, sonst orca)",
    )
    parser.add_argument("--version", action="version", version=__version__)
    args = parser.parse_args()
    if args.uninstall and args.orca:
        parser.error("--uninstall nimmt die Installation für alle Orca-Programme zurück")
    try:
        if os.geteuid() == 0:
            raise PermissionError("Bitte als Desktop-Benutzer ausführen, ohne sudo/root")
        if args.check:
            orcas = identify_all(
                selected_programs(args.orca, Installer(Layout.current()).recorded_programs())
            )
            prerequisites(orcas)
            report_client_role(orcas)
            print(
                "Installationsvoraussetzungen erfüllt. Die vollständige Funktion von "
                "Sprache, Braille und Wiederverbindung ist damit noch nicht geprüft."
            )
            print(
                "Unverändertes Orca 51.1 hat bekannte Kurzschrift-Auswahlfehler; "
                "XRDP 0.10.6.1 kann nach vielen Wiederverbindungen Kanalplätze erschöpfen. "
                "Dieser Installer liefert die Systemkorrekturen nicht mit und prüft "
                "deren Patchstand nicht."
            )
            return 0
        lock = Layout.current().receipt.with_suffix(".lock")
        check_parents(lock)
        lock.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        descriptor = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "rb") as lock_file:
            info = os.fstat(lock_file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                raise ValueError("Unsichere Installationssperre")
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            recorded = Installer(Layout.current()).recorded_programs()
            programs = (
                recorded or (DEFAULT_PROGRAM,)
                if args.uninstall
                else selected_programs(args.orca, recorded)
            )
            orcas = identify_all(programs)
            installer = Installer(
                Layout.current(tuple(orca.directory for orca in orcas)),
                functools.partial(approve, orcas=orcas),
            )
            installer.programs = programs
            installer.profile_cleanup = functools.partial(restore_orca_profiles, orcas)
            return run_action(installer, source, args.uninstall, orcas)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"Installation nicht abgeschlossen: {error}", file=sys.stderr)
        return 1


def run_action(
    installer: Installer, source: Path, uninstall: bool, orcas: Sequence[Orca] = (Orca(),)
) -> int:
    if uninstall:
        installer.uninstall()
    else:
        prerequisites(orcas)
        installer.install(source)
        report_client_role(orcas)
        print("Installiert für: " + ", ".join(orca.program for orca in orcas))
    print(
        "Fertig. Orca und den eigenen Speech Dispatcher vor der Nutzung neu starten "
        "(am einfachsten ab- und wieder anmelden)."
    )
    return 0
