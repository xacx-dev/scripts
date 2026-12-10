#!/usr/bin/env bash
set -euo pipefail
umask 077

die() { echo "$*" >&2; exit 1; }
# Check the credentials of the freshly executed inner shell before starting any tools.
if [[ ${1:-} == __inner ]]; then
    cap_checks=0
    while read -r field value rest; do
        case "$field" in
            CapEff:|CapPrm:|CapBnd:) [[ "$value" =~ ^0*1fb$ ]] || die "Неверная маска $field в пробном процессе." ;;
            CapInh:|CapAmb:) [[ "$value" =~ ^0+$ ]] || die "$field должен быть пустым в пробном процессе." ;;
            NoNewPrivs:) [[ "$value" == 1 ]] || die 'В пробном процессе не установлен NoNewPrivs.' ;;
            *) continue ;;
        esac
        cap_checks=$((cap_checks + 1))
    done < /proc/self/status
    [[ $cap_checks == 6 ]] || die 'Не удалось проверить все ограничения пробного процесса.'
fi

enter_trial() {
    local root=$1 dump=$2 bindir=$3 sharedir=$4 dir src dst
    [[ -n ${AMS_HOST_MNTNS:-} && -n ${AMS_HOST_NETNS:-} && -n ${AMS_HOST_PIDNS:-} &&
       $(readlink /proc/self/ns/mnt) != "$AMS_HOST_MNTNS" && $(readlink /proc/self/ns/net) != "$AMS_HOST_NETNS" &&
       "$root" == */ams-trial.*/root && $(realpath -e -- "$root") == "$root" ]] || die 'Пробный каталог и изоляция должны быть подготовлены через команду run.'
    mount --make-rprivate /
    umask 022
    ip link set lo up

    bind_ro_dir() {
        src=$1; dst="$root$2"
        [[ -d "$src" && $(realpath -m -- "$dst") == "$dst" ]] || die "Непригодный каталог для изолированного запуска: $2"
        mkdir -p -- "$dst"
        mount --bind "$src" "$dst"
        mount -o remount,bind,ro,nosuid,nodev "$dst"
    }
    bind_ro_dir /bin /bin
    bind_ro_dir /usr/bin /usr/bin
    bind_ro_dir /lib/x86_64-linux-gnu /lib/x86_64-linux-gnu
    bind_ro_dir /usr/lib/x86_64-linux-gnu /usr/lib/x86_64-linux-gnu
    bind_ro_dir "$bindir" /usr/lib/postgresql/14
    bind_ro_dir "$sharedir" /usr/share/postgresql/14
    for dir in /usr/lib/python3.[0-9]*; do
        if [[ -d "$dir" && "${dir##*/}" =~ ^python3\.[0-9]+$ ]]; then bind_ro_dir "$dir" "$dir"; fi
    done
    for dir in /usr/lib/locale /usr/share/locale /usr/share/zoneinfo /usr/share/i18n /usr/share/icu; do
        if [[ -d "$dir" ]]; then bind_ro_dir "$dir" "$dir"; fi
    done
    mkdir -p "$root"/{proc,sys,dev,run,tmp,inputs}
    mount -t proc -o nosuid,nodev,noexec proc "$root/proc"
    mount -t sysfs -o ro,nosuid,nodev,noexec sysfs "$root/sys"
    mount -t tmpfs -o nosuid,mode=0755 tmpfs "$root/dev"
    for dir in null zero urandom random; do
        touch "$root/dev/$dir"
        mount --bind "/dev/$dir" "$root/dev/$dir"
    done
    mkdir "$root/dev/shm"
    mount -t tmpfs -o nosuid,nodev,mode=1777 tmpfs "$root/dev/shm"
    mount -t tmpfs -o nosuid,nodev,mode=0755 tmpfs "$root/run"
    mount -t tmpfs -o nosuid,nodev,mode=1777 tmpfs "$root/tmp"
    touch "$root/inputs/pg14.sql.gz"
    mount --bind "$dump" "$root/inputs/pg14.sql.gz"
    mount -o remount,bind,ro,nosuid,nodev,noexec "$root/inputs/pg14.sql.gz"
    for dir in postgres.secjson postgres.masterkey; do
        src="/var/lib/Acronis/Databases/$dir"
        dst="$root/var/lib/Acronis/Databases/$dir"
        [[ -s "$src" && -f "$src" && $(realpath -e -- "$src") == "$src" ]] || die "Не найден обычный файл $dir."
        [[ $(realpath -m -- "$dst") == "$dst" && ! -e "$dst" && ! -L "$dst" ]] || die "Нештатный путь $dir в пробном дереве."
        touch "$dst"
        mount --bind "$src" "$dst"
        mount -o remount,bind,ro,nosuid,nodev,noexec "$dst"
    done
    hostname ams-trial
    # Astra places some OS libraries directly under /lib. Keep the vendor
    # payload visible and fill only dependencies missing from this new root.
    python3 - "$root" "$bindir" <<'PY'
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

root, pgdir = map(Path, sys.argv[1:])
loader = '/lib64/ld-linux-x86-64.so.2'
env = dict(os.environ, LC_ALL='C')
for name in ('LD_PRELOAD', 'LD_LIBRARY_PATH', 'LD_AUDIT'):
    env.pop(name, None)

def list_libraries(command):
    return subprocess.run(command, env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, universal_newlines=True)

commands = []
for name in ('env', 'bash', 'python3', 'awk', 'getent', 'id', 'setpriv', 'chown',
             'chmod', 'mktemp', 'install', 'gzip', 'timeout', 'sha256sum',
             'realpath', 'readlink', 'stat', 'grep', 'mkdir', 'cp', 'rm', 'openssl',
             'groupadd', 'useradd', 'usermod', 'groupmod'):
    host = shutil.which(name, path='/usr/sbin:/usr/bin:/sbin:/bin')
    if host:
        guest = '/usr/sbin/' + name if name in ('groupadd', 'useradd', 'usermod', 'groupmod') else host
        commands.append((guest, host))
for name in ('initdb', 'pg_ctl', 'postgres', 'psql'):
    commands.append(('/usr/lib/postgresql/14/bin/' + name, str(pgdir / 'bin' / name)))

for guest, host in commands:
    probe_cmd = ['chroot', str(root), loader, '--list', guest]
    probe = list_libraries(probe_cmd)
    if probe.returncode == 0:
        continue
    host_list = list_libraries([loader, '--list', host])
    if host_list.returncode:
        sys.exit('Загрузчик рабочей системы не смог проверить ' + host + ': ' + host_list.stdout.strip())
    paths = dict(re.findall(r'^\s*([^\s/]+) => (/\S+) \(', host_list.stdout, re.M))
    while probe.returncode:
        missing = re.search(r': ([\w.+-]+): cannot open shared object file:', probe.stdout)
        if not missing or missing[1] not in paths:
            sys.exit('Проверка загрузчика в пробном каталоге (' + guest + '): ' + probe.stdout.strip())
        soname = missing[1]
        source = Path(paths[soname]).resolve(strict=True)
        if not source.is_file() or not any(Path(d) in source.parents for d in ('/lib', '/usr/lib', '/lib64', '/usr/lib64')):
            sys.exit('Нестандартный системный путь библиотеки ' + soname + ': ' + str(source))
        # /lib belongs to the private root. /lib/x86_64-linux-gnu is a separate read-only mount.
        target = root / 'lib' / soname
        if target.is_symlink() or target.exists() or target.parent.resolve() != root / 'lib':
            sys.exit('Не удалось однозначно разместить в пробном каталоге ' + soname)
        with source.open('rb') as src, target.open('xb') as dst:
            if src.read(4) != b'\x7fELF':
                sys.exit('Некорректный формат библиотеки ' + soname)
            src.seek(0)
            shutil.copyfileobj(src, dst)
        target.chmod(0o644)
        print('Библиотека для пробного запуска: ' + soname, flush=True)
        probe = list_libraries(probe_cmd)
print('Загрузчик проверил системные утилиты и PostgreSQL 14 в пробном каталоге.', flush=True)
PY
    # Astra's setpriv 2.33 can reject "-all" on newer kernels. Iterate the
    # actual kernel capability numbers so unknown capabilities are also dropped.
    exec chroot "$root" /usr/bin/env -i \
        PATH=/usr/lib/postgresql/14/bin:/usr/sbin:/usr/bin:/sbin:/bin HOME=/tmp LANG=C \
        AMS_HOST_NETNS="$AMS_HOST_NETNS" AMS_HOST_PIDNS="$AMS_HOST_PIDNS" \
        AMS_HOST_MNTNS="$AMS_HOST_MNTNS" AMS_HOST_ROOT="$AMS_HOST_ROOT" \
        /usr/bin/python3 -I -B -c '
import ctypes
import os
import sys

libc = ctypes.CDLL(None, use_errno=True)
libc.prctl.argtypes = [ctypes.c_int] + [ctypes.c_ulong] * 4
PR_CAPBSET_DROP = 24
PR_SET_NO_NEW_PRIVS = 38
PR_CAP_AMBIENT = 47
PR_CAP_AMBIENT_CLEAR_ALL = 4
CAPABILITY_VERSION_3 = 0x20080522
# CHOWN, DAC_OVERRIDE, FOWNER, FSETID, KILL, SETGID, SETUID, SETPCAP.
keep = {0, 1, 3, 4, 5, 6, 7, 8}

def check(result, operation):
    if result == -1:
        error = ctypes.get_errno()
        raise OSError(error, operation + ": " + os.strerror(error))

with open("/proc/sys/kernel/cap_last_cap") as src:
    last = int(src.read())
if not max(keep) <= last < 64:
    sys.exit("Unsupported kernel capability range; trial stopped.")
for number in range(last + 1):
    if number not in keep:
        check(libc.prctl(PR_CAPBSET_DROP, number, 0, 0, 0), "PR_CAPBSET_DROP")
check(libc.prctl(PR_CAP_AMBIENT, PR_CAP_AMBIENT_CLEAR_ALL, 0, 0, 0), "PR_CAP_AMBIENT_CLEAR_ALL")
check(libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0), "PR_SET_NO_NEW_PRIVS")

class CapHeader(ctypes.Structure):
    _fields_ = [("version", ctypes.c_uint32), ("pid", ctypes.c_int)]

class CapData(ctypes.Structure):
    _fields_ = [(name, ctypes.c_uint32) for name in ("effective", "permitted", "inheritable")]

header = CapHeader(CAPABILITY_VERSION_3, 0)
data = (CapData * 2)()
mask = sum(1 << number for number in keep)
data[0] = CapData(mask, mask, 0)
libc.capset.argtypes = [ctypes.POINTER(CapHeader), ctypes.POINTER(CapData)]
check(libc.capset(ctypes.byref(header), data), "capset")
os.execv(sys.argv[1], sys.argv[1:])
' /bin/bash /trial/runner.sh __inner
}

check_live_services() {
    local service state running binary
    for service in acronis_ams acronis_asm acronis_mms; do
        state=$(systemctl is-active "$service" 2>/dev/null || true)
        case "$state" in inactive|failed|unknown) ;; *) die "Проверьте состояние службы $service ($state)." ;; esac
    done
    for binary in /proc/[0-9]*/exe; do
        running=$(readlink "$binary" 2>/dev/null) || continue
        if [[ "$running" == /usr/lib/Acronis/* ]]; then die "Работает процесс Кибер Бэкапа: $binary"; fi
    done
}

prepare_trial() {
    [[ $EUID -eq 0 ]] || die 'Запустите от root.'
    local stock=${1:-/root/BackupSrv-files.sHxdtD/core-root.7nJSOa}
    local recovery=/root/BackupSrv-recovery.aDCP7X
    local bindir=/usr/lib/postgresql/14 sharedir=/usr/share/postgresql/14
    local self root run machine account group binary system_tool
    stock=$(realpath -e -- "$stock")
    [[ ${stock##*/} == core-root.* && -f "$stock/usr/lib/Acronis/AMS/ManagementServer" ]] || die 'Укажите каталог core-root, созданный при проверке.'
    [[ $(hostname -s) == BackupSrv ]] || die 'Запустите на BackupSrv.'
    [[ $# -le 1 ]] || die 'Укажите только путь исходного core-root.'
    local stage audit
    stage=$(dirname "$stock")
    [[ $(realpath -e -- "$stage") == "$stage" && $(stat -c %u "$stage") == 0 ]] || die 'Нештатный каталог исходных пакетов.'
    [[ ! -L "$stage/core-programs.lock" && $(( 8#$(stat -c %a "$stage") & 022 )) -eq 0 ]] || die 'Требуется исходный закрытый каталог подготовки пакетов.'
    exec 9>>"$stage/core-programs.lock"
    flock -xn 9 || die 'Уже идёт возврат файлов.'
    check_live_services
    for binary in unshare mount chroot setpriv ip gzip sha256sum python3 getent timeout; do
        command -v "$binary" >/dev/null || die "Нет утилиты $binary."
    done
    for binary in postgres pg_ctl initdb psql; do
        [[ -x "$bindir/bin/$binary" ]] || die "Нет $bindir/bin/$binary."
    done
    [[ -d "$sharedir" ]] || die "Нет $sharedir."
    [[ -r /etc/Acronis/AMS.config && -r /etc/Acronis/BackupAndRecovery.config ]] || die 'Не найдены прежние два конфигурационных файла.'
    (cd "$recovery" && sha256sum -c SHA256SUMS)
    if (( $(df -Pk "$stock" | awk 'END {print $4}') < 4194304 )); then die 'Для пробной копии требуется 4 ГиБ свободного места.'; fi
    audit=$(mktemp -d -- "$stage/console-state.XXXXXX")
    echo "Журнал этого этапа: $audit"
    python3 - "$stock" "$audit" "$recovery/acronis-files.tar.gz" <<'WEB_PY'
def restore_wcs(live_root, stock_root, audit):
    """Return missing WCS launch settings, preferring this host's archived copies."""
    import base64
    import hashlib
    import json
    import os
    import stat
    import tempfile
    from pathlib import Path
    from xml.etree import ElementTree

    live, stock, audit = (Path(arg).absolute() for arg in (live_root, stock_root, audit))
    for folder in (live, stock, audit):
        if folder.resolve(strict=True) != folder or not folder.is_dir():
            raise RuntimeError('Нештатный исходный каталог WCS.')
    archive = audit / 'prior-wcs'
    # These are the exact non-secret files produced by the 17.0.30924 registry
    # tool from WebConsole.reg inside a separate, disposable installation.
    packaged = {
        'etc/Acronis/WebServer.config': (
            'd37de2061459df570f5365536143627a098a16122cf80416cf6af75c184061f9',
            '77u/PD94bWwgdmVyc2lvbj0iMS4wIiBlbmNvZGluZz0iVVRGLTgiID8+DQo8cmVnaXN0cnkgbmFtZT0iV2ViU2VydmVyIj4NCgk8dmFsdWUgbmFtZT0iY29uZmlnIiB0eXBlPSJUU3RyaW5nIj4iL3Zhci9saWIvQWNyb25pcy9XZWJTZXJ2ZXIvY29uZmlnLnhtbCI8L3ZhbHVlPg0KCTx2YWx1ZSBuYW1lPSJzZXJ2ZXIiIHR5cGU9IlRTdHJpbmciPiIvdXNyL2xpYi9BY3JvbmlzL1dlYlNlcnZlci9zZXJ2aWNlLnB5IjwvdmFsdWU+DQo8L3JlZ2lzdHJ5Pg0K'),
        'etc/Acronis/PyShell.config': (
            '46c113150fb0f675f6df07e582db68b2564ffcf220d57ec0c32b53e955289c3f',
            '77u/PD94bWwgdmVyc2lvbj0iMS4wIiBlbmNvZGluZz0iVVRGLTgiID8+DQo8cmVnaXN0cnkgbmFtZT0iUHlTaGVsbCI+DQoJPHZhbHVlIG5hbWU9ImV4ZWN1dGFibGUiIHR5cGU9IlRTdHJpbmciPiIvdXNyL2xpYi9BY3JvbmlzL1B5U2hlbGwvcHl0aG9uIjwvdmFsdWU+DQo8L3JlZ2lzdHJ5Pg0K'),
        'var/lib/Acronis/WebServer/config.xml': (
            'c05c9c0f46e7b256079cd428aa4715b275b0cc92c1e8df95f9a5a6a5cedd608c', None),
        'var/lib/Acronis/WebServer/logging.json': (
            'be19d5acecc4b5dac1c433542b9254c6d3028a6b660e7877ef2169661cd21aac', None),
    }

    def read_small(path):
        if path.resolve(strict=True) != path:
            raise RuntimeError('Символическая ссылка в пути WCS: ' + str(path))
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 1024 * 1024:
            raise RuntimeError('Нештатный файл настроек WCS: ' + str(path))
        return path.read_bytes(), info

    def validate(relative, content):
        if relative.endswith('.json'):
            try:
                data = json.loads(content.decode('utf-8-sig'))
                return isinstance(data.get('handlers', {}).get('file_handler'), dict)
            except (UnicodeError, ValueError, AttributeError):
                return False
        try:
            doc = ElementTree.fromstring(content)
        except ElementTree.ParseError:
            return False
        if relative.endswith('config.xml'):
            return (doc.tag == 'configuration' and doc.find('endpoint') is not None
                    and doc.find('ssl') is not None and doc.findtext('static_folder') is not None
                    and doc.findtext('template_folder') is not None)
        expected = ({'server': '/usr/lib/Acronis/WebServer/service.py',
                     'config': '/var/lib/Acronis/WebServer/config.xml'}
                    if relative.endswith('WebServer.config')
                    else {'executable': '/usr/lib/Acronis/PyShell/python'})
        if doc.tag != 'registry' or doc.attrib.get('name') != Path(relative).stem:
            return False
        for key, value in expected.items():
            matches = [node for node in doc.findall('value') if node.get('name') == key]
            if len(matches) != 1 or matches[0].get('type') != 'TString' or (
                    (matches[0].text or '').strip() != '"' + value + '"'):
                return False
        return True

    pending = []
    review = []
    for relative, (expected, encoded) in packaged.items():
        target = live / relative
        if target.parent.resolve() != target.parent:
            raise RuntimeError('Ссылка в рабочем пути WCS: ' + str(target.parent))
        if os.path.lexists(str(target)):
            content, _ = read_small(target)
            if not validate(relative, content):
                review.append(relative)
            print('WCS: сохранён существующий файл ' + relative)
            continue
        saved = archive / relative
        if saved.resolve() != saved:
            raise RuntimeError('Ссылка в пути извлечённой копии WCS: ' + relative)
        if saved.exists():
            content, info = read_small(saved)
            mode = stat.S_IMODE(info.st_mode)
            if mode & 0o7000:
                raise RuntimeError('Нештатные права файла WCS в копии: ' + relative)
            source, uid, gid = 'копия BackupSrv', info.st_uid, info.st_gid
            if not validate(relative, content):
                review.append(relative)
        else:
            content = base64.b64decode(encoded) if encoded else read_small(stock / relative)[0]
            if hashlib.sha256(content).hexdigest() != expected or not validate(relative, content):
                raise RuntimeError('Непроверенный исходный файл WCS: ' + relative)
            source, uid, gid, mode = 'сборка 17.0.30924', 0, 0, 0o644
        pending.append((target, content, source, uid, gid, mode))

    with (audit / 'wcs-files.jsonl').open('a', encoding='utf-8') as receipt:
        def record(action, path, source):
            receipt.write(json.dumps([action, str(path), source], ensure_ascii=False) + '\n')
            receipt.flush()
            os.fsync(receipt.fileno())

        for target, content, source, uid, gid, mode in pending:
            folder = target.parent
            if not folder.exists():
                if folder != live / 'var/lib/Acronis/WebServer' or folder.parent.resolve(strict=True) != folder.parent:
                    raise RuntimeError('Отсутствует родительский каталог WCS: ' + str(folder))
                record('prepare-directory', folder, source)
                folder.mkdir(mode=0o755)
                directory_fd = os.open(str(folder), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    os.fchmod(directory_fd, 0o755)
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
                record('created-directory', folder, source)
            if folder.resolve(strict=True) != folder or not folder.is_dir():
                raise RuntimeError('Нештатный целевой каталог WCS: ' + str(folder))
            record('prepare', target, source)
            with tempfile.NamedTemporaryFile(dir=str(folder), prefix='.restore-wcs-') as staged:
                staged.write(content)
                staged.flush()
                os.fchown(staged.fileno(), uid, gid)
                os.fchmod(staged.fileno(), mode)
                os.fsync(staged.fileno())
                os.link(staged.name, str(target))
            record('published', target, source)
            print('WCS: восстановлен ' + str(target) + ' (' + source + ').')
    if review:
        print('WCS: требуется сверить формат или параметры существующих настроек: ' + ', '.join(review))
    return not review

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



def check_wcs_access(live_root, audit):
    """Verify local WCS settings using the native account. Report WCS status separately."""
    import contextlib
    import os
    import pwd
    import stat
    import tempfile
    from pathlib import Path

    try:
        wcs = pwd.getpwnam('acronis_wcs')
    except KeyError:
        print('WCS: системная учётная запись acronis_wcs отсутствует. Чтение файлов службой не подтверждено.')
        return False
    if wcs.pw_uid == 0:
        print('WCS: для acronis_wcs требуется отдельная системная учётная запись.')
        return False
    base = Path(live_root).absolute()
    registry = base / 'etc/Acronis'
    product = base / 'var/lib/Acronis'
    webdir = product / 'WebServer'
    search_path = (base, base / 'etc', registry, base / 'var', base / 'var/lib', product, webdir)
    files = (registry / 'WebServer.config', registry / 'PyShell.config',
             webdir / 'config.xml', webdir / 'logging.json')
    audit = Path(audit).absolute()
    acl = None
    changes = []
    with contextlib.ExitStack() as stack:
        try:
            audit_info = audit.stat()
            if (audit.resolve(strict=True) != audit or not stat.S_ISDIR(audit_info.st_mode)
                    or audit_info.st_uid != 0 or stat.S_IMODE(audit_info.st_mode) & 0o077):
                raise RuntimeError('требуется закрытый каталог журнала root')
            groups = set(os.getgrouplist(wcs.pw_name, wcs.pw_gid))
            for path in search_path:
                if path.resolve(strict=True) != path or not path.is_dir():
                    raise RuntimeError('нештатный каталог: ' + str(path))
                ok, reason = dml_probe_as(wcs, path, True)
                if ok:
                    continue
                if path not in (registry, product) or reason not in ('chdir EACCES', 'chdir EPERM'):
                    raise RuntimeError('acronis_wcs не может войти в %s (%s)' % (path, reason))
                fd = os.open(str(path), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                stack.callback(os.close, fd)
                acl = acl or DirectoryAccessACL()
                before = acl.read(fd)
                after = dml_traverse_acl(before, os.fstat(fd), wcs, groups)
                if after is None:
                    raise RuntimeError('права и ACL разрешают проход в %s, но система вернула %s; проверьте журнал отказов Astra' % (path, reason))
                with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=str(audit),
                                                 prefix='before-wcs-access-', suffix='.acl', delete=False) as receipt:
                    receipt.write('# file: ' + str(path) + '\n' + acl.text(before) + '\n')
                    receipt.flush()
                    os.fsync(receipt.fileno())
                if acl.read(fd) != before:
                    raise RuntimeError('ACL был изменён другим процессом: ' + str(path))
                acl.write(fd, after)
                changes.append((fd, path, before, after))
                ok, reason = dml_probe_as(wcs, path, True)
                if not ok or acl.read(fd) != after:
                    raise RuntimeError('не подтверждён проход в %s после изменения ACL (%s)' % (path, reason))
                print('WCS: разрешён проход для acronis_wcs в ' + str(path))
            for path in files:
                if path.resolve(strict=True) != path or not stat.S_ISREG(path.stat().st_mode):
                    raise RuntimeError('нештатный файл: ' + str(path))
                ok, reason = dml_probe_as(wcs, path, False)
                if not ok:
                    raise RuntimeError('acronis_wcs не смог прочитать %s (%s)' % (path, reason))
        except BaseException as error:
            for fd, path, before, after in reversed(changes):
                try:
                    if acl.read(fd) == after:
                        acl.write(fd, before)
                        print('WCS: восстановлен прежний ACL ' + str(path))
                    else:
                        print('WCS: после параллельного изменения ACL требуется сверка с журналом: ' + str(path))
                except (OSError, RuntimeError, ValueError) as rollback_error:
                    print('WCS: не удалось вернуть ACL %s (%s); проверьте закрытый журнал' % (path, rollback_error))
            if not isinstance(error, (OSError, ValueError, RuntimeError)):
                raise
            print('WCS: доступ службы к настройкам не подтверждён: ' + str(error))
            return False
    print('WCS: acronis_wcs вошёл в рабочий каталог и прочитал четыре файла настроек.')
    return True

import json
import os
from pathlib import Path
import shutil
import stat
import tempfile


def check_saved_certificates(live):
    """Compare only public keys from each currently configured certificate and key."""
    import subprocess
    valid = True
    for service, config_name, section, cert_name, key_name in (
            ('ApiGateway', 'api_gateway.json', 'tls', 'cert.pem', 'key.pem'),
            ('AccountServer', 'account_server.json', 'ca', 'ca.cert', 'ca.key')):
        folder = live / 'var/lib/Acronis' / service
        configuration = folder / config_name
        try:
            overrides = json.loads(configuration.read_bytes().decode('utf-8-sig')) if configuration.is_file() else {}
            options = overrides.get(section, {})
            paths = []
            for name, fallback in (('cert_file', cert_name), ('key_file', key_name)):
                raw = Path(options.get(name, fallback))
                path = (live / str(raw).lstrip('/') if raw.is_absolute() else folder / raw).resolve(strict=True)
                path.relative_to(live)
                if not path.is_file():
                    raise ValueError('Нештатный путь сертификата')
                paths.append(str(path))
            cert, key = paths
            result = []
            for args in (['x509', '-in', cert, '-pubkey', '-noout'],
                         ['pkey', '-in', key, '-pubout', '-passin', 'pass:']):
                public = subprocess.run(['/usr/bin/openssl'] + args, stdin=subprocess.DEVNULL,
                                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=8)
                if public.returncode or not public.stdout:
                    raise ValueError('Публичный ключ не прочитан')
                result.append(public.stdout.strip())
            state = 'публичные ключи совпадают' if result[0] == result[1] else 'ключ и сертификат расходятся'
            valid = valid and result[0] == result[1]
        except (OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
            valid = False
            state = 'сопоставление ключа и сертификата требует проверки'
        print(service + ': ' + state)
    return valid


def archive_web_settings(archive_path, audit):
    """Keep only former WCS settings needed to restore missing files."""
    import tarfile
    names = {
        'etc/Acronis/WebServer.config', 'etc/Acronis/PyShell.config',
        'var/lib/Acronis/WebServer/config.xml', 'var/lib/Acronis/WebServer/logging.json',
    }
    found = set()
    with tarfile.open(str(archive_path), 'r|gz') as archive:
        for item in archive:
            name = item.name[2:] if item.name.startswith('./') else item.name
            if name not in names:
                continue
            if name in found or not item.isreg() or item.size <= 0 or item.size > 2 * 1024 * 1024:
                raise ValueError('Нештатная или повторная запись прежней конфигурации: ' + name)
            found.add(name)
            target = audit / 'prior-wcs' / name
            target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            with archive.extractfile(item) as src, target.open('xb') as out:
                shutil.copyfileobj(src, out)
            os.chown(str(target), item.uid, item.gid)
            target.chmod(item.mode & 0o777)



import sys
stock, audit, old = map(Path, sys.argv[1:])
archive_web_settings(old, audit)
layout_ok = restore_wcs(Path('/'), stock, audit)
access_ok = check_wcs_access(Path('/'), audit)
certs_ok = check_saved_certificates(Path('/'))
(audit / 'wcs-status').write_text('ok' if layout_ok and access_ok and certs_ok else 'review')
WEB_PY
    run=$(mktemp -d -- "$(dirname "$stock")/ams-trial.XXXXXX")
    root=$run/root
    mkdir "$root"
    echo "Пробное дерево и закрытые журналы: $root/trial"
    cp -a --reflink=auto -- "$stock/." "$root/"
    for binary in /usr/sbin /etc /var/lib/dbus /trial /lib64 /etc/Acronis /var/lib/postgresql /inputs /run /tmp /dev /proc /sys; do
        [[ $(realpath -m -- "$root$binary") == "$root$binary" ]] || die "Неожиданная ссылка в дереве: $binary"
        mkdir -p -- "$root$binary"
    done
    chmod 0755 "$root" "$root/lib64" "$root/etc" "$root/usr" "$root/usr/lib" \
        "$root/usr/sbin" "$root/var" "$root/var/lib" "$root/var/lib/dbus"
    mkdir -p "$root/usr/share"
    chmod 0755 "$root/usr/share"
    if [[ ! -e "$root/var/run" && ! -L "$root/var/run" ]]; then
        ln -s ../run "$root/var/run"
    fi
    [[ $(realpath -m -- "$root/var/run") == "$root/run" ]] || die 'В пробном дереве /var/run должен указывать на /run.'
    install -m 0755 /lib64/ld-linux-x86-64.so.2 "$root/lib64/ld-linux-x86-64.so.2"
    mkdir -p "$root/etc/alternatives"
    chmod 0755 "$root/etc/alternatives"
    system_tool=$(PATH=/usr/sbin:/usr/bin:/sbin:/bin command -v awk)
    ln -sfn -- "$(realpath -e "$system_tool")" "$root/etc/alternatives/awk"
    for binary in groupadd useradd usermod groupmod; do
        if system_tool=$(PATH=/usr/sbin:/usr/bin:/sbin:/bin command -v "$binary"); then
            install -m 0755 "$system_tool" "$root/usr/sbin/$binary"
        fi
    done
    for binary in AMS.config BackupAndRecovery.config; do
        cp --no-dereference --remove-destination --preserve=mode,ownership,timestamps "/etc/Acronis/$binary" "$root/etc/Acronis/$binary"
        [[ ! -L "$root/etc/Acronis/$binary" ]] || die "У конфигурации $binary нестандартный путь."
    done
    printf 'passwd: files\ngroup: files\nshadow: files\nhosts: files\n' > "$root/etc/nsswitch.conf"
    printf '127.0.0.1 localhost ams-trial\n::1 localhost\n' > "$root/etc/hosts"
    for account in root postgres acronis_ams; do
        getent passwd "$account" | awk -F: 'BEGIN{OFS=":"} {print $1,"x",$3,$4,"",$6,$7}' || die "Не обнаружена учётная запись $account."
    done > "$root/etc/passwd"
    for group in root "$(id -gn postgres)" "$(id -gn acronis_ams)" acronis; do
        getent group "$group" | awk -F: 'BEGIN{OFS=":"} {members=($1=="acronis"?"acronis_ams":""); print $1,"x",$3,members}' || die "Не обнаружена группа $group."
    done | sort -u > "$root/etc/group"
    awk -F: '{print $1":!:1:0:99999:7:::"}' "$root/etc/passwd" > "$root/etc/shadow"
    awk -F: '{print $1":!::"$4}' "$root/etc/group" > "$root/etc/gshadow"
    chmod 0644 "$root/etc/passwd" "$root/etc/group" "$root/etc/nsswitch.conf" "$root/etc/hosts"
    chmod 0600 "$root/etc/shadow" "$root/etc/gshadow"
    machine=$(tr -d '-' < /proc/sys/kernel/random/uuid)
    printf '%s\n' "$machine" > "$root/etc/machine-id"
    printf '%s\n' "$machine" > "$root/var/lib/dbus/machine-id"
    chmod 0444 "$root/etc/machine-id" "$root/var/lib/dbus/machine-id"
    self=$(realpath -e -- "${BASH_SOURCE[0]}")
    install -m 0700 "$self" "$root/trial/runner.sh"
    export AMS_HOST_NETNS AMS_HOST_PIDNS AMS_HOST_MNTNS AMS_HOST_ROOT
    AMS_HOST_NETNS=$(readlink /proc/self/ns/net)
    AMS_HOST_PIDNS=$(readlink /proc/self/ns/pid)
    AMS_HOST_MNTNS=$(readlink /proc/self/ns/mnt)
    AMS_HOST_ROOT=$(stat -Lc '%d:%i' /)
    # The child has a private root, PID/mount/IPC/UTS/network namespaces, no host
    # database socket, and no backup-storage mounts. Only its trial tree is writable.
    unshare --mount --pid --ipc --uts --net --fork --kill-child --propagation private \
        /bin/bash "$self" __enter "$root" "$recovery/pg14.sql.gz" "$bindir" "$sharedir"
    check_live_services
    python3 - "$root/trial/verified-managers" "$audit" <<'HOST_PY'
# First column is the factory SQLite selector, retained here as documentation
# for the file mapping. The PostgreSQL installer omits dbname in its output.
MANAGER_FILES = {
    'account_server.config': ('acronis_account_server', 'cyberprotect_account_server'),
    'agent_manager.config': ('agent_manager', 'cyberprotect_agent_manager'),
    'backup_manager.config': ('acronis_backup_manager', 'cyberprotect_backup_manager'),
    'task_manager.config': ('acronis_task_manager', 'cyberprotect_task_manager'),
    'task_manager_ams.config': ('acronis_task_manager_ams_shard', 'cyberprotect_task_manager_shard'),
    'vault_manager.config': ('acronis_vault_manager', 'cyberprotect_vault_manager'),
    'alert_manager.config': ('acronis_alert_manager', 'cyberprotect_alert_manager'),
    'credentials_store.config': ('acronis_credentials_store', 'cyberprotect_credentials_store'),
    'scheduler.config': ('scheduler', 'cyberprotect_scheduler'),
}


def manager_config_document(filename):
    """Reproduce the exact JSON emitted by this build in a PostgreSQL installation."""
    database = MANAGER_FILES[filename][1]
    return {'databases': [{
        'connection_string': 'postgresql://{{username}}:{{password}}@127.0.0.1:5432/' + database,
        'credentials': 'postgres.secjson',
        'driver': 'postgres',
        'masterkey': 'postgres.masterkey',
    }]}


def manager_config_options(filename):
    return [manager_config_document(filename)]


def validate_manager_candidate(filename, document):
    return filename in MANAGER_FILES and document == manager_config_document(filename)



import json
import os
from pathlib import Path
import shutil
import stat
import tempfile


def check_saved_certificates(live):
    """Compare only public keys from each currently configured certificate and key."""
    import subprocess
    valid = True
    for service, config_name, section, cert_name, key_name in (
            ('ApiGateway', 'api_gateway.json', 'tls', 'cert.pem', 'key.pem'),
            ('AccountServer', 'account_server.json', 'ca', 'ca.cert', 'ca.key')):
        folder = live / 'var/lib/Acronis' / service
        configuration = folder / config_name
        try:
            overrides = json.loads(configuration.read_bytes().decode('utf-8-sig')) if configuration.is_file() else {}
            options = overrides.get(section, {})
            paths = []
            for name, fallback in (('cert_file', cert_name), ('key_file', key_name)):
                raw = Path(options.get(name, fallback))
                path = (live / str(raw).lstrip('/') if raw.is_absolute() else folder / raw).resolve(strict=True)
                path.relative_to(live)
                if not path.is_file():
                    raise ValueError('Нештатный путь сертификата')
                paths.append(str(path))
            cert, key = paths
            result = []
            for args in (['x509', '-in', cert, '-pubkey', '-noout'],
                         ['pkey', '-in', key, '-pubout', '-passin', 'pass:']):
                public = subprocess.run(['/usr/bin/openssl'] + args, stdin=subprocess.DEVNULL,
                                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=8)
                if public.returncode or not public.stdout:
                    raise ValueError('Публичный ключ не прочитан')
                result.append(public.stdout.strip())
            state = 'публичные ключи совпадают' if result[0] == result[1] else 'ключ и сертификат расходятся'
            valid = valid and result[0] == result[1]
        except (OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
            valid = False
            state = 'сопоставление ключа и сертификата требует проверки'
        print(service + ': ' + state)
    return valid


def archive_web_settings(archive_path, audit):
    """Keep only former WCS settings needed to restore missing files."""
    import tarfile
    names = {
        'etc/Acronis/WebServer.config', 'etc/Acronis/PyShell.config',
        'var/lib/Acronis/WebServer/config.xml', 'var/lib/Acronis/WebServer/logging.json',
    }
    found = set()
    with tarfile.open(str(archive_path), 'r|gz') as archive:
        for item in archive:
            name = item.name[2:] if item.name.startswith('./') else item.name
            if name not in names:
                continue
            if name in found or not item.isreg() or item.size <= 0 or item.size > 2 * 1024 * 1024:
                raise ValueError('Нештатная или повторная запись прежней конфигурации: ' + name)
            found.add(name)
            target = audit / 'prior-wcs' / name
            target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            with archive.extractfile(item) as src, target.open('xb') as out:
                shutil.copyfileobj(src, out)
            os.chown(str(target), item.uid, item.gid)
            target.chmod(item.mode & 0o777)


def publish_qualified(verified, audit, live):
    dest = live / 'var/lib/Acronis/Databases'
    if not dest.is_dir() or dest.resolve() != dest:
        raise ValueError('Нештатный путь каталога конфигурации баз.')
    if not verified.is_dir() or verified.resolve() != verified:
        raise ValueError('Нет результатов проверки штатными службами.')

    documents, data = {}, {}
    for candidate in verified.iterdir():
        name = candidate.name
        if name not in MANAGER_FILES:
            continue
        if not stat.S_ISREG(candidate.lstat().st_mode) or candidate.stat().st_size > 8192:
            raise ValueError('Неожиданный файл результата: ' + name)
        document = json.loads(candidate.read_bytes().decode('utf-8-sig'))
        if not validate_manager_candidate(name, document):
            raise ValueError('Формат проверенной конфигурации вышел за пределы шаблона: ' + name)
        documents[name] = document
        data[name] = (json.dumps(document, indent=2, ensure_ascii=True) + '\n').encode()
    receipt = verified.parent / 'database-proof.json'
    if not receipt.is_file() or receipt.resolve() != receipt or receipt.stat().st_size > 8192:
        raise ValueError('Отсутствует сводка подключений на пробном сервере.')
    qualified = json.loads(receipt.read_bytes())
    if qualified != {name: [MANAGER_FILES[name][1]] for name in documents}:
        raise ValueError('Файлы расходятся с результатами аутентификации.')
    pair = {'task_manager.config', 'task_manager_ams.config'}
    if pair.intersection(data) and not pair.issubset(data):
        raise ValueError('Не подтверждены оба подключения TaskManager.')

    pending = []
    for name in sorted(documents):
        path = dest / name
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError('Проверьте тип рабочего файла: ' + name)
        if path.exists():
            print('Сохранена существующая конфигурация: ' + name)
            if name in pair:
                try:
                    same = json.loads(path.read_bytes().decode('utf-8-sig')) == documents[name]
                except (UnicodeError, ValueError):
                    same = False
                if not same and not (dest / (pair - {name}).pop()).exists():
                    raise ValueError('Сохранившийся файл TaskManager отличается. Требуется сверка пары.')
        else:
            pending.append(name)

    with (audit / 'db-before.json').open('x') as out:
        json.dump({'missing_qualified': pending}, out)
        out.flush()
        os.fsync(out.fileno())
    with (audit / 'db-created.txt').open('x') as journal:
        for batch in [[n] for n in pending if n not in pair] + [[n for n in pending if n in pair]]:
            linked = []
            try:
                for name in batch:
                    target = dest / name
                    with tempfile.NamedTemporaryFile(dir=str(dest), prefix='.cb-config-') as staged:
                        staged.write(data[name])
                        staged.flush()
                        # Only credential references and paths, never the underlying password.
                        os.fchmod(staged.fileno(), 0o644)
                        os.fsync(staged.fileno())
                        inode = os.fstat(staged.fileno())
                        os.link(staged.name, str(target))
                        linked.append((target, inode.st_dev, inode.st_ino))
            except BaseException:
                for target, dev, ino in reversed(linked):
                    if os.path.lexists(str(target)):
                        current = target.lstat()
                        if (current.st_dev, current.st_ino) == (dev, ino):
                            target.unlink()
                raise
            for name in batch:
                journal.write(name + '\n')
                print('Восстановлена проверенная конфигурация: ' + name)
            journal.flush()
            os.fsync(journal.fileno())
    remaining = [name for name in sorted(MANAGER_FILES) if not (dest / name).is_file()]
    print('Проверено подключений к базам: %d. Добавлено файлов: %d.' % (len(documents), len(pending)))
    if remaining:
        print('Ещё отсутствуют: ' + ', '.join(remaining))
    return remaining

import sys
verified, audit = map(Path, sys.argv[1:])
missing = publish_qualified(verified, audit, Path('/'))
web_status = (audit / 'wcs-status').read_text()
print('Настройки и права веб-консоли: ' + ('проверены' if web_status == 'ok' else 'требуется сверка по выводу WCS'))
if missing or web_status != 'ok':
    sys.exit(2)
HOST_PY
}

case ${1:-run} in
    __enter) shift; enter_trial "$@" ;;
    __inner)
# Only for the mount, PID and network namespaces prepared by the outer launcher.
set +x
set -euo pipefail
umask 077
export LC_ALL=C
unset PGPASSWORD PGHOST PGHOSTADDR PGPORT PGDATABASE PGUSER PGSERVICE PGSERVICEFILE PGOPTIONS PGPASSFILE PGSSLMODE
unset LD_PRELOAD LD_LIBRARY_PATH
fail() { printf 'Проверка остановлена: %s\n' "$*" >&2; exit 1; }
[[ $EUID -eq 0 ]] || fail 'внутренний процесс не root'
for ns in net pid mnt; do
    case "$ns" in
        net) host_id=${AMS_HOST_NETNS:-} ;;
        pid) host_id=${AMS_HOST_PIDNS:-} ;;
        mnt) host_id=${AMS_HOST_MNTNS:-} ;;
    esac
    [[ -n "$host_id" && $(readlink "/proc/self/ns/$ns") != "$host_id" ]] || fail "отсутствует отдельное пространство $ns"
done
[[ -n ${AMS_HOST_ROOT:-} && $(stat -Lc '%d:%i' /) != "$AMS_HOST_ROOT" ]] || fail 'корень файловой системы совпадает с исходным'
interfaces=$(awk -F: 'NF==2{gsub(/[[:space:]]/, "", $1); print $1}' /proc/net/dev)
[[ "$interfaces" == lo ]] || fail 'в пробной сети есть внешний интерфейс или отсутствует lo'
dump=/inputs/pg14.sql.gz
[[ -r "$dump" && -f "$dump" && ! -L "$dump" ]] || fail 'нет обычного читаемого файла SQL-дампа'
awk -v path="$dump" '
    $5 == path {
        mounts++
        if ($6 ~ /(^|,)ro(,|$)/) readonly++
    }
    END { exit !(mounts == 1 && readonly == 1) }
' /proc/self/mountinfo || fail 'для SQL-дампа требуется отдельное монтирование только для чтения'
[[ -d /trial && ! -L /trial && ! -e /trial/data && ! -L /trial/data ]] || fail 'нужен новый каталог /trial с отсутствующим data'

pgbin=/usr/lib/postgresql/14/bin
for tool in initdb pg_ctl psql; do [[ -x "$pgbin/$tool" ]] || fail "нет $pgbin/$tool"; done
pg_version=$("$pgbin/initdb" --version)
[[ "$pg_version" == *" 14."* ]] || fail 'ожидался PostgreSQL 14'
data=/trial/data
socket=/trial/socket
chown root:postgres /trial
chmod 0750 /trial
logdir=$(mktemp -d /trial/logs.XXXXXX)
echo "Закрытые журналы внутри пробного корня: $logdir"
for user in postgres acronis_ams; do getent passwd "$user" >/dev/null || fail "нет учётной записи $user внутри пробного корня"; done
getent group acronis >/dev/null || fail 'нет группы acronis внутри пробного корня'
pguid=$(id -u postgres); pggid=$(id -g postgres)
[[ "$pguid" != 0 && "$pggid" != 0 ]] || fail 'некорректная тестовая учётная запись postgres'
aspg=(setpriv --reuid "$pguid" --regid "$pggid" --clear-groups)
has_tablespaces=$(gzip -dc -- "$dump" | awk 'toupper($0) ~ /^CREATE[[:space:]]+TABLESPACE[[:space:]]/ {found=1} END{print found+0}')
[[ "$has_tablespaces" == 0 ]] || fail 'дамп содержит пользовательские TABLESPACE; для них нужны отдельные каталоги пробы'
install -d -m 0700 -o postgres -g postgres "$data" "$socket"
admin="cb_trial_$(python3 -c 'import secrets; print(secrets.token_hex(8))')"
bootstrap_pw=$(mktemp /trial/bootstrap.XXXXXX)
pgpass="$logdir/probe.pgp"
server_started=0
gateway_pid=''
account_pid=''
cleanup() {
    local original_status=$?
    trap - EXIT INT TERM HUP
    rm -f -- "$bootstrap_pw" "$pgpass"
    if [[ -n "$account_pid" ]]; then kill "$account_pid" 2>/dev/null || true; fi
    if [[ -n "$gateway_pid" ]]; then kill "$gateway_pid" 2>/dev/null || true; fi
    if [[ "$server_started" == 1 ]]; then
        if ! "${aspg[@]}" "$pgbin/pg_ctl" -D "$data" -t 25 -m fast -w stop > "$logdir/stop.log" 2>&1; then
            echo 'pg_ctl не подтвердил остановку изолированного PostgreSQL.' >&2
            original_status=1
        fi
    fi
    exit "$original_status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP
python3 -c 'import secrets; print(secrets.token_hex(32))' > "$bootstrap_pw"
chown postgres:postgres "$bootstrap_pw"
"${aspg[@]}" "$pgbin/initdb" -D "$data" -U "$admin" --encoding=UTF8 --locale=C \
    --auth-local=trust --auth-host=md5 --pwfile="$bootstrap_pw" \
    > "$logdir/initdb.log" 2>&1 || fail 'initdb не создал отдельный кластер (см. только локальный initdb.log)'
rm -f -- "$bootstrap_pw"
printf '[req]\ndistinguished_name=dn\n[dn]\n' > "$logdir/trial-pg-tls.cnf"
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj '/CN=localhost' \
    -config "$logdir/trial-pg-tls.cnf" -keyout "$data/server.key" -out "$data/server.crt" > "$logdir/pg-tls.log" 2>&1 || fail 'не создался пробный сертификат PostgreSQL'
chown postgres:postgres "$data/server.key" "$data/server.crt"
chmod 0600 "$data/server.key"
pglog="$data/trial-postgres.log"
server_started=1
"${aspg[@]}" "$pgbin/pg_ctl" -D "$data" -l "$pglog" -t 25 -w start \
    -o "-c ssl=on -c jit=off -c listen_addresses=127.0.0.1 -c port=5432 -c unix_socket_directories=$socket -c password_encryption=scram-sha-256 -c log_connections=on -c lc_messages=C -c log_min_error_statement=panic" \
    > "$logdir/start.log" 2>&1 || fail 'пробный PostgreSQL не запустился'
sql=("${aspg[@]}" "$pgbin/psql" -X -w -h "$socket" -p 5432 -U "$admin" -d postgres -v ON_ERROR_STOP=1)
actual=$("${sql[@]}" -Atqc 'SHOW data_directory')
[[ "$actual" == "$data" ]] || fail 'путь подключённого кластера отличается от /trial/data'
echo 'Восстановление SQL-дампа в отдельный PostgreSQL 14...'
if ! gzip -dc -- "$dump" | timeout -k 5s 12m "${sql[@]}" -q -v VERBOSITY=verbose > "$logdir/restore.log" 2>&1; then
    awk '/ERROR:  [[:alnum:]]{5}:/ {print "SQLSTATE: " substr($2,1,5);exit}' "$logdir/restore.log"
    fail 'восстановление копии прервано; причина находится в закрытом restore.log'
fi
count=$("${sql[@]}" -Atqc "SELECT count(*) FROM pg_database WHERE starts_with(datname,'cyberprotect_')")
echo "Баз cyberprotect_* в восстановленном кластере: $count"
[[ "$count" == 23 ]] || fail 'ожидалось 23 базы; AMS не запускался'
required=$("${sql[@]}" -Atqc "SELECT count(*) FROM pg_database WHERE datname IN ('cyberprotect_dml_objects','cyberprotect_data','cyberprotect_dml_archives')")
[[ "$required" == 3 ]] || fail 'в копии отсутствует одна из баз AMS DML'
login=$("${sql[@]}" -Atqc "SELECT rolcanlogin FROM pg_roles WHERE rolname='cyberbackup'")
[[ "$login" == t ]] || fail 'в копии отсутствует роль входа cyberbackup'
superuser=$("${sql[@]}" -Atqc "SELECT rolsuper FROM pg_roles WHERE rolname='cyberbackup'")
printf 'Атрибут SUPERUSER роли cyberbackup в дампе (t/f): %s\n' "$superuser"

for protected in postgres.secjson postgres.masterkey; do
    location="/var/lib/Acronis/Databases/$protected"
    awk -v file="$location" '$5==file {n++; if($6 ~ /(^|,)ro(,|$)/) r++} END{exit !(n==1 && r==1)}' /proc/self/mountinfo || fail "Требуется отдельное монтирование только для чтения: $protected"
done
gateway=/usr/lib/Acronis/ApiGateway/api_gateway
gwdir=/var/lib/Acronis/ApiGateway
mkdir -p "$gwdir"
if [[ -x "$gateway" ]] && command -v openssl >/dev/null; then
    install -d -m 0755 /var/run
    install -d -m 0770 -o root -g acronis /var/run/Acronis /var/run/Acronis/ApiGateway
    printf '[req]\ndistinguished_name = dn\n[dn]\n' > "$logdir/trial-openssl.cnf"
    openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj '/CN=localhost' \
        -config "$logdir/trial-openssl.cnf" -keyout "$gwdir/key.pem" -out "$gwdir/cert.pem" > "$logdir/trial-tls.log" 2>&1 || fail 'не создался временный сертификат шлюза'
    python3 - "$gwdir" "$logdir" <<'PY'
import json, secrets, sys, uuid
from pathlib import Path
gw, logs = map(Path, sys.argv[1:])
with open('/usr/lib/Acronis/ApiGateway/api_gateway.json', encoding='utf-8-sig') as source:
    config = json.load(source)
config['address'] = '127.0.0.1:9877'
config['auth']['client_id'] = str(uuid.uuid4())
config['auth']['client_secret'] = secrets.token_urlsafe(32)
config['session']['cookie_secret'] = secrets.token_hex(16)
config['log']['file'] = str(logs / 'gateway-runtime.log')
config['tls']['cert_file'] = str(gw / 'cert.pem')
config['tls']['key_file'] = str(gw / 'key.pem')
with (gw / 'trial-gateway.json').open('x') as out:
    json.dump(config, out)
PY
    (umask 007; cd "$gwdir" && exec "$gateway" -config "$gwdir/trial-gateway.json") > "$logdir/gateway-start.log" 2>&1 &
    gateway_pid=$!
    if python3 - <<'PY'
import socket, sys, time
for attempt in range(20):
    try:
        with socket.create_connection(('127.0.0.1', 9877), timeout=.4):
            with socket.socket(socket.AF_UNIX) as discovery:
                discovery.settimeout(.75)
                discovery.connect('/var/run/Acronis/ApiGateway/acronis_apigw_discovery')
                discovery.sendall(b'GET /api/gateway/discovery HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n')
                if discovery.makefile('rb').readline(128).split()[1:2] == [b'200']:
                    sys.exit(0)
    except OSError:
        time.sleep(.2)
sys.exit(1)
PY
    then echo 'API Gateway: порт 9877 открыт, локальная служба discovery ответила HTTP 200.'
    else fail 'API Gateway не подтвердил готовность TCP и локальной службы discovery; см. закрытые журналы gateway'
    fi
else
    fail 'для пробного запуска требуются поставляемый API Gateway и openssl'
fi
python3 - "$pglog" "$logdir" /trial/verified-managers <<'MANAGER_PY'
# First column is the factory SQLite selector, retained here as documentation
# for the file mapping. The PostgreSQL installer omits dbname in its output.
MANAGER_FILES = {
    'account_server.config': ('acronis_account_server', 'cyberprotect_account_server'),
    'agent_manager.config': ('agent_manager', 'cyberprotect_agent_manager'),
    'backup_manager.config': ('acronis_backup_manager', 'cyberprotect_backup_manager'),
    'task_manager.config': ('acronis_task_manager', 'cyberprotect_task_manager'),
    'task_manager_ams.config': ('acronis_task_manager_ams_shard', 'cyberprotect_task_manager_shard'),
    'vault_manager.config': ('acronis_vault_manager', 'cyberprotect_vault_manager'),
    'alert_manager.config': ('acronis_alert_manager', 'cyberprotect_alert_manager'),
    'credentials_store.config': ('acronis_credentials_store', 'cyberprotect_credentials_store'),
    'scheduler.config': ('scheduler', 'cyberprotect_scheduler'),
}


def manager_config_document(filename):
    """Reproduce the exact JSON emitted by this build in a PostgreSQL installation."""
    database = MANAGER_FILES[filename][1]
    return {'databases': [{
        'connection_string': 'postgresql://{{username}}:{{password}}@127.0.0.1:5432/' + database,
        'credentials': 'postgres.secjson',
        'driver': 'postgres',
        'masterkey': 'postgres.masterkey',
    }]}


def manager_config_options(filename):
    return [manager_config_document(filename)]


def validate_manager_candidate(filename, document):
    return filename in MANAGER_FILES and document == manager_config_document(filename)


def run_manager_tests(pglog, report_dir, candidate_dir):
    """Run only inside the private restore trial. Verify each service against PostgreSQL."""
    import hashlib
    import json
    import os
    from pathlib import Path
    import re
    import shutil
    import signal
    import stat
    import subprocess
    import tempfile
    import time

    pglog, report_dir, candidate_dir = map(Path, (pglog, report_dir, candidate_dir))
    for kind, variable in (('mnt', 'AMS_HOST_MNTNS'), ('pid', 'AMS_HOST_PIDNS'), ('net', 'AMS_HOST_NETNS')):
        original = os.environ.get(variable)
        if not original or os.readlink('/proc/self/ns/' + kind) == original:
            raise RuntimeError('Для запуска менеджеров требуется отдельное пространство ' + kind)
    original_root = os.environ.get('AMS_HOST_ROOT')
    rootstat = os.stat('/')
    if not original_root or original_root == '%d:%d' % (rootstat.st_dev, rootstat.st_ino):
        raise RuntimeError('Ожидался отдельный пробный корень.')
    if {line.split(':', 1)[0].strip() for line in Path('/proc/net/dev').read_text().splitlines() if ':' in line} != {'lo'}:
        raise RuntimeError('Ожидалась пробная сеть с одним loopback.')
    if pglog != Path('/trial/data/trial-postgres.log') or not pglog.is_file() or pglog.resolve() != pglog:
        raise RuntimeError('Требуется журнал изолированного PostgreSQL 14.')
    for folder in (report_dir, candidate_dir):
        if not folder.is_absolute() or folder.resolve() != folder or Path('/trial') not in folder.parents:
            raise RuntimeError('Нештатный путь каталога пробного отчёта.')
        folder.mkdir(parents=True, mode=0o700, exist_ok=True)
    if any(candidate_dir.iterdir()) or (report_dir / 'verified-managers.json').exists():
        raise RuntimeError('Для результатов требуется новый каталог пробы.')
    data = Path('/var/lib/Acronis/Databases')
    for name in ('postgres.secjson', 'postgres.masterkey'):
        p = data / name
        if p.resolve() != p or not p.is_file() or p.stat().st_size == 0:
            raise ValueError('В пробном каталоге отсутствует обычный непустой файл ' + name)

    # The per-file digests are for the unmodified stock SQLite selector
    # templates. Writing below is confined to the private root.
    digests = {
        'account_server.config': '5479e85813602dacdb4865f922fe0d41e6741c2660a099433e79d978f4db56cf',
        'agent_manager.config': '00050e8a4937d7a538d65cadf5b0860ab92698cdce610162d9f413259f2eca59',
        'backup_manager.config': '137ff2e1dfae41ee799913e69548e4fa4c790461f4584c9358e36252f9e1723e',
        'task_manager.config': 'a29676a43c9977c8cd719a9896f03ce9c8b1f984a37ecf989ca88ed21a1aa38d',
        'task_manager_ams.config': 'a573d43b1304f497b87c41fc9845a5f60b1e7218bb4f501cb342fa57b853a306',
        'vault_manager.config': '695b08b0e041d419bdc05853e24c12e41d99daf4d7517a08bd448b7ac4afc820',
        'alert_manager.config': '5cd653cea0bbf80dad75c20cceb6f3476ed268e1f0347048c7d1635940c89218',
        'credentials_store.config': '59d0c1600ff137024133effcc5144049a182818b1268f975f6dcb764fab48b70',
        'scheduler.config': 'e424da51f7e10df4256458bb21c60f588503264026c9fc419143b9769153cb0c',
    }
    original = {}
    for name, checksum in digests.items():
        src = data / name
        if src.resolve() != src or not src.is_file():
            raise RuntimeError('Нештатный путь шаблона: ' + name)
        payload = src.read_bytes()
        if hashlib.sha256(payload).hexdigest() != checksum:
            raise RuntimeError('Не совпадает штатный шаблон ' + name)
        original[name] = (payload, stat.S_IMODE(src.stat().st_mode))

    def replace_in_trial(path, payload, mode):
        with tempfile.NamedTemporaryFile(dir=str(path.parent), delete=False) as out:
            temp = out.name
            try:
                out.write(payload)
                out.flush()
                os.fchmod(out.fileno(), mode)
                os.replace(temp, str(path))
            finally:
                if os.path.exists(temp):
                    os.unlink(temp)

    jobs = (
        ('AccountServer', ('account_server.config',)),
        ('TaskManager', ('task_manager.config', 'task_manager_ams.config')),
        ('BackupManager', ('backup_manager.config',)),
        ('VaultManager', ('vault_manager.config',)),
        ('AgentManager', ('agent_manager.config',)),
        ('CredStore', ('credentials_store.config',)),
        ('Scheduler', ('scheduler.config',)),
        ('AlertManager', ('alert_manager.config',)),
    )
    programs = Path('/usr/lib/Acronis')
    service_index = json.loads((programs / 'ServiceManager/services.config').read_bytes())['services']
    descriptors = {entry['name']: entry for entry in service_index}
    target_bins = {str(programs / service / descriptors[service]['cmd']) for service, _ in jobs}
    for process in Path('/proc').glob('[0-9]*/exe'):
        try:
            target = os.readlink(str(process))
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        if target in target_bins:
            raise RuntimeError('В пробном корне менеджер был запущен раньше индивидуальной проверки.')

    # Match the entire physical database name, important for the task-manager
    # shard. Each service runs against unique DBs in its own time window.
    backend_pid = re.compile(rb'\[(\d+)\]\s+LOG:\s+')
    local_tcp = re.compile(rb'\bconnection received: host=127\.0\.0\.1 port=\d+(?:\s|$)')
    password_auth = re.compile(rb'\bconnection authenticated: identity="cyberbackup" method=(?:scram-sha-256|md5|password)(?:\s|$)')
    authorization = re.compile(rb'\bconnection authorized: user=cyberbackup database=([A-Za-z0-9_]+)(?:\s|$)')
    def stop_group(process):
        if process is None:
            return
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
                process.wait(timeout=2)
            except ProcessLookupError:
                pass
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait(timeout=4)

    verified, results, account = {}, [], None
    try:
        for service, names in jobs:
            desc = descriptors[service]
            location = programs / service
            args = [str(location / desc['cmd'])]
            args.extend(str(location / arg) if arg.endswith(('.xml', '.yaml', '.yml', '.json')) else arg
                        for arg in desc['argument'])
            current = Path('/var/lib/Acronis') / service
            current.mkdir(mode=0o700, exist_ok=True)
            if service == 'AccountServer' and not (current / 'roles.yml').exists():
                shutil.copyfile(str(location / 'roles.yml'), str(current / 'roles.yml'))
            expected = {MANAGER_FILES[name][1] for name in names}
            observations = set()
            success = False
            candidates = {name: manager_config_document(name) for name in names}
            for name, document in candidates.items():
                replace_in_trial(data / name, json.dumps(document, indent=2).encode() + b'\n', 0o600)
            env = {'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'HOME': '/tmp', 'LC_ALL': 'C',
                   'LD_LIBRARY_PATH': str(location) + ':/usr/lib/Acronis/BackupAndRecovery/Common'}
            process = None
            this_run = set()
            tcp_sessions, password_sessions = set(), set()
            try:
                with pglog.open('rb') as log, tempfile.TemporaryFile(dir='/tmp') as native_output:
                    log.seek(0, os.SEEK_END)
                    process = subprocess.Popen(args, cwd=str(current), env=env, stdin=subprocess.DEVNULL,
                                               stdout=native_output, stderr=subprocess.STDOUT, start_new_session=True)
                    end = time.monotonic() + 45
                    pending = b''
                    while True:
                        lines = (pending + log.read()).split(b'\n')
                        pending = lines.pop()
                        for line in lines:
                            if b'password authentication failed for user "cyberbackup"' in line:
                                observations.add('PG отказал во входе cyberbackup')
                            pid = backend_pid.search(line)
                            if pid:
                                session = pid.group(1)
                                if local_tcp.search(line):
                                    tcp_sessions.add(session)
                                if password_auth.search(line) and session in tcp_sessions:
                                    password_sessions.add(session)
                                match = authorization.search(line)
                                if match and session in password_sessions:
                                    this_run.add(match.group(1).decode('ascii'))
                        if expected <= this_run:
                            success = True
                            break
                        if time.monotonic() >= end or process.poll() is not None:
                            break
                        time.sleep(.2)
                    if not success:
                        if not tcp_sessions:
                            observations.add('новых TCP-подключений к копии PG не зарегистрировано')
                        elif not expected.intersection(this_run):
                            observations.add('парольный вход в ожидаемую базу не подтверждён')
                        if process.poll() is not None:
                            observations.add('процесс завершился, код %d' % process.returncode)
                        else:
                            observations.add('истёк интервал проверки')
                        # Capture only fixed categories; native diagnostics can include DSNs.
                        native_error = os.pread(native_output.fileno(), 65536, 0).lower()
                        if (b'masterkey' in native_error or b'credentials' in native_error) and b'no such file' in native_error:
                            observations.add('служба сообщила об отсутствующем файле реквизитов')
                        if b'ssl is not enabled' in native_error or b'server does not support ssl' in native_error:
                            observations.add('служба сообщила об ошибке TLS подключения к PostgreSQL')
                found = expected & this_run
                if success:
                    for name in names:
                        replace_in_trial(candidate_dir / name, json.dumps(candidates[name], indent=2).encode() + b'\n', 0o600)
                        verified[name] = [MANAGER_FILES[name][1]]
                    if service == 'AccountServer' and process.poll() is None:
                        account = process
                        process = None
            finally:
                stop_group(process)
            results.append({'service': service, 'authenticated': sorted(found), 'verified': success,
                            'observations': [] if success else sorted(observations)})
            summary = 'подтверждено' if success else 'не подтверждено'
            if found:
                summary += ' (' + ', '.join(sorted(found)) + ')'
            if not success and observations:
                summary += ' — ' + ', '.join(sorted(observations))
            print(service + ': ' + summary, flush=True)
    finally:
        stop_group(account)
        for name, (payload, permissions) in original.items():
            replace_in_trial(data / name, payload, permissions)
    report = {'verified_files': sorted(verified), 'results': results}
    with (report_dir / 'verified-managers.json').open('x') as out:
        json.dump(report, out, sort_keys=True, indent=2)
        out.write('\n')
    return verified

import sys, json
from pathlib import Path
qualified = run_manager_tests(*sys.argv[1:])
with (Path('/trial') / 'database-proof.json').open('x') as out:
    json.dump(qualified, out, sort_keys=True)
MANAGER_PY

        ;;
    run) shift || true; prepare_trial "$@" ;;
    *) die "Использование: bash backupsrv-console-state.sh run [core-root]" ;;
esac
