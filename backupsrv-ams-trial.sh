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

prepare_trial() {
    [[ $EUID -eq 0 ]] || die 'Запустите от root.'
    local stock=${1:-/root/BackupSrv-files.sHxdtD/core-root.7nJSOa}
    local recovery=/root/BackupSrv-recovery.aDCP7X
    local bindir=/usr/lib/postgresql/14 sharedir=/usr/share/postgresql/14
    local self root run machine account group binary system_tool
    stock=$(realpath -e -- "$stock")
    [[ ${stock##*/} == core-root.* && -f "$stock/usr/lib/Acronis/AMS/ManagementServer" ]] || die 'Укажите каталог core-root, созданный при проверке.'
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
    --auth-local=trust --auth-host=scram-sha-256 --pwfile="$bootstrap_pw" \
    > "$logdir/initdb.log" 2>&1 || fail 'initdb не создал отдельный кластер (см. только локальный initdb.log)'
rm -f -- "$bootstrap_pw"
pglog="$data/trial-postgres.log"
server_started=1
"${aspg[@]}" "$pgbin/pg_ctl" -D "$data" -l "$pglog" -t 25 -w start \
    -o "-c jit=off -c listen_addresses=127.0.0.1 -c port=5432 -c unix_socket_directories=$socket -c password_encryption=scram-sha-256 -c log_connections=on -c lc_messages=C -c log_min_error_statement=panic" \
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

config=/var/lib/Acronis/AMS/postgresql/dml_postgresql.config
[[ -f "$config" && ! -L "$config" && $(realpath -e -- "$config") == "$config" ]] || fail 'нет обычного файла штатного шаблона DML в пробном корне'
printf '%s  %s\n' bbd613e06e5b557cb9dce242c69b55cfefa2475bb8122b2c4db5d0b7c348a38a "$config" | sha256sum --status -c - || fail 'пробный DML-файл отличается от шаблона 17.0.30924'
python3 - "$config" "$pgpass" <<'PY' | "${sql[@]}" -q > "$logdir/trial-role.log" 2>&1
import os
import pwd
import secrets
import sys
import tempfile
from xml.dom import minidom

target, pgpass = sys.argv[1:]
doc = minidom.parse(target)
cores = doc.getElementsByTagName('core')
pg = [node for node in cores if node.getAttribute('protocol') in {'postgresql', 'rel-postgres'}]
queues = [node for node in cores if node.getAttribute('protocol') == 'message-queue']
databases = {node.getAttribute('db_name') for node in pg}
if len(pg) != 14 or len(queues) != 8 or len(cores) != 22 or databases != {'cyberprotect_data', 'cyberprotect_dml_objects', 'cyberprotect_dml_archives'}:
    raise SystemExit('Непредвиденная структура пробного DML-файла')
password = secrets.token_hex(32)
values = {'user':'cyberbackup', 'password':password, 'port':'5432', 'host':'127.0.0.1'}
for core in pg:
    for key, value in values.items():
        nodes = [p for p in core.childNodes if p.nodeType == p.ELEMENT_NODE and p.tagName == 'parameter' and p.getAttribute('name') == key]
        if len(nodes) != 1:
            raise SystemExit('Неоднозначное поле пробного DML-файла')
        node = nodes[0]
        for child in list(node.childNodes):
            node.removeChild(child)
        node.appendChild(doc.createTextNode(value))
with tempfile.NamedTemporaryFile(dir=os.path.dirname(target), delete=False) as out:
    name = out.name
    out.write(doc.toxml(encoding='UTF-8'))
    ams_user = pwd.getpwnam('acronis_ams')
    os.fchown(out.fileno(), ams_user.pw_uid, ams_user.pw_gid)
    os.fchmod(out.fileno(), 0o600)
os.replace(name, target)
with open(pgpass, 'x') as out:
    out.write('127.0.0.1:5432:*:cyberbackup:' + password + '\n')
# From secrets.token_hex() only; the secret goes to psql on stdin, not argv.
print("ALTER ROLE cyberbackup PASSWORD '%s';" % password)
PY
echo '14 подключений DML настроены на изолированный кластер; заводские секции очередей сохранены.'
for db in cyberprotect_dml_objects cyberprotect_data cyberprotect_dml_archives; do
    readable=$(PGPASSFILE="$pgpass" "$pgbin/psql" -X -w -h 127.0.0.1 -p 5432 -U cyberbackup -d "$db" -v ON_ERROR_STOP=1 -Atqc "
        SELECT count(*) FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        WHERE c.relkind IN ('r','p') AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
          AND has_table_privilege(c.oid, 'SELECT');" 2>> "$logdir/probe.log") || fail "вход cyberbackup в копию $db не удался"
    printf '%s: доступных для SELECT пользовательских таблиц %s\n' "$db" "$readable"
done
rm -f -- "$pgpass"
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
account=/usr/lib/Acronis/AccountServer/account_server
account_dir=/var/lib/Acronis/AccountServer
[[ -x "$account" ]] || fail 'нет исполняемого файла AccountServer в исходных RPM'
mkdir -p "$account_dir"
cp /usr/lib/Acronis/AccountServer/roles.yml "$account_dir/roles.yml"
(umask 007; cd "$account_dir" && exec env LD_LIBRARY_PATH=/usr/lib/Acronis/AccountServer:/usr/lib/Acronis/BackupAndRecovery/Common \
    "$account" --config /usr/lib/Acronis/AccountServer/account_server.json) > "$logdir/account-start.log" 2>&1 &
account_pid=$!
if ! python3 - <<'PY'
import socket, sys, time
for attempt in range(60):
    try:
        with socket.create_connection(('127.0.0.1', 30678), timeout=.3):
            sys.exit(0)
    except OSError:
        time.sleep(.25)
sys.exit(1)
PY
then fail 'временная служба учётных записей не запустилась; причина в закрытом account-start.log'
fi
echo 'Временная служба учётных записей слушает порт 30678 в пробной сети.'
cd /var/lib/Acronis/AMS
ams=/usr/lib/Acronis/AMS/ManagementServer
[[ -x "$ams" ]] || fail 'нет бинарника AMS в пробном корне'
start_offset=$(stat -c %s "$pglog")
rc=0
install -d -o acronis_ams -g acronis -m 0770 /var/lib/Acronis/AMS/logs
(umask 007; exec timeout -k 3s 30s env LD_LIBRARY_PATH=/usr/lib/Acronis/system_libs/8.2.1:/usr/lib/Acronis/BackupAndRecovery/Common \
    "$ams") > "$logdir/ams.log" 2>&1 || rc=$?
printf 'Пробный запуск ManagementServer: код %d (124 означает истечение 30 секунд).\n' "$rc"
awk 'match($0, /(Error|error) 0x[0-9a-fA-F]+/) { code=substr($0,RSTART,RLENGTH); if (!seen[code]++ && n++<8) print code }' "$logdir/ams.log"
if grep -Fq '[server] Building component model' "$logdir/ams.log"; then
    echo 'AMS прошёл регистрацию в API Gateway и начал инициализацию компонентов.'
elif grep -Fq 'Registering service ams in ApiGateway failed' "$logdir/ams.log"; then
    echo 'AMS сообщил об ошибке регистрации в пробном API Gateway.'
fi
if grep -Fq 'permission denied for table pg_proc' "$logdir/ams.log"; then
    echo 'PostgreSQL: AMS получил отказ в доступе к pg_proc в тестовом кластере.'
fi
connections=$(python3 - "$pglog" "$start_offset" <<'PY'
import sys
dbs = [b'cyberprotect_dml_objects', b'cyberprotect_data', b'cyberprotect_dml_archives']
found = set()
with open(sys.argv[1], 'rb') as log:
    log.seek(int(sys.argv[2]))
    for line in log:
        for db in dbs:
            pattern = b'connection authorized: user=cyberbackup database=' + db
            if pattern in line:
                found.add(db)
print(', '.join(db.decode() for db in sorted(found)))
PY
)
printf 'Подтверждённые подключения AMS во время пробы: %s\n' "${connections:-не зарегистрированы}"
if [[ "$rc" != 124 ]] || [[ -z "$connections" ]] || grep -Fq 'Server start failed' "$logdir/ams.log"; then
    echo 'Итог пробы: нормальный запуск AMS не подтверждён.'
    exit 2
fi
echo 'Итог пробы: AMS подключился к копии PostgreSQL и работал до контрольной остановки. Проверка планов и входа в консоль выполняется отдельно.'

        ;;
    run) shift || true; prepare_trial "$@" ;;
    *) die 'Использование: bash backupsrv-ams-trial.sh run [путь к core-root]' ;;
esac
