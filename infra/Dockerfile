# Render builds from the infra/ directory. No gateway source or .env is copied.
FROM golang:1.26-alpine AS build
COPY hosted/*.go hosted/*.html /src/
RUN cd /src && CGO_ENABLED=0 go test *.go && CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /relay relay.go session.go
COPY grafana/dashboards/ /dashboards/
COPY hosted/links.inc /src/links.inc
RUN for file in /dashboards/*.json; do sed -i '1r /src/links.inc' "$file"; done
FROM prom/prometheus:v3.17.0 AS prom
FROM prom/alertmanager:v0.35.1 AS am
# Grafana queries Jaeger through the v1 HTTP endpoints removed in 2.21.
FROM jaegertracing/jaeger:2.20.0 AS trace
FROM grafana/grafana:13.4.0
COPY --from=build /relay /usr/local/bin/relay
COPY --from=prom /bin/prometheus /usr/local/bin/prometheus
COPY --from=am /bin/alertmanager /usr/local/bin/alertmanager
COPY --from=trace /cmd/jaeger/jaeger-linux /usr/local/bin/jaeger
COPY hosted/ /opt/monitor/
COPY alerts.yml /opt/monitor/
COPY --from=build /dashboards/ /var/lib/grafana/dashboards/
COPY grafana/provisioning/dashboards/ /etc/grafana/provisioning/dashboards/
COPY hosted/datasources.yaml /etc/grafana/provisioning/datasources/hosted.yaml
ENV GOMAXPROCS=2
EXPOSE 10000
ENTRYPOINT ["sh", "/opt/monitor/start.sh"]
