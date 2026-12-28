from __future__ import annotations

import argparse
import os
import socket
import sys
import tempfile
import threading
import time
import types
import unittest
import unittest.mock
from pathlib import Path
from unittest.mock import patch

from orca_remote import client
from orca_remote.client_protocol import SpeechClient
from orca_remote.session_guard import SETTLE_SECONDS, Decision, SpeechGuard
from orca_remote.speech_settings import (
    SPEECH_FILE,
    SpeechOptions,
    SpeechSettings,
    VoiceSet,
    write_settings,
)
from orca_remote.wire import VersionMismatch, encode
from tests.test_speech_lifecycle import Synthesizer as Speaker


class ListenerTests(unittest.TestCase):
    def test_idle_connection_survives_longer_than_the_send_limit(self):
        speaker = Speaker()
        with tempfile.TemporaryDirectory() as name:
            path = Path(name) / "speech.sock"
            listener = client.Listener(path, lambda send: SpeechClient(send, speaker))
            threading.Thread(target=listener.serve_forever, daemon=True).start()
            self.assertEqual(0o600, os.stat(path).st_mode & 0o777)
            peer = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            peer.connect(str(path))
            peer.settimeout(5)
            self.assertIn(b"protocol_version", peer.recv(4096))
            self.assertTrue(_wait(listener.opened.is_set))
            self.assertFalse(listener.established.is_set())
            self.assertIsNone(listener.peer)
            peer.sendall(
                encode("protocol_version", version=4, channel="NVDA-SPEECH", software="test")
            )
            self.assertIn(b"output", peer.recv(4096))
            self.assertTrue(_wait(listener.established.is_set))
            self.assertEqual("test", listener.peer)
            # Remote NVDA is often silent for a while between utterances.
            time.sleep(client.SEND_TIMEOUT + 0.5)
            peer.sendall(encode("speak", utterance=1, parts=[{"mark": 1}]))
            self.assertIn(b"done", peer.recv(4096))
            peer.close()
            listener.close()

    def test_second_simultaneous_client_is_refused(self):
        with tempfile.TemporaryDirectory() as name:
            path = Path(name) / "speech.sock"
            listener = client.Listener(path, lambda send: SpeechClient(send, Speaker()))
            threading.Thread(target=listener.serve_forever, daemon=True).start()
            first = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            first.connect(str(path))
            first.settimeout(5)
            self.assertIn(b"protocol_version", first.recv(4096))
            second = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            second.connect(str(path))
            second.settimeout(5)
            self.assertEqual(b"", second.recv(4096))
            first.close()
            second.close()
            listener.close()


class RefusedPeerTests(unittest.TestCase):
    """A remote side of another protocol version, up to the decision to end the session."""

    def refuse(self, first: bytes) -> tuple[client.Listener, list[VersionMismatch]]:
        refused: list[VersionMismatch] = []
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "speech.sock"
        listener = client.Listener(
            path, lambda send: SpeechClient(send, Speaker()), refused.append
        )
        self.addCleanup(listener.close)
        threading.Thread(target=listener.serve_forever, daemon=True).start()
        with patch("sys.stderr"):
            # The remote side asks again after a refusal.
            for _ in range(3):
                peer = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                peer.settimeout(5)
                peer.connect(str(path))
                peer.sendall(first)
                data = peer.recv(4096)
                while data:
                    data = peer.recv(4096)
                peer.close()
                self.assertTrue(_wait(lambda: listener.active is None))
        return listener, refused

    def test_a_peer_of_an_earlier_protocol_is_refused_and_never_established(self):
        # A pickle, as the protocol before version 3 sent.
        listener, refused = self.refuse(b"\x80\x04\x95\x1a\x00\x00\x00\x00\x00\x00\x00")
        self.assertEqual(3, len(refused))
        self.assertTrue(listener.opened.is_set())
        self.assertFalse(listener.established.is_set())
        self.assertEqual([(None, False)] * 3, [(m.peer, m.peer_is_newer) for m in refused])
        guard = SpeechGuard(0.0)
        guard.desktop_appeared(1.0)
        for mismatch in refused:
            guard.refused(mismatch.peer_is_newer, mismatch.peer, 2.0)
        self.assertEqual(
            Decision(end="incompatible_older"),
            guard.check(2.0 + SETTLE_SECONDS, listener.established.is_set()),
        )

    def test_a_peer_of_a_later_protocol_is_named(self):
        listener, refused = self.refuse(
            encode("protocol_version", version=5, channel="NVDA-SPEECH", software="Orca Remote 9")
        )
        self.assertFalse(listener.established.is_set())
        self.assertEqual(("Orca Remote 9", True), (refused[0].peer, refused[0].peer_is_newer))


def _connect(path: Path) -> bytes | None:
    """What a channel attempt gets: None without the socket, else the first bytes."""
    peer = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    peer.settimeout(5)
    try:
        peer.connect(str(path))
        return peer.recv(4096)
    except (FileNotFoundError, ConnectionRefusedError):
        return None
    finally:
        peer.close()


def _wait(condition, seconds: float = 5.0) -> bool:  # type: ignore[no-untyped-def]
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.01)
    return False


class UnavailableOutputTests(unittest.TestCase):
    def listener(self, name: str, factory, pauses):  # type: ignore[no-untyped-def]
        path = Path(name) / "braille.sock"
        listener = client.Listener(path, factory, pauses=pauses)
        thread = threading.Thread(target=listener.serve_forever, daemon=True)
        thread.start()
        return path, listener, thread

    def test_socket_is_withdrawn_for_growing_pauses_and_offered_again(self):
        attempts: list[float] = []

        def factory(send):  # type: ignore[no-untyped-def]
            attempts.append(time.monotonic())
            raise client.OutputUnavailable("no braille display")

        with tempfile.TemporaryDirectory() as name, patch("sys.stderr"):
            path, listener, thread = self.listener(name, factory, (0.3, 0.6))
            self.assertEqual(b"", _connect(path))
            self.assertTrue(_wait(lambda: not path.exists()))
            # Attempts during the pause find no socket and reach no output.
            started = time.monotonic()
            while time.monotonic() - started < 0.2:
                self.assertIsNone(_connect(path))
            self.assertEqual(1, len(attempts))
            self.assertTrue(_wait(path.exists))
            self.assertGreaterEqual(time.monotonic() - attempts[0], 0.3)
            self.assertEqual(0o600, os.stat(path).st_mode & 0o777)
            self.assertEqual(b"", _connect(path))
            self.assertTrue(_wait(lambda: not path.exists()))
            self.assertTrue(_wait(path.exists))
            self.assertGreaterEqual(time.monotonic() - attempts[1], 0.6)
            # The last pause repeats.
            self.assertEqual(b"", _connect(path))
            self.assertTrue(_wait(lambda: len(attempts) == 3 and not path.exists()))
            self.assertTrue(_wait(path.exists))
            self.assertGreaterEqual(time.monotonic() - attempts[2], 0.6)
            listener.close()
            thread.join(5)
            self.assertFalse(thread.is_alive())

    def test_available_output_ends_the_pauses(self):
        available = threading.Event()

        def factory(send):  # type: ignore[no-untyped-def]
            if not available.is_set():
                raise client.OutputUnavailable("no braille display")
            return SpeechClient(send, Speaker())

        with tempfile.TemporaryDirectory() as name, patch("sys.stderr"):
            path, listener, _thread = self.listener(name, factory, (0.1, 30.0))
            self.assertEqual(b"", _connect(path))
            self.assertTrue(_wait(lambda: not path.exists()))
            available.set()
            self.assertTrue(_wait(path.exists))
            self.assertIn(b"protocol_version", _connect(path) or b"")
            self.assertTrue(_wait(lambda: listener.active is None))
            self.assertEqual(0, listener.failures)
            # The next failure starts with the first pause again.
            available.clear()
            self.assertEqual(b"", _connect(path))
            self.assertTrue(_wait(lambda: not path.exists()))
            self.assertTrue(_wait(path.exists, 2.0))
            listener.close()

    def test_close_during_a_pause_ends_the_thread_and_leaves_no_socket(self):
        def factory(send):  # type: ignore[no-untyped-def]
            raise client.OutputUnavailable("no braille display")

        with tempfile.TemporaryDirectory() as name, patch("sys.stderr"):
            path, listener, thread = self.listener(name, factory, (30.0,))
            self.assertEqual(b"", _connect(path))
            self.assertTrue(_wait(lambda: not path.exists()))
            listener.close()
            thread.join(5)
            self.assertFalse(thread.is_alive())
            self.assertFalse(path.exists())

    def test_close_ends_a_waiting_listener(self):
        with tempfile.TemporaryDirectory() as name:
            path, listener, thread = self.listener(
                name, lambda send: SpeechClient(send, Speaker()), (30.0,)
            )
            listener.close()
            thread.join(5)
            self.assertFalse(thread.is_alive())
            self.assertFalse(path.exists())


class BrailleRoleTests(unittest.TestCase):
    def test_braille_without_brlapi_is_reported_as_unavailable(self):
        speaker = Speaker()
        brlapi = types.ModuleType("brlapi")
        brlapi.OperationError = type("OperationError", (Exception,), {})
        brlapi.Connection = unittest.mock.Mock(side_effect=brlapi.OperationError)
        with (
            tempfile.TemporaryDirectory() as name,
            patch.dict(os.environ, {"XDG_RUNTIME_DIR": name}),
            patch("orca_remote.client_output.SpeechdSpeaker", return_value=speaker),
            patch.dict(sys.modules, {"brlapi": brlapi}),
            patch("sys.stderr"),
        ):
            listeners = client.start_listeners("de")
            path = Path(name) / "orca-remote" / client.SOCKETS["braille"]
            self.assertEqual(b"", _connect(path))
            self.assertTrue(_wait(lambda: not path.exists()))
            self.assertEqual(0, listeners[1].pause)
            for listener in listeners:
                listener.close()


class SpeechSettingsSourceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runtime = Path(directory.name) / "orca-remote"
        self.runtime.mkdir(mode=0o700)

    def start(self, **arguments):  # type: ignore[no-untyped-def]
        """The function that gives the speaker its settings."""
        with (
            patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.runtime.parent)}),
            patch("orca_remote.client_output.SpeechdSpeaker") as speaker,
        ):
            for listener in client.start_listeners("de", braille=False, **arguments):
                listener.close()
        settings, language = speaker.call_args.args
        self.assertEqual("de", language)
        return settings

    def publish(self, rate: int) -> SpeechSettings:
        settings = SpeechSettings("espeak-ng", VoiceSet("de", "German", rate))
        write_settings(self.runtime / SPEECH_FILE, settings)
        return settings

    def test_speaker_follows_the_published_settings(self):
        first = self.publish(40)
        settings = self.start()
        self.assertEqual(first, settings())
        self.assertEqual(self.publish(60), settings())
        (self.runtime / SPEECH_FILE).unlink()
        self.assertEqual(SpeechSettings(), settings())

    def test_explicit_values_replace_published_ones(self):
        self.publish(40)
        self.assertEqual(35, self.start(options=SpeechOptions(rate=35))().primary.rate)

    def test_own_settings_do_not_follow_the_screen_reader(self):
        self.publish(40)
        settings = self.start(options=SpeechOptions(rate=35), follow_screen_reader=False)
        self.assertEqual(SpeechSettings(primary=VoiceSet(rate=35)), settings())

    def test_options_name_the_explicit_values(self):
        parser = argparse.ArgumentParser()
        client.add_speech_options(parser)
        args = parser.parse_args(
            ["--module", "espeak-ng", "--voice", "German", "--rate", "50", "--pitch", "-20"]
        )
        self.assertEqual(
            SpeechOptions("espeak-ng", "German", 75, 40, None), client.speech_options(args)
        )
        self.assertFalse(args.own_speech_settings)
        self.assertTrue(parser.parse_args(["--own-speech-settings"]).own_speech_settings)
        with patch("sys.stderr"), self.assertRaises(SystemExit):
            parser.parse_args(["--rate", "101"])

    def test_log_is_written_only_when_it_is_switched_on(self):
        state = {"XDG_STATE_HOME": str(self.runtime)}
        with patch.dict(os.environ, state):
            self.assertIsNone(client.speech_log())
        with patch.dict(os.environ, {**state, client.SPEECH_LOG_SWITCH: "1"}):
            log = client.speech_log()
        self.assertIsNotNone(log)
        log("utterance 1")
        for handler in list(client.logging.getLogger("orca_remote.speech").handlers):
            handler.close()
            client.logging.getLogger("orca_remote.speech").removeHandler(handler)
        self.assertIn("utterance 1", (self.runtime / "orca-remote/speech.log").read_text())


class RuntimeDirTests(unittest.TestCase):
    def test_group_readable_directory_is_rejected(self):
        with tempfile.TemporaryDirectory() as name:
            (Path(name) / "orca-remote").mkdir(mode=0o750)
            os.chmod(Path(name) / "orca-remote", 0o750)
            with (
                patch.dict(os.environ, {"XDG_RUNTIME_DIR": name}),
                self.assertRaises(PermissionError),
            ):
                client.runtime_dir()


if __name__ == "__main__":
    unittest.main()
