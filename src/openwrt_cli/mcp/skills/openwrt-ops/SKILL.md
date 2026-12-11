---
name: openwrt-ops
description: >-
  Operate an OpenWrt router through openwrt-cli MCP tools or read-only CLI JSON.
  Use when the user mentions OpenWrt, LuCI, ubus, UCI, DHCP modes and leases, neighbors/ARP,
  WAN/LAN, Wi-Fi, firewall, SQM/QoS, services, PassWall2, sampled history, SOCKS5 TCP connection
  timeouts, bypass or sidecar proxy, Bandix, doctor, router outage, or home-network troubleshooting.
---

# OpenWrt ops

Drive the **openwrt** MCP (`openwrt-mcp`) when it is configured. Fall back to
`openwrt -f json` for **reads only**.

For a past time range, use `samples_query` first. It reads local SQLite and works when the router is offline. See [the history and TCP connection timeout examples](USAGE.md#sampled-history) for fixed time windows, ACL log pagination, and the counting method. Report coverage gaps and unknown rates explicitly.

## Golden path

```
doctor
  ├─ connect fail → user runs `openwrt setup` / checks host
  ├─ capability missing → switch to SSH, or say the feature is unavailable
  └─ ok → read-only inspect (system / network / passwall2)
         → preview fields you would change
         → writes need global readwrite and effective readwrite on the target profile
         → call a write tool only after the user agrees in chat
         → apply / restart is a second write (confirm again)
```

## Permissions

`~/.openwrt/config.yaml` → `mcp.mode`:

- **readonly** (default): read tools work; write tools return `mcp_readonly`
- **readwrite**: write tools run after the **user** confirms (client `destructiveHint` dialog, or a clear yes in chat)
- **full** does not exist. Never invent it.

`config set --mcp-mode` sets the global permission limit. Global readonly blocks writes for all profiles. When global mode is readwrite, a profile can restrict its access to readonly or inherit the global mode. `profiles_current` is the active profile. `profiles_list` lists names, targets, and effective permissions, with no passwords.

Router tools take an optional `profile`. Omit it to use the active profile. Pass a name to use that profile for this call only. That does not change the active profile in the CLI or TUI. Do not run `openwrt profiles use` to aim later MCP calls at another router. Parallel calls may name different profiles. A write is allowed only when global mode and the target profile's effective mode are both `readwrite`. `openwrt mcp privilege` prints the tool matrix and highlights the effective mode of the active profile.

High-risk ops are **never** MCP tools: reboot, shutdown, backup restore, user add/passwd/delete. Tell the user to run those in a human terminal (`openwrt system reboot --yes`). Do not run them yourself.

## Do not bypass the guard

- When MCP is available, **do not** mutate the router with `openwrt … --yes` or `openwrt -f json` writes. That skips `mcp.mode`.
- Without MCP: CLI reads are fine (`openwrt -f json doctor`). Do not pass `--yes` for the user.
- Never put `password` or key material into MCP config, chat, or tool output.

## Setup (if MCP / skill missing)

```
openwrt skill install --yes
openwrt mcp json
openwrt mcp prompt
```

Ask the user to merge the snippet into their client config (key `openwrt`) and reload MCP.

## Tool cheat-sheet

See `USAGE.md` for the full table.

**Read:** `profiles_current` · `profiles_list` · `doctor` · `system_status` · `system_processes` · `logs_read` · `samples_query` · `network_overview` · `network_neighbors` · `network_leases` · `network_static_leases` · `network_metrics` · `firewall_view` · `qos_view` · `service_list` · `service_show` · `passwall2_status` · `passwall2_nodes` (no Ping) · `passwall2_node_ping` · `passwall2_acl` · `passwall2_acl_show` · `passwall2_acl_log` · `passwall2_acl_stats` · `passwall2_rules` · `passwall2_rule_show` · `passwall2_logs` · `config_show` (language, active name, effective mcp.mode).

**Write** (readwrite + user confirm): `network_set_hostname` · `network_set_dhcp_mode` · `network_set_static_lease` · `wifi_set` · `lan_set` · `firewall_set_redirect` · `network_reload` · `system_hostname` · `service_action` · `passwall2_node_add|set|delete` · `passwall2_shunt_create|set` · `passwall2_rule_add|set|delete` · `passwall2_rule_domain_add|remove` · `passwall2_acl_add|set|delete` · `passwall2_acl_source_add|remove` · `passwall2_forwarding_set` · `backup_create` · `user_key_add`.

For LAN DHCPv4 `static-only` or `off`, follow the [two-call confirmation flow](USAGE.md#lan-dhcpv4-mode).

For global TCP/UDP forwarded and bypassed ports, use `passwall2_forwarding_set` and follow
the [two-call confirmation flow](USAGE.md#passwall2-forwarding-ports).

`lan_set` / `wifi_set` can knock the router offline — say so before asking to confirm.

HTTP transport cannot run iptables/`tc` paths (`firewall` rules, some `qos`). Use SSH or report `error: capability`.

## CLI read-only fallback

```
openwrt -f json doctor
openwrt -f json system status
openwrt -f json network leases
openwrt -f json passwall2 status
```
