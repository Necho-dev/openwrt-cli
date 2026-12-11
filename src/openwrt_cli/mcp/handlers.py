"""Service-facing MCP handlers. No FastMCP dependency."""

from __future__ import annotations

import json
import os
import sqlite3
from base64 import urlsafe_b64decode, urlsafe_b64encode
from datetime import datetime, timedelta
from typing import Any

from openwrt_cli.core.config import ProfileError, mcp_current_profile, mcp_profiles, public_config
from openwrt_cli.core.device import DeviceClient
from openwrt_cli.core.errors import CapabilityError, DeviceCommandError
from openwrt_cli.i18n import t
from openwrt_cli.services.backup import BackupService
from openwrt_cli.services.doctor import DoctorService
from openwrt_cli.services.firewall import FirewallService
from openwrt_cli.services.monitor import MonitorService
from openwrt_cli.services.network import DHCPMode, NetworkService
from openwrt_cli.services.passwall2 import PassWall2Service
from openwrt_cli.services.qos import QoSService
from openwrt_cli.services.result import CommandResult
from openwrt_cli.services.sample_store import LOG_SOURCES, METRIC_SOURCES, SampleStore
from openwrt_cli.services.sampler import router_key
from openwrt_cli.services.service import ServiceService
from openwrt_cli.services.system import SystemService, parse_log_time
from openwrt_cli.services.user import UserService


def _dt(label: str, value: str | None, *, now: datetime | None = None) -> datetime | None:
    if not value:
        return None
    return parse_log_time(value, now=now)


def _merge_ok(*results: CommandResult) -> tuple[dict[str, Any], list[str], bool, str]:
    data: dict[str, Any] = {}
    warnings: list[str] = []
    degraded = False
    transport = ""
    for result in results:
        transport = transport or result.transport
        degraded = degraded or result.degraded
        warnings.extend(result.warnings or [])
        if not result.ok:
            return {}, [result.message or "failed"], True, transport
        if isinstance(result.data, dict):
            data.update(result.data)
    return data, warnings, degraded, transport


def doctor(device: DeviceClient, *, quick: bool = False) -> CommandResult:
    return DoctorService(device).run(quick=quick)


def system_status(device: DeviceClient) -> CommandResult:
    mon = MonitorService(device)
    status = mon.status()
    extras: list[CommandResult] = []
    for fn in (mon.disk, mon.temperature, mon.uptime):
        try:
            extras.append(fn())
        except (DeviceCommandError, CapabilityError, KeyError, TypeError, ValueError):
            continue
    blob = dict(status.data or {})
    warnings = list(status.warnings or [])
    degraded = status.degraded
    for extra in extras:
        if extra.ok and isinstance(extra.data, dict):
            blob[extra.kind or "extra"] = extra.data
        warnings.extend(extra.warnings or [])
        degraded = degraded or extra.degraded
    return CommandResult.ok_data(
        blob,
        transport=device.transport,
        kind="system_status",
        warnings=warnings,
        degraded=degraded,
    )


def system_processes(device: DeviceClient) -> CommandResult:
    return MonitorService(device).processes()


def logs_read(
    device: DeviceClient,
    *,
    source: str = "system",
    tail: int = 80,
    since: str | None = None,
    until: str | None = None,
) -> CommandResult:
    src = (source or "system").lower()
    if src not in {"system", "kernel"}:
        return CommandResult.fail(t("err.logs_source"), data={"error": "bad_source"})
    try:
        since_dt = _dt("since", since)
        until_dt = _dt("until", until)
    except ValueError as e:
        return CommandResult.fail(t("err.time_parse", label="time", error=e), data={"error": "time_parse"})
    return SystemService(device).logs(
        kernel=src == "kernel",
        tail=max(1, min(int(tail or 80), 500)),
        since=since_dt,
        until=until_dt,
    )


def network_overview(device: DeviceClient) -> CommandResult:
    return NetworkService(device).overview()


def network_neighbors(device: DeviceClient, *, ip: str | None = None, mac: str | None = None) -> CommandResult:
    return NetworkService(device).neighbors(ip=ip or None, mac=mac or None, usage=True, live=False)


def network_leases(device: DeviceClient) -> CommandResult:
    return NetworkService(device).leases()


def network_metrics(
    device: DeviceClient,
    *,
    ip: str | None = None,
    mac: str | None = None,
    since: str | None = None,
    until: str | None = None,
) -> CommandResult:
    try:
        since_dt = _dt("since", since)
        until_dt = _dt("until", until)
    except ValueError as e:
        return CommandResult.fail(t("err.time_parse", label="time", error=e), data={"error": "time_parse"})
    return NetworkService(device).metrics(ip=ip or None, mac=mac or None, since=since_dt, until=until_dt)


def firewall_view(device: DeviceClient) -> CommandResult:
    fw = FirewallService(device)
    zones = fw.zones()
    status = fw.status()
    redirects = fw.redirects()
    data, warnings, degraded, transport = _merge_ok(zones, status, redirects)
    if not data and warnings:
        return CommandResult.fail(warnings[0], transport=transport)
    return CommandResult.ok_data(data, transport=transport or device.transport, kind="firewall", warnings=warnings, degraded=degraded)


def firewall_set_redirect(device: DeviceClient, name: str, src_port: int, dest_ip: str, dest_port: int, **options) -> CommandResult:
    return FirewallService(device).set_redirect(name, src_port, dest_ip, dest_port, **options)


def qos_view(device: DeviceClient) -> CommandResult:
    return QoSService(device).status()


def service_list(device: DeviceClient, *, running: bool = False) -> CommandResult:
    return ServiceService(device).list(running_only=running)


def service_show(device: DeviceClient, name: str) -> CommandResult:
    return ServiceService(device).show(name)


def passwall2_status(device: DeviceClient) -> CommandResult:
    return PassWall2Service(device).status()


def passwall2_nodes(device: DeviceClient) -> CommandResult:
    return PassWall2Service(device).nodes(measure=False)


def passwall2_node_show(device: DeviceClient, node_id: str) -> CommandResult:
    return PassWall2Service(device).node_show(node_id)


def passwall2_node_ping(device: DeviceClient, node_id: str, *, tcp: bool = False) -> CommandResult:
    return PassWall2Service(device).node_ping(node_id, mode="tcp" if tcp else None)


def passwall2_acl(device: DeviceClient) -> CommandResult:
    return PassWall2Service(device).acl()


def passwall2_acl_show(device: DeviceClient, acl_id: str) -> CommandResult:
    return PassWall2Service(device).acl_show(acl_id)


def passwall2_acl_log(
    device: DeviceClient,
    acl_id: str,
    *,
    tail: int = 80,
    since: str | None = None,
    until: str | None = None,
    grep: str | None = None,
) -> CommandResult:
    try:
        since_dt = _dt("since", since)
        until_dt = _dt("until", until)
    except ValueError as e:
        return CommandResult.fail(t("err.time_parse", label="time", error=e), data={"error": "time_parse"})
    return PassWall2Service(device).acl_log(
        acl_id,
        tail=max(1, min(int(tail or 80), 500)),
        since=since_dt,
        until=until_dt,
        grep=grep,
    )


def passwall2_acl_stats(device: DeviceClient, *, top: int = 5) -> CommandResult:
    return PassWall2Service(device).acl_stats(top=top)


def passwall2_rules(device: DeviceClient) -> CommandResult:
    return PassWall2Service(device).rules()


def passwall2_rule_show(device: DeviceClient, rule_id: str) -> CommandResult:
    return PassWall2Service(device).rule_show(rule_id)


def passwall2_logs(
    device: DeviceClient,
    *,
    tail: int = 80,
    since: str | None = None,
    until: str | None = None,
) -> CommandResult:
    try:
        since_dt = _dt("since", since)
        until_dt = _dt("until", until)
    except ValueError as e:
        return CommandResult.fail(t("err.time_parse", label="time", error=e), data={"error": "time_parse"})
    return PassWall2Service(device).logs(tail=max(1, min(int(tail or 80), 500)), since=since_dt, until=until_dt)


def config_show(device: DeviceClient | None = None, *, cfg: dict | None = None, path: str | None = None) -> CommandResult:
    data = public_config(cfg or {}, path=path)
    return CommandResult.ok_data(data, transport=str((cfg or {}).get("transport") or ""), kind="config")


def samples_query(
    cfg: dict, *, source: str, since: str | None = None, until: str | None = None,
    subject: str | None = None, limit: int = 100, offset: int = 0, cursor: str | None = None,
) -> CommandResult:
    sources = (*LOG_SOURCES, *METRIC_SOURCES)
    if source not in sources and not (source.startswith("passwall2.acl.") and source.removeprefix("passwall2.acl.")):
        return CommandResult.fail(t("err.samples_source"), data={"error": "samples_source", "sources": list(sources)})
    if subject is not None and (source not in METRIC_SOURCES or not subject.strip()):
        return CommandResult.fail(t("err.samples_subject"), data={"error": "samples_subject"})
    if not 1 <= limit <= 200 or not 0 <= offset <= 2**63 - 1 - limit:
        return CommandResult.fail(t("err.samples_page"), data={"error": "samples_page"})
    router = router_key(cfg)
    snapshot = None
    if cursor is not None:
        try:
            if not 1 <= len(cursor) <= 2048 or offset or any(v is not None for v in (since, until, subject)):
                raise ValueError
            version, target, cursor_source, start_ms, end_ms, subject, snapshot, offset = json.loads(
                urlsafe_b64decode(cursor)
            )
            if (
                version != 1 or target != router or cursor_source != source
                or any(type(v) is not int or not -2**63 <= v < 2**63 for v in (start_ms, end_ms, snapshot, offset))
                or start_ms > end_ms or snapshot < 0 or not 1 <= offset <= 2**63 - 1 - limit
                or (subject is not None and (not isinstance(subject, str) or source not in METRIC_SOURCES))
            ):
                raise ValueError
        except (ValueError, TypeError):
            return CommandResult.fail(t("err.samples_cursor"), data={"error": "samples_cursor"})
    else:
        now = datetime.now()
        try:
            end = _dt("until", until, now=now) or now
            start = _dt("since", since, now=now) or end - timedelta(hours=1)
            start_ms, end_ms = round(start.timestamp() * 1000), round(end.timestamp() * 1000)
        except (ValueError, OverflowError, OSError) as exc:
            return CommandResult.fail(t("err.time_parse", label="time", error=exc), data={"error": "time_parse"})
        if start > end:
            return CommandResult.fail(t("err.samples_window"), data={"error": "samples_window"})
        subject = subject.strip().lower().replace("-", ":") if subject is not None else None
    try:
        data = SampleStore().query(router, source, start_ms, end_ms,
                                   limit=limit, offset=offset, subject=subject, snapshot=snapshot)
    except (sqlite3.Error, ValueError, OSError):
        return CommandResult.fail(t("err.samples_database"), data={"error": "samples_database"})
    snapshot = data.pop("snapshot")
    next_offset = data["next_offset"]
    data["next_cursor"] = (
        urlsafe_b64encode(json.dumps([1, router, source, start_ms, end_ms, subject, snapshot, next_offset]).encode()).decode()
        if next_offset is not None else None
    )
    data.update(source=source, since_ms=start_ms, until_ms=end_ms, offset=offset)
    if subject is not None:
        data["subject"] = subject
    return CommandResult.ok_data(data, transport="local", kind="samples")


def profiles_list(device: DeviceClient | None = None, *, cfg: dict | None = None) -> CommandResult:
    return CommandResult.ok_data(mcp_profiles(cfg or {}), transport="", kind="profiles")


def profiles_current(device: DeviceClient | None = None, *, cfg: dict | None = None) -> CommandResult:
    try:
        card = mcp_current_profile(cfg or {})
    except ProfileError:
        return CommandResult.fail(t("msg.no_profiles"), data={"error": "no_profiles"})
    return CommandResult.ok_data(card, transport="", kind="profile")


def network_static_leases(device: DeviceClient) -> CommandResult:
    return NetworkService(device).static_leases()


def network_set_dhcp_mode(device: DeviceClient, mode: DHCPMode) -> CommandResult:
    return NetworkService(device).set_dhcp_mode(mode)


def network_set_static_lease(device: DeviceClient, mac: str, ip: str, hostname: str) -> CommandResult:
    return NetworkService(device).set_static_lease(mac, ip, hostname)


def network_set_hostname(device: DeviceClient, mac: str, name: str) -> CommandResult:
    return NetworkService(device).set_neighbor_hostname(mac, name)


def wifi_set(device: DeviceClient, section: str, ssid: str | None = None, key: str | None = None) -> CommandResult:
    return NetworkService(device).wifi_set(section, ssid=ssid, key=key)


def lan_set(device: DeviceClient, ipaddr: str) -> CommandResult:
    return NetworkService(device).lan_set(ipaddr)


def network_reload(device: DeviceClient, interface: str | None = None) -> CommandResult:
    return NetworkService(device).reload(interface)


def system_hostname_set(device: DeviceClient, hostname: str) -> CommandResult:
    return SystemService(device).hostname(hostname)


def service_action(device: DeviceClient, name: str, action: str) -> CommandResult:
    allowed = {"start", "stop", "restart", "reload", "enable", "disable"}
    if action not in allowed:
        return CommandResult.fail(t("err.mcp_bad_action", action=action), data={"error": "bad_action"})
    return ServiceService(device).action(name, action)


def passwall2_node_add(
    device: DeviceClient,
    *,
    from_url: str | None = None,
    fields: dict[str, Any] | None = None,
    apply: bool = False,
) -> CommandResult:
    return PassWall2Service(device).node_add(fields, apply=apply, from_url=from_url)


def passwall2_node_set(
    device: DeviceClient,
    node_id: str,
    *,
    fields: dict[str, Any] | None = None,
    unset: list[str] | None = None,
    apply: bool = False,
) -> CommandResult:
    return PassWall2Service(device).node_set(node_id, fields, apply=apply, unset=unset or ())


def passwall2_node_delete(device: DeviceClient, node_id: str, *, apply: bool = False, force: bool = False) -> CommandResult:
    return PassWall2Service(device).node_delete(node_id, apply=apply, force=force)


def passwall2_acl_add(device: DeviceClient, *, fields: dict[str, Any] | None = None, apply: bool = False) -> CommandResult:
    return PassWall2Service(device).acl_add(fields, apply=apply)


def passwall2_acl_set(
    device: DeviceClient,
    acl_id: str,
    *,
    fields: dict[str, Any] | None = None,
    unset: list[str] | None = None,
    apply: bool = False,
) -> CommandResult:
    return PassWall2Service(device).acl_set(acl_id, fields, apply=apply, unset=unset or ())


def passwall2_acl_delete(device: DeviceClient, acl_id: str, *, apply: bool = False) -> CommandResult:
    return PassWall2Service(device).acl_delete(acl_id, apply=apply)


def passwall2_acl_source_add(device: DeviceClient, acl_id: str, sources: list[str] | str, *, apply: bool = False) -> CommandResult:
    return PassWall2Service(device).acl_source_add(acl_id, sources, apply=apply)


def passwall2_acl_source_remove(device: DeviceClient, acl_id: str, sources: list[str] | str, *, apply: bool = False) -> CommandResult:
    return PassWall2Service(device).acl_source_remove(acl_id, sources, apply=apply)


def passwall2_rule_add(
    device: DeviceClient,
    *,
    fields: dict[str, Any] | None = None,
    name: str | None = None,
    apply: bool = False,
) -> CommandResult:
    return PassWall2Service(device).rule_add(fields, name=name, apply=apply)


def passwall2_rule_set(
    device: DeviceClient,
    rule_id: str,
    *,
    fields: dict[str, Any] | None = None,
    unset: list[str] | None = None,
    apply: bool = False,
) -> CommandResult:
    return PassWall2Service(device).rule_set(rule_id, fields, apply=apply, unset=unset or ())


def passwall2_rule_delete(device: DeviceClient, rule_id: str, *, apply: bool = False, force: bool = False) -> CommandResult:
    return PassWall2Service(device).rule_delete(rule_id, apply=apply, force=force)


def passwall2_rule_domain_add(device: DeviceClient, rule_id: str, domains: list[str] | str, *, apply: bool = False) -> CommandResult:
    return PassWall2Service(device).rule_domain_add(rule_id, domains, apply=apply)


def passwall2_rule_domain_remove(device: DeviceClient, rule_id: str, domains: list[str] | str, *, apply: bool = False) -> CommandResult:
    return PassWall2Service(device).rule_domain_remove(rule_id, domains, apply=apply)


def passwall2_shunt_create(
    device: DeviceClient,
    *,
    remarks: str,
    default_node: str,
    rules: dict[str, str] | None = None,
    type_name: str = "sing-box",
    group: str | None = None,
    dry_run: bool = False,
    apply: bool = False,
) -> CommandResult:
    return PassWall2Service(device).shunt_create(
        remarks=remarks,
        default_node=default_node,
        rules=rules,
        type_name=type_name,
        group=group,
        dry_run=dry_run,
        apply=apply,
    )


def passwall2_shunt_set(
    device: DeviceClient,
    node_id: str,
    *,
    remarks: str | None = None,
    default_node: str | None = None,
    rules: dict[str, str] | None = None,
    unset_rules: list[str] | None = None,
    group: str | None = None,
    dry_run: bool = False,
    apply: bool = False,
) -> CommandResult:
    return PassWall2Service(device).shunt_set(
        node_id,
        remarks=remarks,
        default_node=default_node,
        rules=rules,
        unset_rules=unset_rules or (),
        group=group,
        dry_run=dry_run,
        apply=apply,
    )


def backup_create(device: DeviceClient, output: str | None = None) -> CommandResult:
    name = os.path.basename(output or "openwrt-backup.tar.gz") or "openwrt-backup.tar.gz"
    if not name.endswith(".tar.gz"):
        name += ".tar.gz"
    return BackupService(device).create(f"/tmp/{name}")


def user_key_add(device: DeviceClient, key_file: str | None = None) -> CommandResult:
    return UserService(device).key_add(key_file)
