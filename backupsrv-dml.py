#!/usr/bin/env python3
"""Restore only missing, unprivileged program files from the original 17.0.30924 RPM tree."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import stat
import subprocess
import sys
import tempfile


STAGE = Path('/root/BackupSrv-files.sHxdtD')
STOCK = STAGE / 'core-root.7nJSOa/usr/lib/Acronis'
LIVE = Path('/usr/lib/Acronis')
EXPECTED_MANIFEST = 'b98a9c37aea2a35bdf3e29e30fab92339a599a0665a1f79c790ffd6ded377320'
PRIVILEGED_HELPER = 'BackupAndRecovery/Common/check_passwd'


def digest(path):
    with path.open('rb') as stream:
        value = hashlib.sha256()
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(block)
    return value.hexdigest()


def manifest(source):
    if source.resolve(strict=True) != source:
        raise ValueError('Ожидался исходный каталог core-root без символических ссылок.')
    files = []
    fingerprint = hashlib.sha256()
    for path in sorted(source.rglob('*')):
        relative = path.relative_to(source).as_posix()
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            continue
        if not stat.S_ISREG(mode):
            raise ValueError('Неожиданный тип исходного файла: ' + relative)
        if relative == PRIVILEGED_HELPER:
            continue
        permissions = stat.S_IMODE(mode)
        if permissions not in (0o644, 0o755):
            raise ValueError('Неожиданные права исходного файла: ' + relative)
        checksum = digest(path)
        fingerprint.update(('%s\0%o\0%s\n' % (relative, permissions, checksum)).encode('utf-8'))
        files.append((relative, permissions, checksum))
    return files, fingerprint.hexdigest()


def verify_parents(path, boundary):
    for directory in (path.parent, *path.parent.parents):
        if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
            raise ValueError('Нештатный родительский каталог: ' + str(directory))
        if directory == boundary:
            return
    raise ValueError('Путь за пределами каталога восстановления: ' + str(path))


def append_receipt(stream, kind, path, checksum=None):
    stream.write(json.dumps([kind, str(path), checksum], ensure_ascii=False) + '\n')
    stream.flush()
    os.fsync(stream.fileno())


def restore(source, live, stage):
    records, signature = manifest(source)
    if signature != EXPECTED_MANIFEST:
        raise ValueError('Состав или содержимое core-root отличается от исходных RPM 17.0.30924. Проверьте путь.')
    if live.parent.resolve(strict=True) != live.parent:
        raise ValueError('Нестандартный системный путь ' + str(live.parent))
    missing, differences, present, folders = [], [], 0, set()
    for relative, mode, checksum in records:
        target = live / relative
        verify_parents(target, live.parent)
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise ValueError('Нештатный тип рабочего файла: ' + str(target))
        if target.is_file():
            if digest(target) == checksum:
                present += 1
            else:
                differences.append(relative)
            continue
        missing.append((relative, mode, checksum))
        for folder in target.parents:
            if folder == live.parent or folder.exists():
                break
            folders.add(folder)

    size = sum((source / relative).stat().st_size for relative, _, _ in missing)
    free = shutil.disk_usage(live if live.exists() else live.parent).free
    if free < size + 8 * 1024 * 1024 and missing:
        raise ValueError('Для программных файлов недостаточно места, требуется %d МиБ.' % ((size >> 20) + 8))
    journal = Path(tempfile.mkdtemp(prefix='core-programs.', dir=str(stage)))
    planned = {
        'confirmed_source': signature,
        'missing': missing,
        'new_directories': [str(path) for path in sorted(folders)],
        'preserved_differences': differences,
    }
    with (journal / 'before.json').open('x') as out:
        json.dump(planned, out, ensure_ascii=False)
        out.flush()
        os.fsync(out.fileno())
    print('Журнал восстановления: ' + str(journal), flush=True)
    copied = 0
    with (journal / 'created.jsonl').open('x') as out:
        for folder in sorted(folders, key=lambda p: (len(p.parts), str(p))):
            verify_parents(folder, live.parent)
            folder.mkdir(mode=0o755)
            append_receipt(out, 'directory', folder)
        for relative, mode, checksum in missing:
            target = live / relative
            verify_parents(target, live.parent)
            with tempfile.NamedTemporaryFile(dir=str(target.parent), prefix='.cb-restore-') as staged:
                with (source / relative).open('rb') as origin:
                    shutil.copyfileobj(origin, staged, 1024 * 1024)
                staged.flush()
                if digest(Path(staged.name)) != checksum:
                    raise ValueError('Контрольная сумма перед публикацией отличается: ' + relative)
                os.fchmod(staged.fileno(), mode)
                os.utime(staged.fileno(), ns=((source / relative).stat().st_mtime_ns,) * 2)
                os.fsync(staged.fileno())
                # link fails if another process created the destination after preflight.
                os.link(staged.name, str(target))
                append_receipt(out, 'file', target, checksum)
                copied += 1
                if copied % 500 == 0:
                    print('Добавлено файлов: %d из %d.' % (copied, len(missing)), flush=True)
    print('Программные файлы: добавлено %d, совпало %d, сохранено отличающихся %d.' %
          (copied, present, len(differences)))
    for relative in differences[:8]:
        print('Сохранена существующая версия: ' + relative)


def main():
    if sys.argv[1:] not in (['files'], ['dml']):
        raise ValueError('Использование: python3 backupsrv-return-files.py files | dml')
    if os.geteuid() != 0 or socket.gethostname().split('.')[0].lower() != 'backupsrv':
        raise ValueError('Команда рассчитана на root на BackupSrv.')
    if STAGE.resolve(strict=True) != STAGE or STAGE.stat().st_uid != 0 or STAGE.stat().st_mode & 0o022:
        raise ValueError('Требуется исходный каталог подготовки, защищённый от посторонней записи.')
    fd = os.open(str(STAGE / 'core-programs.lock'), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'r+') as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        for service in ('acronis_ams', 'acronis_asm', 'acronis_mms'):
            active = subprocess.run(['systemctl', 'is-active', service], stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, universal_newlines=True)
            if active.stdout.strip() not in ('inactive', 'unknown', 'failed'):
                raise ValueError('Проверьте состояние службы ' + service + ' перед возвратом файлов.')
        for entry in Path('/proc').glob('[0-9]*/exe'):
            try:
                running = os.readlink(str(entry))
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                continue
            if running.startswith(str(LIVE) + '/'):
                raise ValueError('Работает процесс Кибер Бэкапа (PID ' + entry.parent.name + ').')
        if sys.argv[1] == 'files':
            restore(STOCK, LIVE, STAGE)
            report_settings(Path('/'))
        else:
            audit = Path(tempfile.mkdtemp(prefix='core-dml.', dir=str(STAGE)))
            print('Журнал файла DML: ' + str(audit), flush=True)
            restore_dml(Path('/'), STOCK.parents[2], audit)


def report_settings(live_root):
    """Report retained service settings without emitting paths or values from them."""
    import json
    import stat
    from pathlib import Path

    root = Path(live_root).resolve()
    data = root / 'var/lib/Acronis'
    suffixes = ('.rpmsave', '.bak', '.rpmnew')

    def file_state(path):
        try:
            path.resolve().relative_to(root)
            info = path.stat()
            return 'есть' if stat.S_ISREG(info.st_mode) and info.st_size > 0 else 'непригоден'
        except FileNotFoundError:
            return 'отсутствует'
        except (OSError, ValueError, RuntimeError):
            return 'не проверен'

    def json_dict(path):
        try:
            if file_state(path) != 'есть':
                return None
            with path.open('rb') as src:
                raw = src.read(1048577)
            if len(raw) > 1048576:
                return None
            loaded = json.loads(raw.decode('utf-8-sig'))
            return loaded if isinstance(loaded, dict) else None
        except (OSError, UnicodeError, ValueError, RecursionError):
            return None

    def candidates(path):
        state = file_state(path)
        yield path, state
        if state != 'есть':
            for suffix in suffixes:
                extra = path.with_name(path.name + suffix)
                state = file_state(extra)
                if state != 'отсутствует':
                    yield extra, state

    print('Проверка сохранившихся настроек Кибер Бэкапа')
    for service in ('account_server', 'agent_manager', 'backup_manager', 'task_manager', 'vault_manager'):
        for path, state in candidates(data / 'Databases' / (service + '.config')):
            dsn = json_dict(path) if state == 'есть' else None
            if dsn is not None and isinstance(dsn.get('databases'), list) and dsn['databases']:
                counts = {'PostgreSQL': 0, 'SQLite': 0, 'прочие/неизвестные': 0}
                for entry in dsn['databases']:
                    driver = entry.get('driver') if isinstance(entry, dict) else None
                    name = driver.lower() if isinstance(driver, str) else ''
                    if name in ('postgres', 'postgresql'):
                        counts['PostgreSQL'] += 1
                    elif name in ('sqlite', 'sqlite3'):
                        counts['SQLite'] += 1
                    else:
                        counts['прочие/неизвестные'] += 1
                state = ', '.join('{}={}'.format(label, n) for label, n in counts.items() if n)
            elif state == 'есть':
                state = 'формат конфигурации не распознан'
            print('  Databases/{} — {}'.format(path.name, state))

    for service, config_name, section, cert_default, key_default in (
            ('ApiGateway', 'api_gateway.json', 'tls', 'cert.pem', 'key.pem'),
            ('AccountServer', 'account_server.json', 'ca', 'ca.cert', 'ca.key')):
        directory = data / service
        for path, state in candidates(directory / config_name):
            # Missing override: check documented/bundled defaults, without inferring identity.
            if state == 'отсутствует':
                settings = {}
            else:
                config = json_dict(path) if state == 'есть' else None
                settings = config.get(section, {}) if config is not None else None
            if not isinstance(settings, dict):
                print('  {}/{} — {}; пути сертификата и ключа не определены'.format(
                    service, path.name, 'формат не распознан' if state == 'есть' else state))
                continue
            files = []
            for name, default in (('cert_file', cert_default), ('key_file', key_default)):
                value = settings.get(name, default)
                if not isinstance(value, str) or not value.strip() or '\x00' in value:
                    files.append('не определён')
                    continue
                selected = Path(value)
                target = root / value.lstrip('/') if selected.is_absolute() else directory / selected
                files.append(file_state(target))
            print('  {}/{} — {}; сертификат — {}; ключ — {}'.format(
                service, path.name, 'отсутствует (проверены штатные пути)' if state == 'отсутствует' else state,
                files[0], files[1]))

    for path, state in candidates(data / 'WebServer' / 'config.xml'):
        print('  WebServer/{} — {}'.format(path.name, state))

def dml_probe_as(account, path, directory):
    """Test a full pathname with the credentials used by the DML writer's read check."""
    import errno
    import os

    read_end, write_end = os.pipe()
    child = os.fork()
    if child == 0:
        os.close(read_end)
        operation = 'смена пользователя'
        try:
            os.initgroups(account.pw_name, account.pw_gid)
            os.setgid(account.pw_gid)
            os.setuid(account.pw_uid)
            operation = 'chdir' if directory else 'open/read'
            if directory:
                os.chdir(str(path))
            else:
                with os.fdopen(os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW), 'rb') as src:
                    src.read(1)
            response = 'OK'
        except OSError as exc:
            response = operation + ' ' + errno.errorcode.get(exc.errno, str(exc.errno))
        except Exception:
            response = operation + ' не выполнена'
        try:
            os.write(write_end, response.encode('utf-8'))
        finally:
            os._exit(0)
    os.close(write_end)
    try:
        response = os.read(read_end, 512).decode('utf-8')
    finally:
        os.close(read_end)
        status = os.waitpid(child, 0)[1]
    return response == 'OK' and status == 0, response or 'нет ответа от проверки'


class DirectoryAccessACL:
    """Use libacl on a directory fd; operate only on access ACLs, never default ACLs."""
    def __init__(self):
        import ctypes

        self.ct = ctypes
        self.lib = ctypes.CDLL('libacl.so.1', use_errno=True)
        pointer = ctypes.c_void_p
        for name, result, args in (
                ('acl_get_fd', pointer, [ctypes.c_int]),
                ('acl_to_any_text', pointer, [pointer, ctypes.c_char_p, ctypes.c_char, ctypes.c_int]),
                ('acl_from_text', pointer, [ctypes.c_char_p]),
                ('acl_valid', ctypes.c_int, [pointer]),
                ('acl_set_fd', ctypes.c_int, [ctypes.c_int, pointer]),
                ('acl_free', ctypes.c_int, [pointer])):
            method = getattr(self.lib, name)
            method.restype, method.argtypes = result, args

    def check(self, success):
        import os
        if not success:
            code = self.ct.get_errno()
            raise OSError(code, os.strerror(code))

    def read(self, fd):
        acl = self.lib.acl_get_fd(fd)
        self.check(acl)
        try:
            # TEXT_NUMERIC_IDS (0x08) preserves named entries without an NSS lookup.
            raw = self.lib.acl_to_any_text(acl, None, b'\n', 0x08)
            self.check(raw)
            try:
                entries = self.ct.string_at(raw).decode('ascii').strip().splitlines()
            finally:
                self.lib.acl_free(raw)
        finally:
            self.lib.acl_free(acl)
        mapping = {}
        for entry in entries:
            kind, identifier, rights = entry.split(':')
            mapping[(kind, identifier)] = sum(n for n, letter in ((4, 'r'), (2, 'w'), (1, 'x')) if letter in rights)
        return mapping

    @staticmethod
    def text(entries):
        lines = []
        for (kind, identifier), rights in entries.items():
            letters = ''.join(c if rights & bit else '-' for c, bit in (('r', 4), ('w', 2), ('x', 1)))
            lines.append('%s:%s:%s' % (kind, identifier, letters))
        return '\n'.join(lines)

    def write(self, fd, entries):
        acl = self.lib.acl_from_text(self.text(entries).encode('ascii'))
        self.check(acl)
        try:
            self.check(self.lib.acl_valid(acl) == 0)
            self.check(self.lib.acl_set_fd(fd, acl) == 0)
        finally:
            self.lib.acl_free(acl)


def dml_traverse_acl(entries, info, account, groups):
    """Add search for one account only, preserving every other effective grant."""
    owner, group, mask, other = (('user', ''), ('group', ''), ('mask', ''), ('other', ''))
    named_user = ('user', str(account.pw_uid))
    changed = dict(entries)
    if account.pw_uid == info.st_uid:
        if entries[owner] & 1:
            return None
        changed[owner] |= 1
        return changed

    limit = entries.get(mask, 7)
    if named_user in entries:
        effective = entries[named_user] & limit
    else:
        granted = [entries[group]] if info.st_gid in groups else []
        granted += [rights for (kind, gid), rights in entries.items()
                    if kind == 'group' and gid and int(gid) in groups]
        effective = 0
        for rights in granted:
            effective |= rights & limit
        if not granted:
            effective = entries[other]
    if effective & 1:
        return None
    old_mask = entries.get(mask, entries[group])
    # A new user entry can replace an existing grant via "other". Widening the
    # mask to preserve that r/w is safe only when it exposes no dormant grants.
    new_mask = old_mask | effective | 1
    for (kind, qualifier), bits in entries.items():
        if ((kind == 'group' or (kind == 'user' and qualifier and (kind, qualifier) != named_user))
                and bits & (new_mask & ~old_mask)):
            raise RuntimeError('Изменение маски расширило бы доступ другой записи ACL.')
    changed[named_user] = entries.get(named_user, effective) | 1
    changed[mask] = new_mask
    return changed


def ensure_dml_access(live_root, audit_folder, ams):
    import contextlib
    import os
    from pathlib import Path
    import stat
    import tempfile

    base = Path(live_root)
    product = base / 'var/lib/Acronis'
    parent = product / 'AMS/postgresql'
    folders = (base, base / 'var', base / 'var/lib', product, product / 'AMS', parent)
    groups = set(os.getgrouplist(ams.pw_name, ams.pw_gid))
    acl = None
    changes = []
    with contextlib.ExitStack() as stack:
        try:
            for path in folders:
                if path.is_symlink() or path.resolve() != path:
                    raise RuntimeError('Нештатная ссылка в пути DML: ' + str(path))
                if not path.exists() and path in (product / 'AMS', parent):
                    break  # restore_dml creates missing service directories with the service UID.
                ok, reason = dml_probe_as(ams, path, True)
                if ok:
                    continue
                info = path.stat()
                print('Первый недоступный каталог: %s (%s, uid=%s, gid=%s, режим=%04o).' %
                      (path, reason, info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)), flush=True)
                if path not in (product, product / 'AMS', parent) or reason not in ('chdir EACCES', 'chdir EPERM'):
                    raise RuntimeError('Требуется проверка доступа к указанному пути.')
                fd = os.open(str(path), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                stack.callback(os.close, fd)
                acl = acl or DirectoryAccessACL()
                before = acl.read(fd)
                after = dml_traverse_acl(before, os.fstat(fd), ams, groups)
                if after is None:
                    raise RuntimeError('Обычные права и ACL уже разрешают проход. Требуется проверить журнал отказов и метки PARSEC для ' + str(path))
                with (Path(audit_folder) / ('before-access-%d.acl' % len(changes))).open('x') as out:
                    out.write('# file: ' + str(path) + '\n' + acl.text(before) + '\n')
                    out.flush()
                    os.fsync(out.fileno())
                if acl.read(fd) != before:
                    raise RuntimeError('ACL изменён другим процессом: ' + str(path))
                acl.write(fd, after)
                changes.append((fd, path, before, after))
                ok, reason = dml_probe_as(ams, path, True)
                if acl.read(fd) != after or not ok:
                    raise RuntimeError('Проход после точечной правки не подтверждён: %s (%s). Проверьте журнал отказов Astra.' % (path, reason))
                print('Разрешён проход для %s: %s' % (ams.pw_name, path), flush=True)
            if parent.is_dir():
                with tempfile.NamedTemporaryFile(dir=str(parent), prefix='.dml-access-') as sample:
                    os.fchown(sample.fileno(), ams.pw_uid, ams.pw_gid)
                    os.fchmod(sample.fileno(), 0o600)
                    ok, reason = dml_probe_as(ams, Path(sample.name), False)
                    if not ok:
                        raise RuntimeError('Все каталоги проходимы, но пробный файл 0600 не открылся (%s). Проверьте журнал отказов и метки PARSEC в %s.' % (reason, parent))
                print('Проверено: %s открыл пробный файл 0600.' % ams.pw_name, flush=True)
        except BaseException:
            for fd, path, before, after in reversed(changes):
                if acl.read(fd) == after:
                    acl.write(fd, before)
                    print('Восстановлен прежний ACL: ' + str(path), flush=True)
                else:
                    print('ACL изменён повторно, требуется сверка с журналом: ' + str(path), flush=True)
            raise

def restore_dml(live_root, stock_root, audit_folder):
    """Restore only the missing AMS PostgreSQL selector target for build 30924."""
    import contextlib
    import getpass
    import hashlib
    import os
    import pwd
    import secrets
    import stat
    import subprocess
    import sys
    import tempfile
    import warnings
    from pathlib import Path
    from xml.dom import minidom
    from xml.etree import ElementTree

    live, stock, audit = (Path(p).absolute() for p in (live_root, stock_root, audit_folder))
    relative = Path("var/lib/Acronis/AMS/postgresql/dml_postgresql.config")
    destination = live / relative
    selector = live / "etc/Acronis/AMS.config"
    template = stock / relative
    databases = ("cyberprotect_dml_objects", "cyberprotect_data", "cyberprotect_dml_archives")
    ams = pwd.getpwnam("acronis_ams")
    if os.geteuid() != 0 or ams.pw_uid == 0:
        raise RuntimeError("Восстановление требует root и отдельной учётной записи acronis_ams.")
    if any(p.resolve() != p for p in (destination.parent, selector, template, audit)):
        raise RuntimeError("Обнаружена символическая ссылка в пути конфигурации или протокола.")
    info = audit.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
        raise RuntimeError("Для протокола требуется закрытый каталог root.")
    if os.path.lexists(destination):
        raise FileExistsError("Файл DML уже существует. Проверьте владельца и настройки существующего файла.")
    registry = ElementTree.parse(str(selector)).getroot()
    values = registry.findall("./key[@name='Settings']/value[@name='AmsDmlDbProtocol']")
    expected = '"config:///' + relative.as_posix() + '"'
    if (registry.tag != "registry" or registry.get("name") != "AMS" or len(values) != 1
            or values[0].get("type") != "TString" or (values[0].text or "").strip() != expected):
        raise RuntimeError("Сохранённый реестр AMS не подтвердил точный путь к конфигурации PostgreSQL.")
    original = template.read_bytes()
    if hashlib.sha256(original).hexdigest() != "bbd613e06e5b557cb9dce242c69b55cfefa2475bb8122b2c4db5d0b7c348a38a":
        raise RuntimeError("Шаблон DML отличается от штатного файла сборки 17.0.30924.")
    document = minidom.parseString(original)
    cores = document.getElementsByTagName("core")
    pg_cores = [c for c in cores if c.getAttribute("protocol") in ("postgresql", "rel-postgres")]
    queues = [c for c in cores if c.getAttribute("protocol") == "message-queue"]
    if (len(cores) != 22 or len(pg_cores) != 14 or len(queues) != 8
            or {c.getAttribute("db_name") for c in pg_cores} != set(databases)):
        raise RuntimeError("Неожиданная структура шаблона подключений AMS.")
    if not sys.stdin.isatty():
        raise RuntimeError("Запустите команду dml в интерактивном терминале.")
    ensure_dml_access(live, audit, ams)
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        password = getpass.getpass("Пароль PostgreSQL для cyberbackup: ")
    if not password or any(ch in password for ch in "\r\n\x00"):
        raise ValueError("Для конфигурации требуется непустой однострочный пароль.")
    fields = {"user": "cyberbackup", "password": password, "host": "127.0.0.1", "port": "5432"}
    for core in pg_cores:
        for key, value in fields.items():
            matches = [node for node in core.childNodes if node.nodeType == node.ELEMENT_NODE
                       and node.tagName == "parameter" and node.getAttribute("name") == key]
            if len(matches) != 1:
                raise RuntimeError("В шаблоне отсутствует однозначное поле подключения.")
            node = matches[0]
            for child in list(node.childNodes):
                node.removeChild(child)
            node.appendChild(document.createTextNode(value))
    content = document.toxml(encoding="UTF-8")
    ElementTree.fromstring(content)  # Reject characters XML 1.0 cannot represent.
    psql = str(live / "usr/lib/postgresql/14/bin/psql")
    sql = """SELECT current_user, current_database(), inet_server_addr(), inet_server_port(),
       current_setting('server_version_num')::int / 10000, current_setting('transaction_read_only'),
       count(*) FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
       WHERE c.relkind IN ('r','p') AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
         AND has_table_privilege(c.oid, 'SELECT');"""
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8", dir=str(audit)) as pgpass:
        escaped = password.replace("\\", "\\\\").replace(":", "\\:")
        for db in databases:
            pgpass.write("127.0.0.1:5432:" + db + ":cyberbackup:" + escaped + "\n")
        pgpass.flush()
        pgpass.seek(0)
        env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "HOME": str(audit),
               "PGPASSFILE": "/proc/self/fd/" + str(pgpass.fileno()),
               "PGCLIENTENCODING": "UTF8", "PGCONNECT_TIMEOUT": "5", "PGAPPNAME": "backupsrv-dml-check",
               "PGOPTIONS": "-c default_transaction_read_only=on -c statement_timeout=10000"}
        for db in databases:
            command = [psql, "-X", "-w", "-A", "-t", "-F", "|", "-v", "ON_ERROR_STOP=1",
                       "-h", "127.0.0.1", "-p", "5432", "-U", "cyberbackup", "-d", db, "-c", sql]
            probe = subprocess.run(command, env=env, pass_fds=(pgpass.fileno(),),
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   universal_newlines=True, timeout=20)
            row = probe.stdout.strip().split("|")
            if (probe.returncode or row[:-1] != ["cyberbackup", db, "127.0.0.1", "5432", "14", "on"]
                    or not row[-1].isdigit() or int(row[-1]) == 0):
                raise RuntimeError("Проверка подключения и доступных для SELECT таблиц не прошла: " + db)
            print(db + ": SELECT доступен, таблиц " + row[-1])

    token = secrets.token_hex(8)
    def receipt(stage):
        path = audit / ("dml-" + token + "-" + stage + ".txt")
        with os.fdopen(os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:
            out.write(str(destination) + "\n")
            out.flush()
            os.fsync(out.fileno())

    dir_flags = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
    with contextlib.ExitStack() as stack:
        fd = os.open(str(live), dir_flags)
        stack.callback(os.close, fd)
        receipt("before")
        for index, part in enumerate(relative.parent.parts):
            created = False
            try:
                child = os.open(part, dir_flags, dir_fd=fd)
            except FileNotFoundError:
                if index < 3:  # /var/lib/Acronis must already exist.
                    raise
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                    created = True
                except FileExistsError:
                    pass
                child = os.open(part, dir_flags, dir_fd=fd)
            stack.callback(os.close, child)
            if created:
                os.fchown(child, ams.pw_uid, ams.pw_gid)
                os.fchmod(child, 0o750)
                os.fsync(fd)
            fd = child
        temp = ".dml-" + token + ".tmp"
        out_fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        try:
            with os.fdopen(out_fd, "wb") as out:
                out.write(content)
                out.flush()
                os.fchown(out.fileno(), ams.pw_uid, ams.pw_gid)
                os.fchmod(out.fileno(), 0o600)
                os.fsync(out.fileno())
            readable, detail = dml_probe_as(ams, destination.parent / temp, False)
            if not readable:
                raise RuntimeError("acronis_ams не открыл подготовленный файл DML в %s (%s)." %
                                   (destination.parent, detail))
            os.link(temp, destination.name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
            os.fsync(fd)
            receipt("after")
        finally:
            os.unlink(temp, dir_fd=fd)
            os.fsync(fd)
    print("Восстановлен файл PostgreSQL DML для AMS: " + str(destination))
    # Inventory possible surviving installer metadata for the missing manager
    # configurations. These are presence checks, independent of DML success.
    for name in ("postgres.secjson", "postgres.masterkey", "postgres_credentials.json"):
        candidate = live / "var/lib/Acronis/Databases" / name
        try:
            info = candidate.lstat()
            state = "есть" if stat.S_ISREG(info.st_mode) and info.st_size > 0 else "нестандартный файл"
        except FileNotFoundError:
            state = "отсутствует"
        except OSError:
            state = "не проверен"
        print("  Databases/" + name + " — " + state)


if __name__ == '__main__':
    # Private logs and temporary files use explicit modes. New program directories
    # must allow the original service accounts to traverse them.
    os.umask(0o022)
    try:
        main()
    except (OSError, ValueError, RuntimeError, EOFError, KeyError, SyntaxError, subprocess.SubprocessError) as error:
        sys.exit('Восстановление остановлено: ' + str(error))
