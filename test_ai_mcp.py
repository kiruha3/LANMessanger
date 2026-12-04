import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt6.QtCore import QCoreApplication, QProcess

from app.core.ai_mcp import FilesPlugin, McpStdioClient, load_files_plugin

APP = QCoreApplication.instance() or QCoreApplication([])


def wait_for(predicate, timeout=7):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        APP.processEvents()
        if predicate():
            return
        time.sleep(.01)
    raise AssertionError("MCP did not reach expected state")


def close_client(client):
    client.close()
    wait_for(lambda: all(process.state() == QProcess.ProcessState.NotRunning
                         for process in client.findChildren(QProcess)))


FIXTURE = '''
import json, sys
for line in sys.stdin:
    message = json.loads(line)
    method = message['method']
    if 'id' not in message:
        continue
    if method == 'initialize':
        result = {'protocolVersion': '2025-06-18', 'capabilities': {'tools': {}}}
    elif method == 'tools/list':
        if not message['params']:
            result = {'tools': [{'name': 'blocked'}], 'nextCursor': 'next'}
        else:
            result = {'tools': [{'name': 'list_directory', 'inputSchema': {'type': 'object',
                       'properties': {'path': {'type': 'string'}}, 'required': ['path']}}]}
    else:
        result = {'content': [{'type': 'text', 'text': 'Файл: marker.txt'}]}
    packet = (json.dumps({'jsonrpc': '2.0', 'id': message['id'], 'result': result}, ensure_ascii=False) + '\\n').encode()
    for offset in range(0, len(packet), 11):
        sys.stdout.buffer.write(packet[offset:offset+11])
        sys.stdout.buffer.flush()
'''


class McpStdioTests(unittest.TestCase):
    def test_discovers_paginated_tools_and_only_lists_within_granted_folder(self):
        with tempfile.TemporaryDirectory() as root:
            base = Path(root)
            directory = base / "allowed"
            directory.mkdir()
            script = base / "mcp_fixture.py"
            script.write_text(FIXTURE, encoding="utf-8")
            grant = FilesPlugin(sys.executable, str(script), str(directory), "fixture")
            client = McpStdioClient()
            try:
                client.connect_plugin(grant)
                wait_for(lambda: client.status == "ready")
                self.assertEqual(client.tools, ("blocked", "list_directory"))
                replies = []
                client.list_directory(grant, "..", "chat", replies.append)
                self.assertTrue(replies[0].get("error"))
                client.list_directory(grant, ".", "chat", replies.append)
                wait_for(lambda: len(replies) == 2)
                self.assertEqual(replies[1], {"text": "Файл: marker.txt"})
            finally:
                close_client(client)

    @unittest.skipUnless(os.environ.get("LANMESSENGER_TEST_FILES_MCP"), "real external Files package not configured")
    def test_real_files_package_reports_the_granted_folder(self):
        with tempfile.TemporaryDirectory() as root:
            Path(root, "control.txt").write_text("Fixture", encoding="utf-8")
            grant = load_files_plugin(os.environ["LANMESSENGER_TEST_FILES_MCP"], root)
            client = McpStdioClient()
            try:
                results = []
                client.list_directory(grant, ".", "chat", results.append)
                wait_for(lambda: bool(results))
                self.assertEqual(client.status, "ready", client.detail)
                self.assertIn("control.txt", results[0].get("text", ""))
            finally:
                close_client(client)


if __name__ == "__main__":
    unittest.main()
