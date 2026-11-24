"""An operator opens ntfy to a self-hosted server on the LAN through NTFY_* variables."""

from __future__ import annotations

import pytest

from inator_backend_kit.notifications import NtfySender, ntfy_policy_from_env
from inator_backend_kit.outbound_targets import outbound_policy_from_env

pytest.importorskip("httpx")


def _sender(**environ: str) -> NtfySender:
    return NtfySender(ntfy_policy_from_env(environ))


def test_without_settings_only_public_servers_are_accepted() -> None:
    sender = _sender()

    assert sender.url_problem("https://ntfy.sh/things") is None
    assert sender.url_problem("http://192.168.1.50/things") is not None
    assert sender.url_problem("https://10.0.0.5/things") is not None


def test_blank_settings_are_the_default_as_compose_passes_unset_variables() -> None:
    sender = _sender(NTFY_ALLOWED_NETWORKS="", NTFY_BLOCKED_NETWORKS=" ")

    assert sender.url_problem("http://192.168.1.50/things") is not None
    assert sender.url_problem("https://ntfy.sh/things") is None


@pytest.mark.parametrize("separator", [",", ", ", ";", "; ", " "])
def test_allowed_networks_open_the_listed_lan_over_http_and_keep_public_servers(separator: str) -> None:
    sender = _sender(NTFY_ALLOWED_NETWORKS=separator.join(["192.168.1.0/24", "10.0.0.0/8"]))

    assert sender.url_problem("http://192.168.1.50/things") is None
    assert sender.url_problem("https://10.20.30.40/prefix/things") is None
    assert sender.url_problem("https://ntfy.sh/things") is None
    assert sender.url_problem("http://172.16.0.9/things") is not None
    assert sender.url_problem("http://192.168.2.1/things") is not None


def test_allowed_networks_do_not_open_loopback_unless_it_is_listed() -> None:
    lan = _sender(NTFY_ALLOWED_NETWORKS="192.168.1.0/24")
    with_loopback = _sender(NTFY_ALLOWED_NETWORKS="192.168.1.0/24, 127.0.0.0/8, ::1")

    assert "loopback" in (lan.url_problem("http://127.0.0.1/things") or "")
    assert with_loopback.url_problem("http://127.0.0.1/things") is None
    assert with_loopback.url_problem("http://[::1]/things") is None


def test_cloud_metadata_stays_refused_inside_an_allowed_network() -> None:
    sender = _sender(NTFY_ALLOWED_NETWORKS="169.254.0.0/16")

    assert sender.url_problem("http://169.254.10.10/things") is None
    assert "metadata" in (sender.url_problem("http://169.254.169.254/things") or "")


def test_blocked_networks_win_over_allowed_networks() -> None:
    sender = _sender(
        NTFY_ALLOWED_NETWORKS="192.168.1.0/24",
        NTFY_BLOCKED_NETWORKS="192.168.1.1/32; 192.168.1.128/25",
    )

    assert sender.url_problem("http://192.168.1.50/things") is None
    assert "denied" in (sender.url_problem("http://192.168.1.1/things") or "")
    assert "denied" in (sender.url_problem("http://192.168.1.200/things") or "")


def test_blocked_networks_also_refuse_public_servers() -> None:
    sender = _sender(NTFY_BLOCKED_NETWORKS="8.8.8.0/24")

    assert "denied" in (sender.url_problem("https://8.8.8.8/things") or "")


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("NTFY_ALLOWED_NETWORKS", "192.168.1.0/33"),
        ("NTFY_ALLOWED_NETWORKS", "192.168.1.0/24, lan"),
        ("NTFY_BLOCKED_NETWORKS", "10.0.0.0/8;10.0.0.300"),
        ("NTFY_NAT64_NETWORKS", "10.0.0.0/8"),
    ],
)
def test_a_bad_entry_fails_at_start_up_naming_the_variable(name: str, value: str) -> None:
    with pytest.raises(RuntimeError, match=name):
        ntfy_policy_from_env({name: value})


def test_a_deployment_nat64_prefix_adds_to_the_well_known_ones() -> None:
    sender = _sender(NTFY_NAT64_NETWORKS="2001:67c:64::/96")

    assert "loopback" in (sender.url_problem("https://[2001:67c:64::7f00:1]/things") or "")
    assert "loopback" in (sender.url_problem("https://[64:ff9b::7f00:1]/things") or "")


def test_the_generic_helper_reads_its_own_prefix_and_keeps_the_schemes() -> None:
    policy = outbound_policy_from_env(
        "WEBHOOK",
        environ={"WEBHOOK_ALLOWED_NETWORKS": "10.0.0.0/8", "NTFY_ALLOWED_NETWORKS": "192.168.0.0/16"},
        schemes=frozenset({"https"}),
    )

    assert policy.url_problem("https://10.1.2.3/hook") is None
    assert policy.url_problem("https://192.168.1.1/hook") is not None
    assert policy.url_problem("http://10.1.2.3/hook") is not None
