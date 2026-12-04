"""Private runtime installation: integrity, extraction, cancellation and discovery."""
import hashlib
import os
from pathlib import Path
import tempfile
import threading
import tarfile
import io
import unittest
import sys
import time
from unittest.mock import patch
import zipfile

from app.core import ai_installer as installer
from app.core.ai import runtime_command, prepare_environment


class InstallerTests(unittest.TestCase):
    def test_slow_continuous_download_can_be_cancelled(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        finished = threading.Event()

        class SlowHandler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                try:
                    while not finished.wait(.03):
                        self.wfile.write(b'x'); self.wfile.flush()
                except OSError:
                    pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), SlowHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        cancel = threading.Event()
        timer = threading.Timer(.2, cancel.set); timer.start()
        try:
            with tempfile.TemporaryDirectory() as root:
                started = time.monotonic()
                with self.assertRaises(installer.InstallCancelled):
                    installer.download(f'http://127.0.0.1:{server.server_port}', Path(root, 'download'), '', lambda *_: None, cancel)
                self.assertLess(time.monotonic() - started, 1.5)
        finally:
            finished.set(); timer.cancel(); server.shutdown(); server.server_close(); thread.join(2)

    def test_installer_wait_is_bounded_and_worker_can_finish_after_cancellation(self):
        with patch.object(installer, 'install_runtime', side_effect=lambda _progress, cancel: cancel.wait(5)):
            worker = installer.RuntimeInstaller()
            worker.start()
            self.assertFalse(worker.wait(20))
            worker.cancel()
            self.assertTrue(worker.wait(500))

    def test_download_checks_hash(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder, 'source'); source.write_bytes(b'payload')
            target = Path(folder, 'target')
            installer.download(source.as_uri(), target, hashlib.sha256(b'payload').hexdigest(), lambda *_: None, threading.Event())
            self.assertEqual(target.read_bytes(), b'payload')
            with self.assertRaisesRegex(ValueError, 'SHA256'):
                installer.download(source.as_uri(), target, '0'*64, lambda *_: None, threading.Event())

    def test_cancelled_download_does_not_install(self):
        with tempfile.TemporaryDirectory() as folder:
            cancel = threading.Event(); cancel.set()
            with self.assertRaises(installer.InstallCancelled):
                installer.download('https://invalid.example', Path(folder, 'out'), '', lambda *_: None, cancel)

    def test_cancel_stops_running_hidden_process(self):
        with tempfile.TemporaryDirectory() as folder:
            cancel = threading.Event()
            timer = threading.Timer(.5, cancel.set)
            timer.start()
            started = time.monotonic()
            try:
                with self.assertRaises(installer.InstallCancelled):
                    installer.run_hidden([sys.executable, '-c', 'import time; time.sleep(30)'], Path(folder), dict(os.environ), cancel)
                self.assertLess(time.monotonic() - started, 5)
            finally:
                timer.cancel()

    def test_zip_rejects_escape_and_symlink(self):
        with tempfile.TemporaryDirectory() as folder:
            archive = Path(folder, 'bad.zip')
            for name in ('../escape', '/absolute', 'C:/escape', 'a:stream', 'a\\..\\escape'):
                with zipfile.ZipFile(archive, 'w') as z: z.writestr(name, b'bad')
                with self.assertRaises(ValueError):
                    installer.extract_zip(archive, Path(folder, 'out'), threading.Event())
            with zipfile.ZipFile(archive, 'w') as z:
                info = zipfile.ZipInfo('link'); info.external_attr = 0o120777 << 16
                z.writestr(info, '../escape')
            with self.assertRaises(ValueError):
                installer.extract_zip(archive, Path(folder, 'out'), threading.Event())

    def test_managed_node_and_shell_work_without_system_path(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder, 'runtime')
            for name in ('node/node.exe', 'git/bin/bash.exe', 'node_modules/@mariozechner/pi-coding-agent/dist/cli.js', 'node_modules/@mariozechner/pi-coding-agent/dist/index.js'):
                p = root / name; p.parent.mkdir(parents=True, exist_ok=True); p.touch()
            data = Path(folder, 'data'); data.mkdir()
            with patch.object(installer, 'runtime_folder', return_value=root), patch('shutil.which', return_value=None):
                node, args, _ = runtime_command()
                self.assertEqual(node, str(root / 'node/node.exe'))
                env = prepare_environment(data, {'provider':'openai'}, '')
                self.assertIn(str(root / 'node'), env['PATH'])
                self.assertEqual(env['NODE_USE_SYSTEM_CA'],'1')
                import json
                self.assertEqual(json.loads((data / 'pi/settings.json').read_text())['shellPath'], str(root / 'git/bin/bash.exe'))

    def test_tar_materializes_hardlinks_without_creating_virtual_symlinks(self):
        with tempfile.TemporaryDirectory() as folder:
            archive = Path(folder, 'git.tar.bz2')
            with tarfile.open(archive, 'w:bz2') as tar:
                file = tarfile.TarInfo('usr/bin/bash.exe'); file.size = 4; tar.addfile(file, io.BytesIO(b'bash'))
                link = tarfile.TarInfo('bin/bash.exe'); link.type=tarfile.LNKTYPE; link.linkname='usr/bin/bash.exe'; tar.addfile(link)
                dev = tarfile.TarInfo('dev/fd'); dev.type=tarfile.SYMTYPE; dev.linkname='/proc/self/fd'; tar.addfile(dev)
            out = Path(folder, 'out')
            installer.extract_tar(archive, out, threading.Event())
            self.assertEqual((out/'bin/bash.exe').read_bytes(), b'bash')
            self.assertFalse((out/'dev/fd').exists())
            with tarfile.open(archive, 'w:bz2') as tar:
                bad = tarfile.TarInfo('../escape'); bad.size = 1; tar.addfile(bad, io.BytesIO(b'x'))
            with self.assertRaises(ValueError):
                installer.extract_tar(archive, out, threading.Event())

    def test_incomplete_ready_marker_does_not_skip_repair_or_damage_old_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder,'runtime'); root.mkdir(); (root/'ready').write_text('0.73.1')
            (root/'keep').write_text('old')
            with patch.object(installer, 'supported', return_value=True), patch.object(installer, 'download', side_effect=OSError('network')) as load:
                with self.assertRaises(OSError):
                    installer.install_runtime(lambda *_:None, threading.Event(), root)
                self.assertTrue(load.called)
            self.assertEqual((root/'keep').read_text(), 'old')

    def test_interrupted_activation_recovers_backup_before_network(self):
        with tempfile.TemporaryDirectory() as folder:
            target=Path(folder,'runtime'); backup=Path(folder,'runtime-previous')
            for name in ('ready','node/node.exe','node_modules/@mariozechner/pi-coding-agent/dist/cli.js','node_modules/@mariozechner/pi-coding-agent/dist/index.js','git/bin/bash.exe','tools/rg.exe','tools/fd.exe'):
                file=backup/name; file.parent.mkdir(parents=True,exist_ok=True); file.touch()
            with patch.object(installer,'supported',return_value=True), patch.object(installer,'download',side_effect=AssertionError('No network needed')):
                installer.install_runtime(lambda *_:None,threading.Event(),target)
            self.assertTrue(installer.runtime_complete(target))
            self.assertFalse(backup.exists())

    def test_successful_activation_is_not_reported_as_failed_when_cleanup_is_blocked(self):
        real_temporary_directory = tempfile.TemporaryDirectory
        with real_temporary_directory() as folder:
            target = Path(folder, "runtime")
            events = []

            def fixture_extract(archive, destination, _cancel):
                if archive.name.endswith("win-x64.zip"):
                    node = f"node-v{installer.NODE_VERSION}-win-x64"
                    files = [f"{node}/node.exe", f"{node}/node_modules/npm/bin/npm-cli.js"]
                else:
                    files = ["package/rg.exe" if "ripgrep" in archive.name else "package/fd.exe"]
                for name in files:
                    file = destination / name
                    file.parent.mkdir(parents=True, exist_ok=True)
                    file.touch()

            def fixture_extract_git(_archive, destination, _cancel):
                shell = destination / "bin/bash.exe"
                shell.parent.mkdir(parents=True)
                shell.touch()

            def fixture_run(_args, _cwd, env, _cancel, _timeout=600, **_kwargs):
                stage = Path(env["npm_config_cache"]).parent / "runtime"
                pi = stage / "node_modules/@mariozechner/pi-coding-agent/dist"
                pi.mkdir(parents=True, exist_ok=True)
                for filename in ("cli.js", "index.js"):
                    (pi / filename).touch()

            def fixture_cleanup(_name, ignore_errors=False, **_kwargs):
                if not ignore_errors:
                    raise OSError(145, "Temporary npm cache is still in use")

            with (patch.object(installer, "supported", return_value=True),
                  patch.object(installer, "download"),
                  patch.object(installer, "extract_zip", side_effect=fixture_extract),
                  patch.object(installer, "extract_tar", side_effect=fixture_extract_git),
                  patch.object(installer, "run_hidden", side_effect=fixture_run),
                  patch.object(real_temporary_directory, "_rmtree", side_effect=fixture_cleanup)):
                installer.install_runtime(lambda message, percent: events.append(percent), threading.Event(), target)
            self.assertTrue(installer.runtime_complete(target))
            self.assertEqual(events[-1], 100)

    def test_retry_after_pi_failure_reuses_all_verified_components(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder, "runtime")
            events, npm_attempts = [], []

            def put(destination, name):
                path = destination / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"checked component")

            def unzip(archive, destination, _cancel):
                if archive.name.startswith("node-"):
                    node = destination / f"node-v{installer.NODE_VERSION}-win-x64"
                    put(node, "node.exe")
                    put(node, "node_modules/npm/bin/npm-cli.js")
                else:
                    put(destination / "package", "rg.exe" if "ripgrep" in archive.name else "fd.exe")

            def untar(_archive, destination, _cancel):
                put(destination, "bin/bash.exe")

            def run(args, cwd, env, _cancel, _timeout=600, **_kwargs):
                if "install" not in args:
                    return
                npm_attempts.append(cwd)
                stage = Path(args[args.index("--prefix") + 1])
                cache = Path(env["npm_config_cache"])
                if len(npm_attempts) == 1:
                    put(cache, "keep-on-retry")
                    raise ValueError("npm failed")
                self.assertTrue((cache / "keep-on-retry").is_file())
                put(stage, "node_modules/@mariozechner/pi-coding-agent/dist/cli.js")
                put(stage, "node_modules/@mariozechner/pi-coding-agent/dist/index.js")

            report = lambda message, percent: events.append((message, percent))
            with (patch.object(installer, "supported", return_value=True),
                  patch.object(installer, "download") as download,
                  patch.object(installer, "extract_zip", side_effect=unzip),
                  patch.object(installer, "extract_tar", side_effect=untar),
                  patch.object(installer, "run_hidden", side_effect=run)):
                with self.assertRaisesRegex(ValueError, "npm failed"):
                    installer.install_runtime(report, threading.Event(), target)
                self.assertFalse(target.exists())
                self.assertEqual(download.call_count, len(installer.ASSETS))
                installer.install_runtime(report, threading.Event(), target)
                self.assertEqual(download.call_count, len(installer.ASSETS))
                self.assertEqual(npm_attempts[0], npm_attempts[1])
            self.assertTrue(installer.runtime_complete(target))
            self.assertTrue(any("Node.js" in message and "уже" in message for message, _ in events))
            self.assertEqual(events[-1][1], 100)

    def test_child_diagnostics_distinguish_success_and_npm_network_error(self):
        with tempfile.TemporaryDirectory() as root:
            env = dict(os.environ)
            installer.run_hidden([sys.executable, "-c", "print('npm error code 0')"], Path(root), env, threading.Event())
            with self.assertRaisesRegex(ValueError, r"Pi.*7.*ECONNRESET"):
                installer.run_hidden([sys.executable, "-c", "print('npm error code ECONNRESET'); raise SystemExit(7)"],
                                     Path(root), env, threading.Event(), label="Установка Pi")


if __name__ == '__main__': unittest.main()
