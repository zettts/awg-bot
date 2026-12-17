# Bot monitoring: OVH and Ihor

Deployed on 2026-11-04. The bot is on OVH; Ihor is queried over SSH.
The old `/home/ubuntu/.ssh/ihor_tunnel` key was absent on OVH, and the
old collector ignored SSH exit status and stderr, resulting in `н/д`.

- Collector: `src/monitoring.py`; installed as `/home/ubuntu/awg-bot/src/monitoring.py`.
- OVH bot user: `ubuntu`; private monitoring key lives only on OVH at
  `/home/ubuntu/.ssh/ihor_monitor_ed25519`, mode 0600.
- Ihor helper: `deploy/topvpn-node-monitor`, installed root-owned as
  `/usr/local/sbin/topvpn-node-monitor`, mode 0755.
- Ihor root authorized_keys entry for `topvpn-bot-monitor` uses `restrict`,
  `from="92.222.25.198,10.20.0.2"` and the forced helper command. It exposes
  only `stats` and `network`; no shell, forwarding, or arbitrary commands.
- Trusted host keys are in `/home/ubuntu/.ssh/known_hosts` on OVH.
- Optional environment overrides: `TOPVPN_MONITOR_IHOR_HOST`,
  `TOPVPN_MONITOR_IHOR_USER`, `TOPVPN_MONITOR_SSH_KEY`,
  `TOPVPN_MONITOR_KNOWN_HOSTS`. Defaults match this deployment.
- Collector enforces a ten-second subprocess timeout and logs command
  failures. It fixes the command locale to C and samples CPU twice.
- Compatibility names `get_oracle_stats` and network key `oracle` refer to
  the local OVH metrics for old callers; neither queries Oracle or changes totals.

Backups before this repair: OVH `src/monitoring.py.before-monitor-20261104`;
Ihor `/root/.ssh/authorized_keys.before-monitor-20261104`.

Validated on OVH as the bot user: both server metric functions and network
counters return data; arbitrary SSH command is rejected with exit code 64.
Only monitoring.py was deployed to the bot, followed by restarting `awgbot`.
