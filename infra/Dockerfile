# Render builds from the infra/ directory. No gateway source or .env is copied.
FROM golang:1.26-alpine AS build
COPY hosted/relay.go /src/relay.go
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /relay /src/relay.go
FROM prom/prometheus:v3.17.0 AS prom
FROM prom/alertmanager:v0.35.1 AS am
FROM jaegertracing/jaeger:2.23.0 AS trace
FROM grafana/grafana:13.4.0
COPY --from=build /relay /usr/local/bin/relay
COPY --from=prom /bin/prometheus /usr/local/bin/prometheus
COPY --from=am /bin/alertmanager /usr/local/bin/alertmanager
COPY --from=trace /cmd/jaeger/jaeger-linux /usr/local/bin/jaeger
COPY hosted/ /opt/monitor/
COPY alerts.yml /opt/monitor/
COPY grafana/dashboards/ /var/lib/grafana/dashboards/
COPY grafana/provisioning/dashboards/ /etc/grafana/provisioning/dashboards/
COPY hosted/datasources.yaml /etc/grafana/provisioning/datasources/hosted.yaml
ENV GOMAXPROCS=2
EXPOSE 10000
ENTRYPOINT ["sh", "/opt/monitor/start.sh"]
