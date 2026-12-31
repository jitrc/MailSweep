"""Scan folders whose SEARCH reply exceeds imaplib's default line limit.

Uses a local socket server so the real imapclient and imaplib code runs.
"""
from __future__ import annotations

import imaplib
import socketserver
import threading

import pytest
from imapclient import IMAPClient

from mailsweep.db.repository import AccountRepository, FolderRepository, MessageRepository
from mailsweep.db.schema import init_db
from mailsweep.models.account import Account
from mailsweep.models.folder import Folder
from mailsweep.workers import qt_scan_worker
from mailsweep.workers.qt_scan_worker import QtScanWorker

DEFAULT_LIMIT = 1_000_000
MESSAGE_SIZE = 10
FOLDERS = {
    "Big": range(100_000, 250_000),  # 150,000 UIDs: a SEARCH reply of about 1.05 MB
    "Small": range(1, 4),
}


class _Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        try:
            self._serve()
        except OSError:
            pass  # The client dropped the connection mid-reply

    def _serve(self) -> None:
        uids: range = range(0)
        self.wfile.write(b"* PREAUTH ready\r\n")
        for raw in self.rfile:
            tag, _, command = raw.decode().strip().partition(" ")
            words = command.split()
            verb = words[0].upper()
            if verb == "UID":
                verb = words[1].upper()

            if verb == "CAPABILITY":
                self.wfile.write(b"* CAPABILITY IMAP4rev1\r\n")
            elif verb == "EXAMINE":
                uids = FOLDERS[words[1].strip('"')]
                self.wfile.write(
                    f"* {len(uids)} EXISTS\r\n* OK [UIDVALIDITY 7] ok\r\n".encode()
                )
            elif verb == "SEARCH":
                self.wfile.write(f"* SEARCH {' '.join(map(str, uids))}\r\n".encode())
            elif verb == "FETCH":
                self.wfile.write("".join(
                    f"* {uid} FETCH (UID {uid} RFC822.SIZE {MESSAGE_SIZE})\r\n"
                    for uid in words[2].split(",")
                ).encode())
            elif verb == "LOGOUT":
                self.wfile.write(b"* BYE\r\n")
            self.wfile.write(f"{tag} OK done\r\n".encode())
            if verb == "LOGOUT":
                return


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


@pytest.fixture
def scan(monkeypatch):
    """Return a function that scans both folders and reports the outcome."""
    server = _Server(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    connections: list[IMAPClient] = []

    def fake_connect(_account: Account) -> IMAPClient:
        client = IMAPClient("127.0.0.1", port=server.server_address[1], ssl=False, timeout=10)
        connections.append(client)
        return client

    monkeypatch.setattr(qt_scan_worker, "connect", fake_connect)
    conn = init_db(":memory:")

    def run():
        account = AccountRepository(conn).upsert(
            Account(display_name="t", host="localhost", username="t")
        )
        folder_repo = FolderRepository(conn)
        folders = [
            folder_repo.upsert(Folder(account_id=account.id, name=name)) for name in FOLDERS
        ]
        worker = QtScanWorker(account, folders, folder_repo, MessageRepository(conn))
        errors: list[str] = []
        worker.error.connect(errors.append)
        worker.run()
        stats = {
            f.name: (f.message_count, f.total_size_bytes)
            for f in folder_repo.get_by_account(account.id)
        }
        return stats, errors, len(connections)

    yield run
    conn.close()
    server.shutdown()
    server.server_close()


def test_search_reply_over_default_limit_is_scanned(scan):
    stats, errors, connection_count = scan()

    assert errors == []
    assert stats == {"Big": (150_000, 1_500_000), "Small": (3, 30)}
    assert connection_count == 1


def test_failed_folder_does_not_break_the_next_one(scan, monkeypatch):
    monkeypatch.setattr(imaplib, "_MAXLINE", DEFAULT_LIMIT)

    stats, errors, connection_count = scan()

    assert len(errors) == 1
    assert "got more than 1000000 bytes" in errors[0]
    assert stats == {"Big": (0, 0), "Small": (3, 30)}
    assert connection_count == 2
