"""Processes forked for downloads must not keep the browser's connections open."""

import socket
import sys
import time

import pytest

import download_process

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the app forks on Linux only")


@pytest.fixture
def connection():
    with socket.create_server(("127.0.0.1", 0)) as server:
        browser = socket.create_connection(server.getsockname(), timeout=5)
        ours, _ = server.accept()
        yield browser, ours
        browser.close()
        ours.close()


def test_a_running_download_does_not_hold_connections_and_can_report(connection):
    browser, ours = connection
    reports = download_process._StatusPipe()

    def work():
        reports.put("started")
        time.sleep(30)

    process = download_process._MP_CTX.Process(target=work)
    process.start()
    reports.process_started()
    try:
        assert reports.get() == "started"
        ours.close()
        assert browser.recv(1) == b""
    finally:
        process.kill()
        process.join()
