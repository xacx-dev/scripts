#!/usr/bin/env python3
"""КП-10.2 · cop-psy-app · Astra Linux · готовые образы 978a6124

Без аргументов или info — только локальная проверка и kp-info.txt рядом с файлом.
Для отправки в чат предназначен только kp-info.txt. Установка не требуется.

Команды выполняются по отдельности через python3 -I kp.py КОМАНДА
  merge         собрать /opt/cop-psy/.env из восьми /opt/kpp_*/.env и проверить Compose
                --support ПОЧТА и --origin URL можно задать при запуске или ответить
                на вопросы в терминале. Существующий .env не перезаписывается.
  prepare       записать конфигурации в /opt/cop-psy без замены существующих
  init URL ПУТЬ создать .env с действующими JWT_SECRET_KEY и REFRESH_SECRET_KEY из
                указанного локального файла. Остальные подключения заполнить вручную.
  http          разрешить HTTP для gitlab.abmcom.ru:5050 через reload Docker
  pull          временный docker login и загрузка 11 образов через docker-compose
                по HTTP только в доверенной сети с временным deploy token read_registry
                без постоянного входа. На время сеанса используется /dev/shm.
  tls           убрать исключение для HTTP
  check         проверить настройки, локальные образы и внешние сети, без доступа к БД
  rehearse      снять три дампа в /root/cop-psy-transition и проверить восстановление
                и миграции на изолированной копии. Рабочие приложения остаются включены.
  retry КАТАЛОГ повторить репетицию из сохранённых дампов после проверки SHA256SUMS.
                Укажите имя папки репетиции внутри /root/cop-psy-transition.
                Подключение к рабочим БД и повторный pg_dump не выполняются.
  stop-old      только в окно переключения после резервной копии. Проверит схемы
                и остановит 9 старых приложений без удаления, отключит их автозапуск.
  up            проверить ревизии PostgreSQL и запустить новый проект без сборки
  rollback-old  вернуть прежние политики и запуск после остановки новой версии
                и проверки совместимости схем.

Задайте DIAGNOSTIC_FILES_DIR для действующего каталога с blanks при его наличии.
До переключения трафика проверьте состояние всех приложений. Не запускайте две
версии одновременно на рабочих данных. Рабочий .env остаётся на сервере.
"""
import argparse
import base64
import hashlib
import hmac
import re
import secrets
import shutil
from urllib.parse import urlsplit
import datetime
import json
import os
from pathlib import Path
import signal
import socket
import subprocess as sp
import sys
import tempfile
import time

REG = 'gitlab.abmcom.ru:5050'
BASE = REG + '/thexacx/cop-psy-hmao/'
TAG = '978a6124e44f64fd205bc4bd6769ec8f1f8e9924'
# Контрольные суммы манифестов из GitLab API по HTTPS для задания 11987.
DIGEST = dict(line.split() for line in """kpp-associations sha256:ebe9608cb49d0ee7bb7198f6c05ea2f0782f8816ab0892d9f20a06a7d7764c48
kpp-auth sha256:618b2051c22e73769538f2ecf4befe9bb308a169b29bc9a35b2f5d45ac6b333f
kpp-backend sha256:cb0675f172573b8dee871226f4f333fc82bfdb92cf3470b6201a4e4fb70e0032
kpp-calendar sha256:daed85419b62044612d9df54cfbd14ece521c7a35c9f47b292aed4138cd9a134
kpp-chats sha256:026a19eb8cb217cc01ce86f30369897845db681d33b253870911da9922851ccf
kpp-conciliums sha256:66ba3c7b8749aebef5fdd13e0de116262e0a785be10014986aa95afff9bfea0e
kpp-diagnostics sha256:aa9a5325071f45bfb6fd063f413fd8d67febdc7ab6423959c684b159b69e607a
kpp-frontend sha256:741c87cbc676a3b2413abf9155f812611ba13c64328bff48fde3aae75dfb4799
kpp-notifications sha256:f6db3aefaaee649f47a6be6fb5e5fa3591829869a762e8cd8500e81dcb9ce435
nginx sha256:ce90ccc9502787e3982271d4050da9227a2280e8542c935f5452739e0a22673b
rpc-broker sha256:1f6cc164ea7dca50e09fd5ff130ffa11abb9505bf8e75b99bbf58d7b376a02c8""".splitlines())
APPS = ['kpp_fronted'] + ['kpp_' + n + '_fastapi_1' for n in
        ('backend', 'auth', 'notifications', 'diagnostics', 'conciliums', 'chats', 'calendar', 'associations')]
ROOT = Path('/root/cop-psy-transition')
CONF = Path('/etc/docker/daemon.json')


def fail(message):
    raise SystemExit(message)


def output(*args):
    return sp.check_output(args, universal_newlines=True).strip()


def run(*args, **kw):
    sp.run(args, check=True, **kw)


def store(path, data):
    with path.open('xb') as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def folder(prefix):
    return Path(tempfile.mkdtemp(prefix=datetime.datetime.now().strftime('%Y%m%d-%H%M%S-') + prefix + '-', dir=str(ROOT)))


def registry_http():
    cfg = json.loads(output('docker', 'info', '--format', '{{json .RegistryConfig.IndexConfigs}}'))
    return cfg.get(REG, {}).get('Secure') is False


def write_conf(data):
    fd, filename = tempfile.mkstemp(dir=str(CONF.parent), prefix='.psy-', suffix='.json')
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
        run('dockerd', '--validate', '--config-file=' + filename)
        os.replace(filename, str(CONF))
    finally:
        if os.path.exists(filename):
            os.unlink(filename)


def reload_docker(expected):
    run('systemctl', 'reload', 'docker')
    for _ in range(20):
        time.sleep(0.5)
        if registry_http() == expected:
            return
    fail('Docker не применил изменение. Проверьте journalctl -u docker. Restart не выполнялся.')


def http(enable):
    if registry_http() == enable:
        print('Уже настроено. HTTP для', REG, 'разрешён' if enable else 'отключён')
        return
    pid = output('systemctl', 'show', '-p', 'MainPID', '--value', 'docker')
    args = Path('/proc', pid, 'cmdline').read_bytes().split(b'\0')
    if any(a.startswith((b'--config-file', b'--insecure-registry')) for a in args):
        fail('Нестандартные параметры запуска dockerd. Конфигурация не изменена.')
    CONF.parent.mkdir(mode=0o755, exist_ok=True)
    if CONF.is_symlink() or (CONF.exists() and not CONF.is_file()):
        fail('Нестандартный daemon.json. Проверьте путь.')
    previous = CONF.read_bytes() if CONF.exists() else None
    data = json.loads(previous) if previous is not None else {}
    regs = data.setdefault('insecure-registries', [])
    if not isinstance(regs, list) or not all(isinstance(s, str) for s in regs):
        fail('Проверьте поле insecure-registries.')
    if enable:
        if REG not in regs:
            regs.append(REG)
    else:
        if REG not in regs:
            fail('Адрес разрешён не через отдельную запись в daemon.json. Файл сохранён без изменений.')
        regs.remove(REG)
    backup = folder('docker')
    store(backup / ('daemon.json' if previous is not None else 'absent'), previous or b'')
    print('Резервная копия настроек Docker', backup)
    write_conf((json.dumps(data, indent=2) + '\n').encode())
    try:
        reload_docker(enable)
    except BaseException:
        print('Восстанавливаю предыдущий файл настроек Docker', file=sys.stderr)
        if previous is None:
            CONF.unlink()
        else:
            write_conf(previous)
        sp.run(['systemctl', 'reload', 'docker'])
        raise
    print(REG, 'HTTP разрешён' if enable else 'исключение HTTP удалено')


def verify():
    for name, digest in DIGEST.items():
        ref = BASE + name
        digests = json.loads(output('docker', 'image', 'inspect', '--format', '{{json .RepoDigests}}', ref + ':' + TAG))
        if ref + '@' + digest not in (digests or []):
            fail('Не подтверждён манифест ' + name + '. Не запускайте новую версию.')
    print('Все 11 образов совпадают с манифестами GitLab для ' + TAG[:8])


def pull():
    if output('stat', '-f', '-c', '%T', '/dev/shm') != 'tmpfs':
        fail('Для временного Docker Config требуется tmpfs /dev/shm.')
    if not registry_http():
        fail('На этом хосте пока не разрешён HTTP для ' + REG + '.')
    print('Вводите только временные имя и токен проекта с read_registry. Соединение HTTP.', flush=True)
    with tempfile.TemporaryDirectory(prefix='kp-', dir='/dev/shm') as tmp:
        env = dict(os.environ, HOME=tmp, DOCKER_CONFIG=tmp)
        env.pop('DOCKER_AUTH_CONFIG', None)
        # Непустая карта auths исключает автовыбор постоянного хранилища учётных данных Docker CLI 25.
        store(Path(tmp, 'config.json'), json.dumps({'auths': {REG: {}}}).encode())
        compose = Path(tmp, 'compose.pull.yml')
        store(compose, ('services:\n' + ''.join('  %s:\n    image: %s%s:%s\n' %
              (n, BASE, n, TAG) for n in DIGEST)).encode())
        dc = ['docker-compose', '-p', 'cop-psy-download', '-f', str(compose)]
        run(*dc, 'config', '-q', cwd=tmp, env=env)
        user = input('Username deploy token: ').strip()
        if not user:
            fail('Не указано имя deploy token.')
        try:
            run('docker', 'login', '--username', user, REG, cwd=tmp, env=env)
            run(*dc, 'pull', cwd=tmp, env=env)
        finally:
            sp.run(['docker', 'logout', REG], cwd=tmp, env=env, stdout=sp.DEVNULL)
    verify()


def inspect_apps():
    result = json.loads(output('docker', 'inspect', '--type', 'container', *APPS))
    if [c['Name'].lstrip('/') for c in result] != APPS:
        fail('Изменился состав контейнеров.')
    for name, c in zip(APPS, result):
        service = 'kpp-frontend-angular' if name == 'kpp_fronted' else name[:-10].replace('_', '-')
        if not c['Config']['Image'].startswith('gitlab.devtrix.ru:4567/kpp/' + service + ':'):
            fail('Неожиданный образ ' + name + '. Действие отменено.')
        if c['HostConfig'].get('AutoRemove'):
            fail('Контейнер с автоматическим удалением: ' + name)
    return result

def stop():
    last = ROOT / 'stopped'
    if last.exists():
        fail('Сохранено состояние предыдущей остановки. См. ' + str(last))
    dst, state = backup_state()
    ids = [state[n]['id'] for n in APPS]
    store(last, dst.name.encode())
    run('docker', 'update', '--restart=no', *ids)
    active = [state[n]['id'] for n in APPS if state[n]['running']]
    if active:
        run('docker', 'stop', '-t', '60', *active)
    for c in inspect_apps():
        if c['State']['Running'] or c['HostConfig']['RestartPolicy']['Name'] != 'no':
            fail('Проверьте ' + c['Name'])
    print('Остановлены 9 старых контейнеров. Автозапуск Docker отключён, контейнеры сохранены.')


def rollback():
    last = ROOT / 'stopped'
    state = json.loads((ROOT / last.read_text() / 'state.json').read_text())
    apps = inspect_apps()
    if any(c['Id'] != state[n]['id'] for n, c in zip(APPS, apps)):
        fail('Часть контейнеров была заменена. Возврат отменён.')
    for name in reversed(APPS):
        saved = state[name]
        run('docker', 'update', '--restart=' + saved['restart'], saved['id'])
        if saved['running']:
            run('docker', 'start', saved['id'])
    last.unlink()
    print('Восстановлены прежние политики и запуск ранее работавших контейнеров.')

LAYERS = {
    "kpp-associations": "34ec243940bca8e8af1d5adc534310d27f1492cc9460f6b03541ad15852be642",
    "kpp-auth": "f613a6233e144e8e364c09130a0711c76479a78ba809bb766a0b6e5badd9f455",
    "kpp-backend": "92b2a6c98f0b864e516d0d9c7d63d36d4e7804855e746b20022c71589378faf5",
    "kpp-calendar": "9786a3a50da79c6c4824cc1620f5f9895f26593ace46320d4a33a66c3cbba246",
    "kpp-chats": "5589ee8a5695f3c87342820913759d4efc015c59e465d7d8656357a8b2d89034",
    "kpp-conciliums": "c39c5489e92f40f715c2ed310da03bccc963203340002b4af2091179d760c924",
    "kpp-diagnostics": "136bfca04fb83eb96db71b98abb99af585805fe3aa940e7fde0f3a1c79abfa3c",
    "kpp-frontend": "d631d1e7dc62b583c1463ca078eee1d4b1d5264c4dac597b011fbc6f2523102e",
    "kpp-notifications": "1ec0779a9b76b15e4c7e0403d5bb8e836854d679f73a8020d95277bd6fe1e4ee",
    "nginx": "b9051df7b20d4927637412de633960d667a922e2210457409d9c267dca67f7f0",
    "rpc-broker": "9b828c1f95e8930bd8ad14dc59b59698f52686c4a0431a543fe886b4d597f841"
}
KNOWN = frozenset("""ACCESS_SECRET_KEY ACCESS_TOKEN_EXPIRE_MINUTES ALGORITHM ALLOWED_ORIGINS ASSOCIATIONS_DB_HOST ASSOCIATIONS_DB_NAME ASSOCIATIONS_DB_PASSWORD ASSOCIATIONS_DB_PORT ASSOCIATIONS_DB_USER ASSOCIATIONS_GATEWAY ASSOCIATIONS_TOKEN AUTH_DB_HOST AUTH_DB_NAME AUTH_DB_PASSWORD AUTH_DB_PORT AUTH_DB_USER AUTH_GATEWAY AUTH_TOKEN BACKEND_GATEWAY CALENDAR_DB_HOST CALENDAR_DB_NAME CALENDAR_DB_PASSWORD CALENDAR_DB_PORT CALENDAR_DB_USER CALENDAR_GATEWAY CHATS_DB_HOST CHATS_DB_NAME CHATS_DB_PASSWORD CHATS_DB_PORT CHATS_DB_USER CHATS_GATEWAY COMPRESSION CONCILIUMS_DB_HOST CONCILIUMS_DB_NAME CONCILIUMS_DB_PASSWORD CONCILIUMS_DB_PORT CONCILIUMS_DB_USER CONCILIUMS_GATEWAY COP_PSY_BIND COP_PSY_PORT DATABASE_DSN DATABASE_HOST DATABASE_NAME DATABASE_PASSWORD DATABASE_PORT DATABASE_URL DATABASE_USER DEBUG DEV_ID DEV_KEY DIAGNOSTICS_GATEWAY DIAGNOSTICS_TOKEN DIAGNOSTIC_FILES_DIR DIAGNOSTIC_SUPERUSER DIAGNOSTIC_USER_ID DIR EDU_AUTH_GATEWAY EDU_DEV_ID EDU_DEV_KEY EDU_GATEWAY EMAIL_HOST EMAIL_HOST_PASSWORD ENVIRONMENT FILES_PATH FRONTEND_GATEWAY GAR_GATEWAY GAR_ORIGIN GAR_USE_RPC GATEWAY GRAYLOG_URL IMAGE_PREFIX IMAGE_TAG JWT_SECRET JWT_SECRET_KEY KPP_DB_HOST KPP_DB_NAME KPP_DB_PASSWORD KPP_DB_PORT KPP_DB_USER KPP_GATEWAY KPP_RPC_ASSOC_PASSWORD KPP_RPC_AUTH_PASSWORD KPP_RPC_CHATS_PASSWORD KPP_RPC_CONCILIUMS_PASSWORD KPP_RPC_DIAGNOSTICS_PASSWORD KPP_RPC_MAIN_PASSWORD KPP_RPC_NOTIFY_PASSWORD KPP_RPC_PUBLIC_ORIGIN KPP_RPC_RUN_SCHEDULER KPP_RPC_URL KPP_RUN_SCHEDULER KPP_SUPERUSER_ROLE KPP_TOKEN KPP_URL LOGGING_DIR MINIO_ACCESS_KEY MINIO_ENDPOINT MINIO_HOST MINIO_PORT MINIO_ROOT_PASSWORD MINIO_ROOT_USER MINIO_SECRET_KEY MONGODB_URL MONGO_DATABASE MONGO_DSN MONGO_HOST MONGO_INITDB_DATABASE MONGO_INITDB_ROOT_PASSWORD MONGO_INITDB_ROOT_USERNAME MONGO_PASSWORD MONGO_PORT MONGO_USER NOTIFICATIONS_GATEWAY NOTIFY_GATEWAY NOTIFY_SUPERUSER NOTIFY_TOKEN NOTIFY_USER_ID NTF_DB_HOST NTF_DB_NAME NTF_DB_PASSWORD NTF_DB_PORT NTF_DB_USER OKSM_CSV_FILE_PATH POSTGRES_DB POSTGRES_HOST POSTGRES_PASSWORD POSTGRES_USER REDIS_HOST REDIS_HOSTS REDIS_PASSWORD REDIS_PORT REDIS_URL REFRESH_SECRET_KEY REFRESH_TOKEN_EXPIRE_MINUTES ROTATION_TIME SECRET_KEY SENTRY_DSN SERVER_ALL_CERT_PATH SERVER_CERT_PATH SERVER_GATEWAY SERVER_HOST SERVER_KEY_PATH SERVER_MAX_FILE_SIZE SERVER_ORIGIN SERVER_PORT SERVER_SUPERUSER_ROLE SERVER_USE_TLS SMTP_FROM SMTP_HOST SMTP_LOGIN SMTP_PASSWORD SMTP_PORT SMTP_SENDER SMTP_START_TLS SMTP_USER SMTP_VALIDATE_CERTS SUPERUSER SUPERUSER_ID SUPPORT_RECIPIENT TIMEZONE""".split())
BUNDLE = {
    'docker-compose.yml': r'''# Подключение к существующим хранилищам. Схемы проверяют и обновляют отдельно.

x-api: &api
  restart: unless-stopped
  networks: [kpp, rpc, data]
  extra_hosts:
    - "host.docker.internal:host-gateway"
  depends_on:
    rpc-broker: {condition: service_healthy}

x-api-health: &api-health
  interval: 15s
  timeout: 15s
  retries: 10
  start_period: 45s

x-app-env: &app-env
  ENVIRONMENT: production
  DEBUG: "false"
  FORWARDED_ALLOW_IPS: "*"
  JWT_SECRET_KEY: ${JWT_SECRET_KEY:?}

x-notify: &notify
  NOTIFY_GATEWAY: "http://kpp-notifications:8003/api/v1/"
  NOTIFY_USER_ID: "-1"
  NOTIFY_SUPERUSER: psycho_superuser

x-frontend: &frontend
  FRONTEND_GATEWAY: "${KPP_RPC_PUBLIC_ORIGIN:?}/"
  KPP_GATEWAY: "http://kpp-backend:8000/api/v1/"
  KPP_SUPERUSER_ROLE: superuser
  SERVER_USE_TLS: "false"

services:
  rpc-broker:
    image: gitlab.abmcom.ru:5050/thexacx/cop-psy-hmao/rpc-broker:978a6124e44f64fd205bc4bd6769ec8f1f8e9924
    restart: unless-stopped
    command: ["-c", "/etc/nats/nats.conf"]
    environment:
      KPP_RPC_AUTH_PASSWORD: ${KPP_RPC_AUTH_PASSWORD:?}
      KPP_RPC_MAIN_PASSWORD: ${KPP_RPC_MAIN_PASSWORD:?}
      KPP_RPC_ASSOC_PASSWORD: ${KPP_RPC_ASSOC_PASSWORD:?}
      KPP_RPC_NOTIFY_PASSWORD: ${KPP_RPC_NOTIFY_PASSWORD:?}
      KPP_RPC_CHATS_PASSWORD: ${KPP_RPC_CHATS_PASSWORD:?}
      KPP_RPC_CONCILIUMS_PASSWORD: ${KPP_RPC_CONCILIUMS_PASSWORD:?}
      KPP_RPC_DIAGNOSTICS_PASSWORD: ${KPP_RPC_DIAGNOSTICS_PASSWORD:?}
    volumes:
      - ./nats.conf:/etc/nats/nats.conf:ro
    networks: [rpc]
    healthcheck:
      test:
        - CMD-SHELL
        - >-
          printf 'CONNECT {"user":"auth","pass":"%s"}\r\nPING\r\n'
          "$$KPP_RPC_AUTH_PASSWORD" |
          nc -w 2 127.0.0.1 4222 | grep -q '^PONG'
      interval: 5s
      timeout: 4s
      retries: 8

  kpp-backend:
    networks: [kpp, rpc, data, kpp_backend_psychologists, gar]
    <<: *api
    image: gitlab.abmcom.ru:5050/thexacx/cop-psy-hmao/kpp-backend:978a6124e44f64fd205bc4bd6769ec8f1f8e9924
    command: ["uvicorn", "kpp.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*", "--no-access-log"]
    environment:
      <<: [*app-env, *notify]
      DATABASE_HOST: ${KPP_DB_HOST:?}
      DATABASE_PORT: ${KPP_DB_PORT:?}
      DATABASE_NAME: ${KPP_DB_NAME:?}
      DATABASE_USER: ${KPP_DB_USER:?}
      DATABASE_PASSWORD: ${KPP_DB_PASSWORD:?}
      TIMEZONE: Asia/Yekaterinburg
      SERVER_USE_TLS: "false"
      SERVER_GATEWAY: "${KPP_RPC_PUBLIC_ORIGIN:?}/"
      FRONTEND_GATEWAY: "${KPP_RPC_PUBLIC_ORIGIN:?}/"
      SERVER_MAX_FILE_SIZE: 30MB
      SERVER_SUPERUSER_ROLE: superuser
      MINIO_HOST: ${MINIO_HOST:?}
      MINIO_PORT: ${MINIO_PORT:?}
      MINIO_ROOT_USER: ${MINIO_ROOT_USER:?}
      MINIO_ROOT_PASSWORD: ${MINIO_ROOT_PASSWORD:?}
      AUTH_GATEWAY: "http://kpp-auth:8006/api/v1/"
      GAR_GATEWAY: "${GAR_ORIGIN:?}/api/v1"
      GAR_USE_RPC: "false"
      DIAGNOSTICS_GATEWAY: "http://kpp-diagnostics:8004/api/v1/"
      ASSOCIATIONS_GATEWAY: "http://kpp-associations:8006/api/v1/"
      REFRESH_SECRET_KEY: ${REFRESH_SECRET_KEY:?}
      AUTH_TOKEN: ${AUTH_TOKEN:?}
      DIAGNOSTICS_TOKEN: ${DIAGNOSTICS_TOKEN:?}
      KPP_RPC_URL: "nats://main:${KPP_RPC_MAIN_PASSWORD:?}@rpc-broker:4222"
      KPP_RUN_SCHEDULER: ${KPP_RPC_RUN_SCHEDULER:-0}
    healthcheck:
      <<: *api-health
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/v1/health/', timeout=10)"]

  kpp-auth:
    <<: *api
    image: gitlab.abmcom.ru:5050/thexacx/cop-psy-hmao/kpp-auth:978a6124e44f64fd205bc4bd6769ec8f1f8e9924
    command: ["uvicorn", "kppauth.main:app", "--host", "0.0.0.0", "--port", "8006", "--proxy-headers", "--forwarded-allow-ips", "*", "--no-access-log"]
    environment:
      <<: [*app-env, *notify, *frontend]
      DATABASE_HOST: ${AUTH_DB_HOST:?}
      DATABASE_PORT: ${AUTH_DB_PORT:?}
      DATABASE_NAME: ${AUTH_DB_NAME:?}
      DATABASE_USER: ${AUTH_DB_USER:?}
      DATABASE_PASSWORD: ${AUTH_DB_PASSWORD:?}
      REFRESH_SECRET_KEY: ${REFRESH_SECRET_KEY:?}
      ASSOCIATIONS_GATEWAY: "http://kpp-associations:8006/api/v1/"
      KPP_TOKEN: ${KPP_TOKEN:?}
      ASSOCIATIONS_TOKEN: ${ASSOCIATIONS_TOKEN:?}
      NOTIFY_TOKEN: ${NOTIFY_TOKEN:?}
      EDU_GATEWAY: ${EDU_GATEWAY:-https://edu.invalid/}
      EDU_AUTH_GATEWAY: "${KPP_RPC_PUBLIC_ORIGIN:?}/api/auth/api/v1/"
      EDU_DEV_ID:
      EDU_DEV_KEY:
      KPP_RPC_URL: "nats://auth:${KPP_RPC_AUTH_PASSWORD:?}@rpc-broker:4222"
    healthcheck:
      <<: *api-health
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8006/api/v1/health/', timeout=10)"]

  kpp-chats:
    <<: *api
    image: gitlab.abmcom.ru:5050/thexacx/cop-psy-hmao/kpp-chats:978a6124e44f64fd205bc4bd6769ec8f1f8e9924
    command: ["uvicorn", "src.main:app", "--host", "0.0.0.0", "--port", "8002", "--proxy-headers", "--forwarded-allow-ips", "*", "--no-access-log"]
    environment:
      <<: [*app-env, *notify]
      DATABASE_HOST: ${CHATS_DB_HOST:?}
      DATABASE_PORT: ${CHATS_DB_PORT:?}
      DATABASE_NAME: ${CHATS_DB_NAME:?}
      DATABASE_USER: ${CHATS_DB_USER:?}
      DATABASE_PASSWORD: ${CHATS_DB_PASSWORD:?}
      SERVER_USE_TLS: "false"
      KPP_URL: "http://kpp-backend:8000"
      KPP_GATEWAY: "http://kpp-backend:8000/api/v1/"
      SUPERUSER: superuser
      SUPERUSER_ID: "-1"
      ALLOWED_ORIGINS: ${KPP_RPC_PUBLIC_ORIGIN:?}
      KPP_RPC_URL: "nats://chats:${KPP_RPC_CHATS_PASSWORD:?}@rpc-broker:4222"
    healthcheck:
      <<: *api-health
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8002/api/v1/health/', timeout=10)"]

  kpp-notifications:
    <<: *api
    image: gitlab.abmcom.ru:5050/thexacx/cop-psy-hmao/kpp-notifications:978a6124e44f64fd205bc4bd6769ec8f1f8e9924
    command: ["uvicorn", "src.main:app", "--host", "0.0.0.0", "--port", "8003", "--proxy-headers", "--forwarded-allow-ips", "*", "--no-access-log"]
    environment:
      <<: *app-env
      DATABASE_HOST: ${NTF_DB_HOST:?}
      DATABASE_PORT: ${NTF_DB_PORT:?}
      DATABASE_NAME: ${NTF_DB_NAME:?}
      DATABASE_USER: ${NTF_DB_USER:?}
      DATABASE_PASSWORD: ${NTF_DB_PASSWORD:?}
      KPP_URL: "http://kpp-backend:8000"
      NOTIFY_USER_ID: "-1"
      NOTIFY_SUPERUSER: psycho_superuser
      REDIS_HOST: ${REDIS_HOST:?}
      REDIS_PORT: ${REDIS_PORT:?}
      REDIS_PASSWORD:
      SMTP_HOST: ${SMTP_HOST:?}
      SMTP_PORT: ${SMTP_PORT:?}
      SMTP_START_TLS: ${SMTP_START_TLS:?}
      SMTP_VALIDATE_CERTS: ${SMTP_VALIDATE_CERTS:?}
      SMTP_SENDER: ${SMTP_SENDER:?}
      SUPPORT_RECIPIENT: ${SUPPORT_RECIPIENT:?}
      SMTP_LOGIN:
      SMTP_PASSWORD:
      ALLOWED_ORIGINS: ${KPP_RPC_PUBLIC_ORIGIN:?}
      KPP_RPC_URL: "nats://notifications:${KPP_RPC_NOTIFY_PASSWORD:?}@rpc-broker:4222"
    healthcheck:
      <<: *api-health
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8003/api/v1/health/', timeout=10)"]

  kpp-diagnostics:
    networks: [kpp, rpc, data, kpp_backend_psychologists]
    <<: *api
    image: gitlab.abmcom.ru:5050/thexacx/cop-psy-hmao/kpp-diagnostics:978a6124e44f64fd205bc4bd6769ec8f1f8e9924
    command: ["uvicorn", "src.main:app", "--host", "0.0.0.0", "--port", "8004", "--proxy-headers", "--forwarded-allow-ips", "*", "--no-access-log"]
    environment:
      <<: [*app-env, *notify]
      SERVER_USE_TLS: "false"
      SSL_CERT_FILE: /etc/ssl/certs/ca-certificates.crt
      KPP_URL: "http://kpp-backend:8000"
      MONGO_HOST: ${MONGO_HOST:?}
      MONGO_PORT: ${MONGO_PORT:?}
      MONGO_INITDB_DATABASE: ${MONGO_INITDB_DATABASE:?}
      MONGO_USER: ${MONGO_USER:?}
      MONGO_PASSWORD: ${MONGO_PASSWORD:?}
      FILES_PATH: files
      DIAGNOSTIC_USER_ID: "-1"
      DIAGNOSTIC_SUPERUSER: superuser
      KPP_RPC_REPORT_STORAGE_ORIGIN: "http://${MINIO_HOST:?}:${MINIO_PORT:?}"
      KPP_RPC_URL: "nats://diagnostics:${KPP_RPC_DIAGNOSTICS_PASSWORD:?}@rpc-broker:4222"
    volumes:
      - diagnostic_files:/app/files
    healthcheck:
      <<: *api-health
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8004/api/v1/health/', timeout=10)"]

  kpp-calendar:
    <<: *api
    image: gitlab.abmcom.ru:5050/thexacx/cop-psy-hmao/kpp-calendar:978a6124e44f64fd205bc4bd6769ec8f1f8e9924
    networks: [kpp, data]
    depends_on: {}
    command: ["uvicorn", "clndr.main:app", "--host", "0.0.0.0", "--port", "8005", "--proxy-headers", "--forwarded-allow-ips", "*", "--no-access-log"]
    environment:
      <<: *app-env
      DATABASE_HOST: ${CALENDAR_DB_HOST:?}
      DATABASE_PORT: ${CALENDAR_DB_PORT:?}
      DATABASE_NAME: ${CALENDAR_DB_NAME:?}
      DATABASE_USER: ${CALENDAR_DB_USER:?}
      DATABASE_PASSWORD: ${CALENDAR_DB_PASSWORD:?}
      KPP_URL: "http://kpp-backend:8000"
      SUPERUSER: superuser
      SUPERUSER_ID: "-1"
    healthcheck:
      <<: *api-health
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8005/api/v1/health/', timeout=10)"]

  kpp-conciliums:
    <<: *api
    image: gitlab.abmcom.ru:5050/thexacx/cop-psy-hmao/kpp-conciliums:978a6124e44f64fd205bc4bd6769ec8f1f8e9924
    command: ["uvicorn", "conciliums.main:app", "--host", "0.0.0.0", "--port", "8007", "--proxy-headers", "--forwarded-allow-ips", "*", "--no-access-log"]
    environment:
      <<: [*app-env, *notify, *frontend]
      DATABASE_HOST: ${CONCILIUMS_DB_HOST:?}
      DATABASE_PORT: ${CONCILIUMS_DB_PORT:?}
      DATABASE_NAME: ${CONCILIUMS_DB_NAME:?}
      DATABASE_USER: ${CONCILIUMS_DB_USER:?}
      DATABASE_PASSWORD: ${CONCILIUMS_DB_PASSWORD:?}
      TIMEZONE: Asia/Yekaterinburg
      KPP_RPC_URL: "nats://conciliums:${KPP_RPC_CONCILIUMS_PASSWORD:?}@rpc-broker:4222"
    healthcheck:
      <<: *api-health
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8007/api/v1/health/', timeout=10)"]

  kpp-associations:
    <<: *api
    image: gitlab.abmcom.ru:5050/thexacx/cop-psy-hmao/kpp-associations:978a6124e44f64fd205bc4bd6769ec8f1f8e9924
    command: ["uvicorn", "associations.main:app", "--host", "0.0.0.0", "--port", "8006", "--proxy-headers", "--forwarded-allow-ips", "*", "--no-access-log"]
    environment:
      <<: [*app-env, *notify, *frontend]
      DATABASE_HOST: ${ASSOCIATIONS_DB_HOST:?}
      DATABASE_PORT: ${ASSOCIATIONS_DB_PORT:?}
      DATABASE_NAME: ${ASSOCIATIONS_DB_NAME:?}
      DATABASE_USER: ${ASSOCIATIONS_DB_USER:?}
      DATABASE_PASSWORD: ${ASSOCIATIONS_DB_PASSWORD:?}
      KPP_RPC_URL: "nats://associations:${KPP_RPC_ASSOC_PASSWORD:?}@rpc-broker:4222"
    healthcheck:
      <<: *api-health
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8006/api/v1/health/', timeout=10)"]

  kpp-frontend:
    image: gitlab.abmcom.ru:5050/thexacx/cop-psy-hmao/kpp-frontend:978a6124e44f64fd205bc4bd6769ec8f1f8e9924
    restart: unless-stopped
    networks: [kpp]
    healthcheck:
      test: ["CMD-SHELL", "wget -qO - http://127.0.0.1/index.html | grep -q '<div id=\"app\">'"]
      interval: 5s
      timeout: 4s
      retries: 8

  nginx:
    image: gitlab.abmcom.ru:5050/thexacx/cop-psy-hmao/nginx:978a6124e44f64fd205bc4bd6769ec8f1f8e9924
    restart: unless-stopped
    ports:
      - "${COP_PSY_BIND:-127.0.0.1}:${COP_PSY_PORT:-8080}:80"
    environment:
      GAR_ORIGIN: ${GAR_ORIGIN:?}
      NGINX_ENVSUBST_FILTER: "^GAR_ORIGIN$$"
    extra_hosts:
      - "host.docker.internal:host-gateway"
    volumes:
      - ./psy.conf:/etc/nginx/templates/default.conf.template:ro
    depends_on:
      kpp-frontend: {condition: service_healthy}
      kpp-backend: {condition: service_healthy}
      kpp-auth: {condition: service_healthy}
      kpp-chats: {condition: service_healthy}
      kpp-notifications: {condition: service_healthy}
      kpp-diagnostics: {condition: service_healthy}
      kpp-calendar: {condition: service_healthy}
      kpp-conciliums: {condition: service_healthy}
      kpp-associations: {condition: service_healthy}
    healthcheck:
      test: ["CMD-SHELL", "wget -q -O /dev/null http://127.0.0.1/healthz || exit 1"]
      interval: 10s
      timeout: 5s
      retries: 8
    networks: [kpp, ingress, data, gar]

volumes:
  diagnostic_files:

networks:
  kpp:
    internal: true
  rpc:
    internal: true
  data:
  ingress:
  kpp_backend_psychologists:
    external: true
  gar:
    external: true
''',
    'nats.conf': r'''port: 4222
max_payload: 262144
max_connections: 256
authorization {
  timeout: 2
  users: [
    {user: "auth", password: $KPP_RPC_AUTH_PASSWORD, permissions: {
      publish: [
        "kpp.directory.lookup.v1", "kpp.directory.scopes.v1", "kpp.directory.removed.v1",
        "kpp.directory.user.v1", "kpp.directory.roles.v1", "kpp.associations.member-roles.v1",
        "kpp.notifications.email.v1"
      ]
      subscribe: ["_INBOX.auth.>", "kpp.auth.credentials.initialize.v1 auth-credentials", "kpp.auth.credentials.retire.v1 auth-credentials"]
      allow_responses: {max: 1, expires: "7s"}
    }}
    {user: "main", password: $KPP_RPC_MAIN_PASSWORD, permissions: {
      publish: [
        "kpp.auth.credentials.initialize.v1", "kpp.auth.credentials.retire.v1", "kpp.notifications.email.v1", "kpp.notifications.system.v1",
        "kpp.diagnostics.individual.read.v1", "kpp.diagnostics.group.read.v1",
        "kpp.diagnostics.methodology.read.v1",
        "kpp.diagnostics.calendar.v1", "kpp.diagnostics.card-history.v1", "kpp.diagnostics.coverage.v1", "kpp.diagnostics.profile-used.v1",
        "kpp.associations.member-roles.v1", "kpp.associations.organization-admins.v1",
        "kpp.associations.regional-manager.v1", "kpp.conciliums.file-access.v1",
        "kpp.chats.appeal-source.v1"
      ]
      subscribe: [
        "kpp.directory.lookup.v1 main-directory", "kpp.directory.removed.v1 main-directory", "kpp.directory.scopes.v1 main-directory",
        "kpp.directory.user.v1 main-directory", "kpp.directory.roles.v1 main-directory",
        "kpp.directory.association-members.v1 main-directory", "_INBOX.main.>",
        "kpp.directory.organization-type.v1 main-directory", "kpp.directory.psych-notification-contact.v1 main-directory",
        "kpp.chat-directory.actor.v1 main-directory", "kpp.chat-directory.sender.v1 main-directory",
        "kpp.chat-directory.users.v1 main-directory", "kpp.chat-directory.roles.v1 main-directory",
        "kpp.chat-directory.organization.v1 main-directory", "kpp.chat-directory.fast-contacts.v1 main-directory",
        "kpp.chat-directory.recipients.v1 main-directory",
        "kpp.directory.association-member-id.v1 main-directory", "kpp.directory.association-member-details.v1 main-directory",
        "kpp.directory.diagnostics-roster.v1 main-directory",
        "kpp.directory.diagnostics-member-group.v1 main-directory",
        "kpp.files.diagnostic-report.lookup.v1 diagnostic-files",
        "kpp.files.diagnostic-report.upload-ticket.v1 diagnostic-files",
        "kpp.files.diagnostic-report.finalize.v1 diagnostic-files",
        "kpp.files.diagnostic-report.read-ticket.v1 main-directory",
        "kpp.directory.organization.get.v1 main-directory",
        "kpp.directory.organizations.list.v1 main-directory",
        "kpp.directory.child.get.v1 main-directory",
        "kpp.directory.organization-member.get.v1 main-directory",
        "kpp.directory.organization-members.list.v1 main-directory",
        "kpp.directory.concilium-actor.v1 main-directory",
        "kpp.directory.organization-nested.list.v1 main-directory",
        "kpp.directory.child-ids.v1 main-directory",
        "kpp.directory.file-ids.v1 main-directory",
        "kpp.directory.association-user.v1 main-directory",
        "kpp.directory.association-organization.v1 main-directory",
        "kpp.directory.association-file.v1 main-directory",
        "kpp.directory.association-managers.v1 main-directory",
        "kpp.directory.association-regional-manager.v1 main-directory",
        "kpp.directory.association-event-creators.v1 main-directory"
      ]
      allow_responses: {max: 1, expires: "60s"}
    }}
    {user: "associations", password: $KPP_RPC_ASSOC_PASSWORD, permissions: {
      publish: [
        "kpp.directory.association-members.v1", "kpp.notifications.email.v1", "kpp.notifications.system.v1",
        "kpp.directory.association-member-id.v1", "kpp.directory.association-member-details.v1",
        "kpp.directory.roles.v1", "kpp.directory.association-user.v1",
        "kpp.directory.association-organization.v1",
        "kpp.directory.association-file.v1",
        "kpp.directory.association-managers.v1",
        "kpp.directory.association-regional-manager.v1",
        "kpp.directory.association-event-creators.v1"
      ]
      subscribe: [
        "kpp.associations.member-roles.v1 association-roles", "_INBOX.associations.>",
        "kpp.associations.organization-admins.v1 association-roles",
        "kpp.associations.regional-manager.v1 association-maintenance"
      ]
      allow_responses: {max: 1, expires: "12s"}
    }}
    {user: "notifications", password: $KPP_RPC_NOTIFY_PASSWORD, permissions: {
      subscribe: [
        "kpp.notifications.email.v1 notification-email", "kpp.notifications.system.v1 notification-system",
        "kpp.notifications.presence.active.v1 notification-presence"
      ]
      allow_responses: {max: 1, expires: "6s"}
    }}
    {user: "chats", password: $KPP_RPC_CHATS_PASSWORD, permissions: {
      publish: [
        "kpp.notifications.system.v1", "kpp.notifications.presence.active.v1", "kpp.directory.roles.v1",
        "kpp.chat-directory.actor.v1", "kpp.chat-directory.sender.v1", "kpp.chat-directory.users.v1",
        "kpp.chat-directory.roles.v1", "kpp.chat-directory.organization.v1",
        "kpp.chat-directory.fast-contacts.v1", "kpp.chat-directory.recipients.v1"
      ]
      subscribe: ["_INBOX.chats.>", "kpp.chats.appeal-source.v1 chats-appeals"]
      allow_responses: {max: 1, expires: "10s"}
    }}
    {user: "conciliums", password: $KPP_RPC_CONCILIUMS_PASSWORD, permissions: {
      publish: [
        "kpp.notifications.email.v1", "kpp.notifications.system.v1",
        "kpp.directory.organization.get.v1",
        "kpp.directory.organizations.list.v1",
        "kpp.directory.child.get.v1",
        "kpp.directory.organization-member.get.v1",
        "kpp.directory.organization-members.list.v1",
        "kpp.directory.concilium-actor.v1",
        "kpp.directory.organization-nested.list.v1",
        "kpp.directory.child-ids.v1",
        "kpp.directory.file-ids.v1",
        "kpp.directory.association-file.v1"
      ]
      subscribe: ["_INBOX.conciliums.>", "kpp.conciliums.file-access.v1 conciliums-files"]
      allow_responses: {max: 1, expires: "10s"}
    }}
    {user: "diagnostics", password: $KPP_RPC_DIAGNOSTICS_PASSWORD, permissions: {
      publish: [
        "kpp.notifications.email.v1", "kpp.notifications.system.v1",
        "kpp.directory.organization-type.v1", "kpp.directory.psych-notification-contact.v1",
        "kpp.directory.diagnostics-roster.v1", "kpp.directory.diagnostics-member-group.v1",
        "kpp.files.diagnostic-report.lookup.v1",
        "kpp.files.diagnostic-report.upload-ticket.v1",
        "kpp.files.diagnostic-report.finalize.v1",
        "kpp.files.diagnostic-report.read-ticket.v1"
      ]
      subscribe: [
        "_INBOX.diagnostics.>", "kpp.diagnostics.individual.read.v1 diagnostics-reads",
        "kpp.diagnostics.group.read.v1 diagnostics-reads", "kpp.diagnostics.methodology.read.v1 diagnostics-reads",
        "kpp.diagnostics.calendar.v1 diagnostics-calendar", "kpp.diagnostics.card-history.v1 diagnostics-reads",
        "kpp.diagnostics.coverage.v1 diagnostics-reads", "kpp.diagnostics.profile-used.v1 diagnostics-reads"
      ]
      allow_responses: {max: 1, expires: "6s"}
    }}
  ]
}
''',
    'psy.conf': r'''# Маршруты deploy/nginx/psy.conf для установки за внешним TLS-прокси.
resolver 127.0.0.11 valid=10s ipv6=off;

map $http_upgrade $connection_upgrade {
    default upgrade;
    ''      close;
}

# Схему берём из заголовка внешнего прокси, если он есть, иначе — свою.
map $http_x_forwarded_proto $fwd_proto {
    default $http_x_forwarded_proto;
    ''      $scheme;
}

map $server_port $frontend_upstream {
    default http://kpp-frontend:80;
    include /etc/nginx/frontend-selection/*.conf;
}

server {
    listen 80;
    server_name _;

    # У backend SERVER_MAX_FILE_SIZE=30MB; запас на multipart-обвязку.
    client_max_body_size 64m;

    # backend конвертирует документы через LibreOffice — это долго.
    proxy_read_timeout 300s;
    proxy_send_timeout 300s;
    proxy_connect_timeout 10s;

    proxy_http_version 1.1;

    # Наследуются во все location, где нет собственных proxy_set_header.
    # ВНИМАНИЕ: если location объявляет хотя бы один proxy_set_header, он
    # перекрывает ВСЕ унаследованные — поэтому в WebSocket-блоках ниже набор
    # выписан целиком.
    # $http_host (а не $host) сохраняет порт: FastAPI/uvicorn строит
    # абсолютные URL 307-редиректов (добавление/снятие слеша) из Host, и без
    # порта демо-стенд (28091) уводит браузер на 80-й порт — CORS-ошибка.
    proxy_set_header Host              $http_host;
    proxy_set_header X-Real-IP         $remote_addr;
    proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $fwd_proto;
    proxy_set_header X-Forwarded-Host  $http_host;

    # Точка для healthcheck самого nginx.
    location = /healthz {
        access_log off;
        default_type text/plain;
        return 200 "ok\n";
    }

    # ───────────────────────────── API ─────────────────────────────

    location ^~ /api/v1/ {
        set $up http://kpp-backend:8000;
        proxy_pass $up$request_uri;
    }

    # Swagger основного API. Отдельными точными location, потому что Swagger UI
    # подтягивает /openapi.json от корня домена. У остальных сервисов свой /docs
    # доступен только по локальному порту (127.0.0.1:800x) — через gateway он
    # работать не может по той же причине.
    location = /docs {
        set $up http://kpp-backend:8000;
        proxy_pass $up$request_uri;
    }

    location = /redoc {
        set $up http://kpp-backend:8000;
        proxy_pass $up$request_uri;
    }

    location = /openapi.json {
        set $up http://kpp-backend:8000;
        proxy_pass $up$request_uri;
    }

    location ^~ /api/auth/api/v1/ {
        set $up http://kpp-auth:8006;
        rewrite ^/api/auth(/api/v1/.*)$ $1 break;
        proxy_pass $up;
    }

    # /chat — то, что использует фронт; /chats — синоним на случай ручных запросов.
    location ^~ /chat/api/v1/ {
        set $up http://kpp-chats:8002;
        rewrite ^/chats?(/api/v1/.*)$ $1 break;
        proxy_pass $up;
    }

    location ^~ /chats/api/v1/ {
        set $up http://kpp-chats:8002;
        rewrite ^/chats?(/api/v1/.*)$ $1 break;
        proxy_pass $up;
    }

    location ^~ /notifications/api/v1/ {
        set $up http://kpp-notifications:8003;
        rewrite ^/notifications(/api/v1/.*)$ $1 break;
        proxy_pass $up;
    }

    # Validate selected functional roles before forwarding to a specialised service.
    location = /_functional_access {
        internal;
        set $role_check http://kpp-backend:8000/api/v1/info/authorize/;
        proxy_pass $role_check;
        proxy_pass_request_body off;
        proxy_set_header Content-Length "";
        proxy_set_header Authorization $http_authorization;
        proxy_set_header X-Policy-Path $policy_uri;
        proxy_set_header X-Policy-Method $policy_method;
    }

    location ^~ /diagnostics/api/v1/ {
        set $policy_uri $uri;
        set $policy_method $request_method;
        auth_request /_functional_access;
        set $up http://kpp-diagnostics:8004;
        rewrite ^/diagnostics(/api/v1/.*)$ $1 break;
        proxy_pass $up;
    }

    location ^~ /calendar/api/v1/ {
        set $policy_uri $uri;
        set $policy_method $request_method;
        auth_request /_functional_access;
        set $up http://kpp-calendar:8005;
        rewrite ^/calendar(/api/v1/.*)$ $1 break;
        proxy_pass $up;
    }

    location ^~ /conciliums/api/v1/ {
        set $policy_uri $uri;
        set $policy_method $request_method;
        auth_request /_functional_access;
        set $up http://kpp-conciliums:8007;
        rewrite ^/conciliums(/api/v1/.*)$ $1 break;
        proxy_pass $up;
    }

    location ^~ /associations/api/v1/ {
        set $up http://kpp-associations:8006;
        rewrite ^/associations(/api/v1/.*)$ $1 break;
        proxy_pass $up;
    }

    # Внешнему ГАР нужны только параметры адресного поиска.
    location ~ ^/gar/api/v1/(?:full-text-search|search|available_levels)?$ {
        limit_except GET { deny all; }
        proxy_pass_request_headers off;
        proxy_pass_request_body off;
        proxy_set_header Content-Length "";
        proxy_set_header Host $proxy_host;
        proxy_hide_header Set-Cookie;
        proxy_hide_header Location;
        proxy_ignore_headers X-Accel-Redirect;
        proxy_ssl_server_name on;
        proxy_ssl_verify on;
        proxy_ssl_trusted_certificate /etc/ssl/certs/ca-certificates.crt;
        proxy_ssl_verify_depth 4;
        rewrite ^/gar(/api/v1/.*)$ $1 break;
        proxy_pass ${GAR_ORIGIN};
    }

    location /gar/ {
        return 404;
    }

    # ────────────────────────── Socket.IO ──────────────────────────
    #
    # Префикс без завершающего слеша: socket.io-client добавляет слеш к path сам
    # (/sockets/?EIO=4&transport=websocket), но в некоторых версиях клиента
    # addTrailingSlash отключён — ^~ /sockets покрывает оба варианта.

    location ^~ /sockets {
        set $up http://kpp-chats:8002;
        proxy_pass $up$request_uri;

        proxy_set_header Upgrade           $http_upgrade;
        proxy_set_header Connection        $connection_upgrade;
        proxy_set_header Host              $http_host;
        proxy_set_header X-Real-IP         $remote_addr;
        proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $fwd_proto;
        proxy_set_header X-Forwarded-Host  $http_host;

        proxy_read_timeout 7d;
        proxy_send_timeout 7d;
        proxy_buffering off;
    }

    location ^~ /ntf/sockets {
        set $up http://kpp-notifications:8003;
        rewrite ^/ntf(/sockets.*)$ $1 break;
        proxy_pass $up;

        proxy_set_header Upgrade           $http_upgrade;
        proxy_set_header Connection        $connection_upgrade;
        proxy_set_header Host              $http_host;
        proxy_set_header X-Real-IP         $remote_addr;
        proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $fwd_proto;
        proxy_set_header X-Forwarded-Host  $http_host;

        proxy_read_timeout 7d;
        proxy_send_timeout 7d;
        proxy_buffering off;
    }

    # ──────────────────────── Фронтенд (SPA) ────────────────────────
    #
    # Все клиентские маршруты Angular (/auth/…, /app/…, /calendar, /notifications
    # и прочие) попадают сюда; внутри контейнера фронта работает
    # try_files $uri $uri/ /index.html.

    include /etc/nginx/frontend-routing/*.conf;

    location / {
        proxy_pass $frontend_upstream$request_uri;
    }

    # В браузере сохранён исходный путь формы. SMTP-адрес берётся из настроек
    # сервиса. Внутренний /api/v1/send/email для сервисных клиентов не меняется.
    location = /notifications/api/v1/send/email {
        client_max_body_size 48k;
        limit_req zone=support_form burst=4 nodelay;
        limit_req_status 429;
        set $up http://kpp-notifications:8003/api/v1/support/email;
        proxy_pass $up;
    }

    location ^~ /notifications/api/v1/support/ {
        return 404;
    }
}

limit_req_zone $binary_remote_addr zone=support_form:1m rate=6r/m;
''',
    '.env.example': r'''# Создайте .env один раз через init-env.py. Сохраните его при обновлении образов.
# Адрес реестра с путём проекта без схемы и без завершающего слеша.
IMAGE_PREFIX=gitlab.abmcom.ru:5050/thexacx/cop-psy-hmao
IMAGE_TAG=978a6124e44f64fd205bc4bd6769ec8f1f8e9924
# Публичный адрес кабинета с https:// без завершающего слеша.
KPP_RPC_PUBLIC_ORIGIN=
COP_PSY_BIND=127.0.0.1
COP_PSY_PORT=8080
# Включите на одном экземпляре после переключения трафика.
KPP_RPC_RUN_SCHEDULER=0

# Для compose.files.yml укажите абсолютный путь к существующим файлам диагностики.
# DIAGNOSTIC_FILES_DIR=

# PostgreSQL. Уточните адреса, порты, имена баз и учётные записи перед запуском.
# Замените ссылки на общие параметры у баз со своими реквизитами.
# Для значений с $ или # используйте одинарные кавычки.
POSTGRES_HOST=
POSTGRES_USER=
POSTGRES_PASSWORD=

KPP_DB_NAME=kpp
KPP_DB_HOST=${POSTGRES_HOST}
KPP_DB_PORT=5454
KPP_DB_USER=${POSTGRES_USER}
KPP_DB_PASSWORD=${POSTGRES_PASSWORD}

AUTH_DB_NAME=auth
AUTH_DB_HOST=${POSTGRES_HOST}
AUTH_DB_PORT=5438
AUTH_DB_USER=${POSTGRES_USER}
AUTH_DB_PASSWORD=${POSTGRES_PASSWORD}

CHATS_DB_NAME=chats
CHATS_DB_HOST=${POSTGRES_HOST}
CHATS_DB_PORT=5455
CHATS_DB_USER=${POSTGRES_USER}
CHATS_DB_PASSWORD=${POSTGRES_PASSWORD}

NTF_DB_NAME=ntf
NTF_DB_HOST=${POSTGRES_HOST}
NTF_DB_PORT=5452
NTF_DB_USER=${POSTGRES_USER}
NTF_DB_PASSWORD=${POSTGRES_PASSWORD}

CALENDAR_DB_NAME=calendar
CALENDAR_DB_HOST=${POSTGRES_HOST}
CALENDAR_DB_PORT=5435
CALENDAR_DB_USER=${POSTGRES_USER}
CALENDAR_DB_PASSWORD=${POSTGRES_PASSWORD}

CONCILIUMS_DB_NAME=conciliums
CONCILIUMS_DB_HOST=${POSTGRES_HOST}
CONCILIUMS_DB_PORT=5437
CONCILIUMS_DB_USER=${POSTGRES_USER}
CONCILIUMS_DB_PASSWORD=${POSTGRES_PASSWORD}

ASSOCIATIONS_DB_NAME=associations
ASSOCIATIONS_DB_HOST=${POSTGRES_HOST}
ASSOCIATIONS_DB_PORT=5436
ASSOCIATIONS_DB_USER=${POSTGRES_USER}
ASSOCIATIONS_DB_PASSWORD=${POSTGRES_PASSWORD}

# Укажите пользователя MongoDB с правами на базу диагностики.
MONGO_HOST=
MONGO_PORT=27017
MONGO_INITDB_DATABASE=psychodiagnostics
MONGO_USER=
MONGO_PASSWORD=

REDIS_HOST=
REDIS_PORT=6378
# Если Redis не требует пароль, закомментируйте следующую строку.
REDIS_PASSWORD=

# Нужен внутренний HTTP API MinIO и доступ к бакету files.
MINIO_HOST=kpp_backend_minio_1
MINIO_PORT=9000
MINIO_ROOT_USER=
MINIO_ROOT_PASSWORD=

# Работающий ГАР, доступный из nginx и kpp-backend. Например, http://gar:8000.
# Только http(s)://хост[:порт], без логина, пароля, пути /api/v1 и слеша в конце.
GAR_ORIGIN=http://gar_api_fastapi_1:8000

# Уведомления и обращения в поддержку. Для SMTP без входа оставьте
# SMTP_LOGIN и SMTP_PASSWORD закомментированными.
SMTP_HOST=
SMTP_PORT=587
SMTP_START_TLS=true
SMTP_VALIDATE_CERTS=true
SMTP_SENDER=
SUPPORT_RECIPIENT=
# SMTP_LOGIN=
# SMTP_PASSWORD=

# При подключении внешнего входа укажите адрес и обе переменные EDU_DEV_*.
EDU_GATEWAY=https://edu.invalid/
# EDU_DEV_ID=
# EDU_DEV_KEY=

# Ключи и подписанные сервисные токены подставит init-env.py.
JWT_SECRET_KEY=
REFRESH_SECRET_KEY=
DIAGNOSTICS_TOKEN=
AUTH_TOKEN=
KPP_TOKEN=
ASSOCIATIONS_TOKEN=
NOTIFY_TOKEN=

# У каждого клиента NATS свой пароль.
KPP_RPC_AUTH_PASSWORD=
KPP_RPC_MAIN_PASSWORD=
KPP_RPC_ASSOC_PASSWORD=
KPP_RPC_NOTIFY_PASSWORD=
KPP_RPC_CHATS_PASSWORD=
KPP_RPC_CONCILIUMS_PASSWORD=
KPP_RPC_DIAGNOSTICS_PASSWORD=
''',
    'compose.files.yml': r'''# Смонтировать существующий каталог диагностики вместе с подкаталогом blanks.
services:
  kpp-diagnostics:
    volumes:
      - type: bind
        source: ${DIAGNOSTIC_FILES_DIR:?}
        target: /app/files
''',
    'check-schema.py': r'''#!/usr/bin/env python3
"""Сверить Alembic heads внутри образа сервиса. Приложение и миграции не запускаются."""

import ast
import asyncio
import os
import re
from configparser import ConfigParser
from graphlib import TopologicalSorter
from pathlib import Path


class CheckError(Exception):
    """Статическая диагностика без значений переменных окружения и ошибок драйвера."""


def read_revision(path):
    metadata = {}
    for node in ast.parse(path.read_bytes()).body:
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        else:
            continue
        for target in targets:
            if isinstance(target, ast.Name) and target.id in (
                "revision", "down_revision", "depends_on",
            ):
                metadata[target.id] = ast.literal_eval(node.value)

    if "down_revision" not in metadata or metadata.get("depends_on") is not None:
        raise CheckError("Неподдерживаемые зависимости в миграциях образа.")
    revision = metadata.get("revision")
    parents = metadata["down_revision"]
    if parents is None:
        parents = ()
    elif isinstance(parents, str):
        parents = (parents,)
    if not isinstance(parents, (tuple, list)) or not all(
        isinstance(value, str) and value for value in (revision, *parents)
    ):
        raise CheckError("Некорректные идентификаторы миграций в образе.")
    return revision, parents


def expected_heads(workspace):
    config = ConfigParser(interpolation=None)
    with (workspace / "alembic.ini").open(encoding="utf-8-sig") as file:
        config.read_file(file)
    alembic = config["alembic"]
    if alembic.get("script_location") != "migrations" or alembic.get("version_locations"):
        raise CheckError("Неизвестный путь к миграциям Alembic в образе.")

    graph = {}
    for path in (workspace / "migrations" / "versions").glob("*.py"):
        revision, parents = read_revision(path)
        if revision in graph:
            raise CheckError("Повторная ревизия Alembic в образе.")
        graph[revision] = parents
    parent_ids = {parent for parents in graph.values() for parent in parents}
    if not graph or not parent_ids <= graph.keys():
        raise CheckError("В образе отсутствуют миграции или их предшественники.")
    TopologicalSorter(graph).prepare()  # Отказ и при цикле в отдельной ветке.
    return sorted(graph.keys() - parent_ids)


def database_settings():
    if os.getenv("DATABASE_DSN"):
        raise CheckError("Задан DATABASE_DSN. Требуются отдельные DATABASE_* из Compose.")
    settings = {}
    for name in ("host", "port", "name", "user", "password"):
        key = "DATABASE_" + name.upper()
        if not os.getenv(key):
            raise CheckError(f"В контейнере не задана переменная {key}.")
        settings[name] = os.environ[key]
    port = settings["port"]
    if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
        raise CheckError("Недопустимый DATABASE_PORT.")
    settings["port"] = int(port)
    settings["database"] = settings.pop("name")
    return settings


async def actual_heads(settings):
    import asyncpg

    connection = await asyncpg.connect(
        **settings,
        timeout=8,
        command_timeout=8,
        server_settings={"default_transaction_read_only": "on"},
    )
    try:
        async with connection.transaction(readonly=True):
            rows = await connection.fetch("SELECT version_num FROM public.alembic_version")
    except asyncpg.UndefinedTableError:
        raise CheckError("Отсутствует таблица public.alembic_version.") from None
    finally:
        await connection.close(timeout=5)

    versions = [row["version_num"] for row in rows]
    # У всех миграций проекта 12 шестнадцатеричных цифр. Не печатаем произвольные данные БД.
    if not all(isinstance(v, str) and re.fullmatch(r"[0-9a-f]{12}", v) for v in versions):
        raise CheckError("Неожиданный формат version_num в public.alembic_version.")
    return sorted(versions)


def main():
    try:
        expected = expected_heads(Path.cwd())
        actual = asyncio.run(actual_heads(database_settings()))
        if actual != expected:
            print(
                f"Расхождение Alembic. Образ — {', '.join(expected)}. "
                f"База — {', '.join(actual) or 'таблица версий пуста'}."
            )
            return 1
        print(f"Alembic heads совпали ({', '.join(expected)}).")
        return 0
    except CheckError as error:
        print(error)
    except Exception as error:
        # Сообщения драйвера и трассировки могут содержать адрес, логин и параметры доступа.
        print(f"Ошибка проверки Alembic ({type(error).__name__}).")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
''',
}

APPDIR = Path('/opt/cop-psy')
PROJECT = 'cop-psy-hmao-prod'
PG = ['kpp-' + x for x in ('backend','auth','chats','notifications','calendar','conciliums','associations')]
PEERS = {'kpp_backend_minio_1': 'kpp_backend_psychologists', 'gar_api_fastapi_1': 'gar'}
ASSETS = ('docker-compose.yml','nats.conf','psy.conf')
HERE = APPDIR


def query(*args):
    try:
        return sp.check_output(args, stderr=sp.DEVNULL, timeout=12).decode('utf-8','replace').strip()
    except (OSError, sp.SubprocessError):
        return None


def version(*args):
    v = query(*args) or ''
    match = re.fullmatch(r'([0-9]{1,3}\.[0-9]{1,3}(?:\.[0-9]{1,4})?)(?:[-.+][0-9A-Za-z._-]+)?', v)
    return match.group(1) if match else 'нет данных'


def meta(name, field):
    return query('docker','inspect','--type','container','--format',field,name)


def peer_ok(name, net):
    s = meta(name, '{{.State.Running}} {{range $n, $_ := .NetworkSettings.Networks}}{{$n}} {{end}}')
    return bool(s and s.split()[0]=='true' and net in s.split()[1:])


def health(name):
    raw = meta(name, '{{.State.Status}} {{.HostConfig.RestartPolicy.Name}} {{if .State.Health}}{{.State.Health.Status}}{{end}}')
    if not raw:
        return 'не найден или нет доступа'
    allowed = {'running','created','exited','paused','dead','removing','restarting','no',
               'always','unless-stopped','on-failure','healthy','unhealthy','starting'}
    return ' '.join(x if x in allowed else '?' for x in raw.split()[:3])


def filename_keys(path):
    # Возвращаем только имена. Не выполняем .env и не подставляем окружение.
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size>1048576:
            return None
        found = {}
        with path.open('rb') as src:
            for line in src:
                m = re.match(rb'^\s*(?:export[ \t]+)?([A-Za-z_][A-Za-z_0-9]{0,80})[ \t]*=', line.lstrip(b'\xef\xbb\xbf'))
                if m:
                    found[m.group(1).decode('ascii')] = line[m.end():].strip() not in (b'',b'""',b"''")
        return found
    except OSError:
        return None


def summary(keys):
    if keys is None:
        return 'не найден или недоступен'
    selected=set(keys) & KNOWN
    filled = ', '.join(sorted(k for k in selected if keys[k])) or '—'
    empty = ', '.join(sorted(k for k in selected if not keys[k]))
    suffix = (' / пустые ' + empty) if empty else ''
    return filled + suffix + ' / прочих ' + str(len(keys)-len(selected))


def image_state(service):
    ref = BASE + service + ':' + TAG
    fmt = '{{.Os}}/{{.Architecture}} {{join .RootFS.Layers ","}}'
    value = query('docker','image','inspect','--format',fmt,ref)
    if not value:
        return 'нет или недоступен'
    if hashlib.sha256(value.encode()).hexdigest() == LAYERS[service]:
        return 'совпадает'
    return 'слои отличаются'


def daemon_status():
    raw=query('docker','info','--format','{{json .RegistryConfig.IndexConfigs}}')
    try:
        return 'да' if json.loads(raw).get(REG,{}).get('Secure') is False else 'нет'
    except (ValueError,TypeError,AttributeError):
        return 'нет данных'


def info():
    # Только фиксированные названия, статусы и числа. Никаких логов, аргументов
    # запуска, произвольных путей, значений переменных или текста исключений.
    lines = ['КП-10.2 | выпуск '+TAG[:8]+' | '+datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%d %H:%M UTC'),
             'Docker Engine '+version('docker','version','--format','{{.Server.Version}}'),
             'docker-compose '+version('docker-compose','version','--short'),
             'Python '+'.'.join(map(str,sys.version_info[:3])),
             'Исключение HTTP для реестра проекта — '+daemon_status()]
    for label, path in [('/opt','/opt'), ('Docker',query('docker','info','--format','{{.DockerRootDir}}'))]:
        try:
            if path and path.startswith('/'):
                lines.append('Свободно '+label+' — %.1f ГиБ' % (shutil.disk_usage(path).free / 2**30))
        except (OSError,ValueError):
            pass
    ss = query('ss','-ltnH','sport = :8080')
    lines.append('TCP 8080 — '+('нет данных' if ss is None else 'занят' if ss else 'свободен'))
    lines.append('\nВнешние сервисы')
    for name, net in PEERS.items():
        lines.append(name+' — '+health(name)+' / сеть '+net+' — '+('доступна по метаданным Docker' if peer_ok(name,net) else 'не подтверждена'))
    lines.append('\nСтарые приложения | состояние, автозапуск, имена настроек')
    for name in APPS:
        lines.append(name+' — '+health(name))
        raw=meta(name,'{{range .Config.Env}}{{println (index (split . "=") 0)}}{{end}}')
        keys = None if raw is None else {k:True for k in raw.splitlines() if re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]{0,80}',k)}
        lines.append('  Docker — '+summary(keys))
        if name != 'kpp_fronted':
            path = legacy_file(name[4:-10])
            lines.append('  .env — '+summary(filename_keys(path)))
        if name=='kpp_diagnostics_fastapi_1':
            mounted=meta(name,'{{range .Mounts}}{{if eq .Destination "/app/files"}}{{.Type}}{{end}}{{end}}')
            lines.append('  /app/files — '+(mounted if mounted in ('bind','volume','tmpfs') else 'отдельное монтирование не подтверждено'))
    lines.append('\nНовая версия | локальные образы и контейнеры')
    for svc in sorted(DIGEST):
        lines.append(svc+' — '+image_state(svc)+' / '+health(PROJECT+'_'+svc+'_1'))
    deployment=filename_keys(APPDIR/'.env')
    lines.append('\nОбщий .env — '+('найден' if deployment is not None else 'не найден или недоступен'))
    if deployment is not None:
        need = set(re.findall(r'\$\{([A-Z0-9_]+):\?\}',BUNDLE['docker-compose.yml']))
        lines.append('Пустые или отсутствующие имена — '+(', '.join(sorted(k for k in need if not deployment.get(k))) or 'нет'))
    lines.append('Проверены только наличие настроек и локальные метаданные. Запросов к базам и ГАР не было.')
    return '\n'.join(lines)+'\n'


def report():
    result=info()
    path = Path(__file__).resolve().with_name('kp-info.txt')
    # Атомарная замена только нашего отчёта. Владелец каталога сможет скачать его по SFTP.
    if path.exists() and (path.is_symlink() or not path.is_file() or path.stat().st_size>1048576 or not path.read_bytes()[:64].startswith('КП-10.2 | выпуск '.encode())):
        fail('Рядом уже есть другой kp-info.txt. Перенесите его и повторите.')
    with tempfile.NamedTemporaryFile(dir=str(path.parent),prefix='.kp-info-',delete=False) as tmp:
        tmp.write(result.encode('utf-8'))
        if os.geteuid()==0:
            os.fchown(tmp.fileno(),path.parent.stat().st_uid,-1)
    os.replace(tmp.name,str(path))
    print('Готово. Для чата только',path)


SIGNING_KEYS = ("JWT_SECRET_KEY", "REFRESH_SECRET_KEY")


def service_token(secret, scope):
    # Контракт deploy/local/init-settings.py. Для уведомлений нужна отдельная роль.
    def encode(data):
        return base64.urlsafe_b64encode(data).rstrip(b"=")

    header = {"alg": "HS256", "typ": "JWT"}
    body = {
        "sub": scope,
        "user_id": -1,
        "scopes": scope,
        "auth_role": scope,
        "association": "",
    }
    message = b".".join(
        encode(json.dumps(item, separators=(",", ":")).encode())
        for item in (header, body)
    )
    signature = hmac.digest(secret.encode(), message, "sha256")
    return (message + b"." + encode(signature)).decode()


def load_keys(path):
    """Читаем только две однострочные константы, без выполнения или подстановок."""
    keys = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        name, sep, value = line.partition("=")
        name = name.strip()
        if not sep or name not in SIGNING_KEYS:
            continue
        if name in keys:
            raise SystemExit(f"Ключ {name} объявлен повторно.")
        value = value.strip()
        if re.fullmatch(r"'[^'\\]+'", value):
            value = value[1:-1]
        elif re.fullmatch(r'''"[^'"$\\]+"''', value):
            value = value[1:-1]
        elif not re.fullmatch(r'''[^'"$#\\\s]+''', value):
            raise SystemExit(f"Проверьте формат {name}. Требуется непустое значение без подстановок.")
        keys[name] = value
    missing = set(SIGNING_KEYS) - keys.keys()
    if missing:
        raise SystemExit("Отсутствуют ключи " + ", ".join(sorted(missing)))
    return keys

def render(args):
    template = (HERE / ".env.example").read_text(encoding="utf-8")
    keys = load_keys(args.keys_from) if args.keys_from else {
        name: secrets.token_hex(32) for name in SIGNING_KEYS
    }
    secret = keys["JWT_SECRET_KEY"]
    token = service_token(secret, "superuser")
    settings = {
        "IMAGE_PREFIX": args.image_prefix,
        "IMAGE_TAG": args.image_tag,
        "KPP_RPC_PUBLIC_ORIGIN": args.origin,
        "COP_PSY_PORT": str(args.port),
        **{name: f"'{value}'" for name, value in keys.items()},
        "DIAGNOSTICS_TOKEN": token,
        "AUTH_TOKEN": token,
        "KPP_TOKEN": token,
        "ASSOCIATIONS_TOKEN": token,
        "NOTIFY_TOKEN": service_token(secret, "psycho_superuser"),
    }
    if args.gar_origin:
        settings["GAR_ORIGIN"] = args.gar_origin

    lines = []
    for line in template.splitlines():
        name, sep, _ = line.partition("=")
        if sep and re.fullmatch(r"KPP_RPC_\w+_PASSWORD", name):
            settings[name] = secrets.token_hex(32)
        if sep and args.smoke and name.endswith("_DB_PORT"):
            settings[name] = "5432"
        if sep and name in settings:
            line = f"{name}={settings.pop(name)}"
        lines.append(line)
    if settings:
        raise SystemExit("В шаблоне отсутствуют параметры " + ", ".join(sorted(settings)))
    return "\n".join(lines) + "\n"


def validate_origin(parser, option, value):
    value = (value or "").rstrip("/")
    if not re.fullmatch(r"https?://[A-Za-z0-9][A-Za-z0-9._-]*(?::[0-9]+)?", value):
        parser.error(f"Укажите {option} с протоколом, доменом и при необходимости портом, без пути.")
    try:
        if urlsplit(value).port == 0:
            parser.error(f"Недопустимый порт в {option}.")
    except ValueError:
        parser.error(f"Недопустимый порт в {option}.")
    return value

# Однократный перенос. Читаем ровно восемь файлов настроек из известного набора.
LEGACY_ROOT=Path('/opt')
DB_SOURCES={'backend':'KPP','auth':'AUTH','notifications':'NTF','chats':'CHATS',
            'calendar':'CALENDAR','conciliums':'CONCILIUMS','associations':'ASSOCIATIONS'}
DB_KEYS=('HOST','PORT','NAME','USER','PASSWORD')
SOURCES=tuple(DB_SOURCES)+('diagnostics',)
SHARED={'ALGORITHM','JWT_SECRET_KEY','FRONTEND_GATEWAY','REFRESH_SECRET_KEY'}
IMPORTS={
    'backend': {'MINIO_ROOT_USER','MINIO_ROOT_PASSWORD'},
    'auth': {'EDU_GATEWAY','EDU_DEV_ID','EDU_DEV_KEY'},
    'notifications': {'REDIS_HOST','REDIS_PORT','REDIS_PASSWORD','SMTP_HOST','SMTP_PORT',
        'SMTP_START_TLS','SMTP_VALIDATE_CERTS','SMTP_SENDER','SMTP_LOGIN','SMTP_PASSWORD','SUPPORT_RECIPIENT'},
    'diagnostics': {'MONGO_HOST','MONGO_PORT','MONGO_USER','MONGO_PASSWORD','MONGO_INITDB_DATABASE'}
}


def legacy_file(name):
    return LEGACY_ROOT/('kpp_'+name)/'.env'


def parse_line_value(raw, where):
    # Однострочные значения dotenv, без запуска shell.
    raw=raw.lstrip()
    if raw[:1] not in ("'",'"'):
        return re.sub(r'\s+#.*$','',raw).strip()
    quote=raw[0]
    escapes={'\\':'\\', quote:quote}
    if quote=='"':
        escapes.update({"'":"'","t":"\t","r":"\r","n":"\n","b":"\b","f":"\f","v":"\v","a":"\a"})
    i=1
    chars=[]
    while i<len(raw):
        c=raw[i]
        i+=1
        if c==quote:
            if raw[i:].strip() and not raw[i:].lstrip().startswith('#'):
                fail('Лишние символы в '+where)
            return ''.join(chars)
        if c=='\\' and i<len(raw) and raw[i] in escapes:
            c=escapes[raw[i]]
            i+=1
        chars.append(c)
    fail('Нужна однострочная запись в '+where)


def read_legacy(name):
    path=legacy_file(name)
    if path.parent.is_symlink() or path.is_symlink() or not path.is_file() or path.stat().st_size>1048576:
        fail('Проверьте обычный файл '+str(path))
    wanted=SHARED | IMPORTS.get(name,set())
    if name in DB_SOURCES:
        wanted=wanted | {'DATABASE_'+k for k in DB_KEYS} | {'DATABASE_DSN'}
    raw={}
    for line in path.read_text(encoding='utf-8-sig').splitlines():
        m=re.match(r'^\s*(?:export[ \t]+)?([A-Za-z_][A-Za-z0-9_]*)[ \t]*=',line)
        if not m:
            continue
        key=m.group(1).upper()
        if key not in wanted:
            continue
        where=str(path)+' / '+key
        if key in raw:
            fail('Повторная настройка '+where)
        raw[key]=parse_line_value(line[m.end():],where)
    # Допускаются ссылки на другие импортируемые параметры только из этого же файла.
    resolved={}
    def resolve(key, chain):
        if key in resolved:
            return resolved[key]
        if key in chain or len(chain)>10:
            fail('Неоднозначная ссылка в '+str(path)+' / '+key)
        def local(match):
            other=match.group(1)
            if other not in raw:
                fail('Не разрешена ссылка в '+str(path)+' / '+key)
            return resolve(other,chain+(key,))
        if len(raw[key])>16384 or raw[key].count(chr(36)+'{')>20:
            fail('Слишком длинная строка в '+str(path)+' / '+key)
        value=re.sub(r'\$\{([A-Z_][A-Z_0-9]*)\}',local,raw[key])
        if len(value)>16384 or any(x in value for x in ('\x00','\r','\n',chr(36)+'{','$(')):
            fail('Сложная подстановка или многострочное значение в '+str(path)+' / '+key)
        resolved[key]=value
        return value
    return {k:resolve(k,()) for k in raw}


def valid_origin(value):
    value=value.strip().rstrip('/')
    if not re.fullmatch(r'https?://[A-Za-z0-9][A-Za-z0-9._-]*(?::[0-9]+)?',value):
        return ''
    try:
        parts=urlsplit(value)
        if parts.port==0 or parts.hostname in ('localhost','127.0.0.1','0.0.0.0','::1'):
            return ''
    except ValueError:
        return ''
    return value.lower()


def validate_dsn(name, src):
    # Если задан полный DSN, старые версии могут предпочитать его раздельным полям.
    from urllib.parse import unquote
    dsn=src.get('DATABASE_DSN')
    if not dsn:
        return
    try:
        p=urlsplit(dsn)
        ok=(p.scheme in ('postgres','postgresql','postgresql+asyncpg','postgresql+psycopg2')
            and not p.query and not p.fragment
            and p.hostname==src['DATABASE_HOST'].lower()
            and (p.port or 5432)==int(src['DATABASE_PORT'])
            and unquote(p.path[1:])==src['DATABASE_NAME']
            and unquote(p.username or '')==src['DATABASE_USER']
            and unquote(p.password or '')==src['DATABASE_PASSWORD'])
    except (ValueError,TypeError):
        ok=False
    if not ok:
        fail('Проверьте соответствие DATABASE_DSN и DATABASE_* в kpp_'+name+'. Значения не показаны.')


def require_values(src, keys, service):
    missing=[k for k in keys if not src.get(k)]
    if missing:
        fail('Проверьте '+service+' / '+', '.join(sorted(missing)))


def quoted_env(value, key):
    if any(ord(c)<32 for c in value) or value.endswith('\\') or chr(36)+'{' in value:
        fail('Проверьте специальные символы в '+key)
    if re.fullmatch(r'[A-Za-z0-9_./:@+,-]+',value):
        return value
    return "'"+value.replace('\\','\\\\').replace("'","\\'")+"'"


def merge_settings(sources, origin, recipient):
    auth=sources['auth']
    require_values(auth,SIGNING_KEYS,'kpp_auth')
    for service,src in sources.items():
        if src.get('ALGORITHM','HS256')!='HS256':
            fail('Проверьте ALGORITHM в kpp_'+service+'. Нужен совместимый алгоритм HS256.')
        for key in SIGNING_KEYS:
            if key=='JWT_SECRET_KEY' or service in ('auth','backend') or key in src:
                if src.get(key)!=auth[key]:
                    fail('Ключ '+key+' отличается или отсутствует в kpp_'+service+'. Исходные файлы оставлены без изменений.')
    values={k:auth[k] for k in SIGNING_KEYS}
    for service,prefix in DB_SOURCES.items():
        src=sources[service]
        require_values(src,['DATABASE_'+key for key in DB_KEYS],'kpp_'+service)
        validate_dsn(service,src)
        for key in DB_KEYS:
            values[prefix+'_DB_'+key]=src['DATABASE_'+key]
    for service,keys in IMPORTS.items():
        for key in keys:
            if sources[service].get(key):
                values[key]=sources[service][key]
    require_values(values,IMPORTS['diagnostics'],'kpp_diagnostics')
    require_values(values,IMPORTS['backend'],'kpp_backend')
    require_values(values,['REDIS_HOST','REDIS_PORT','SMTP_HOST','SMTP_PORT','SMTP_SENDER'],'kpp_notifications')
    for group in [('SMTP_LOGIN','SMTP_PASSWORD'),('EDU_DEV_ID','EDU_DEV_KEY')]:
        if any(values.get(k) for k in group):
            require_values(values,group,'пара настроек')
    if values.get('EDU_DEV_ID'):
        require_values(values,['EDU_GATEWAY'],'kpp_auth')
    for key in ['SMTP_VALIDATE_CERTS','SMTP_START_TLS']:
        flag=values.get(key,'true').lower()
        if flag not in ('true','false','1','0','yes','no','on','off'):
            fail('Нужен логический параметр '+key)
        values[key]='true' if flag in ('true','1','yes','on') else 'false'
    for k,v in values.items():
        if k.endswith('_PORT') and (not re.fullmatch('[0-9]{1,5}',v) or not 1<=int(v)<=65535):
            fail('Проверьте '+k)
        if k.endswith('_HOST') and v.lower() in ('localhost','127.0.0.1','0.0.0.0','::1'):
            fail(k+' указывает на сам контейнер. Уточните адрес хранилища или SMTP.')
    origins={valid_origin(src['FRONTEND_GATEWAY']) for src in sources.values() if src.get('FRONTEND_GATEWAY')}
    if not origin and len(origins)==1:
        origin=next(iter(origins))
    if not origin and sys.stdin.isatty():
        origin=input('Укажите публичный адрес кабинета с https:// без пути: ').strip()
    origin=valid_origin(origin or '')
    if not origin:
        fail('Уточните публичный адрес кабинета через merge --origin https://домен')
    values['KPP_RPC_PUBLIC_ORIGIN']=origin
    recipient=recipient or values.get('SUPPORT_RECIPIENT','')
    if not recipient and sys.stdin.isatty():
        recipient=input('Адрес почты получателя обращений поддержки (SUPPORT_RECIPIENT): ').strip()
    if not re.fullmatch(r'[^@\s<>,;]+@[^@\s<>,;]+\.[^@\s<>,;]+',recipient):
        fail('Укажите действующий адрес поддержки локально при запуске merge или через --support.')
    values['SUPPORT_RECIPIENT']=recipient
    # Внешние контейнеры не меняем. Для межсервисных обращений используем адреса нового проекта.
    values.update(IMAGE_PREFIX=BASE.rstrip('/'),IMAGE_TAG=TAG,
                  GAR_ORIGIN='http://gar_api_fastapi_1:8000',
                  MINIO_HOST='kpp_backend_minio_1',MINIO_PORT='9000',
                  COP_PSY_BIND='127.0.0.1',COP_PSY_PORT='8080',KPP_RPC_RUN_SCHEDULER='0')
    token=service_token(auth['JWT_SECRET_KEY'],'superuser')
    for name in ('AUTH_TOKEN','KPP_TOKEN','DIAGNOSTICS_TOKEN','ASSOCIATIONS_TOKEN'):
        values[name]=token
    values['NOTIFY_TOKEN']=service_token(auth['JWT_SECRET_KEY'],'psycho_superuser')
    for key in re.findall(r'^(KPP_RPC_[A-Z_]+_PASSWORD)=',BUNDLE['.env.example'],re.M):
        values[key]=secrets.token_hex(32)
    required=set(re.findall(r'\$\{([A-Z0-9_]+):\?\}',BUNDLE['docker-compose.yml']))
    require_values(values,required,'обязательные переменные')
    lines=['# Общая конфигурация КП. Только для этого сервера. Не отправлять в чат.']
    for key in sorted(values):
        lines.append(key+'='+quoted_env(values[key],key))
    lines+=['# Проверьте прежний каталог диагностики перед переключением.',
            '# DIAGNOSTIC_FILES_DIR=']
    return '\n'.join(lines)+'\n'


def merge():
    parser=argparse.ArgumentParser(prog='kp.py merge')
    parser.add_argument('--origin')
    parser.add_argument('--support')
    args=parser.parse_args(sys.argv[2:])
    target=APPDIR/'.env'
    if target.exists() or target.is_symlink():
        fail('Общий .env уже существует. Перезапись исключена. Для проверки выполните info.')
    sources={s:read_legacy(s) for s in SOURCES}
    print('Найдены все восемь файлов. Исходные .env останутся на месте.')
    text=merge_settings(sources,args.origin,args.support)
    render_files()
    # Перед публикацией проверяем конфигурацию без печати и без вызовов приложений.
    with tempfile.NamedTemporaryFile(dir=str(APPDIR),prefix='.merge-',mode='wb') as f:
        f.write(text.encode('utf-8'))
        f.flush()
        os.fsync(f.fileno())
        cmd=['docker-compose','-p',PROJECT,'--env-file',f.name,'-f','docker-compose.yml']
        if not dc(cmd,'config','-q'):
            fail('docker-compose config -q не прошёл. Итоговый .env не записан.')
        os.link(f.name,str(target))
    print('Создан /opt/cop-psy/.env с правами 600. Настройки семи PostgreSQL перенесены раздельно.')
    print('Проверена только конфигурация. Контейнеры не изменены. Проверьте файлы диагностики, SMTP и вход через EDU до переключения.')
    report()


# Одноразовая репетиция именно с ревизий, установленных на cop-psy-app.
# Доступ к рабочим БД есть только у клиента pg_dump. Копии живут в tmpfs.
TRIAL = {
    'backend': ('9e037f93e098', '9c1712000002', 'users',
                """SELECT to_regclass('public.uq_share_post_single') IS NOT NULL
                      AND to_regclass('public.manager_approved_program') IS NOT NULL
                      AND EXISTS (SELECT 1 FROM pg_trigger WHERE tgrelid='public.users'::regclass
                                  AND tgname='kp_directory_audit')
                      AND NOT EXISTS (SELECT 1 FROM public.addresses a WHERE NOT a.personal AND
                           a.id IN (SELECT legal_address_id FROM public.users
                                    UNION SELECT actual_address_id FROM public.users))"""),
    'chats': ('abd78444e23d', '9c1612a00001', 'messages',
              """SELECT count(*)=3 FROM information_schema.columns WHERE table_schema='public'
                 AND table_name='messages' AND column_name IN ('attachment_name','attachment_size','attachment_data')"""),
    'conciliums': ('31a1edfb0a78', '9c1612c00001', 'concilium',
                   """SELECT count(*)=3 FROM information_schema.columns WHERE table_schema='public'
                      AND table_name IN ('document','final_document','file') AND column_name='author_member_id'"""),
}


def trial_diagnostic(args, stderr):
    # Сообщения драйверов могут содержать значения строк и текст SQL.
    # В консоль попадают только готовые фразы из фиксированного списка.
    stage=next((x for x in ('createdb','pg_restore','psql','alembic','python','pg_isready','stop')
                if x in args),'Docker')
    if stage=='pg_restore' and '--list' in args:
        stage='pg_restore --list'
    if 'dump' in args:
        stage='pg_dump'
    reason='неопознанная ошибка'
    msg=(stderr or b'').lower()
    for token,explanation in (
        (b'no space left on device','исчерпано место в контейнере или tmpfs'),
        (b'out of memory','нехватка памяти'),
        (b'permission denied to create extension','недостаточно прав для установки расширения'),
        (b'must be owner of extension','расширение принадлежит другой роли'),
        (b'shared_preload_libraries','нужна предварительная загрузка библиотеки PostgreSQL'),
        (b'is not available','зависимость недоступна'),
        (b'could not open extension control file','в образе нет расширения'),
        (b'could not open file','не удалось открыть файл'),
        (b'unsupported version','неподдерживаемая версия архива'),
        (b'not appear to be a valid archive','неверный формат дампа'),
        (b'end of file','неожиданный конец архива'),
        (b'could not read from input file','ошибка чтения архива'),
        (b'could not read from input','ошибка чтения архива'),
        (b'could not uncompress','ошибка распаковки архива'),
        (b'password authentication failed','ошибка аутентификации PostgreSQL'),
        (b'could not translate host name','не разрешается имя сервера'),
        (b'connection refused','сервер не принял соединение'),
        (b'no pg_hba.conf entry','нет подходящего правила подключения PostgreSQL'),
        (b'permission denied','недостаточно прав'),
        (b'must be owner','другая роль владеет объектом'),
        (b'must be superuser','нужны права администратора PostgreSQL'),
        (b'duplicate key','нарушение уникальности'),
        (b'violates foreign key','нарушена внешняя ссылка'),
        (b'violates not-null','обязательное поле не заполнено'),
        (b'violates check constraint','нарушено ограничение CHECK'),
        (b'collation','ошибка локали или порядка сортировки'),
        (b'does not exist','не найден требуемый объект'),
        (b'already exists','объект уже существует'),
        (b'could not execute query','ошибка выполнения SQL'),
        (b'network','ошибка сети Docker'),
    ):
        if token in msg:
            reason=explanation
            break
    return stage+' — '+reason


def trial_docker(*args, **kw):
    env={'PATH':os.environ['PATH'],'HOME':'/root','DOCKER_HOST':'unix:///var/run/docker.sock'}
    try:
        return sp.run(['docker']+list(args),env=env,stderr=sp.PIPE,
                      stdout=kw.pop('stdout',sp.PIPE),timeout=kw.pop('timeout',180),
                      check=True,**kw).stdout
    except sp.CalledProcessError as error:
        error.diagnostic=trial_diagnostic(args,error.stderr)
        error.stderr=error.stdout=None
        raise


def dump_settings(service):
    prefix=DB_SOURCES[service]+'_DB_'
    values={}
    for line in (APPDIR/'.env').read_text(encoding='utf-8-sig').splitlines():
        key,sep,raw=line.partition('=')
        if sep and key.startswith(prefix) and key[len(prefix):] in DB_KEYS:
            field=key[len(prefix):]
            value=parse_line_value(raw,key)
            if field in values or not value or quoted_env(value,key)!=raw:
                fail('Нужны однозначные параметры '+key+' из merge.')
            values[field]=value
    if (set(values)!=set(DB_KEYS) or not re.fullmatch(r'[A-Za-z0-9._-]+',values['HOST'])
            or not re.fullmatch(r'[A-Za-z0-9._-]+',values['NAME'])
            or not re.fullmatch(r'[0-9]{1,5}',values['PORT']) or not 1<=int(values['PORT'])<=65535):
        fail('Проверьте параметры '+prefix+' в общем .env.')
    # Передать только клиенту через stdin. Пароля нет в docker inspect и аргументах.
    return ''.join(values[field]+'\n' for field in DB_KEYS).encode()


def save_trial_dump(image, service, directory):
    # Отдельный клиент в сети data. Нет томов, приложений и подключений к контейнеру ГАР.
    script=r'''
set -eu
IFS= read -r PGHOST
IFS= read -r PGPORT
IFS= read -r PGDATABASE
IFS= read -r PGUSER
IFS= read -r PGPASSWORD
export PGHOST PGPORT PGDATABASE PGUSER PGPASSWORD PGCONNECT_TIMEOUT=8
export PGOPTIONS="-c default_transaction_read_only=on -c lock_timeout=5s"
rev=$(psql -XwAtq -v ON_ERROR_STOP=1 -c "SELECT version_num FROM public.alembic_version
    WHERE current_setting('server_version_num')::int/10000=16 AND NOT pg_is_in_recovery()") || exit 43
[ "$rev" = "$1" ] || exit 42
exec pg_dump -w -Fc --lock-wait-timeout=5s
'''
    dest=directory/(service+'.dump')
    tmp=dest.with_suffix('.partial')
    try:
        with tmp.open('xb') as f:
            trial_docker('run','--rm','--pull=never','--network',PROJECT+'_data','--log-driver=none',
                         '--user','postgres','--read-only','--tmpfs','/tmp:size=32m','-i',
                         '--entrypoint','sh',image,'-c',script,'dump',TRIAL[service][0],
                         input=dump_settings(service),stdout=f,timeout=300)
            f.flush()
            os.fsync(f.fileno())
        with tmp.open('rb') as f:
            if f.read(5)!=b'PGDMP':
                fail('Не подтверждён формат pg_dump для '+service)
        tmp.rename(dest)
    finally:
        if tmp.is_file():
            tmp.unlink()
    return dest


def trial_digest(path):
    digest=hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda:f.read(1024*1024),b''):
            digest.update(chunk)
    return digest.hexdigest()


def trial_app(image, pg, service, password, check=False):
    # Только синтетическая конфигурация. В сетевом пространстве копии есть лишь loopback.
    fake=dict(DATABASE_HOST='127.0.0.1',DATABASE_PORT='5432',DATABASE_NAME=service,
              DATABASE_USER='kp_copy',DATABASE_PASSWORD=password,ENVIRONMENT='development',
              JWT_SECRET_KEY=secrets.token_hex(32),REFRESH_SECRET_KEY=secrets.token_hex(32),
              KPP_GATEWAY='http://127.0.0.1:1',NOTIFY_GATEWAY='http://127.0.0.1:1',
              NOTIFY_USER_ID='-1',NOTIFY_SUPERUSER='psycho_superuser',KPP_SUPERUSER_ROLE='superuser',
              SUPERUSER_ID='-1',SUPERUSER='superuser',MINIO_HOST='127.0.0.1',MINIO_PORT='1',
              MINIO_ROOT_USER='trial',MINIO_ROOT_PASSWORD=secrets.token_hex(24),
              DIAGNOSTICS_TOKEN='trial',KPP_RUN_SCHEDULER='0',GAR_USE_RPC='false',
              NO_PROXY='127.0.0.1,localhost',no_proxy='127.0.0.1,localhost')
    opts=['run','--rm','--pull=never','--log-driver=none','--network','container:'+pg,
          '--read-only','--tmpfs','/tmp:size=32m','--cap-drop=ALL','--security-opt=no-new-privileges']
    for key,value in fake.items():
        opts+=['-e',key+'='+value]
    if check:
        trial_docker(*opts,'-i','--entrypoint','python',image,'-I','-B','-',
                     input=BUNDLE['check-schema.py'].encode())
    else:
        trial_docker(*opts,'--entrypoint','alembic',image,'upgrade',TRIAL[service][1])


def trial_sql(pg, db, sql, user='kp_copy'):
    return trial_docker('exec','-i','--user','postgres',pg,'psql','-XwAtq',
                        '-U',user,'-d',db,'-v','ON_ERROR_STOP=1',input=(sql+';\n').encode()).strip()


def trial_restore_options(pg, service, dump):
    # Смотрим только оглавление. Из дампа под postgres ничего не исполняется.
    with dump.open('rb') as f:
        toc=trial_docker('exec','-i','--user','postgres',pg,'pg_restore','--list',stdin=f)
    entries=toc.splitlines(keepends=True)
    stat=re.compile(rb'[0-9]+; [0-9]+ [0-9]+ EXTENSION - pg_stat_statements\s*')
    comment=re.compile(rb'[0-9]+; [0-9]+ [0-9]+ COMMENT - EXTENSION pg_stat_statements\s*')
    if not any(stat.fullmatch(line) for line in entries):
        print(service,'— в оглавлении нет pg_stat_statements.',flush=True)
        return []
    print(service,'— найдено pg_stat_statements, создаю расширение только в копии.',flush=True)
    trial_sql(pg,service,'CREATE EXTENSION pg_stat_statements WITH SCHEMA public',user='postgres')
    if trial_sql(pg,service,'SELECT count(*)>=0 FROM public.pg_stat_statements')!=b't':
        fail('В копии недоступно pg_stat_statements.')
    # Восстанавливаем все остальные записи, включая комментарии прикладных таблиц.
    # Перечень существует только в tmpfs этой одноразовой копии.
    plan=b''.join(line for line in entries if not stat.fullmatch(line) and not comment.fullmatch(line))
    trial_docker('exec','-i','--user','postgres',pg,'sh','-ec',
                 'umask 077; cat > /var/lib/postgresql/data/kp-restore.list',input=plan)
    return ['--use-list=/var/lib/postgresql/data/kp-restore.list']


def trial_restore(pg, service, dump, image, pw):
    old,new,table,verify=TRIAL[service]
    print(service,'— создание пустой БД в изолированном PostgreSQL',flush=True)
    trial_docker('exec','--user','postgres',pg,'createdb','-U','postgres','-O','kp_copy',service)
    options=trial_restore_options(pg,service,dump)
    print(service,'— восстановление в изолированной копии',flush=True)
    with dump.open('rb') as f:
        trial_docker('exec','-i','--user','postgres',pg,'pg_restore','-w','-U','kp_copy','-d',service,
                     '--exit-on-error','--single-transaction','--no-owner','--no-acl','--no-tablespaces',*options,stdin=f)
    print(service,'— проверка восстановленной БД',flush=True)
    def query_copy(sql):
        return trial_sql(pg,service,sql)
    revision='SELECT version_num FROM public.alembic_version'
    count='SELECT count(*) FROM public.'+table
    if query_copy(revision)!=old.encode():
        fail('Исходная ревизия копии не совпала для '+service)
    if service=='backend' and query_copy('SELECT EXISTS(SELECT 1 FROM public.share_post '
                                        'WHERE post_id IS NOT NULL GROUP BY post_id HAVING count(*)>1)')!=b'f':
        fail('В копии есть повторы share_post.post_id. Обновление рабочей базы не выполнялось.')
    before=query_copy(count)
    print(service,'— Alembic на копии',old,'→',new,flush=True)
    trial_app(image,pg,service,pw)
    print(service,'— проверка результата',flush=True)
    trial_app(image,pg,service,pw,check=True)
    if query_copy(revision)!=new.encode() or query_copy(verify)!=b't' or query_copy(count)!=before:
        fail('Не прошла контрольная проверка копии '+service)
    print(service,'— OK, ревизия и структура проверены, число строк '+table+' сохранено.',flush=True)


def trial_cluster(image, apps, directory):
    token=secrets.token_hex(12)
    name='kp-rehearsal-'+token
    label='kp.rehearsal='+token
    pw=secrets.token_hex(24)
    try:
        pg=trial_docker('run','--rm','--pull=never','-d','--name',name,'--label',label,
                        '--network','none','--log-driver=none','--tmpfs','/var/lib/postgresql/data:size=384m',
                        '-e','POSTGRES_PASSWORD='+secrets.token_hex(32),image,
                        '-c','shared_preload_libraries=pg_stat_statements').decode().strip()
        if not re.fullmatch('[a-f0-9]{64}',pg) or trial_docker(
                'inspect','--type','container','--format','{{.HostConfig.NetworkMode}}',pg).strip()!=b'none':
            fail('Изоляция временного PostgreSQL не подтверждена.')
        for _ in range(60):
            try:
                trial_docker('exec',pg,'pg_isready','-h','127.0.0.1','-U','postgres','-t','1',timeout=6)
                break
            except sp.CalledProcessError:
                time.sleep(1)
        else:
            fail('Временный сервер PostgreSQL не готов.')
        trial_sql(pg,'postgres',"CREATE ROLE kp_copy LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD '"+pw+"'",
                  user='postgres')
        for service in TRIAL:
            trial_restore(pg,service,directory/(service+'.dump'),apps[service],pw)
    finally:
        # На сбое или прерывании убираем только свой временный кластер с уникальной меткой.
        own=trial_docker('ps','-aq','--no-trunc','--filter','label='+label,'--filter','name=^/'+name+'$').decode().split()
        if own:
            if len(own)!=1 or not re.fullmatch('[a-f0-9]{64}',own[0]):
                fail('Проверьте временный контейнер '+name)
            trial_docker('stop','-t','8',own[0])
        if trial_docker('ps','-q','--filter','label='+label).strip():
            fail('Проверьте остановку временного контейнера '+name)


def trial_saved(saved):
    if not re.fullmatch(r'[0-9]{8}-[0-9]{6}-rehearsal-[a-zA-Z0-9_-]{8}',saved):
        fail('Укажите только имя папки репетиции из /root/cop-psy-transition.')
    directory=ROOT/saved
    files=[directory/(s+'.dump') for s in TRIAL]
    manifest=directory/'SHA256SUMS'
    for path in [directory,manifest]+files:
        if (path.is_symlink() or not (path.is_dir() if path==directory else path.is_file())
                or path.stat().st_uid or path.stat().st_mode & 0o077):
            fail('Каталог или файл репетиции отсутствует либо права отличаются от исходных.')
    ok=directory/'REHEARSAL_OK'
    if ok.exists() or ok.is_symlink():
        fail('В каталоге уже есть отметка REHEARSAL_OK. Она оставлена без изменений.')
    digests={path:trial_digest(path) for path in files}
    expected=''.join(d+'  '+p.name+'\n' for p,d in digests.items()).encode()
    if manifest.stat().st_size!=len(expected) or manifest.read_bytes()!=expected:
        fail('SHA256SUMS не совпадает с тремя дампами. Восстановление отменено.')
    print('Проверены SHA256SUMS всех трёх дампов. Повторный pg_dump не выполняется.',flush=True)
    return directory,digests


def rehearse(saved=None):
    if saved is not None:
        directory,digests=trial_saved(saved)
        if any(image_state('kpp-'+s)!='совпадает' for s in TRIAL):
            fail('Сверьте локальные образы backend, chats и conciliums с выпуском 978a6124.')
    else:
        preflight()
        if shutil.disk_usage(str(ROOT)).free < 512*1024**2:
            fail('Недостаточно места для копий в '+str(ROOT))
        directory=folder('rehearsal')
        digests={}
    pg=query('docker','image','inspect','--format','{{.Id}}','postgres:16') or ''
    if not re.fullmatch('sha256:[0-9a-f]{64}',pg):
        fail('На cop-psy-app нет локального тега postgres:16. Загрузка не выполнялась.')
    print('Закрытый каталог репетиции',directory,flush=True)
    try:
        apps={s:trial_docker('image','inspect','--format','{{.Id}}',BASE+'kpp-'+s+':'+TAG).decode().strip()
              for s in TRIAL}
        if not all(re.fullmatch('sha256:[0-9a-f]{64}',i) for i in apps.values()):
            fail('Не удалось определить образы для репетиции.')
        if saved is None:
            for service in TRIAL:
                print(service,'— pg_dump, рабочая база только для чтения',flush=True)
                path=save_trial_dump(pg,service,directory)
                digests[path]=trial_digest(path)
                print(service,'— дамп сохранён, байт',path.stat().st_size,flush=True)
            store(directory/'SHA256SUMS',''.join(d+'  '+p.name+'\n' for p,d in digests.items()).encode())
        print('Запуск временного PostgreSQL 16 без внешней сети.',flush=True)
        trial_cluster(pg,apps,directory)
        if any(trial_digest(p)!=d for p,d in digests.items()):
            fail('Контрольная сумма дампа изменилась.')
    except sp.CalledProcessError as e:
        if e.returncode==43:
            fail('Клиент PostgreSQL не смог прочитать ревизию. Проверьте доступ из сети '+PROJECT+'_data.')
        if e.returncode==42:
            fail('Исходный сервер или ревизия отличаются от ожидаемых. Рабочие схемы не менялись.')
        fail('Репетиция прервана. '+getattr(e,'diagnostic','Ошибка Docker')+
             ', код '+str(e.returncode)+'. Рабочие схемы не менялись.')
    except sp.TimeoutExpired:
        fail('Время ожидания истекло. Проверьте временные контейнеры. Рабочие схемы не менялись.')
    store(directory/'REHEARSAL_OK',(TAG+'\n').encode())
    print('Репетиция пройдена. Три дампа восстановлены, миграции проверены на копиях.')
    print('Временный PostgreSQL остановлен. Рабочие базы и приложения оставлены без изменений.')
    print('Дампы сняты в разное время при работающей системе. До переключения нужен финальный срез.')



def render_files():
    APPDIR.mkdir(mode=0o700,parents=True,exist_ok=True)
    if APPDIR.is_symlink() or APPDIR.stat().st_uid or APPDIR.stat().st_mode & 0o022:
        fail('Каталог проекта должен принадлежать root, без записи для группы и остальных.')
    for name in ASSETS:
        asset(name)
    if not (APPDIR/'.env').exists():
        asset('.env.example')


def asset(name):
    dst=APPDIR/name
    data=BUNDLE[name].encode()
    if dst.is_symlink() or (dst.exists() and (not dst.is_file() or dst.read_bytes()!=data)):
        fail('Существующий файл отличается, сохранён без изменений: '+name)
    if not dst.exists():
        store(dst,data)


def compose():
    render_files()
    path = APPDIR/'.env'
    if path.is_symlink() or not path.is_file():
        fail('Нет /opt/cop-psy/.env. Подготовьте его по шаблону .env.example и сохраните действующие ключи.')
    if path.stat().st_uid or path.stat().st_mode & 0o077:
        fail('Проверьте владельца root и права 600 у /opt/cop-psy/.env.')
    cmd = ['docker-compose','-p',PROJECT,'--env-file',str(path),'-f','docker-compose.yml']
    for line in path.read_text(encoding='utf-8-sig').splitlines():
        if re.match(r'^\s*DIAGNOSTIC_FILES_DIR\s*=',line):
            value=line.split('=',1)[1].strip().strip('"\'')
            if value:
                if not value.startswith('/') or not (Path(value)/'blanks').is_dir():
                    fail('Уточните путь DIAGNOSTIC_FILES_DIR. Каталог blanks не найден.')
                asset('compose.files.yml')
                cmd+=['-f','compose.files.yml']
            break
    return cmd


def dc(cmd, *args, data=None):
    # Не передаём Compose случайные настройки текущего shell, не выводим строки с секретами.
    env={k:os.environ[k] for k in ('PATH','HOME','LANG','LC_ALL','DOCKER_HOST') if k in os.environ}
    return sp.run(cmd+list(args),cwd=str(APPDIR),env=env,input=data,
                  stdout=sp.DEVNULL,stderr=sp.DEVNULL).returncode==0


def preflight():
    cmd=compose()
    if not dc(cmd,'config','-q'):
        fail('Конфигурация не прошла проверку. Сверьте заполнение .env, вызовите info.')
    missing=[s for s in DIGEST if image_state(s)!='совпадает']
    if missing:
        fail('Проверьте набор образов: '+', '.join(missing))
    for peer,net in PEERS.items():
        if not peer_ok(peer,net):
            fail('Нужны работающий контейнер '+peer+' и сеть '+net)
    print('Проверка Compose, 11 образов и двух сетей пройдена.')
    return cmd


def schema(cmd):
    for service in PG:
        ok=dc(cmd,'run','--rm','--no-deps','-T','--entrypoint','python',
              service,'-I','-B','-',data=BUNDLE['check-schema.py'].encode())
        if not ok:
            fail(service+' — проверка схемы не пройдена. Запуск отменён.')
        print(service,'— ревизии совпали')


def start():
    cmd=preflight()
    live=query('docker','ps','--format','{{.Names}}')
    if live is None or set(live.splitlines()).intersection(APPS):
        fail('Проверьте старые контейнеры. Параллельный запуск с рабочими данными запрещён.')
    schema(cmd)
    if not dc(cmd,'up','-d','--no-build'):
        fail('Не все сервисы запущены. Проверьте info и состояние контейнеров.')
    print('Команда запуска принята. Дождитесь готовности и проверьте info перед переключением прокси.')


def materialize():
    render_files()
    print('Файлы проекта готовы в',APPDIR,'Существующий .env сохранён без изменений.')


def init_local():
    # Только по отдельной команде. Действующие ключи читаются локально.
    if len(sys.argv)!=4:
        fail('init https://адрес-кабинета /путь/к/файлу-с-ключами')
    render_files()
    if (APPDIR/'.env').exists():
        fail('Общий .env уже есть. Перезапись исключена.')
    args=argparse.Namespace(origin=validate_origin(argparse.ArgumentParser(),'origin',sys.argv[2]),
        keys_from=Path(sys.argv[3]),image_prefix=BASE.rstrip('/'),image_tag=TAG,port=8080,smoke=False,gar_origin=None)
    store(APPDIR/'.env',render(args).encode())
    print('Создан закрытый /opt/cop-psy/.env. Заполните подключения к БД, MinIO, Redis, SMTP и внешнюю авторизацию.')


def backup_state():
    # Только идентификаторы старых контейнеров и политика запуска. Значения окружения не сохраняются.
    apps=inspect_apps()
    dst=folder('state')
    state={}
    for name,c in zip(APPS,apps):
        p=c['HostConfig']['RestartPolicy']
        restart=p.get('Name') or 'no'
        if restart=='on-failure' and p.get('MaximumRetryCount',0):
            restart+=':'+str(p['MaximumRetryCount'])
        state[name]=dict(id=c['Id'],restart=restart,running=c['State']['Running'])
    store(dst/'state.json',json.dumps(state).encode())
    return dst,state


def stop_old():
    cmd=preflight()
    schema(cmd)
    stop()


def return_old():
    active=query('docker','ps','--filter','label=com.docker.compose.project='+PROJECT,'--format','{{.ID}}')
    if active is None or active:
        fail('Сначала убедитесь, что новый проект остановлен и схемы совместимы со старой версией.')
    rollback()


def main():
    os.umask(0o077)
    mode=sys.argv[1] if len(sys.argv)>1 else 'info'
    if mode in ('help','-h','--help'):
        print(__doc__)
        return
    os.environ.pop('DOCKER_CONTEXT',None)
    os.environ['DOCKER_HOST']='unix:///var/run/docker.sock'
    if mode=='info':
        report()
        return
    actions={'merge':merge,'prepare':materialize,'init':init_local,'pull':pull,'check':preflight,
             'http':lambda:http(True),'tls':lambda:http(False),'up':start,'rehearse':rehearse,
             'retry':lambda:rehearse(saved=sys.argv[2]),
             'stop-old':stop_old,'rollback-old':return_old}
    if mode not in actions or (mode not in ('init','merge') and len(sys.argv)!=(3 if mode=='retry' else 2)):
        fail('Список команд: python3 -I kp.py help')
    if os.geteuid()!=0 or socket.gethostname().split('.')[0]!='cop-psy-app':
        fail('Управление проектом доступно только под root на cop-psy-app.')
    if mode in ('stop-old','rollback-old','http','tls','rehearse','retry'):
        if mode!='retry':
            ROOT.mkdir(mode=0o700,exist_ok=True)
        if ROOT.is_symlink() or not ROOT.is_dir() or ROOT.stat().st_uid or ROOT.stat().st_mode & 0o077:
            fail('Проверьте закрытый каталог действий в /root.')
    actions[mode]()


if __name__=='__main__':
    signal.signal(signal.SIGTERM,lambda *_:sys.exit(143))
    signal.signal(signal.SIGHUP,lambda *_:sys.exit(129))
    try:
        main()
    except (OSError,ValueError,sp.CalledProcessError,KeyError,EOFError) as error:
        fail('Не удалось выполнить команду ('+type(error).__name__+'). Проверьте права, конфигурацию и доступность Docker.')

