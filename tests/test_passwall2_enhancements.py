from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from openwrt_cli.app import app, hoist_global_options
from openwrt_cli.core.config import ConfigManager, normalize_config
from openwrt_cli.mcp import handlers
from openwrt_cli.mcp.guard import TOOLS, WRITE_TOOLS, check_call
from openwrt_cli.services.passwall2 import PassWall2Service, match_acl_source
from openwrt_cli.services.result import CommandResult

runner = CliRunner()


def _base_fixture() -> dict:
    return {
        "cfgglobal": {".type": "global", "node": "cfghk1"},
        "cfgswitch": {".type": "global_acl", "acl_enable": "1"},
        "cfghk1": {
            ".type": "nodes",
            "remarks": "HK-10M",
            "type": "sing-box",
            "protocol": "socks",
            "address": "125.122.159.56",
            "port": "1080",
        },
        "cfgshunt1": {
            ".type": "nodes",
            "remarks": "Shunt-HK",
            "type": "sing-box",
            "protocol": "_shunt",
            "default_node": "cfghk1",
            "PrivateIP": "_direct",
        },
        "PrivateIP": {
            ".type": "shunt_rules",
            "remarks": "PrivateIP",
            "network": "tcp,udp",
            "ip_list": "geoip:private",
        },
        "cfgacl1": {
            ".type": "acl_rule",
            "enabled": "1",
            "remarks": "RPA-181-185",
            "sources": ["192.168.9.181-192.168.9.185"],
            "node": "cfghk1",
            "log": "1",
        },
        "cfgacl2": {
            ".type": "acl_rule",
            "enabled": "1",
            "remarks": "Office-CIDR",
            "sources": ["192.168.9.0/28", "aa:bb:cc:dd:ee:ff"],
            "node": "cfgshunt1",
        },
        "cfgacl_off": {
            ".type": "acl_rule",
            "enabled": "0",
            "remarks": "Disabled",
            "sources": ["192.168.9.200"],
            "node": "cfghk1",
        },
    }


class FakeUci:
    def __init__(self, values: dict):
        self.values = copy.deepcopy(values)
        self._seq = 0

    def show(self, config: str):
        return self.values if config == "passwall2" else {}

    def set(self, path: str, value: str):
        _config, section, option = path.split(".", 2)
        self.set_values("passwall2", section, {option: value})

    def set_values(self, config: str, section: str, values: dict):
        sec = self.values.setdefault(section, {".type": "nodes"})
        sec.update(values)

    def add(self, config: str, typ: str, values=None, name=None):
        self._seq += 1
        sid = name or f"cfgnew{self._seq}"
        self.values[sid] = {".type": typ, **dict(values or {})}
        return sid

    def delete(self, config: str, section: str, option=None, options=None):
        names = [item for item in (options or ([option] if option else [])) if item]
        if names:
            sec = self.values.get(section) or {}
            for key in names:
                sec.pop(key, None)
            return
        self.values.pop(section, None)

    def commit(self, config=None):
        return None


class FakeFs:
    def __init__(self, files: dict[str, str] | None = None):
        self.files = dict(files or {})

    def exists(self, path: str) -> bool:
        return path in self.files

    def read(self, path: str) -> str:
        return self.files[path]


class FakeDevice:
    transport = "ssh"
    capabilities = frozenset()
    host = "192.0.2.1"
    user = "root"

    def __init__(self, values=None, files=None):
        self.uci = FakeUci(values if values is not None else _base_fixture())
        self.fs = FakeFs(files)

    def close(self):
        return None


def test_shunt_rule_crud_and_domains():
    dev = FakeDevice()
    svc = PassWall2Service(dev)

    added = svc.rule_add(
        {"remarks": "DirectOSS", "domain_list": ["full:a.oss-cn-hangzhou.aliyuncs.com"]},
        name="DirectOSS",
    )
    assert added.ok is True
    assert added.data["id"] == "DirectOSS"
    assert added.data["domain_count"] == 1
    assert dev.uci.values["DirectOSS"]["network"] == "tcp,udp"

    dup = svc.rule_add({"remarks": "DirectOSS"}, name="DirectOSS")
    assert dup.ok is False and dup.data["error"] == "pw2_rule_exists"

    bad_id = svc.rule_add({"remarks": "Bad"}, name="bad-id!")
    assert bad_id.ok is False and bad_id.data["error"] == "pw2_rule_id"

    shown = svc.rule_show("DirectOSS")
    assert shown.ok is True
    assert shown.data["rule"]["id"] == "DirectOSS"

    dom_add = svc.rule_domain_add(
        "DirectOSS",
        ["full:a.oss-cn-hangzhou.aliyuncs.com", "full:b.oss-cn-shanghai.aliyuncs.com"],
    )
    assert dom_add.ok is True
    assert dom_add.data["added"] == ["full:b.oss-cn-shanghai.aliyuncs.com"]
    assert len(dom_add.data["domain_list"]) == 2

    patched = svc.rule_set("DirectOSS", {"network": "tcp", "remarks": "OSS-Direct"})
    assert patched.ok is True
    assert dev.uci.values["DirectOSS"]["network"] == "tcp"
    assert dev.uci.values["DirectOSS"]["remarks"] == "OSS-Direct"

    dom_rm = svc.rule_domain_remove("DirectOSS", ["full:a.oss-cn-hangzhou.aliyuncs.com"])
    assert dom_rm.ok is True
    assert dom_rm.data["domain_list"] == ["full:b.oss-cn-shanghai.aliyuncs.com"]

    dom_rm_missing = svc.rule_domain_remove("DirectOSS", ["nope.example.com"])
    assert dom_rm_missing.ok is False and dom_rm_missing.data["error"] == "pw2_rule_domain_missing"

    # PrivateIP is referenced by cfgshunt1
    blocked = svc.rule_delete("PrivateIP")
    assert blocked.ok is False and blocked.data["error"] == "pw2_rule_in_use"
    assert blocked.data["refs"] == ["cfgshunt1.PrivateIP"]

    forced = svc.rule_delete("PrivateIP", force=True)
    assert forced.ok is True and forced.data["deleted"] is True
    assert "PrivateIP" not in dev.uci.values
    assert "PrivateIP" not in dev.uci.values["cfgshunt1"]


def test_shunt_node_create_set_and_dry_run():
    dev = FakeDevice()
    svc = PassWall2Service(dev)
    svc.rule_add({"remarks": "DirectOSS", "domain_list": ["full:bucket.oss-cn-hangzhou.aliyuncs.com"]}, name="DirectOSS")

    preview = svc.shunt_create(
        remarks="Shunt-181",
        default_node="cfghk1",
        rules={"PrivateIP": "_direct", "DirectOSS": "_direct"},
        dry_run=True,
    )
    assert preview.ok is True
    assert preview.data["dry_run"] is True
    assert preview.data["id"] is None
    assert preview.data["after"]["DirectOSS"] == "_direct"
    assert "cfgnew1" not in dev.uci.values

    bad_rule = svc.shunt_create(
        remarks="Bad",
        default_node="cfghk1",
        rules={"NoSuchRule": "_direct"},
    )
    assert bad_rule.ok is False and bad_rule.data["error"] == "pw2_shunt_invalid"

    bad_node = svc.shunt_create(remarks="Bad", default_node="no_such_node")
    assert bad_node.ok is False and bad_node.data["error"] == "pw2_shunt_invalid"

    created = svc.shunt_create(
        remarks="Shunt-181",
        default_node="cfghk1",
        rules={"PrivateIP": "_direct", "DirectOSS": "_direct"},
    )
    assert created.ok is True
    sid = created.data["id"]
    assert dev.uci.values[sid]["protocol"] == "_shunt"
    assert dev.uci.values[sid]["default_node"] == "cfghk1"
    assert dev.uci.values[sid]["DirectOSS"] == "_direct"

    not_shunt = svc.shunt_set("cfghk1", default_node="_direct")
    assert not_shunt.ok is False and not_shunt.data["error"] == "pw2_not_shunt"

    self_ref = svc.shunt_set(sid, default_node=sid)
    assert self_ref.ok is False and self_ref.data["error"] == "pw2_shunt_invalid"

    set_preview = svc.shunt_set(sid, unset_rules=["PrivateIP"], dry_run=True)
    assert set_preview.ok is True and set_preview.data["dry_run"] is True
    assert "PrivateIP" in dev.uci.values[sid]

    updated = svc.shunt_set(sid, unset_rules=["PrivateIP"], remarks="Shunt-181-v2")
    assert updated.ok is True
    assert "PrivateIP" not in dev.uci.values[sid]
    assert dev.uci.values[sid]["remarks"] == "Shunt-181-v2"


def test_acl_log_grep_filters_before_tail():
    log_text = "\n".join([
        "2026-12-10 10:00:01 INFO [1] outbound/direct: yuce-hangzhou.oss-cn-hangzhou.aliyuncs.com:443",
        "2026-12-10 10:00:02 INFO [2] outbound/socks: taobao.com:443",
        "2026-12-10 10:00:03 INFO [3] outbound/direct: yuce-rpa-replay.oss-cn-shanghai.aliyuncs.com:443",
        "2026-12-10 10:00:04 INFO [4] outbound/socks: tmall.com:443",
    ])
    dev = FakeDevice(files={"/tmp/log/passwall2_acl_cfgacl1.log": log_text})
    res = PassWall2Service(dev).acl_log("cfgacl1", tail=1, grep="OSS-CN")
    assert res.ok is True
    assert res.data["count"] == 1
    assert res.data["grep"] == "OSS-CN"
    assert "oss-cn-shanghai" in res.data["entries"][0]["msg"]

    mcp_res = handlers.passwall2_acl_log(dev, "cfgacl1", tail=10, grep="oss-cn")
    assert mcp_res.ok is True and mcp_res.data["count"] == 2


def test_match_acl_source_and_acl_stats(monkeypatch: pytest.MonkeyPatch):
    assert match_acl_source("192.168.9.181", ip="192.168.9.181", mac="")
    assert match_acl_source("192.168.9.181-192.168.9.185", ip="192.168.9.183", mac="")
    assert not match_acl_source("192.168.9.181-192.168.9.185", ip="192.168.9.186", mac="")
    assert match_acl_source("192.168.9.0/28", ip="192.168.9.10", mac="")
    assert match_acl_source("AA-BB-CC-DD-EE-FF", ip="10.0.0.1", mac="aa:bb:cc:dd:ee:ff")
    assert not match_acl_source("!192.168.9.181", ip="192.168.9.181", mac="")

    fake_neighbors = CommandResult.ok_data(
        {
            "source": "bandix",
            "neighbors": [
                {"ip": "192.168.9.181", "mac": "00:11:22:33:44:01", "hostname": "RV0021",
                 "rx_bytes": 1000, "tx_bytes": 5000, "wan_rx_bytes": 800, "wan_tx_bytes": 4000,
                 "rx_bps": 100.0, "tx_bps": 900.0, "wan_rx_bps": 80.0, "wan_tx_bps": 800.0,
                 "conns": 12, "tcp": 10, "udp": 2},
                {"ip": "192.168.9.182", "mac": "00:11:22:33:44:02", "hostname": "RV0022",
                 "rx_bytes": 2000, "tx_bytes": 15000, "wan_rx_bytes": 1500, "wan_tx_bytes": 12000,
                 "rx_bps": 200.0, "tx_bps": 2500.0, "wan_rx_bps": 150.0, "wan_tx_bps": 2000.0,
                 "conns": 30, "tcp": 25, "udp": 5},
                {"ip": "192.168.9.10", "mac": "00:11:22:33:44:03", "hostname": "OfficePC",
                 "rx_bytes": 500, "tx_bytes": 500, "wan_rx_bytes": 500, "wan_tx_bytes": 500,
                 "rx_bps": 50.0, "tx_bps": 50.0, "wan_rx_bps": 50.0, "wan_tx_bps": 50.0,
                 "conns": 4, "tcp": 4, "udp": 0},
                {"ip": "192.168.9.200", "mac": "00:11:22:33:44:04", "hostname": "Unmatched",
                 "rx_bytes": 100, "tx_bytes": 200, "wan_rx_bytes": 100, "wan_tx_bytes": 200,
                 "rx_bps": 10.0, "tx_bps": 10.0, "wan_rx_bps": 10.0, "wan_tx_bps": 10.0,
                 "conns": 2, "tcp": 2, "udp": 0},
            ],
        },
        transport="ssh",
        kind="neighbors",
    )
    monkeypatch.setattr("openwrt_cli.services.network.NetworkService.neighbors", lambda self, **kw: fake_neighbors)

    dev = FakeDevice()
    res = PassWall2Service(dev).acl_stats(top=1)
    assert res.ok is True
    by_id = {row["id"]: row for row in res.data["acls"]}
    assert by_id["cfgacl1"]["device_count"] == 2
    assert by_id["cfgacl1"]["tx_bytes"] == 20000
    assert by_id["cfgacl1"]["conns"] == 42
    assert len(by_id["cfgacl1"]["top_devices"]) == 1
    assert by_id["cfgacl1"]["top_devices"][0]["ip"] == "192.168.9.182"
    assert by_id["cfgacl2"]["device_count"] == 1
    assert by_id["cfgacl_off"]["device_count"] == 0
    assert res.data["unmatched"]["device_count"] == 1
    assert res.data["unmatched"]["top_devices"][0]["ip"] == "192.168.9.200"


def test_cli_global_profile_and_hoist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    assert hoist_global_options(["system", "status", "--profile", "lab"]) == [
        "--profile", "lab", "system", "status",
    ]
    assert hoist_global_options(["sample", "config", "set", "--profile", "lab", "--all-acls"]) == [
        "sample", "config", "set", "--profile", "lab", "--all-acls",
    ]
    cfg_path = tmp_path / "openwrt.yaml"
    ConfigManager(str(cfg_path)).save(normalize_config({
        "active": "home",
        "profiles": [
            {"name": "home", "host": "192.0.2.1", "user": "root", "transport": "ssh"},
            {"name": "lab", "host": "192.0.2.2", "user": "root", "transport": "ssh"},
        ],
    }))
    seen_hosts: list[str] = []

    def fake_open(cfg: dict):
        seen_hosts.append(str(cfg.get("host")))
        return FakeDevice()

    monkeypatch.setattr("openwrt_cli.context.open_connection", fake_open)
    res = runner.invoke(app, ["--config", str(cfg_path), "--profile", "lab", "--json", "passwall2", "rules"])
    assert res.exit_code == 0, res.stdout
    assert seen_hosts == ["192.0.2.2"]
    assert json.loads(res.stdout)["ok"] is True

    missing = runner.invoke(app, ["--config", str(cfg_path), "--profile", "nope", "--json", "passwall2", "rules"])
    assert missing.exit_code == 2
    assert json.loads(missing.stdout)["error"] == "profile_missing"


def test_cli_network_overview_and_sample_query(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    dev = FakeDevice()
    monkeypatch.setattr("openwrt_cli.context.open_connection", lambda cfg: dev)
    monkeypatch.setattr(
        "openwrt_cli.services.network.NetworkService.overview",
        lambda self: CommandResult.ok_data(
            {"interfaces": {"interfaces": []}, "routes": {"routes": []}, "dns": {"servers": ["1.1.1.1"]}, "lan": {"ipaddr": "192.168.1.1"}},
            transport="ssh",
            kind="network_overview",
        ),
    )
    cfg_path = tmp_path / "openwrt.yaml"
    ConfigManager(str(cfg_path)).save(normalize_config({"host": "192.0.2.1", "user": "root", "transport": "ssh"}))

    ov = runner.invoke(app, ["--config", str(cfg_path), "--json", "network", "overview"])
    assert ov.exit_code == 0, ov.stdout
    assert json.loads(ov.stdout)["lan"]["ipaddr"] == "192.168.1.1"

    monkeypatch.setattr(
        "openwrt_cli.mcp.handlers.SampleStore.query",
        lambda self, *a, **kw: {"items": [{"msg": "hello"}], "coverage": [], "next_offset": None, "snapshot": 1},
    )
    sq = runner.invoke(app, ["--config", str(cfg_path), "--json", "sample", "query", "system"])
    assert sq.exit_code == 0, sq.stdout
    body = json.loads(sq.stdout)
    assert body["ok"] is True
    assert body["source"] == "system"
    assert body["items"] == [{"msg": "hello"}]


def test_cli_shunt_dry_run_skips_confirm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    dev = FakeDevice()
    monkeypatch.setattr("openwrt_cli.context.open_connection", lambda cfg: dev)
    cfg_path = tmp_path / "openwrt.yaml"
    ConfigManager(str(cfg_path)).save(normalize_config({"host": "192.0.2.1", "user": "root", "transport": "ssh"}))

    res = runner.invoke(
        app,
        [
            "--config", str(cfg_path), "--json",
            "passwall2", "shunt", "create",
            "--remarks", "Shunt-Preview",
            "--default-node", "cfghk1",
            "--rule", "PrivateIP=_direct",
            "--dry-run",
        ],
    )
    assert res.exit_code == 0, res.stdout
    body = json.loads(res.stdout)
    assert body["ok"] is True and body["dry_run"] is True


def test_new_mcp_tools_permissions():
    pytest.importorskip("mcp")
    from openwrt_cli.mcp.server import registered_tools

    tools = registered_tools()
    expected_read = {"passwall2_rules", "passwall2_rule_show", "passwall2_acl_log", "passwall2_acl_stats"}
    expected_write = {
        "passwall2_rule_add", "passwall2_rule_set", "passwall2_rule_delete",
        "passwall2_rule_domain_add", "passwall2_rule_domain_remove",
        "passwall2_shunt_create", "passwall2_shunt_set",
    }
    for name in expected_read:
        assert name in tools
        assert tools[name].annotations.model_dump(by_alias=True)["readOnlyHint"] is True
    for name in expected_write:
        assert name in tools
        hints = tools[name].annotations.model_dump(by_alias=True)
        assert hints["readOnlyHint"] is False
        assert hints["destructiveHint"] is True

    readonly_cfg = normalize_config({"mcp": {"mode": "readonly"}})
    assert check_call("passwall2.rules", readonly_cfg) is None
    assert check_call("passwall2.acl_log", readonly_cfg) is None
    assert check_call("passwall2.acl_stats", readonly_cfg) is None
    assert check_call("passwall2.rule_add", readonly_cfg) is not None
    assert check_call("passwall2.shunt_create", readonly_cfg) is not None
    assert "passwall2.rule_add" in WRITE_TOOLS
    assert "passwall2.shunt_create" in WRITE_TOOLS
    assert set(tools) == {item.name for item in TOOLS}
