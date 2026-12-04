"""Opt-in, per-user Windows runtime. Never changes system PATH or installs globally."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
import uuid
import zipfile

from PyQt6.QtCore import QLockFile, QObject, pyqtSignal
from .https import open_url, network_error_message

PI_VERSION = '0.73.1'
NODE_VERSION = '22.23.5'
ASSETS = {
    'Node.js': ('https://nodejs.org/dist/v22.23.5/node-v22.23.5-win-x64.zip',
                '4a191082e9706866830379d577d2cc8a50c776fcd9436a8d061b063ed0d9a0e3'),
    'Git Bash': ('https://github.com/git-for-windows/git/releases/download/v2.56.1.windows.1/Git-2.56.1-64-bit.tar.bz2',
                 'd7d89e69855f00e73d957b513c49538a420c465c84b9d212cf1add400eecdf54'),
    'ripgrep': ('https://github.com/BurntSushi/ripgrep/releases/download/15.2.0/ripgrep-15.2.0-x86_64-pc-windows-msvc.zip',
                '71b2fef860abe467217a538ff31de02f5258807c0129f771846f87bd029aafc5'),
    'fd': ('https://github.com/sharkdp/fd/releases/download/v10.5.2/fd-v10.5.2-x86_64-pc-windows-msvc.zip',
           '7edac75ef96b7e9a01ebb251a21ee86ea365a09adcfb865f1ec3346a906153b6'),
}


def runtime_folder() -> Path:
    return Path(os.environ.get('LOCALAPPDATA', str(Path.home() / 'AppData/Local'))) / 'LANMessenger/ai-runtime/pi-0.73.1-node22-v1'


def runtime_setup_folder(target: Path) -> Path:
    identity = hashlib.sha256(os.fsencode(target.name)).hexdigest()[:12]
    return target.with_name('setup-' + identity)


def managed_shell(root: Path | None = None) -> Path:
    root = root or runtime_folder()
    for relative in ('git/bin/bash.exe', 'git/usr/bin/bash.exe'):
        candidate = root / relative
        if candidate.is_file():
            return candidate
    return root / 'git/bin/bash.exe'


def runtime_complete(root: Path) -> bool:
    files = ('ready', 'node/node.exe', 'node_modules/@mariozechner/pi-coding-agent/dist/cli.js',
             'node_modules/@mariozechner/pi-coding-agent/dist/index.js', 'tools/rg.exe', 'tools/fd.exe')
    return all((root / name).is_file() for name in files) and managed_shell(root).is_file()


def supported() -> bool:
    return sys.platform == 'win32' and platform.machine().lower() in ('amd64', 'x86_64')


class InstallCancelled(Exception):
    pass


def check_cancel(cancel):
    if cancel.is_set():
        raise InstallCancelled('Установка отменена. Можно попробовать снова.')


def download(url: str, target: Path, sha256: str, progress, cancel):
    check_cancel(cancel)
    digest = hashlib.sha256()
    request = urllib.request.Request(url, headers={'User-Agent': 'LANMessenger-runtime-installer'})
    deadline = time.monotonic() + 300
    with open_url(request, timeout=5) as response, target.open('wb') as output:
        total = int(response.headers.get('Content-Length', 0))
        size = 0
        while True:
            check_cancel(cancel)
            if time.monotonic() > deadline:
                raise ValueError('Время загрузки истекло. Повторите установку.')
            chunk = getattr(response, 'read1', response.read)(256 * 1024)
            if not chunk:
                break
            output.write(chunk)
            digest.update(chunk)
            size += len(chunk)
            if size > 512 * 1024 * 1024:
                raise ValueError('Слишком большой файл компонентов ИИ')
            progress(size, total)
    check_cancel(cancel)
    if digest.hexdigest() != sha256:
        target.unlink(missing_ok=True)
        raise ValueError('SHA256 не совпадает: загруженный файл не будет запущен. Повторите установку.')


def extract_zip(archive: Path, destination: Path, cancel):
    destination.mkdir(parents=True, exist_ok=True)
    root = destination.resolve()
    with zipfile.ZipFile(archive) as z:
        total = 0
        for entry in z.infolist():
            check_cancel(cancel)
            name = entry.filename.replace('\\', '/')
            path = PurePosixPath(name)
            if (path.is_absolute() or '..' in path.parts or ':' in name
                    or stat.S_ISLNK(entry.external_attr >> 16)
                    or not (root / name).resolve().is_relative_to(root)):
                raise ValueError('Небезопасный путь в архиве компонентов ИИ')
            total += entry.file_size
            if total > 2 * 1024**3:
                raise ValueError('Слишком большой распакованный архив')
            z.extract(entry, root)


def extract_tar(archive: Path, destination: Path, cancel):
    """Materialize files/hardlinks; MSYS virtual /dev links are not Windows files."""
    destination.mkdir(parents=True, exist_ok=True)
    root = destination.resolve()
    total = 0
    with tarfile.open(archive) as tar:
        for entry in tar:
            check_cancel(cancel)
            name = entry.name.replace('\\', '/')
            path = PurePosixPath(name)
            if path.is_absolute() or '..' in path.parts or ':' in name or not (root / name).resolve().is_relative_to(root):
                raise ValueError('Небезопасный путь в архиве Git Bash')
            if entry.issym():
                continue
            if entry.isdir():
                (root / name).mkdir(parents=True, exist_ok=True)
            elif entry.isfile() or entry.islnk():
                if entry.islnk() and (PurePosixPath(entry.linkname).is_absolute() or '..' in PurePosixPath(entry.linkname).parts or ':' in entry.linkname):
                    raise ValueError('Небезопасная ссылка в архиве Git Bash')
                output = root / name
                output.parent.mkdir(parents=True, exist_ok=True)
                with tar.extractfile(entry) as source, output.open('wb') as dest:
                    while chunk := source.read(256 * 1024):
                        check_cancel(cancel)
                        total += len(chunk)
                        if total > 2 * 1024**3:
                            raise ValueError('Слишком большой распакованный архив')
                        dest.write(chunk)
            else:
                raise ValueError('Недопустимый файл в архиве Git Bash')


def run_hidden(args, cwd: Path, env: dict, cancel, timeout=600, *, label='Установка компонентов ИИ'):
    """Bounded process with cancellation; no shell or visible console windows."""
    check_cancel(cancel)
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == 'win32' else 0
    with tempfile.TemporaryFile() as output:
        process = subprocess.Popen(args, cwd=cwd, env=env, stdout=output,
                                   stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                   creationflags=flags)
        deadline = time.monotonic() + timeout
        try:
            while (exit_code := process.poll()) is None:
                check_cancel(cancel)
                if time.monotonic() > deadline:
                    raise ValueError(f'{label}: время ожидания истекло. Можно продолжить установку.')
                cancel.wait(.1)
            check_cancel(cancel)
            if exit_code != 0:
                output.seek(max(0, output.seek(0, os.SEEK_END) - 16384))
                tail = output.read().decode('utf-8', 'replace')
                codes = re.findall(r'(?im)^[ \t]*npm (?:err!|error) code ([A-Z][A-Z0-9_]{1,63})[ \t\r]*$', tail)
                code = codes[-1].upper() if codes else ''
                detail = f' npm сообщил {code}.' if code else ''
                if code in ('ECONNRESET', 'ECONNREFUSED', 'EHOSTUNREACH', 'ENETUNREACH', 'ENOTFOUND', 'EAI_AGAIN', 'ETIMEDOUT'):
                    detail += ' Проверьте доступ к registry.npmjs.org.'
                elif code == 'ENOTCACHED':
                    detail += ' npm работает без сети, а пакет отсутствует в кэше.'
                elif code in ('SELF_SIGNED_CERT_IN_CHAIN', 'UNABLE_TO_VERIFY_LEAF_SIGNATURE', 'CERT_HAS_EXPIRED'):
                    detail += ' Проверьте системное доверие HTTPS-сертификату и время Windows.'
                elif code in ('EACCES', 'EPERM', 'EBUSY', 'ENOSPC'):
                    detail += ' Проверьте доступ к папке установки и свободное место.'
                raise ValueError(f'{label}: процесс завершился с кодом {exit_code}.{detail} Можно продолжить установку.')
        finally:
            if process.poll() is None:
                if sys.platform == 'win32':
                    subprocess.run(['taskkill', '/F', '/T', '/PID', str(process.pid)],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   creationflags=flags, timeout=10)
                else:
                    process.kill()
                process.wait(timeout=10)


def runtime_environment() -> dict:
    root = runtime_folder()
    if not (root / 'node/node.exe').is_file():
        return {}
    paths = [root / 'node', root / 'tools', root / 'git/bin', root / 'git/usr/bin', root / 'git/cmd']
    return {'PATH': os.pathsep.join([*(str(p) for p in paths), os.environ.get('PATH', '')]),
            'NODE_USE_SYSTEM_CA': '1'}


def checkpoint_matches(marker: Path, value: str, *files: Path) -> bool:
    try:
        return all(file.is_file() for file in files) and marker.read_text(encoding='utf-8') == value
    except (OSError, UnicodeError):
        return False


def write_checkpoint(marker: Path, value: str):
    temporary = marker.with_name(marker.name + '.tmp')
    temporary.write_text(value, encoding='utf-8')
    temporary.replace(marker)


def replace_component(prepared: Path, destination: Path, scratch: Path):
    if destination.resolve() != destination:
        raise ValueError('Папка компонентов ИИ перенаправлена. Выберите локальную папку установки.')
    previous = scratch / 'previous'
    if destination.exists():
        destination.rename(previous)
    try:
        prepared.rename(destination)
    except OSError:
        if previous.exists():
            previous.rename(destination)
        raise


def install_assets(work: Path, stage: Path, progress, cancel):
    node = stage / 'node'
    tools = stage / 'tools'
    components = {
        'Node.js': (node / 'node.exe', node / 'node_modules/npm/bin/npm-cli.js'),
        'Git Bash': (managed_shell(stage),),
        'ripgrep': (tools / 'rg.exe',),
        'fd': (tools / 'fd.exe',),
    }
    for number, (label, (url, digest)) in enumerate(ASSETS.items()):
        check_cancel(cancel)
        marker = work / 'checks' / label
        if checkpoint_matches(marker, digest, *components[label]):
            progress(f'{label} уже подготовлен.', (number + 1) * 18)
            continue
        marker.unlink(missing_ok=True)
        with tempfile.TemporaryDirectory(prefix='asset-', dir=work, ignore_cleanup_errors=True) as temp:
            scratch = Path(temp)
            archive = scratch / url.rsplit('/', 1)[-1]

            def report(size, total):
                fraction = size / total if total else 0
                suffix = f' из {total // 1048576} МБ' if total else ''
                progress(f'Загрузка {label}: {size // 1048576} МБ{suffix}', int(number * 18 + fraction * 17))

            download(url, archive, digest, report, cancel)
            progress(f'Распаковка {label}…', number * 18 + 17)
            extracted = scratch / 'extracted'
            if label == 'Git Bash':
                extract_tar(archive, extracted, cancel)
                replace_component(extracted, stage / 'git', scratch)
                components[label] = (managed_shell(stage),)
            else:
                extract_zip(archive, extracted, cancel)
                if label == 'Node.js':
                    replace_component(extracted / f'node-v{NODE_VERSION}-win-x64', node, scratch)
                else:
                    # Keep the license/readme beside each tool.
                    tools.mkdir(exist_ok=True)
                    if tools.resolve() != tools:
                        raise ValueError('Папка инструментов ИИ перенаправлена.')
                    for item in next(extracted.iterdir()).iterdir():
                        if item.is_file():
                            destination = tools / (item.name if item.suffix == '.exe' else label + '-' + item.name)
                            if destination.resolve() != destination:
                                raise ValueError('Файл инструмента ИИ перенаправлен.')
                            shutil.copy2(item, destination)
            if not all(file.is_file() for file in components[label]):
                raise ValueError(f'{label}: в распакованном компоненте отсутствуют обязательные файлы.')
            write_checkpoint(marker, digest)


def install_pi(work: Path, stage: Path, progress, cancel):
    env = dict(os.environ)
    env['NODE_USE_SYSTEM_CA'] = '1'
    env['PATH'] = os.pathsep.join([str(stage / p) for p in ('node', 'tools', 'git/bin', 'git/usr/bin', 'git/cmd')] + [env.get('PATH', '')])
    # Do not inherit developer global npm configuration or install scripts.
    env['npm_config_cache'] = str(work / 'npm-cache')
    for kind in ('user', 'global'):
        npm_config = work / f'npm-{kind}.npmrc'
        npm_config.write_text('', encoding='utf-8')
        env[f'npm_config_{kind}config'] = str(npm_config)
    cli = stage / 'node_modules/@mariozechner/pi-coding-agent/dist/cli.js'
    index = cli.with_name('index.js')
    node = stage / 'node/node.exe'
    marker = work / 'checks' / 'Pi'
    if not checkpoint_matches(marker, PI_VERSION, cli, index):
        marker.unlink(missing_ok=True)
        progress('Установка локального агента Pi…', 76)
        run_hidden([str(node), str(stage / 'node/node_modules/npm/bin/npm-cli.js'),
                    'install', '--prefix', str(stage), '--registry=https://registry.npmjs.org',
                    '--ignore-scripts', '--omit=optional', '--no-audit', '--no-fund',
                    '--save-exact', f'@mariozechner/pi-coding-agent@{PI_VERSION}'], work, env, cancel,
                   label='Установка Pi')
        if not cli.is_file() or not index.is_file():
            raise ValueError('npm завершился успешно, но файлы Pi отсутствуют. Можно продолжить установку.')
        write_checkpoint(marker, PI_VERSION)
    else:
        progress('Pi уже установлен. Проверяем запуск…', 76)
    progress('Проверка компонентов…', 94)
    env['PI_CODING_AGENT_DIR'] = str(work / 'check-data')
    env['PI_OFFLINE'] = '1'
    try:
        run_hidden([str(node), str(cli), '--version'], work, env, cancel, 45, label='Проверка запуска Pi')
    except (OSError, ValueError):
        marker.unlink(missing_ok=True)
        raise
    try:
        run_hidden([str(managed_shell(stage)), '-c', 'printf runtime-ok'], work, env, cancel, 30, label='Проверка Git Bash')
    except (OSError, ValueError):
        (work / 'checks' / 'Git Bash').unlink(missing_ok=True)
        raise


def install_runtime(progress, cancel, target: Path | None = None):
    if not supported():
        raise ValueError('Автоматическая установка доступна в Windows x64. На этой системе настройте Pi вручную.')
    target = target or runtime_folder()
    target.parent.mkdir(parents=True, exist_ok=True)
    target = target.parent.resolve() / target.name
    lock = QLockFile(str(target.parent / 'install.lock'))
    lock.setStaleLockTime(0)
    if not lock.tryLock(0):
        raise ValueError('Компоненты ИИ уже устанавливаются в другом окне мессенджера.')
    try:
        check_cancel(cancel)
        backup = target.with_name(target.name + '-previous')
        work = runtime_setup_folder(target)
        stage = work / 'runtime'
        if any(path.resolve() != path for path in (target, backup, work, stage, work / 'checks')):
            raise ValueError('Не удалось использовать перенаправленную папку установки компонентов ИИ.')
        # Recover an activation interrupted between the two directory renames.
        if backup.exists() and not target.exists():
            backup.rename(target)
        elif backup.exists() and not runtime_complete(target) and runtime_complete(backup):
            damaged = target.with_name(target.name + '-damaged-' + uuid.uuid4().hex)
            target.rename(damaged)
            try:
                backup.rename(target)
            except OSError:
                damaged.rename(target)
                raise
            shutil.rmtree(damaged, ignore_errors=True)
        if runtime_complete(target):
            if backup.exists():
                shutil.rmtree(backup, ignore_errors=True)
            shutil.rmtree(work, ignore_errors=True)
            progress('Компоненты ИИ уже установлены.', 100)
            return
        if backup.exists():
            shutil.rmtree(backup)
        stage.mkdir(parents=True, exist_ok=True)
        (work / 'checks').mkdir(exist_ok=True)
        install_assets(work, stage, progress, cancel)
        install_pi(work, stage, progress, cancel)
        check_cancel(cancel)
        write_checkpoint(stage / 'ready', PI_VERSION)
        if target.exists():
            target.rename(backup)
        try:
            stage.rename(target)
        except OSError:
            if backup.exists():
                backup.rename(target)
            raise
        if backup.exists():
            shutil.rmtree(backup, ignore_errors=True)
        shutil.rmtree(work, ignore_errors=True)
        progress('Компоненты ИИ установлены. Настройте подключение и отправьте сообщение.', 100)
    finally:
        lock.unlock()


class RuntimeInstaller(QObject):
    progress = pyqtSignal(str, int)
    succeeded = pyqtSignal()
    failed = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.cancel_event = threading.Event()
        self.thread = None

    def start(self):
        if not self.isRunning():
            self.thread = threading.Thread(target=self.run, daemon=True)
            self.thread.start()

    def isRunning(self):
        return self.thread is not None and self.thread.is_alive()

    def wait(self, milliseconds=None):
        if self.thread:
            self.thread.join(None if milliseconds is None else milliseconds / 1000)
        return not self.isRunning()

    def _notify(self, signal, *args):
        try:
            signal.emit(*args)
        except RuntimeError:
            pass

    def cancel(self):
        self.cancel_event.set()

    def run(self):
        try:
            install_runtime(lambda *args: self._notify(self.progress, *args), self.cancel_event)
        except Exception as exc:
            self._notify(self.failed, network_error_message(exc))
        else:
            self._notify(self.succeeded)
