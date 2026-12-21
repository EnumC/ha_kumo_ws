# Security policy

## Supported versions

This fork supports only its latest release. Fixes go into a new release rather than older ones.

## Reporting a vulnerability

Please report security problems privately, not in a public issue:

1. Open the repository's **Security** tab.
2. Choose **Report a vulnerability**.
3. Describe the problem, how to reproduce it, and what an attacker could do with it.

Please leave out real credentials, tokens, unit serial numbers and IP addresses. Use placeholders instead.

You should get a reply within a week. Once the problem is confirmed, a fix is released and credited to you, unless you'd rather not be named.

If the problem is in code that this fork shares unchanged with [EnumC/ha_kumo_ws](https://github.com/EnumC/ha_kumo_ws), please also report it to that project privately.

## Scope

In scope: the integration code in `custom_components/ha_kumo_ws`, including how it stores and sends Kumo Cloud credentials and unit passwords, and this repository's workflows.

Out of scope: Mitsubishi's Kumo Cloud service, the Wi-Fi adapter firmware, and Home Assistant itself. Report those to their vendors.
