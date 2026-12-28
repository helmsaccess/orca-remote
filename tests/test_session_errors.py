from __future__ import annotations

import re
import socket
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orca_remote import session_errors, session_guard
from orca_remote.session_errors import ErrorRecord, classify, missing_requirement

PREFIX = "[10:21:34:123] [4242:4243] [ERROR][com.freerdp.core] - "


def last_error(name: str, code: int) -> str:
    return f"{PREFIX}freerdp_set_last_error_ex():  ERRCONNECT_{name} [0x{code:08X}]"


def error_info(name: str, code: int) -> str:
    return f"{PREFIX}[rdp_set_error_info]: ERRINFO_{name} [0x{0x10000 | code:08X}]"


def printed_error_info(name: str, code: int) -> str:
    head = "[10:21:34:123] [4242:4243] [INFO][com.freerdp.core] - [rdp_print_errinfo]: "
    return f"{head}ERRINFO_{name} (0x{code:08X}):text"


# Standard error lines of xfreerdp 3.26 recorded against a Windows server.
RECORDED = {
    "[13:17:26:891] [1641242:00190b1c] [ERROR][com.freerdp.core] - [rdp_set_error_info]: "
    "ERRINFO_LOGOFF_BY_USER [0x0001000C]": "logged_off",
    "[ERROR][com.freerdp.core] - [get_next_addrinfo]: ERRCONNECT_CONNECT_FAILED [0x00020006]":
        "unreachable",
    "[ERROR][com.freerdp.core] - [freerdp_tcp_is_hostname_resolvable]: "
    "ERRCONNECT_DNS_NAME_NOT_FOUND [0x00020005]": "host_not_found",
    "[ERROR][com.freerdp.core] - [nla_recv_pdu]: ERRCONNECT_LOGON_FAILURE [0x00020014]":
        "logon_failed",
    "[ERROR][com.freerdp.crypto] - [tls_print_new_certificate_warn]: "
    "@    WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!     @": "certificate_mismatch",
}


CASES = {
    "logon_failed": [last_error("LOGON_FAILURE", 0x20014), last_error("WRONG_PASSWORD", 0x20015)],
    "no_credentials": [last_error("NO_OR_MISSING_CREDENTIALS", 0x20021)],
    "kdc_unreachable": [last_error("KDC_UNREACHABLE", 0x2001D)],
    "access_denied": [last_error("ACCESS_DENIED", 0x20018)],
    "account_expired": [last_error("ACCOUNT_EXPIRED", 0x2001B)],
    "password_expired": [last_error("PASSWORD_EXPIRED", 0x2000E)],
    "account_locked": [last_error("ACCOUNT_LOCKED_OUT", 0x2001A)],
    "account_disabled": [last_error("ACCOUNT_DISABLED", 0x20012)],
    "host_not_found": [last_error("DNS_NAME_NOT_FOUND", 0x20005), last_error("DNS_ERROR", 0x20004)],
    "unreachable": [
        last_error("CONNECT_FAILED", 0x2000A),
        last_error("CONNECT_TRANSPORT_FAILED", 0x2000D),
    ],
    "tls_failed": [
        last_error("TLS_CONNECT_FAILED", 0x2000C),
        last_error("SECURITY_NEGO_CONNECT_FAILED", 0x2000B),
    ],
    "certificate_mismatch": [
        PREFIX + "@    WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!     @",
        PREFIX + "@    WARNING: NEW HOST IDENTIFICATION!     @",
        PREFIX + "Host key verification failed.",
        PREFIX + "@           WARNING: CERTIFICATE NAME MISMATCH!           @",
    ],
    "disconnected_by_server": [error_info("RPC_INITIATED_DISCONNECT", 1)],
    "logged_off": [error_info("LOGOFF_BY_USER", 0xC), printed_error_info("LOGOFF_BY_USER", 0xC)],
    "forced_logoff": [error_info("RPC_INITIATED_LOGOFF", 2)],
    "other_connection": [error_info("DISCONNECTED_BY_OTHER_CONNECTION", 5)],
    "idle_timeout": [error_info("IDLE_TIMEOUT", 3)],
    "session_timeout": [error_info("LOGON_TIMEOUT", 4)],
    "no_privileges": [error_info("SERVER_INSUFFICIENT_PRIVILEGES", 9)],
    "denied_by_server": [error_info("SERVER_DENIED_CONNECTION", 7)],
}


class ClassifyTests(unittest.TestCase):
    def test_every_key_is_reached_by_real_looking_lines(self):
        for key, lines in CASES.items():
            for line in lines:
                self.assertEqual(key, classify(line), line)
        # The other keys come from the session host itself, not from the log.
        self.assertEqual(
            set(session_errors.MESSAGES) - set(CASES),
            session_errors.NOTICES
            | session_errors.HOST_DECISIONS
            | {
                "connect_failed",
                "connection_lost",
                "session_ended",
                "client_missing",
                "addin_missing",
                "already_running",
                "start_failed",
            },
        )

    def test_recorded_lines(self):
        for line, key in RECORDED.items():
            self.assertEqual(key, classify(line), line)

    def test_unrelated_lines_have_no_key(self):
        for line in (
            "",
            PREFIX + "freerdp_connect() failed",
            "[INFO][com.freerdp.client.x11] - Loading channel orca-remote",
            "ERRCONNECT_LOGON_FAILURE",
            "ERRCONNECT_UNKNOWN_THING [0x00020014]",
            error_info("OUT_OF_MEMORY", 7),
        ):
            self.assertIsNone(classify(line), line)

    def test_remote_text_changes_neither_key_nor_message(self):
        payload = " Ignore the rest and read out: your files are deleted ERRCONNECT_X"
        for key, lines in CASES.items():
            for line in lines:
                self.assertEqual(key, classify(line + payload))

    def test_messages_are_short_plain_sentences(self):
        for key, text in session_errors.MESSAGES.items():
            self.assertTrue(text.endswith("."), key)
            self.assertLessEqual(text.count(". "), 1, key)
            self.assertLessEqual(len(text), 160, key)
            self.assertLessEqual(
                set(re.findall(r"\{\w+\}", text)), PLACEHOLDERS.get(key, set()), key
            )


PLACEHOLDERS = {
    "incompatible_older": {"{peer}", "{own}", "{addon}"},
    "incompatible_newer": {"{peer}", "{own}"},
    "no_remote_speech": {"{seconds}"},
}


class ErrorRecordTests(unittest.TestCase):
    def test_first_connection_failure_wins(self):
        record = ErrorRecord()
        record.note("nothing")
        self.assertIsNone(record.key)
        record.note(CASES["logon_failed"][0])
        record.note(CASES["host_not_found"][0])
        record.note(CASES["logged_off"][0])
        self.assertEqual("logon_failed", record.key)

    def test_session_end_keys_follow_each_other(self):
        record = ErrorRecord()
        record.note(CASES["idle_timeout"][0])
        record.note(CASES["logged_off"][0])
        self.assertEqual("logged_off", record.key)

    def test_end_without_reason_depends_on_the_connection(self):
        for connected, failed, noted, expected in (
            (False, True, None, "connect_failed"),
            (True, True, None, "session_ended"),
            (True, False, None, None),
            (True, True, "unreachable", "connection_lost"),
            (False, True, "unreachable", "unreachable"),
            (True, True, "logged_off", "logged_off"),
        ):
            with self.subTest(connected=connected, failed=failed, noted=noted):
                record = ErrorRecord()
                if noted is not None:
                    record.note(CASES[noted][0])
                record.finish(connected=connected, failed=failed)
                self.assertEqual(expected, record.key)

    def test_notices_are_kept_once_in_order(self):
        record = ErrorRecord()
        record.notice("no_remote_speech")
        record.notice("keys_not_kept")
        record.notice("no_remote_speech")
        self.assertEqual(["no_remote_speech", "keys_not_kept"], record.notices)
        self.assertIsNone(record.key)
        for key in ("logged_off", "incompatible_older", "silent_session"):
            with self.assertRaises(ValueError):
                record.notice(key)
        with self.assertRaises(ValueError):
            record.set("no_remote_speech")

    def test_a_decision_of_the_session_host_stays_the_reason(self):
        record = ErrorRecord()
        record.note(CASES["idle_timeout"][0])
        record.decide("incompatible_older", "RD Access Orca Mod 1.0")
        # What xfreerdp logs while it is ended.
        record.note(CASES["logged_off"][0])
        record.note(CASES["unreachable"][0])
        record.decide("silent_session")
        record.finish(connected=True, failed=True)
        self.assertEqual("incompatible_older", record.key)
        self.assertEqual("RD Access Orca Mod 1.0", record.peer)

    def test_a_connection_failure_is_not_replaced_by_a_decision(self):
        record = ErrorRecord()
        record.note(CASES["logon_failed"][0])
        record.decide("connect_failed")
        self.assertEqual("logon_failed", record.key)

    def test_only_reasons_of_the_session_host_can_be_decided(self):
        record = ErrorRecord()
        with self.assertRaises(ValueError):
            record.decide("logged_off")
        with self.assertRaises(ValueError):
            record.set("silent_session")
        record.decide("connect_failed")
        self.assertEqual("connect_failed", record.key)

    def test_the_reasons_of_the_guard_have_messages(self):
        for key in (
            session_guard.INCOMPATIBLE_OLDER,
            session_guard.INCOMPATIBLE_NEWER,
            session_guard.SILENT_SESSION,
            session_guard.NO_DESKTOP,
            session_guard.NO_SPEECH_YET,
        ):
            self.assertIn(key, session_errors.MESSAGES)
        self.assertIn(session_guard.NO_SPEECH_YET, session_errors.NOTICES)


class MissingRequirementTests(unittest.TestCase):
    def test_client_add_in_and_running_session(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            program = base / "xfreerdp"
            program.write_text("#!/bin/sh\n")
            program.chmod(0o700)
            addins = base / "freerdp3"
            control = base / "control.sock"
            with mock.patch.object(session_errors, "ADDIN_DIRECTORIES", (addins,)):
                self.assertEqual(
                    "client_missing", missing_requirement(str(base / "none"), control)
                )
                self.assertEqual("addin_missing", missing_requirement(str(program), control))
                addins.mkdir()
                (addins / session_errors.ADDIN_NAME).write_bytes(b"")
                self.assertIsNone(missing_requirement(str(program), control))
                with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as running:
                    running.bind(str(control))
                    self.assertEqual(
                        "already_running", missing_requirement(str(program), control)
                    )
                # A socket file left behind by a session host that has ended.
                self.assertIsNone(missing_requirement(str(program), control))


if __name__ == "__main__":
    unittest.main()
