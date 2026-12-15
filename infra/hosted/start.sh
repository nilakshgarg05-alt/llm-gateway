#!/bin/sh
set -eu
cd /opt/monitor
export PORT="${PORT:-10000}"
export GF_SERVER_HTTP_ADDR=127.0.0.1
export GF_SERVER_ROOT_URL="${RENDER_EXTERNAL_URL:-http://localhost:$PORT}/"
export GF_AUTH_ANONYMOUS_ENABLED=false GF_AUTH_PROXY_ENABLED=true
export GF_AUTH_PROXY_HEADER_NAME=X-WEBAUTH-USER GF_AUTH_PROXY_AUTO_SIGN_UP=true
export GF_AUTH_PROXY_WHITELIST=127.0.0.1 GF_USERS_AUTO_ASSIGN_ORG_ROLE=Viewer
export GF_AUTH_BASIC_ENABLED=false GF_AUTH_DISABLE_LOGIN_FORM=true
export GF_SECURITY_ADMIN_PASSWORD="$(head -c 32 /dev/urandom | base64)" GF_USERS_ALLOW_SIGN_UP=false
export GF_ANALYTICS_REPORTING_ENABLED=false GF_ANALYTICS_CHECK_FOR_UPDATES=false
export GF_PLUGINS_PREINSTALL_DISABLED=true GF_UNIFIED_ALERTING_ENABLED=false
export GF_DASHBOARDS_DEFAULT_HOME_DASHBOARD_PATH=/var/lib/grafana/dashboards/operations.json
export GF_LOG_LEVEL=warn

# Only the authenticated relay listens on an external interface.
GOMEMLIMIT=64MiB prometheus --config.file=prometheus.yaml --storage.tsdb.path=/tmp/prom \
  --storage.tsdb.retention.time=12h --storage.tsdb.retention.size=100MB \
  --web.listen-address=127.0.0.1:9090 --web.external-url="${GF_SERVER_ROOT_URL}prometheus" --web.route-prefix=/prometheus --log.level=warn &
GOMEMLIMIT=32MiB alertmanager --config.file=alerts.yaml --storage.path=/tmp/am \
  --cluster.listen-address= --web.listen-address=127.0.0.1:9093 --web.external-url="${GF_SERVER_ROOT_URL}alerts" --web.route-prefix=/alerts --log.level=warn &
GOMEMLIMIT=64MiB jaeger --config=/opt/monitor/jaeger.yaml &
GOMEMLIMIT=185MiB /run.sh &
exec relay
