"""Processes forked for downloads must not keep the browser's connections open."""

import socket
import sys
import time

import pytest

import ytdl

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the app forks on Linux only")


@pytest.fixture
def connection():
    with socket.create_server(("127.0.0.1", 0)) as server:
        browser = socket.create_connection(server.getsockname(), timeout=5)
        ours, _ = server.accept()
        yield browser, ours
        browser.close()
        ours.close()


def test_the_queue_manager_does_not_hold_connections(connection):
    browser, ours = connection
    manager = ytdl._MP_CTX.Manager()
    try:
        ours.close()
        assert browser.recv(1) == b"", "the browser never learns that the connection closed"
        queue = manager.Queue()
        queue.put("still works")
        assert queue.get(timeout=5) == "still works"
    finally:
        manager.shutdown()


def test_a_running_download_does_not_hold_connections_and_can_report(connection):
    browser, ours = connection
    manager = ytdl._MP_CTX.Manager()
    queue = manager.Queue()

    def work():
        queue.put("started")
        time.sleep(30)

    process = ytdl._MP_CTX.Process(target=work)
    process.start()
    try:
        assert queue.get(timeout=5) == "started"
        ours.close()
        assert browser.recv(1) == b""
    finally:
        process.kill()
        process.join()
        manager.shutdown()
