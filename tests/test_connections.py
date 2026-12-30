from __future__ import annotations

import json
import os
import stat
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orca_remote import connections
from orca_remote.connections import Connection

FINGERPRINT = ":".join(["ab"] * 32)


def confirm(kind: int, value: int) -> bytes:
    body = struct.pack("<BBHI", kind, 0, 8, value)
    tpdu = bytes([6 + len(body), 0xD0]) + b"\x00" * 5 + body
    return struct.pack(">BBH", 3, 0, 4 + len(tpdu)) + tpdu


class ValidationTest(unittest.TestCase):
    def test_accepts(self) -> None:
        for host in ("example.org", "host_1", "10.0.0.1", "::1", "fe80::1", "[::1]", "a-b.c"):
            connections.validate(Connection("Office", host, 3389, "user", "EXAMPLE", FINGERPRINT))
        connections.validate(Connection("x", "h", 65535))

    def test_rejects(self) -> None:
        bad = [
            Connection("", "h"),
            Connection("a/b", "h"),
            Connection("n" * 65, "h"),
            Connection("a\nb", "h"),
            Connection("n", ""),
            Connection("n", "-h"),
            Connection("n", "/h"),
            Connection("n", "a b"),
            Connection("n", "a" * 254),
            Connection("n", "999.1.1.1"),
            Connection("n", "h", 0),
            Connection("n", "h", 65536),
            Connection("n", "h", user="a:b"),
            Connection("n", "h", user="a b"),
            Connection("n", "h", domain="a/b"),
            Connection("n", "h", user="u" * 105),
            Connection("n", "h", fingerprint="AB:" * 31 + "AB"),
            Connection("n", "h", fingerprint="ab:cd"),
        ]
        for conn in bad:
            with self.subTest(conn=conn), self.assertRaises(ValueError):
                connections.validate(conn)


class InputErrorTest(unittest.TestCase):
    def test_field_and_translated_text(self) -> None:
        with self.assertRaises(connections.InputError) as raised:
            connections.validate(Connection("n", "h", 0))
        self.assertEqual("port", raised.exception.field)
        self.assertEqual(
            "[The port must be between 1 and 65535.]", raised.exception.message(lambda t: f"[{t}]")
        )

    def test_values_are_filled_in_after_translation(self) -> None:
        error = connections.InputError("a {x} b", "name", x=3)
        self.assertEqual("A 3 B", error.message(lambda text: text.upper().replace("{X}", "{x}")))

    def test_name_clash_names_the_field(self) -> None:
        with self.assertRaises(connections.InputError) as raised:
            connections.validate_all([Connection("A", "h"), Connection("a", "h2")])
        self.assertEqual("name", raised.exception.field)

    def test_unreachable_computer_hides_system_text(self) -> None:
        with mock.patch(
            "socket.create_connection", side_effect=OSError(111, "refused")
        ), self.assertRaises(connections.InputError) as raised:
            connections.fetch_fingerprint("h", 3389)
        self.assertEqual("The computer cannot be reached.", raised.exception.message(str))

    def test_refusal_hides_the_protocol_code(self) -> None:
        with self.assertRaises(connections.InputError) as raised:
            connections.parse_connection_confirm(confirm(3, 5))
        self.assertEqual("The computer refused the connection.", raised.exception.message(str))


class StoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        patcher = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self.temp.name})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_round_trip_and_modes(self) -> None:
        items = [
            Connection("One", "a.example", 3390, "u", "D", FINGERPRINT, True),
            Connection("Two", "10.1.2.3"),
        ]
        connections.save(items)
        self.assertEqual(connections.load(), items)
        path = connections.config_path()
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertEqual([p.name for p in path.parent.iterdir()], ["connections.json"])

    def test_invalid_entries_skipped(self) -> None:
        path = connections.config_path()
        path.parent.mkdir(parents=True)
        path.write_text(
            json.dumps(
                {
                    "connections": [
                        {"name": "ok", "host": "h"},
                        {"name": "bad/name", "host": "h"},
                        {"name": "port", "host": "h", "port": "x"},
                        {"name": "OK", "host": "other"},
                        "junk",
                        {"host": "h"},
                    ]
                }
            )
        )
        self.assertEqual(connections.load(), [Connection("ok", "h")])

    def test_unreadable_store_is_empty(self) -> None:
        self.assertEqual(connections.load(), [])
        path = connections.config_path()
        path.parent.mkdir(parents=True)
        path.write_text("{")
        self.assertEqual(connections.load(), [])

    def test_names_unique_case_insensitive(self) -> None:
        with self.assertRaises(ValueError):
            connections.save([Connection("A", "h"), Connection("a", "h2")])
        self.assertFalse(connections.config_path().exists())


class ArgumentsTest(unittest.TestCase):
    def test_arguments(self) -> None:
        conn = Connection("n", "h.example", 3390, "user", "")
        self.assertEqual(
            connections.xfreerdp_arguments(conn),
            ["/v:h.example:3390", "/u:user", "/d:", "/from-stdin"],
        )
        conn = Connection("n", "h.example", 3389, "user", "EXAMPLE", FINGERPRINT)
        self.assertEqual(
            connections.xfreerdp_arguments(conn),
            [
                "/v:h.example:3389",
                "/u:user",
                "/d:EXAMPLE",
                "/from-stdin",
                f"/cert:fingerprint:sha256:{FINGERPRINT}",
            ],
        )

    def test_start_session_passes_password_on_stdin(self) -> None:
        conn = Connection("n", "h", windowed=True)
        with mock.patch("subprocess.Popen") as popen:
            connections.start_session(conn, "secret")
        command = popen.call_args.args[0]
        self.assertNotIn("secret", " ".join(command))
        self.assertIn("--windowed", command)
        self.assertEqual(command[command.index("--") + 1 :], connections.xfreerdp_arguments(conn))
        popen.return_value.stdin.write.assert_called_once_with(b"secret\n")
        popen.return_value.stdin.close.assert_called_once_with()
        self.assertTrue(
            popen.call_args.kwargs["env"]["PYTHONPATH"].startswith(
                str(Path(connections.__file__).resolve().parent.parent)
            )
        )


class ShortNameTest(unittest.TestCase):
    def resolve(self, conn: Connection, known: set[str]) -> str:
        def lookup(host: str, port: object) -> list[object]:
            if host not in known:
                raise OSError
            return []

        with mock.patch("socket.getaddrinfo", side_effect=lookup):
            return connections.with_resolvable_host(conn).host

    def test_unknown_short_name_uses_the_domain(self) -> None:
        conn = Connection("n", "pc", domain="example.org")
        self.assertEqual(self.resolve(conn, {"pc.example.org"}), "pc.example.org")

    def test_known_short_name_is_kept(self) -> None:
        conn = Connection("n", "pc", domain="example.org")
        self.assertEqual(self.resolve(conn, {"pc", "pc.example.org"}), "pc")

    def test_logon_domain_without_dot_is_not_appended(self) -> None:
        self.assertEqual(self.resolve(Connection("n", "pc", domain="EXAMPLE"), set()), "pc")


class X224Test(unittest.TestCase):
    def test_request_bytes(self) -> None:
        request = connections.x224_connection_request()
        self.assertEqual(request[:4], b"\x03\x00\x00\x13")
        self.assertEqual(len(request), 19)
        self.assertEqual(request[4:6], b"\x0e\xe0")
        self.assertEqual(request[11:], b"\x01\x00\x08\x00\x03\x00\x00\x00")

    def test_confirm_selects_tls(self) -> None:
        self.assertEqual(connections.parse_connection_confirm(confirm(2, 1)), 1)
        self.assertEqual(connections.parse_connection_confirm(confirm(2, 2)), 2)

    def test_confirm_rejections(self) -> None:
        for data in (
            confirm(3, 5),
            confirm(2, 0),
            confirm(2, 4),
            confirm(7, 1),
            b"",
            b"HTTP/1.1 400 Bad Request\r\n\r\n",
            confirm(2, 1)[:12],
        ):
            with self.subTest(data=data), self.assertRaises(ValueError):
                connections.parse_connection_confirm(data)

    def test_format_fingerprint(self) -> None:
        value = connections.format_fingerprint(b"certificate")
        self.assertRegex(value, r"^([0-9a-f]{2}:){31}[0-9a-f]{2}$")


class AddressTest(unittest.TestCase):
    def test_ipv6_host_is_bracketed(self) -> None:
        conn = connections.Connection(name="v6", host="fd00::1", user="u")
        self.assertEqual(connections.xfreerdp_arguments(conn)[0], "/v:[fd00::1]:3389")

    def test_password_with_line_break_is_refused(self) -> None:
        conn = connections.Connection(name="n", host="h", user="u")
        with self.assertRaises(ValueError):
            connections.start_session(conn, "a\nb")


if __name__ == "__main__":
    unittest.main()
