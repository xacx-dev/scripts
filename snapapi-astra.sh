#!/usr/bin/env bash
# Команды для Linux-агента Кибер Бэкап 17, SnapAPI 1.0.3.
# Выполнять на машине с агентом. По умолчанию запускается только проверка.
set -euo pipefail
export PATH="$PATH:/usr/sbin:/sbin"

usage() {
    cat <<'HELP'
  bash snapapi-astra.sh check      Служба, соединения, DKMS и видимые диски
  bash snapapi-astra.sh register   Регистрация на 192.168.0.158 по маркеру
  bash snapapi-astra.sh build      Сборка при необходимости, загрузка SnapAPI и перезапуск MMS
  bash snapapi-astra.sh restart    Загрузка установленного SnapAPI и перезапуск MMS

Если агент ещё не установлен, запустите в каталоге установщика:
  sudo ./CyberBackup_17_64-bit.x86_64
Запускайте build и restart, когда на узле нет активных заданий копирования или восстановления.
После загрузки SnapAPI эти команды перезапускают MMS и показывают доступные ему диски.
Затем запустите план в веб-консоли и проверьте новую точку восстановления.
HELP
}

action=${1:-check}
case "$action" in
    -h|--help) usage; exit 0 ;;
    check|register|build|restart) ;;
    *) usage >&2; exit 2 ;;
esac
if (( EUID != 0 )); then
    echo "Запустите под root или через sudo." >&2
    exit 1
fi

kernel=$(uname -r)
version=1.0.3
ams=192.168.0.158
disk_test=/usr/lib/Acronis/BackupAndRecovery/dsk_supp_test
plugins="/lib/modules/$kernel/build/scripts/gcc-plugins"

show_disks() {
    # Показываем таблицы DISKS и VOLUMES, пропускаем большой дамп метаданных LVM.
    "$disk_test" | sed '/^------ Dumping DISKS locations ------/,$d'
}

restart_mms() {
    echo "Перезапускаю MMS для обновления списка дисков после загрузки SnapAPI."
    systemctl restart acronis_mms.service
    echo "Ожидаю 10 секунд для инициализации MMS."
    sleep 10
    systemctl is-active --quiet acronis_mms.service
    systemctl show acronis_mms.service -p ActiveState -p SubState -p MainPID
    show_disks
    if command -v acrocmd >/dev/null; then
        echo "Диски и тома по ответу MMS:"
        timeout 60 acrocmd list disks --service=mms --size_measure=gb
    else
        echo "Утилита acrocmd отсутствует. Проверьте список целевых томов в веб-консоли."
    fi
}

if [[ "$action" == check ]]; then
    hostname
    uname -r
    systemctl show acronis_mms -p LoadState -p ActiveState
    ss -ntp state established '( dport = :7780 or dport = :9877 )'
    dkms status -m snapapi26 -k "$kernel"
    lsblk -o NAME,TYPE,SIZE,FSTYPE,MOUNTPOINT
    if [[ -d /sys/module/snapapi26 ]]; then
        lsmod | grep -w snapapi26
        show_disks
    else
        echo "snapapi26 сейчас не загружен. Для установки или загрузки используйте build."
    fi
    exit 0
fi

if [[ "$action" == register ]]; then
    # Маркер создаётся в нужной консоли: Устройства → Добавить → Маркер регистрации.
    if command -v nc >/dev/null; then
        nc -vz -w 3 "$ams" 9877
        nc -vz -w 3 "$ams" 7780
    fi
    read -rsp "Маркер регистрации на $ams: " token
    printf '\n'
    [[ -n "$token" ]] || { echo "Пустой маркер."; exit 1; }
    /usr/lib/Acronis/RegisterAgentTool/RegisterAgent -o register -a "$ams:9877" --token "$token"
    unset token
    exit 0
fi

if [[ "$action" == restart ]]; then
    modprobe snapapi26
    restart_mms
    exit 0
fi

if modinfo -k "$kernel" -n snapapi26 >/dev/null 2>&1; then
    echo "Модуль для $kernel уже установлен. Проверяю загрузку и диски."
    modprobe snapapi26
    restart_mms
    exit 0
fi

# Окружение временного компилятора действует только во время сборки.
(
# Пробуем именно те два плагина, которые использует Kbuild на ядрах с ними.
probe_cc() {
    local cc=$1 flags=()
    if grep -qx 'CONFIG_GCC_PLUGIN_STACKLEAK=y' "/boot/config-$kernel"; then
        flags+=("-fplugin=$plugins/stackleak_plugin.so"
                -fplugin-arg-stackleak_plugin-arch=x86
                -fplugin-arg-stackleak_plugin-track-min-size=100)
    fi
    if grep -qx 'CONFIG_GCC_PLUGIN_STRUCTLEAK=y' "/boot/config-$kernel"; then
        flags+=("-fplugin=$plugins/structleak_plugin.so")
    fi
    "$cc" -x c -c /dev/null -o /dev/null "${flags[@]}"
}

image_rev=$(dpkg-query -W -f='${Version}' "linux-image-$kernel")
gcc_name=$(awk -F= '/^CONFIG_GCC_VERSION=[1-9][0-9]*$/ {printf "gcc-%d", $2/10000}' "/boot/config-$kernel")
[[ -n "$gcc_name" ]] || { echo "Не удалось определить версию GCC из /boot/config-$kernel."; exit 1; }
apt-get install make flex bison "linux-headers-$kernel=$image_rev"

kernel_compiler=$(sed -n 's/^CONFIG_CC_VERSION_TEXT="\(.*\)"$/\1/p' "/boot/config-$kernel")
can_use_archived_gcc=false
if [[ "$(uname -m)" == x86_64 && "$gcc_name" == gcc-8 &&
      "$kernel_compiler" == *" (AstraLinux 8.3.0-6+b1) 8.3.0" ]]; then
    can_use_archived_gcc=true
fi
if ! command -v "$gcc_name" >/dev/null && [[ "$can_use_archived_gcc" == false ]]; then
    apt-get install "$gcc_name"
fi
if command -v "$gcc_name" >/dev/null && probe_cc "$(command -v "$gcc_name")"; then
    CC=$(command -v "$gcc_name")
elif [[ "$can_use_archived_gcc" == true ]]; then
    echo "Использую отдельную сборку GCC 8.3.0-6+b1 из архива Astra Linux."
    work=$(mktemp -d /opt/snapapi-gcc8.XXXXXXXX)
    trap 'rm -rf -- "$work"' EXIT
    cd "$work"
    chmod 755 "$work"
    repo=https://dl.astralinux.ru/astra/frozen/1.7_x86-64/1.7.6/repository-base
    echo "deb $repo 1.7_x86-64 main" > astra.list
    mkdir -p lists/partial toolchain
    opts=(-o "Dir::Etc::sourcelist=$work/astra.list"
          -o "Dir::Etc::sourceparts=-"
          -o "Dir::State::lists=$work/lists")
    apt-get "${opts[@]}" update
    apt-get "${opts[@]}" download gcc-8=8.3.0-6+b1 cpp-8=8.3.0-6+b1 \
        libgcc-8-dev=8.3.0-6+b1 libisl19=0.20-2+b1
    for deb in ./*.deb; do dpkg-deb -x "$deb" toolchain; done
    CC="$work/toolchain/usr/bin/gcc-8"
    export GCC_EXEC_PREFIX="$work/toolchain/usr/lib/gcc/"
    export LD_LIBRARY_PATH="$work/toolchain/usr/lib/x86_64-linux-gnu${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
    probe_cc "$CC"
else
    echo "Для $kernel ($image_rev) нужен совместимый $gcc_name из репозитория этой сборки Astra."
    grep '^CONFIG_CC_VERSION_TEXT=' "/boot/config-$kernel" || true
    apt-cache policy "$gcc_name"
    exit 1
fi

export CC
"$CC" --version | head -n 1
if ! MAKEFLAGS="CC=$CC V=1" dkms install -m snapapi26 -v "$version" -k "$kernel"; then
    log="/var/lib/dkms/snapapi26/$version/build/make.log"
    if [[ -f "$log" ]]; then tail -n 60 "$log"; fi
    exit 1
fi
)
modprobe snapapi26
dkms status -m snapapi26 -k "$kernel"
restart_mms
