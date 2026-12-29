#!/bin/sh
# Run as root after placing verified vmagent and node_exporter binaries in the supplied directory.
set -eu
node=${1:?node label required}
bindir=${2:?binary directory required}
interval=${3:-10m}
id topvpn-metrics >/dev/null 2>&1 || useradd --system --home-dir /var/lib/topvpn-vmagent --shell /usr/sbin/nologin topvpn-metrics
install -d -o topvpn-metrics -g topvpn-metrics -m 0750 /var/lib/topvpn-vmagent
install -d -o root -g topvpn-metrics -m 0750 /etc/topvpn-metrics
install -o root -g root -m 0755 "$bindir/vmagent-prod" /usr/local/bin/topvpn-vmagent
install -o root -g root -m 0755 "$bindir/pkg/usr/bin/prometheus-node-exporter" /usr/local/bin/topvpn-node-exporter
if [ ! -f /etc/topvpn-metrics/grafana-token ]; then
  install -o root -g topvpn-metrics -m 0640 /etc/alloy/grafana-cloud-api-key /etc/topvpn-metrics/grafana-token
fi
cat > /etc/topvpn-metrics/scrape.yml <<EOC
global:
  scrape_interval: $interval
  external_labels:
    project: topvpn
    environment: production
    node: $node
    service: host
scrape_configs:
  - job_name: topvpn-host
    static_configs:
      - targets: [127.0.0.1:19100]
EOC
chown root:topvpn-metrics /etc/topvpn-metrics/scrape.yml
chmod 0640 /etc/topvpn-metrics/scrape.yml
cat > /etc/systemd/system/topvpn-node-exporter.service <<'EOC'
[Unit]
Description=TopVPN lightweight host exporter
After=network.target
[Service]
User=topvpn-metrics
Group=topvpn-metrics
Environment=GOMAXPROCS=1
ExecStart=/usr/local/bin/topvpn-node-exporter --web.listen-address=127.0.0.1:19100 --collector.disable-defaults --collector.cpu --collector.loadavg --collector.meminfo --collector.netdev
Restart=on-failure
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
[Install]
WantedBy=multi-user.target
EOC
cat > /etc/systemd/system/topvpn-vmagent.service <<'EOC'
[Unit]
Description=TopVPN Grafana remote-write agent
After=network-online.target topvpn-node-exporter.service
Wants=network-online.target
[Service]
User=topvpn-metrics
Group=topvpn-metrics
Environment=GOMAXPROCS=1
ExecStart=/usr/local/bin/topvpn-vmagent -httpListenAddr=127.0.0.1:18429 -promscrape.config=/etc/topvpn-metrics/scrape.yml -remoteWrite.url=https://prometheus-prod-72-prod-eu-west-4.grafana.net/api/prom/push -remoteWrite.basicAuth.username=3775066 -remoteWrite.basicAuth.passwordFile=/etc/topvpn-metrics/grafana-token -remoteWrite.tmpDataPath=/var/lib/topvpn-vmagent -remoteWrite.maxDiskUsagePerURL=100MB
Restart=on-failure
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/var/lib/topvpn-vmagent
[Install]
WantedBy=multi-user.target
EOC
systemctl daemon-reload
systemctl enable --now topvpn-node-exporter topvpn-vmagent
systemctl restart topvpn-node-exporter topvpn-vmagent
systemctl is-active topvpn-node-exporter topvpn-vmagent
