# Облегчённый мониторинг TopVPN

На NTX и Oracle системные метрики собирает `topvpn-node-exporter`, а `topvpn-vmagent` передаёт их в Grafana Cloud через Prometheus remote write. Обе службы включены в автозапуск и слушают только 127.0.0.1 (порты 19100 и 18429). Проект `topvpn`, узлы `ntx` и `oracle`; сбор раз в 10 минут. Собираются CPU, load average, RAM, swap и сетевые интерфейсы. Старый Alloy удалён.

На тестах Oracle пара использовала около 29 МиБ RSS, NTX около 36 МиБ; значения меняются. Перед переключением оба узла отправили пробные данные в Grafana без ошибок. После переезда данные появляются постепенно; для rate-графиков нужны минимум две регулярные точки. Короткий период просмотра (например 5 минут) не подходит для измерений с шагом 10 минут. При смене агента временные выбросы графика CPU могут быть артефактом смены рядов.

Проверка: `systemctl status topvpn-node-exporter topvpn-vmagent`; `journalctl -u topvpn-vmagent -n 50`; `curl -s localhost:18429/metrics | grep vmagent_remotewrite_blocks_sent_total`. При 10-минутном интервале первый сбор может быть не сразу; `errors_total` и размер очереди также важны. Пакет Alloy не нужен.

Конфигурация: `/etc/topvpn-metrics/scrape.yml`, systemd units `/etc/systemd/system/topvpn-{node-exporter,vmagent}.service`, очередь `/var/lib/topvpn-vmagent` (ограничена 100 МБ). Ключ `/etc/topvpn-metrics/grafana-token`, права root:topvpn-metrics 0640; секреты не помещать в Git. Для восстановления установите полученные из официальных источников бинарники vmagent и node_exporter, заранее разместите токен в указанном файле и выполните `install.sh ntx /path/to/binaries` либо `install.sh oracle /path/to/binaries`. Структура каталога: `vmagent-prod` и `pkg/usr/bin/prometheus-node-exporter`. Во время миграции installer может скопировать ключ из ранее установленного Alloy. Перед установкой проверяйте целостность и подлинность загрузок.

Обновление после установки вручную: проверять обновления обоих бинарников отдельно. Дашборд: https://loyalalbacore1043.grafana.net/d/topvpn-servers/topvpn- .

График CPU: доля суммы скоростей не-idle состояний от суммы скоростей всех состояний CPU (guest и guest_nice исключены, поскольку они уже включены в user/nice). Окно 30 минут; тестовые узлы с суффиксом `-test` исключены. Это устраняет искусственное завышение при неполном наборе точек после миграции. Значения являются усреднением за доступный интервал, не мгновенным замером. Формула:

```promql
100 * sum by (node) (rate(node_cpu_seconds_total{project="topvpn",node!~".*-test",mode!~"idle|guest|guest_nice"}[30m])) / sum by (node) (rate(node_cpu_seconds_total{project="topvpn",node!~".*-test",mode!~"guest|guest_nice"}[30m]))
```
