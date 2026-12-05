# Network profiles

Back to the [README](../README.md#your-own-project).

`localvm init-policy` sets a global deny-all policy once for the sbx installation. Each project then
picks one of two profiles with the `network.mode` key of its [configuration](configuration.md).

**restricted**: only the exact TCP destinations of `network.allow` and the known agent-kit
destinations are permitted. Unknown grants, including an unexpected wildcard or UDP grant, are
refused.

In both profiles, `sbx create` gives a Claude VM deny rules for two kit integrations
(`mcp-proxy.anthropic.com`, `bridge.claudeusercontent.com`); localvm refuses a VM that lacks them.

**open** is a trade-off: the application can reach any destination, and so can the agent, which
can then send anything it reads to any server. Use it only when the application cannot work with a
fixed list.

## Open

For an application that discovers its destinations while running, such as a crawler or a tool that
calls URLs its users type, set this in its **external project configuration before preparing a new
instance**:

```json
"network": {"mode": "open"}
```

Open adds a TCP `**` allow rule scoped to this instance, so it takes no `allow` list: the
configuration is refused with one. It keeps global deny-all, rejects global allow rules, preserves
the kit-integration deny rules, and does not change another VM's rules.
The selected profile is saved in the instance and shown by `config` and `status`. localvm verifies
its grants before running commands. The VM keeps its other boundaries: filesystem, Docker, MCP and
loopback port.

Open changes permitted destinations, not the network implementation. Docker Sandboxes proxies TCP;
ICMP remains blocked. Tools that rely on raw packets, ICMP or local-network discovery will see a
different network than on a conventional host; use a dedicated conventional VM for those. See
Docker's [isolation documentation](https://docs.docker.com/ai/sandboxes/security/isolation/).

## UDP

If the application needs external UDP, set `"network": {"mode": "open", "udp": true}`. localvm
checks these sbx settings and refuses with the missing command instead of enabling
installation-wide features itself:

```bash
sbx settings set platform.allowExperimentalFeatures true
sbx settings set feature.udp-egress true
```

These switches enable an experimental capability for the sbx installation; they do not add allow
rules to other VMs. localvm grants UDP only to an instance configured to request it. Docker still
blocks some UDP destinations, notably local-network destinations, even with an open rule. See
[Docker's UDP limitations](https://docs.docker.com/ai/governance/local/network-rules/#allow-outbound-udp).

## Changing profile

`network.mode` and `network.udp` are fixed when an instance is created: a change applies to the
instances created after it, and existing instances keep their profile, so a restricted and an open
instance can run side by side. To change the profile of an instance, create a new one.
`network.allow` is different: destinations you add reach existing restricted instances at their
next `agent`, `handoff` or `create`, and destinations you remove stay granted to them. See
[Changing the configuration](configuration.md#changing-the-configuration).

Do not add wildcard rules manually: a restricted instance will correctly refuse them. localvm never
resets global policy to make a profile work.
