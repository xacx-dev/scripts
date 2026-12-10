#!/usr/bin/env bash
set -euo pipefail
umask 077

recovery=/root/BackupSrv-recovery.aDCP7X
archive=$recovery/acronis-files.tar.gz
configs=(
    etc/Acronis/AMS.config
    etc/Acronis/BackupAndRecovery.config
    var/lib/Acronis/Databases/ams.config
    var/lib/Acronis/AMS/user.config
)
mode=${1:-stage}

if [[ "$mode" == restore-program ]]; then
    [[ $EUID -eq 0 && $(hostname -s) == BackupSrv && $# == 2 ]] || { echo "Используйте на BackupSrv: bash $0 restore-program КАТАЛОГ_ИЗВЛЕЧЕНИЯ" >&2; exit 1; }
    if systemctl is-active --quiet acronis_ams; then
        echo "AMS работает; восстановление файлов остановлено." >&2
        exit 1
    fi
    for package in AcronisCentralizedManagementServer MonitoringServer WebConsole; do
        installed=$(rpm --dbpath /var/lib/Acronis/.rpmdb -q --qf '%{VERSION}-%{RELEASE}.%{ARCH}' "$package" || true)
        if [[ "$installed" != 17.0.30924-1.x86_64 ]]; then
            echo "$package: сборка 17.0.30924-1 не зарегистрирована. Для восстановления пакетов нужен вывод stage." >&2
            exit 1
        fi
    done
    python3 - "$2/files" <<'PY'
import hashlib, os, shutil, sys, tempfile
from pathlib import Path

source_root = Path(sys.argv[1])
files = [
    ('usr/lib/Acronis/AMS/ManagementServer', 'b24e15295b0ee08b815a5e453eedfd038c4d09e83cd0ae8725f1ddbf07ef8980', 0o755, 1714639519),
    ('usr/lib/Acronis/WebServer/acronis_web_service', 'a5236bd7c96afd542d2ec217d01119ab407052ba2c5d14a3c23df61d73c6ca47', 0o755, 1714639528),
    ('usr/sbin/acronis_ams', 'f2bed1695fbf7f9e1deae54bf73202aeb79f879d980d1ac2c14eb8f69b99a1b8', 0o755, 1714639519),
    ('etc/systemd/system/acronis_ams.service', '9ab01f6517c87e5f6adfead023aa18cfcc4c1eb9a7b6f9c9d8b4e018f15a1097', 0o644, 1714639518),
]
missing = []
for relative, checksum, mode, mtime in files:
    target = Path('/') / relative
    if target.parent.resolve() != target.parent or not target.parent.is_dir():
        raise SystemExit('Проверьте каталог пакета: ' + str(target.parent))
    if target.is_symlink() or (target.exists() and not target.is_file()):
        raise SystemExit('Проверьте тип рабочего файла: ' + str(target))
    if target.exists():
        if hashlib.sha256(target.read_bytes()).hexdigest() != checksum:
            raise SystemExit('Существующий файл отличается от RPM: ' + str(target))
    else:
        source = source_root / relative
        if hashlib.sha256(source.read_bytes()).hexdigest() != checksum:
            raise SystemExit('Ошибка проверки извлечённого файла: ' + str(source))
        missing.append((source, target, checksum, mode, mtime))
for source, target, checksum, mode, mtime in missing:
    with tempfile.NamedTemporaryFile(dir=str(target.parent), prefix='.acronis-restore-') as staged:
        with source.open('rb') as binary:
            shutil.copyfileobj(binary, staged)
        staged.flush()
        staged.seek(0)
        if hashlib.sha256(staged.read()).hexdigest() != checksum:
            raise SystemExit('Ошибка проверки копии: ' + str(target))
        os.fchown(staged.fileno(), 0, 0)
        os.fchmod(staged.fileno(), mode)
        os.utime(staged.name, (mtime, mtime))
        os.fsync(staged.fileno())
        os.link(staged.name, str(target))
        print('Восстановлен из RPM:', target)
print('Проверено программных файлов:', len(files), 'восстановлено:', len(missing))
PY
    systemctl daemon-reload
    exit 0
fi

if [[ "$mode" == restore-config ]]; then
    [[ $EUID -eq 0 && $(hostname -s) == BackupSrv ]] || { echo "Требуется root на BackupSrv." >&2; exit 1; }
    (cd "$recovery" && sha256sum -c SHA256SUMS)
    if systemctl is-active --quiet acronis_ams; then
        echo "AMS работает; восстановление файлов остановлено." >&2
        exit 1
    fi
    # Accept only regular files from this host's archive. Refuse symlinks,
    # alternate roots, and duplicates. tar restores the recorded attributes.
    candidates=$(python3 - "$archive" "${configs[@]}" <<'PY'
import sys, tarfile
allowed = set(sys.argv[2:])
found = {}
with tarfile.open(sys.argv[1], 'r|gz') as archive:
    for member in archive:
        if member.name in allowed:
            if member.name in found or not member.isfile() or not member.size:
                raise SystemExit("Проверьте тип или повтор записи: " + member.name)
            found[member.name] = True
for path in sorted(found):
    print(path)
PY
    )
    saved=0
    for path in "${configs[@]}"; do
        if [[ -e "/$path" || -L "/$path" ]]; then
            echo "Уже существует: /$path"
        elif ! grep -Fxq -- "$path" <<< "$candidates"; then
            echo "Отсутствует в копии: /$path"
        elif [[ ! -d "/${path%/*}" || $(realpath -e -- "/${path%/*}") != "/${path%/*}" ]]; then
            echo "Проверьте родительский каталог вручную: /${path%/*}"
        else
            tar --extract --gzip --file="$archive" --directory=/ --keep-old-files \
                --numeric-owner --same-permissions --acls \
                --xattrs --xattrs-include='*' -- "$path"
            echo "Восстановлен из копии этого сервера: /$path"
            saved=$((saved + 1))
        fi
    done
    echo "Восстановлено файлов: $saved"
    exit 0
fi

if [[ "$mode" != stage ]]; then
    echo "Режимы: stage [дистрибутив] [каталог], restore-config, restore-program КАТАЛОГ_ИЗВЛЕЧЕНИЯ" >&2
    exit 2
fi
bundle=${2:-/home/rcodaib/Desktops/Desktop1/CyberBackup_17_64-bit.x86_64}
parent=${3:-/root}
for tool in python3 rpm2cpio cpio; do
    command -v "$tool" >/dev/null || { echo "Требуется утилита $tool." >&2; exit 1; }
done
stage=$(mktemp -d "$parent/BackupSrv-files.XXXXXX")
stage=$(realpath -e -- "$stage")
echo "Каталог извлечения: $stage"
mkdir "$stage/rpm" "$stage/files"
python3 - "$bundle" "$stage/rpm" <<'PY'
import hashlib, os, shutil, sys, zipfile
from pathlib import Path

bundle, dest = map(Path, sys.argv[1:3])
digest = hashlib.sha256()
with bundle.open('rb') as source:
    for block in iter(lambda: source.read(1024 * 1024), b''):
        digest.update(block)
expected = 'c5ad435c3d800ea1d287b66ae523d10272c7cc0bd17e2926b82faff4f7902b81'
if digest.hexdigest() != expected:
    raise SystemExit('SHA-256 отличается от проверенного дистрибутива BackupSrv.')
packages = [name + '-17.0.30924-1.x86_64.rpm' for name in (
    'AcronisCentralizedManagementServer', 'WebConsole', 'MonitoringServer',
    'StorageServer', 'BackupAndRecoveryAgent', 'BackupAndRecoveryBootableComponents')]
packages += ['dkms-3.0.3.3-100.noarch.rpm', 'snapapi26_modules-1.0.3-1.noarch.rpm']
with zipfile.ZipFile(bundle) as archive:
    needed = sum(archive.getinfo(name).file_size for name in packages)
    if shutil.disk_usage(dest).free < needed + 512 * 1024 * 1024:
        raise SystemExit('Недостаточно места для пакетов и файлов AMS.')
    for name in packages:
        output = dest / name
        with archive.open(name) as source, output.with_suffix('.partial').open('xb') as target:
            shutil.copyfileobj(source, target, 1024 * 1024)
        os.rename(str(output.with_suffix('.partial')), str(output))
        print('RPM:', name, flush=True)
PY
ams="$stage/rpm/AcronisCentralizedManagementServer-17.0.30924-1.x86_64.rpm"
files=(
    usr/lib/Acronis/AMS/ManagementServer
    usr/lib/Acronis/WebServer/acronis_web_service
    usr/sbin/acronis_ams
    etc/systemd/system/acronis_ams.service
    var/lib/Acronis/Databases/ams.config
)
(
    cd "$stage/files"
    rpm2cpio "$ams" | cpio --extract --make-directories --no-absolute-filenames --quiet "${files[@]/#/.\/}"
    for path in "${files[@]}"; do test -s "$path" || { echo "Не извлечён $path" >&2; exit 1; }; done
)
echo "Файлы из исходного RPM извлечены в $stage/files."
if [[ -r "$archive" ]]; then
    tar -tzf "$archive" > "$stage/archive-paths.txt"
    for path in "${configs[@]}"; do
        live=нет; saved=нет
        if [[ -s "/$path" ]]; then live=есть; fi
        if grep -Fxq -- "$path" "$stage/archive-paths.txt"; then saved=есть; fi
        printf '/%s   сервер=%s   архив=%s\n' "$path" "$live" "$saved"
    done
fi
for tree in /etc/Acronis /var/lib/Acronis /var/backups; do
    [[ -d "$tree" ]] || continue
    find "$tree" -xdev -maxdepth 6 -type f \( -iname 'ams.config[._]*' -o -iname 'BackupAndRecovery.config[._]*' -o -ipath '*/AMS/user.config[._]*' \) -print
done
if [[ -f /var/lib/Acronis/Databases/ams.config ]]; then
    python3 - <<'PY'
import json
try:
    with open('/var/lib/Acronis/Databases/ams.config', encoding='utf-8-sig') as config:
        entries = json.load(config).get('databases')
    if isinstance(entries, list):
        print("Записей databases в существующем ams.config:", len(entries))
    else:
        print("ams.config имеет другую структуру; содержимое не выводится.")
except (OSError, ValueError, AttributeError):
    print("Структуру ams.config определить не удалось; файл сохранён.")
PY
fi
if [[ -d /var/lib/Acronis/.rpmdb ]] && command -v rpm >/dev/null; then
    rpm --dbpath /var/lib/Acronis/.rpmdb -q AcronisCentralizedManagementServer WebConsole MonitoringServer || true
    cp -a -- /var/lib/Acronis/.rpmdb "$stage/rpmdb-test"
    packages=()
    for package in "$stage"/rpm/*.rpm; do
        # The bootable media component was still installed before the last attempt.
        [[ ${package##*/} == BackupAndRecoveryBootableComponents-* ]] || packages+=("$package")
    done
    if rpm --dbpath "$stage/rpmdb-test" --test -Uvh "${packages[@]}" > "$stage/rpm-test.log" 2>&1; then
        echo "Проверка RPM: пройдена. Транзакция не применялась."
    else
        echo "Проверка RPM: есть ошибки. Начало отчёта:"
        head -n 16 "$stage/rpm-test.log"
    fi
fi
if command -v systemctl >/dev/null; then
    systemctl show acronis_ams --property=LoadState,ActiveState,FragmentPath || true
fi
