#!/bin/sh
# Fabric 命令的统一入口：用服务的那份环境（~/.config/datafabric-publication/runtime.env），不受登录终端的代理影响。
#
#   scripts/fabric.sh run <脚本路径 | -m 模块> [参数]   在仓库的 .venv 里执行
#   scripts/fabric.sh check-db [--reset]                 隔离库 fabric_check：没有就建，迁移跑到最新；--reset 先删再建
#
# 环境变量 FABRIC_DB（只许 fabric 或 fabric_check）：给了，就把连接串（DATAFABRIC_DATABASE_URL）里的库名换成它；
# 会写库的命令（如 ops/recollect.py）要求显式给；不给时连正式库，只读命令用。DB_NAME 是 zk 文档库（zk_legacy），不是资料库，不换。
# 这个脚本不打印连接串和令牌（不 echo 任何变量，不开 set -x）。
set -eu

ROOT=$(cd "$(dirname "$0")/.." && pwd)
ENV_FILE="$HOME/.config/datafabric-publication/runtime.env"
CHECK_DB=fabric_check
PROD_DB=fabric

die() {
    echo "fabric.sh: $1" >&2
    exit "${2:-2}"
}

# 1 清掉继承来的代理变量  2 读服务的环境（它自带的代理设置就是服务用的值）  3 PYTHONPATH  4 FABRIC_DB
load_env() {
    given_set=${FABRIC_DB+set}
    given=${FABRIC_DB-}
    unset HTTP_PROXY HTTPS_PROXY ALL_PROXY NO_PROXY http_proxy https_proxy all_proxy no_proxy
    [ -r "$ENV_FILE" ] || die "cannot read $ENV_FILE"
    set -a
    # shellcheck disable=SC1090
    . "$ENV_FILE"
    set +a
    PYTHONPATH="$ROOT"
    export PYTHONPATH
    if [ -n "$given_set" ]; then
        case "$given" in
            fabric | fabric_check) ;;
            *) die "FABRIC_DB must be fabric or fabric_check" ;;
        esac
        [ -n "${DATAFABRIC_DATABASE_URL:-}" ] || die "DATAFABRIC_DATABASE_URL is not set in runtime.env"
        DATAFABRIC_DATABASE_URL="${DATAFABRIC_DATABASE_URL%/*}/$given"
        FABRIC_DB="$given"
        export DATAFABRIC_DATABASE_URL FABRIC_DB
    fi
}

psql_admin() {
    (cd / && sudo -n -u postgres psql -X -At -v ON_ERROR_STOP=1 "$@")
}

check_db() {
    reset=false
    case "${1-}" in
        "") ;;
        --reset) reset=true ;;
        *) die "usage: fabric.sh check-db [--reset]" ;;
    esac
    [ "$#" -le 1 ] || die "usage: fabric.sh check-db [--reset]"
    FABRIC_DB="$CHECK_DB"
    load_env
    # 迁移前保险：连接目标必须就是 fabric_check
    [ "${DATAFABRIC_DATABASE_URL##*/}" = "$CHECK_DB" ] || die "connection target is not $CHECK_DB, nothing was done" 1
    owner=$(psql_admin -c "select pg_get_userbyid(datdba) from pg_database where datname = '$PROD_DB'") ||
        die "cannot read the owner of $PROD_DB" 1
    [ -n "$owner" ] || die "database $PROD_DB not found, nothing was done" 1
    exists=$(psql_admin -c "select 1 from pg_database where datname = '$CHECK_DB'") || die "cannot list databases" 1
    created=false
    if [ "$reset" = true ] && [ -n "$exists" ]; then
        psql_admin -c "select pg_terminate_backend(pid) from pg_stat_activity where datname = '$CHECK_DB' and pid <> pg_backend_pid()" >/dev/null ||
            die "cannot disconnect $CHECK_DB" 1
        psql_admin -c "drop database $CHECK_DB" >/dev/null || die "cannot drop $CHECK_DB" 1
        exists=""
    fi
    if [ -z "$exists" ]; then
        psql_admin -c "create database $CHECK_DB owner $owner" >/dev/null || die "cannot create $CHECK_DB" 1
        created=true
    fi
    "$ROOT/.venv/bin/python" -m store.migrations.runner --db fabric --apply >&2 || die "migration failed" 1
    printf '{"db":"%s","created":%s,"reset":%s,"ok":true}\n' "$CHECK_DB" "$created" "$reset"
}

[ "$#" -ge 1 ] || die "usage: fabric.sh run <script | -m module> [args] | check-db [--reset]"
cmd=$1
shift
case "$cmd" in
    run)
        [ "$#" -ge 1 ] || die "usage: fabric.sh run <script | -m module> [args]"
        load_env
        exec "$ROOT/.venv/bin/python" "$@"
        ;;
    check-db) check_db "$@" ;;
    *) die "unknown command: $cmd" ;;
esac
