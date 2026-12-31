"""RoutingPolicy transport choice and reason codes."""

import pytest

from custom_components.ha_kumo_ws.pykumo2.domain.commands import RebootAdapter, SetPower
from custom_components.ha_kumo_ws.pykumo2.domain.enums import ConnectionMode, LinkState, SetupMethod
from custom_components.ha_kumo_ws.pykumo2.routing.policy import NoRouteError, RoutingPolicy
from custom_components.ha_kumo_ws.pykumo2.transport import TransportKind

LOCAL, CLOUD = TransportKind.LOCAL, TransportKind.CLOUD
CMD = SetPower(on=True)


def test_auto_poll_transport() -> None:
    policy = RoutingPolicy(ConnectionMode.AUTO, has_local=True, has_cloud=True)
    assert policy.allow_cloud_retry_on_local_failure
    for state in (LinkState.LOCAL_OK, LinkState.LOCAL_DEGRADED, LinkState.RECOVERING):
        assert policy.poll_transport(state) is LOCAL
    for state in (
        LinkState.CLOUD_FALLBACK,
        LinkState.AUTH_STALE,
        LinkState.ADDRESS_LOST,
        LinkState.NO_CREDENTIALS,
    ):
        assert policy.poll_transport(state) is CLOUD


def test_forced_modes_never_cross() -> None:
    local_only = RoutingPolicy(ConnectionMode.LOCAL_ONLY, has_local=True, has_cloud=True)
    cloud_only = RoutingPolicy(ConnectionMode.CLOUD_ONLY, has_local=True, has_cloud=True)
    assert not local_only.allow_cloud_retry_on_local_failure
    assert not cloud_only.allow_cloud_retry_on_local_failure
    for state in LinkState:
        assert local_only.poll_transport(state) is not CLOUD
        assert cloud_only.poll_transport(state) is CLOUD
        assert cloud_only.command_transport(CMD, state, True, True) is CLOUD
        if state is not LinkState.NO_CREDENTIALS:
            assert local_only.command_transport(CMD, state, True, True) is LOCAL
    assert local_only.poll_transport(LinkState.NO_CREDENTIALS) is None


def test_reason_codes() -> None:
    auto = RoutingPolicy(ConnectionMode.AUTO, has_local=True, has_cloud=True)
    reboot = RebootAdapter()
    with pytest.raises(NoRouteError, match="local_unavailable"):
        auto.command_transport(reboot, LinkState.CLOUD_FALLBACK, True, False)
    with pytest.raises(NoRouteError, match="not_supported_cloud"):
        auto.command_transport(reboot, LinkState.LOCAL_OK, False, False)
    cloud_only = RoutingPolicy(ConnectionMode.CLOUD_ONLY, has_local=True, has_cloud=True)
    with pytest.raises(NoRouteError, match="not_supported_cloud") as info:
        cloud_only.command_transport(reboot, LinkState.CLOUD_ONLY, True, False)
    assert info.value.reason == "not_supported_cloud"
    local_only = RoutingPolicy(ConnectionMode.LOCAL_ONLY, has_local=True, has_cloud=True)
    with pytest.raises(NoRouteError, match="cloud_disabled"):
        local_only.command_transport(CMD, LinkState.LOCAL_OK, False, True)
    with pytest.raises(NoRouteError, match="local_unavailable"):
        local_only.command_transport(CMD, LinkState.NO_CREDENTIALS, True, True)


def test_setup_methods_and_normalization() -> None:
    ws = RoutingPolicy.for_setup(SetupMethod.CLOUD_WS, ConnectionMode.AUTO, has_cloud=True)
    assert ws.mode is ConnectionMode.CLOUD_ONLY
    assert not ws.has_local
    backup = RoutingPolicy.for_setup(SetupMethod.LOCAL_BACKUP, ConnectionMode.AUTO, has_cloud=False)
    assert backup.mode is ConnectionMode.LOCAL_ONLY
    assert not backup.has_cloud
    with pytest.raises(ValueError):
        RoutingPolicy(ConnectionMode.LOCAL_ONLY, has_local=False, has_cloud=True)
    with pytest.raises(ValueError):
        RoutingPolicy(ConnectionMode.CLOUD_ONLY, has_local=True, has_cloud=False)
