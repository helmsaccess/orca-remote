#!/usr/bin/env python3
"""Speech of a session from end to end on one computer, without RDP and without sound.

SSIP program -> Speech Dispatcher -> output module -> client role -> second
Speech Dispatcher -> synthesizer.  Both Speech Dispatchers, the runtime
directory and all files are private to this run.  The synthesizer is a
stand-in that writes down what it is told; ``--espeak`` uses espeak-ng with
ALSA's null device and shows what the client role reports.

A second connection plays a host that sends several languages in one text,
which Orca never does.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orca_remote.runtime import GlobalValues, GlobalVoiceFile
from orca_remote.speech_settings import SpeechSettings, VoiceSet, write_settings
from orca_remote.wire import encode

VOICES = (("Anna", "de-DE"), ("Markus", "de-DE"), ("Samantha", "en-US"), ("Tom", "en-US"))
NEW_VOICE = ("Audrey", "fr-FR")
STAND_IN = "stand-in"
WORD_SECONDS = 0.05


def wait_for(description: str, condition: Callable[[], object], seconds: float = 10) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out: {description}")
        time.sleep(0.02)


class StandIn:
    """An output module that speaks one word in WORD_SECONDS and logs each message."""

    def __init__(self, log: Path) -> None:
        self.log = log
        self.settings: dict[str, str] = {}
        self.output = threading.Lock()
        self.interrupted = threading.Event()
        self.speaking: threading.Thread | None = None
        self.answer = ""
        # Another voice is installed while the program runs; it needs a new start.
        added = log.with_name(NEW_VOICE[0]).exists()
        self.voices = (*VOICES, NEW_VOICE) if added else VOICES

    def say(self, text: str) -> None:
        with self.output:
            sys.stdout.write(text + "\n")
            sys.stdout.flush()

    def voice(self) -> str:
        named = self.settings.get("synthesis_voice")
        if named in dict(VOICES):
            return str(named)
        language = self.settings.get("language", "").partition("-")[0]
        return next((name for name, code in VOICES if code.startswith(language)), "Anna")

    def speak(self, command: str, text: str) -> None:
        def value(name: str) -> int:
            return (int(self.settings.get(name, "0")) + 100) // 2

        entry = {
            "command": command,
            "voice": self.voice(),
            "rate": value("rate"),
            "pitch": value("pitch"),
            "range": value("pitch_range"),
            "volume": value("volume"),
            "punctuation": self.settings.get("punctuation_mode"),
            "text": re.sub(r"<[^>]*>", "", text),
        }
        with self.log.open("a") as stream:
            stream.write(json.dumps(entry, ensure_ascii=False) + "\n")
        self.say("701 BEGIN")
        for piece in re.split(r'(<mark name="[^"]*"/>)', text):
            if mark := re.fullmatch(r'<mark name="([^"]*)"/>', piece):
                self.say(f"700-{mark[1]}\n700 INDEX MARK")
                continue
            for _word in re.sub(r"<[^>]*>", "", piece).split():
                if self.interrupted.wait(WORD_SECONDS):
                    self.say(self.answer)
                    return
        self.say("702 END")

    def run(self) -> None:
        def block() -> str:
            return "\n".join(iter(lambda: sys.stdin.readline().rstrip("\n"), "."))

        for line in sys.stdin:
            command = line.strip()
            if command == "INIT":
                self.say("299-STAND-IN\n299 OK LOADED SUCCESSFULLY")
            elif command in ("SET", "LOGLEVEL", "AUDIO"):
                self.say(("207" if command == "AUDIO" else "203") + " OK RECEIVING SETTINGS")
                text = block()
                if command == "AUDIO" and "audio_output_method=server" in text:
                    self.say("300 SERVER AUDIO NOT SUPPORTED")
                    continue
                if command == "SET":
                    self.settings.update(row.split("=", 1) for row in text.splitlines())
                self.say("203 OK SETTINGS RECEIVED")
            elif command.startswith("LIST VOICES"):
                self.say("\n".join(f"200-{name}\t{code}\tnone" for name, code in self.voices))
                self.say("200 OK VOICE LIST SENT")
            elif command in ("SPEAK", "CHAR", "KEY"):
                self.say("202 OK RECEIVING MESSAGE")
                text = block()
                if self.speaking is not None:
                    self.speaking.join()
                self.interrupted.clear()
                self.say("200 OK SPEAKING")
                self.speaking = threading.Thread(target=self.speak, args=(command, text))
                self.speaking.start()
            elif command in ("STOP", "PAUSE"):
                self.answer = "703 STOP" if command == "STOP" else "704 PAUSE"
                self.interrupted.set()
            elif command == "QUIT":
                self.say("210 OK QUIT")
                return
            else:
                self.say("300 UNKNOWN COMMAND")


def run_module(path: str) -> None:
    """The output module as installed, except that its channel is a Unix socket."""
    from orca_remote import module
    from orca_remote.transport import UnixTestChannel

    module.XrdpChannel = lambda: UnixTestChannel(path)
    sys.argv = [sys.argv[0]]
    module.main()


def run_client() -> None:
    """The client role as installed, except that it never starts the user's Speech Dispatcher."""
    import speechd.client

    from orca_remote import client

    speechd.client.SPD_SPAWN_CMD = "/bin/false"
    sys.argv = [sys.argv[0], "--no-braille"]
    client.main()


def hang_up(*ends: socket.socket) -> None:
    """Unlike close(), this also reaches the other side while a thread still reads."""
    for end in ends:
        with contextlib.suppress(OSError):
            end.shutdown(socket.SHUT_RDWR)


class Bridge:
    """Between output module and client role, in place of XRDP and FreeRDP; logs the lines."""

    def __init__(self, path: Path, client: Path) -> None:
        self.client = client
        self.messages: list[tuple[str, dict[str, object]]] = []
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(str(path))
        self.server.listen(1)
        self.sockets: list[socket.socket] = []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                host, _ = self.server.accept()
            except OSError:
                return
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.connect(str(self.client))
            host.sendall(b"\x11")  # XON, as the FreeRDP add-in reports the local client.
            self.sockets = [host, client]
            for side, source, target in (("host", host, client), ("client", client, host)):
                threading.Thread(
                    target=self._copy, args=(side, source, target), daemon=True
                ).start()

    def _copy(self, side: str, source: socket.socket, target: socket.socket) -> None:
        rest = b""
        try:
            while data := source.recv(65536):
                *lines, rest = (rest + data).split(b"\n")
                self.messages += [(side, json.loads(line)) for line in lines]
                target.sendall(data)
        except OSError:
            pass
        hang_up(source, target)

    def of(self, side: str, kind: str) -> list[dict[str, object]]:
        return [fields for origin, fields in self.messages if (origin, fields["type"]) == (side, kind)]

    def close(self) -> None:
        hang_up(self.server, *self.sockets)


class SpeechPath:
    """The whole path; ``environment`` is what an SSIP program or Orca on the host needs."""

    def __init__(self, work: Path, settings: SpeechSettings, espeak: bool = False) -> None:
        self.work = work
        self.espeak = espeak
        self.processes: list[subprocess.Popen[bytes]] = []
        self.spoken_log = work / "spoken.jsonl"
        self.spoken_log.touch()
        self.runtime = work / "runtime"
        self.runtime.mkdir(mode=0o700, exist_ok=True)
        self.environment = {
            **os.environ,
            "XDG_RUNTIME_DIR": str(self.runtime),
            "XDG_STATE_HOME": str(work / "state"),
            "LC_ALL": "de_DE.UTF-8",
            "PYTHONPATH": str(ROOT / "src"),
        }
        self.environment.setdefault("DISPLAY", ":0")  # Names the files; nothing opens it.
        own = [sys.executable, str(Path(__file__).resolve())]
        if espeak:
            local = self._dispatcher("local", "espeak-ng", None)
        else:
            local = self._dispatcher(
                "local", STAND_IN, [*own, "--stand-in", str(self.spoken_log)]
            )
        self.local = local
        self.directory = self.runtime / "orca-remote"
        self.directory.mkdir(mode=0o700, exist_ok=True)
        self.local_settings(settings)
        self.client_errors = work / "client.err"
        self.client_socket = self.directory / "client-speech.sock"
        self.processes.append(
            self._start(
                [*own, "--client"],
                {"SPEECHD_ADDRESS": local, "ORCA_REMOTE_SPEECH_LOG": "1"},
                self.client_errors,
            )
        )
        wait_for("client role", self.client_socket.exists)
        self.bridge = Bridge(work / "peer", self.client_socket)
        self.environment["SPEECHD_ADDRESS"] = self._dispatcher(
            "host", "orca-remote", [*own, "--module", str(work / "peer")]
        )
        wait_for("negotiation", lambda: self.bridge.of("client", "output"))

    def _start(self, command: list[str], extra: dict[str, str], errors: Path) -> subprocess.Popen[bytes]:
        with errors.open("wb") as stream:
            return subprocess.Popen(
                command,
                env={**self.environment, **extra},
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=stream,
            )

    def restart_local(self) -> None:
        """Ends Speech Dispatcher like a crash and starts it again a moment later."""
        dispatcher = self.processes[0]
        dispatcher.kill()
        dispatcher.wait(5)
        (self.work / NEW_VOICE[0]).touch()
        time.sleep(1.2)
        (self.work / "local/ssip").unlink()
        self.processes[0] = self._run_dispatcher(self.work / "local")

    def _dispatcher(self, name: str, module: str, command: Sequence[str] | None) -> str:
        directory = self.work / name
        directory.mkdir()
        if command is None:
            add = f'AddModule "{module}" "sd_{module}" "{module}.conf"'
        else:
            launcher = directory / "module"
            launcher.write_text("#!/bin/sh\nexec " + shlex.join(command) + "\n")
            launcher.chmod(0o700)
            add = f'AddModule "{module}" "{launcher}"'
        (directory / "speechd.conf").write_text(
            f'LogLevel 4\n{add}\nDefaultModule "{module}"\n'
            'AudioOutputMethod "alsa"\nAudioALSADevice "null"\n'
            "DefaultVolume 100\n"  # As in the configuration that Speech Dispatcher installs.
        )
        self.processes.append(self._run_dispatcher(directory))
        return f"unix_socket:{directory / 'ssip'}"

    def _run_dispatcher(self, directory: Path) -> subprocess.Popen[bytes]:
        address = directory / "ssip"
        process = self._start(
            [
                *("speech-dispatcher", "--run-single", "--timeout", "0"),
                *("--config-dir", str(directory), "--log-dir", str(directory)),
                *("--socket-path", str(address), "--pid-file", str(directory / "pid")),
            ],
            {},
            directory / "errors",
        )
        wait_for(f"Speech Dispatcher {directory.name}", address.exists)
        time.sleep(0.3)
        return process

    def local_settings(self, settings: SpeechSettings) -> None:
        write_settings(self.directory / "speech.json", settings)

    def spoken(self) -> list[dict[str, object]]:
        return [json.loads(line) for line in self.spoken_log.read_text().splitlines()]

    def module_log(self) -> str:
        return "".join(path.read_text(errors="replace") for path in (self.work / "host").glob("*.log"))

    def client_log(self) -> str:
        path = self.work / "state/orca-remote/speech.log"
        return path.read_text() if path.exists() else ""

    def close(self) -> None:
        for process in reversed(self.processes):
            process.terminate()
        for process in self.processes:
            try:
                process.wait(5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(5)
        self.bridge.close()


class Program:
    """An SSIP program on the host."""

    def __init__(self, address: str) -> None:
        import speechd

        self.types = speechd.CallbackType
        self.client = speechd.SSIPClient("speech-path", address=address)
        self.client.set_data_mode(speechd.DataMode.SSML)
        self.client.set_priority(speechd.Priority.MESSAGE)
        self.client.set_pause_context(0)
        self.events: dict[str, list[str]] = {}

    def say(self, name: str, text: str) -> None:
        events = self.events[name] = []
        kinds = self.types

        def callback(kind: str, index_mark: str | None = None) -> None:
            events.append(index_mark or kind)

        self.client.speak(
            f"<speak>{text}</speak>",
            callback=callback,
            event_types=(
                *(kinds.BEGIN, kinds.INDEX_MARK, kinds.END),
                *(kinds.CANCEL, kinds.PAUSE, kinds.RESUME),
            ),
        )

    def finished(self, name: str) -> list[str]:
        ends = (self.types.END, self.types.CANCEL)
        wait_for(f"end of {name}", lambda: self.events[name] and self.events[name][-1] in ends)
        time.sleep(0.05)
        return self.events[name]


class ManyLanguages:
    """A host that connects to the client role directly."""

    def __init__(self, path: Path) -> None:
        self.received: list[dict[str, object]] = []
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.socket.connect(str(path))
        self.closed = threading.Event()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        try:
            with self.socket.makefile() as lines:
                for line in lines:
                    self.received.append(json.loads(line))
        except OSError:
            pass
        self.closed.set()

    def send(self, kind: str, **fields: object) -> None:
        self.socket.sendall(encode(kind, **fields))


def expect(name: str, found: object, expected: object) -> None:
    print(f"{'ok ' if found == expected else 'BAD'} {name}: {found}")
    if found != expected:
        raise AssertionError(f"{name}: expected {expected}")


def values(entry: dict[str, object]) -> tuple[object, ...]:
    return tuple(entry[name] for name in ("voice", "rate", "pitch", "range", "volume"))


def connect(path: SpeechPath, version: int) -> ManyLanguages:
    """The client role serves one host at a time and closes the connection of any other."""
    hosts: list[ManyLanguages] = []

    def accepted() -> bool:
        hosts.append(ManyLanguages(path.client_socket))
        wait_for("answer", lambda: hosts[-1].received or hosts[-1].closed.is_set())
        return bool(hosts[-1].received)

    wait_for("client role free", accepted)
    hosts[-1].send(
        "protocol_version", version=version, channel="NVDA-SPEECH", software="test host 1"
    )
    return hosts[-1]


def ends(messages: list[dict[str, object]]) -> list[tuple[object, object]]:
    return [(m["utterance"], m["reason"]) for m in messages if m["type"] == "done"]


def check_values(path: SpeechPath, program: Program) -> None:
    """Saved on the host: rate 47.  Locally 75, for English 73 with the voice Tom."""
    GlobalVoiceFile(path.runtime, path.environment["DISPLAY"]).publish(GlobalValues(rate=-6))
    client = program.client

    def heard(name: str, german: int, english: int) -> list[tuple[object, ...]]:
        before = len(path.spoken())
        for language, rate, text in (("de", german, "Hallo Welt"), ("en", english, "Hello")):
            client.set_language(language)
            client.set_rate(rate)
            program.say(name + language, text)
            program.finished(name + language)
        client.set_language("de")
        client.set_rate(german)
        client.key("Tab")
        wait_for("key", lambda: len(path.spoken()) == before + 3)
        return [values(entry) for entry in path.spoken()[before:]]

    def expected(german: int, english: int) -> list[tuple[object, ...]]:
        anna, tom = ("Anna", german, 40, 45, 80), ("Tom", english, 40, 45, 80)
        return [anna, tom, anna]

    expect("nothing set on the host", heard("plain", -6, -6), expected(75, 73))
    expect("twice faster", heard("keys", 14, 14), expected(85, 83))
    expect("English at 37 on the host", heard("set", -6, -26), expected(75, 63))
    client.set_rate(-6)
    client.set_language("en")
    client.set_synthesis_voice("Samantha")
    program.say("named", "Hello")
    program.finished("named")
    expect("voice named on the host", values(path.spoken()[-1]), ("Samantha", 73, 40, 45, 80))
    client.set_language("de")
    client.set_synthesis_voice("Standardstimme")


def check_course(path: SpeechPath, program: Program) -> None:
    text = 'eins <mark name="a"/>zwei <mark name="b"/>drei'
    program.say("marks", text)
    expect("marks", program.finished("marks"), ["begin", "a", "b", "end"])
    program.say("only marks", '<mark name="a"/><mark name="b"/>')
    expect("only marks", program.finished("only marks"), ["begin", "a", "b", "end"])
    program.say("old", "alt " * 100)
    wait_for("begin", lambda: program.events["old"])
    program.client.cancel()
    program.say("new", "neu")
    expect("cancelled", program.finished("old"), ["begin", "cancel"])
    expect("next text", program.finished("new"), ["begin", "end"])
    program.say("paused", 'eins <mark name="a"/>' + "zwei " * 10 + '<mark name="b"/>drei')
    wait_for("first mark", lambda: "a" in program.events["paused"])
    program.client.pause()
    wait_for("pause", lambda: "pause" in program.events["paused"])
    time.sleep(0.8)
    expect("while paused", program.events["paused"], ["begin", "a", "pause"])
    program.client.resume()
    # Speech Dispatcher sends the rest again, from the last mark it was told.
    resumed = ["begin", "a", "pause", "resume", "a", "b", "end"]
    expect("resumed", program.finished("paused"), resumed)
    said = [m["utterance"] for m in path.bridge.of("host", "speak")]
    done = [number for number, _reason in ends(path.bridge.of("client", "done"))]
    expect("each utterance ended exactly once", sorted(done) == sorted(said), True)


def check_restart(path: SpeechPath, program: Program) -> None:
    """The local Speech Dispatcher ends while it speaks and starts again with another voice."""
    program.say("lost", "alt " * 200)
    wait_for("begin", lambda: program.events["lost"])
    path.restart_local()
    expect("text lost with Speech Dispatcher", program.finished("lost"), ["begin", "cancel"])
    wait_for("voices again", lambda: len(path.bridge.of("client", "output")) == 2)
    voices = path.bridge.of("client", "output")[-1]["voices"]
    expect("new voice", [v["id"] for v in voices][-1], NEW_VOICE[0])
    program.say("again", "neu")
    expect("speaks again", program.finished("again"), ["begin", "end"])
    expect("as before", values(path.spoken()[-1]), ("Anna", 75, 40, 45, 80))
    print("    client role:", path.client_errors.read_text().strip())


def check_long(path: SpeechPath, program: Program) -> None:
    """A line longer than one message may be."""
    before = len(path.bridge.of("host", "speak"))
    program.say("long", "Wort " * 30000 + '<mark name="z"/>.')
    wait_for("begin", lambda: program.events["long"])
    program.client.cancel()
    expect("long line is spoken", program.finished("long"), ["begin", "cancel"])
    program.say("after", "neu")
    expect("text after it", program.finished("after"), ["begin", "end"])
    expect("messages", len(path.bridge.of("host", "speak")) - before, 2)


def check_languages(path: SpeechPath, english: str) -> None:
    """Several languages in one text; cancelled in the middle, new text at once; pause."""
    path.bridge.close()
    host = connect(path, 4)
    parts: list[dict[str, object]] = [
        {"mark": 1},
        {"text": "Das Wort "},
        {"mark": 2},
        {"text": "computer ", "lang": "en"},
        {"mark": 3},
        {"text": "ist englisch.", "by": {"pitch": 10}},
    ]
    before = len(path.spoken())
    host.send("speak", utterance=1, lang="de", parts=parts)
    wait_for("end", lambda: ends(host.received), 20)
    marks = [m["mark"] for m in host.received if m["type"] == "progress"]
    expect("marks of a text in two languages", (marks, ends(host.received)), ([1, 2, 3], [(1, "end")]))
    if not path.espeak:
        expect(
            "one message for each run of equal settings",
            [(entry["voice"], entry["rate"], entry["pitch"]) for entry in path.spoken()[before:]],
            [("Anna", 75, 40), (english, 73, 40), ("Anna", 75, 50)],
        )
    long: list[dict[str, object]] = []
    for number in range(1, 7):
        long += [{"mark": number}, {"text": "wort " * 12, "lang": ("de", "en")[number % 2]}]
    before = len(path.spoken())
    host.send("speak", utterance=2, parts=long)
    wait_for("second part", lambda: {"type": "progress", "utterance": 2, "mark": 2} in host.received, 30)
    host.send("cancel")
    host.send("speak", utterance=3, lang="de", parts=[{"text": "neuer Text"}])
    wait_for("end of the new text", lambda: len(ends(host.received)) == 3, 20)
    expect("cancel and new text", ends(host.received)[1:], [(2, "cancelled"), (3, "end")])
    if not path.espeak:
        texts = [str(entry["text"])[:10] for entry in path.spoken()[before:]]
        expect("nothing of the old text follows", texts, ["wort wort ", "wort wort ", "neuer Text"])
    host.send("speak", utterance=4, parts=long[:4])
    wait_for("first part", lambda: {"type": "progress", "utterance": 4, "mark": 1} in host.received)
    host.send("pause", on=True)
    time.sleep(0.8)
    count = len(host.received)
    time.sleep(0.8)
    expect("silent while paused", len(host.received), count)
    host.send("pause", on=False)
    wait_for("end after pause", lambda: len(ends(host.received)) == 4, 20)
    expect("resumed", ends(host.received)[3], (4, "end"))
    hang_up(host.socket)


def check_versions(path: SpeechPath) -> None:
    old = connect(path, 3)
    wait_for("refusal", old.closed.is_set)
    message = path.client_errors.read_text().splitlines()[-1]
    print("    client role:", message)
    expect("another version is refused", "speaks protocol 3" in message, True)
    expect("and gets no voices", [m["type"] for m in old.received], ["protocol_version"])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--espeak", action="store_true", help="espeak-ng instead of the stand-in")
    parser.add_argument("--stand-in", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--module", help=argparse.SUPPRESS)
    parser.add_argument("--client", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.stand_in:
        StandIn(args.stand_in).run()
        return
    if args.module:
        run_module(args.module)
        return
    if args.client:
        run_client()
        return
    if os.geteuid() == 0:
        raise SystemExit("Run as an ordinary user")
    english = "English (America)" if args.espeak else "Tom"
    settings = SpeechSettings(
        "espeak-ng" if args.espeak else STAND_IN,
        VoiceSet("de", None, 75, 40, 45, 80),
        {"en": VoiceSet("en", english, 73, 40, 45, 80)},
    )
    with tempfile.TemporaryDirectory(prefix="orca-remote-path-") as name:
        path = SpeechPath(Path(name), settings, args.espeak)
        try:
            program = Program(path.environment["SPEECHD_ADDRESS"])
            listed = [voice[:2] for voice in program.client.list_synthesis_voices()]
            print("voices:", len(listed), listed[:3])
            if not args.espeak:
                check_values(path, program)
            check_course(path, program)
            if not args.espeak:
                check_long(path, program)
                check_restart(path, program)
            program.client.close()
            check_languages(path, english)
            check_versions(path)
            print(path.client_log())
        except AssertionError:
            print(path.client_errors.read_text(), path.client_log(), path.module_log()[-3000:])
            raise
        finally:
            path.close()
    print("PASS")


if __name__ == "__main__":
    main()
