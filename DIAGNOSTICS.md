# Casambi connection diagnostics

This fork's `diagnostics-v0.2.2` branch is based on upstream v0.2.2 and keeps
`casambi-bt==0.3.2`. Version `0.2.2.post4` adds a single recovery task per network.
After disconnect it waits 30 seconds, then retries at 60, 120, 240 and
300 seconds (capped). A minute health check catches missed disconnects.
Each attempt has a 90-second timeout. Authentication failures start reauth
and unload cancels recovery. SDK callbacks are registered once per client.
The watchdog cannot detect a stale connection still reported as connected.

Every diagnostic message starts with
`[GUNNARTORFIS_CASAMBI_FORK version=0.2.2.post4] CASAMBI_DIAG`.
The version is embedded in the executing Python module, not read from the
manifest at runtime. A `fork_loaded` startup message also identifies the fork
URL and upstream base; minute health records repeat the prefix. Check fresh
timestamps to identify the currently loaded code rather than an earlier boot.
This identifies the running module, not a cryptographic attestation or an
automatic check for files replaced on disk since startup. INFO records connection attempts and
elapsed time, disconnect callbacks, light command start/return/failure, and a
health snapshot every 60 seconds. DEBUG adds unit update events and at most
one advertisement record per minute. The timer is removed on integration unload.

Enable `custom_components.casambi_bt.diagnostics: debug` with the Home Assistant
`logger.set_level` action. To retain that setting across restarts, merge it
under `logger.logs` in configuration.yaml. Do not enable raw CasambiBt DEBUG
logging merely to collect these diagnostics: upstream SDK logs can contain
protocol data. Also leave the parent `custom_components.casambi_bt` logger at
its normal level; its upstream discovery handler logs full advertisements.

Health snapshots show authenticated connection state, connection age, age of
the last unit update and advertisement callback, the best observed Bluetooth
source and RSSI, online/total unit count, reconnect lock state, and proxy update
entity availability. The best observed source is not proof of which adapter
carries the active connection. Advertisement age counts callbacks since setup,
not a guarantee of continuously received advertising. Unknown unit counts are
logged as None before the network is loaded. Proxy update entities are selected
by the conventional bluetooth_proxy entity name and may be absent if renamed.

`command_returned` means the integration's library call completed, not physical
confirmation that a lamp changed. Compare subsequent unit updates and actual
lamp behavior. No passwords, authentication keys, command arguments, raw BLE
payloads, or exception message text are added by this instrumentation. Logs do
contain local device addresses and entity IDs; review before sharing publicly.

Checks: `python3 -m unittest discover -s tests` and Ruff on changed Python files.
The small dependency-free tests execute the production diagnostic methods and
cover preconnection state, source/RSSI/count capture, logging failure isolation,
command return semantics, and preserving original exceptions without messages.

For a manual installation, back up the existing custom_components/casambi_bt
directory outside custom_components, copy this release's integration directory,
and restart Home Assistant. Configuration entries and .storage/casambi_bt must
be preserved. Roll back by restoring that directory and restarting. A manual
installation does not change Marketplace's upstream tracking; do not apply an
upstream update until deliberately leaving the diagnostic fork.
