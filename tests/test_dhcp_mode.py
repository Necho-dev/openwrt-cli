from copy import deepcopy

import pytest
from typer.testing import CliRunner

from openwrt_cli.app import app
from openwrt_cli.core.errors import DeviceCommandError
from openwrt_cli.services.network import DHCPMode, NetworkService
from test_static_leases import HttpRouter, Router, host


@pytest.mark.parametrize('router_cls', [Router, HttpRouter])
def test_static_only_overrides_ipv4_without_changing_ipv6_or_bindings(router_cls):
    config = {
        'home_pool': {'.type': 'dhcp', 'interface': 'lan', 'ignore': '1', 'dhcpv6': 'disabled',
                      'dynamicdhcp': '1', 'dynamicdhcpv4': '1'},
        'guest_pool': {'.type': 'dhcp', 'interface': 'guest', 'dynamicdhcp': '1'},
        'printer': host(),
    }
    router = router_cls(config)
    network = NetworkService(router)
    assert network.set_dhcp_mode(DHCPMode.STATIC_ONLY).data['action'] == 'updated'
    expected = deepcopy(config)
    expected['home_pool'].update(ignore='0', dhcpv4='server', dynamicdhcpv4='0')
    assert router.config == expected
    assert network.set_dhcp_mode(DHCPMode.STATIC_ONLY).data['action'] == 'unchanged'
    if router.transport == 'http':
        assert ('confirm', None) in router.calls
    else:
        assert '/etc/init.d/dnsmasq reload' in router.calls


def test_off_preserves_ipv6_and_reservations():
    config = {'lan': {'.type': 'dhcp', 'interface': 'lan', 'dhcpv4': 'server', 'dhcpv6': 'server', 'ra': 'server'},
              'printer': host()}
    router = Router(config)
    assert NetworkService(router).set_dhcp_mode(DHCPMode.OFF).ok
    config['lan']['dhcpv4'] = 'disabled'
    assert router.config == config


def test_enabling_ignored_lan_with_ipv6_services_is_rejected():
    router = Router({'lan': {'.type': 'dhcp', 'interface': 'lan', 'ignore': '1', 'ra': 'server'}})
    assert not NetworkService(router).set_dhcp_mode(DHCPMode.STATIC_ONLY).ok
    assert router.calls == []


def test_http_failed_readback_does_not_confirm(monkeypatch):
    router = HttpRouter({'lan': {'.type': 'dhcp', 'interface': 'lan', 'dhcpv4': 'server'}})
    call = router.call

    def fail_readback(obj, method, params=None):
        if method == 'apply':
            router.config['lan']['dynamicdhcpv4'] = '1'
        return call(obj, method, params)

    monkeypatch.setattr(router, 'call', fail_readback)
    with pytest.raises(DeviceCommandError):
        NetworkService(router).set_dhcp_mode(DHCPMode.STATIC_ONLY)
    assert ('confirm', None) not in router.calls


def test_ssh_reload_failure_restores_previous_options(monkeypatch):
    config = {'lan': {'.type': 'dhcp', 'interface': 'lan', 'ignore': '1', 'dhcpv4': 'server'}}
    router = Router(config)
    execute = router.exec
    reload_attempts = iter([False, True])

    def reload_once(command, *, check):
        if command == '/etc/init.d/dnsmasq reload' and not next(reload_attempts):
            raise DeviceCommandError('reload failed')
        return execute(command, check=check)

    def delete(config_name, section, *, options):
        assert config_name == 'dhcp'
        for name in options:
            del router.config[section][name]

    monkeypatch.setattr(router, 'exec', reload_once)
    monkeypatch.setattr(router, 'delete', delete, raising=False)
    with pytest.raises(DeviceCommandError):
        NetworkService(router).set_dhcp_mode(DHCPMode.STATIC_ONLY)
    assert router.config == config


def test_cli_preserves_dhcp_query_and_validates_mode():
    runner = CliRunner()
    assert runner.invoke(app, ['network', 'dhcp', '--help']).exit_code == 0
    help_result = runner.invoke(app, ['network', 'set-dhcp-mode', '--help'])
    assert help_result.exit_code == 0
    assert 'static-only' in help_result.output
    assert runner.invoke(app, ['network', 'set-dhcp-mode', 'dynamic', '--yes']).exit_code == 2
