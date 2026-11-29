from pydantic import Field, model_validator
from typing import Iterator, Optional, Dict
from ipaddress import IPv4Address

from models.nodes import (
    UNDECLARED_MACHINE_HINT,
    NodeNotFound,
    NodeRef,
    Selector,
    WebServiceRef,
    find_node,
    iter_nodes,
    iter_web_services,
    node_dns_labels,
    node_kind,
    select_nodes,
    unknown_under_names,
)

from models.docker.lookup import check_location

from .host import Host
from .proxy import AccessList
from .settings import Settings
from .custom_types import UNMANAGED_OS, StrictModel
from .common_validators.hostname import validate_hostname_label


class YamlRoot(StrictModel):
    """The whole homelab config — the root of `homelab.yml`.

    Two blocks: `settings` for everything global, and `hosts` for the inventory
    tree. Unknown keys are rejected everywhere rather than ignored, so a typo is
    a validation error instead of a setting that silently never applied.
    """

    settings: Settings = Field(
        ..., description="Credentials, the secret store, DNS, proxy and target sets."
    )
    hosts: Optional[Dict[str, Host]] = Field(
        None,
        description=(
            "The inventory, keyed by node name. Proxmox hosts nest their guests "
            "underneath as `vm:` and `lxc:`, so this one block is the whole tree."
        ),
    )

    # ─── Asking the tree ──────────────────────────────────────────────────────
    #
    # The three shapes of that question — walk it, find one node, select a subset.
    # See models/nodes.py for the ordering, the record types and the matching rule.

    def iter_nodes(self) -> Iterator[NodeRef]:
        """Every host, VM and LXC in the config, at any depth."""
        return iter_nodes(self.hosts)

    def iter_web_services(self) -> Iterator[WebServiceRef]:
        """Every web_service in the config — each node's own and its stacks'."""
        return iter_web_services(self.hosts)

    def find_node(self, node_id: str, setting: Optional[str] = None) -> NodeRef:
        """The one node named by ``node_id`` — a name or IP."""
        return find_node(self.hosts, node_id, setting)

    def select(self, sel: Selector) -> list[NodeRef]:
        """The nodes a selector matches, in tree order. See models/nodes.py."""
        return select_nodes(self.hosts, sel)

    # ─── Validators ───────────────────────────────────────────────────────────

    @model_validator(mode="after")
    def propagate_host_names(self) -> "YamlRoot":
        # The key names the host unless the host overrides it. Runs first, so
        # every later validator sees effective names rather than keys.
        if self.hosts:
            for k, host in self.hosts.items():
                if not host.name:
                    host.name = k
        return self

    @model_validator(mode="after")
    def validate_creds_available(self) -> "YamlRoot":
        """Every node labops connects to must have credentials from somewhere.

        `settings.default_creds` is optional because a config that only renders a
        Caddyfile or publishes DNS records never opens an SSH connection, and
        inventing an unused username to satisfy the schema is worse than not
        requiring one. But the moment a node is managed, something has to log in.

        Checked here rather than on `Settings`, which cannot see the host tree.
        An unmanaged node is exempt: setup and update skip it, and it is kept for
        its ip, DNS records and proxy routes alone.
        """
        if self.settings.default_creds is not None:
            return self

        missing: list[str] = [
            " → ".join(ref.path)
            for ref in self.iter_nodes()
            if ref.node.os != UNMANAGED_OS and ref.node.creds is None
        ]
        if missing:
            raise ValueError(
                "settings.default_creds is required: "
                + ", ".join(f"'{where}'" for where in missing)
                + " have no 'creds' of their own. Set settings.default_creds, give "
                "each of them 'creds', or mark the ones labops should not touch "
                "with 'os: unmanaged'."
            )

        return self

    @model_validator(mode="after")
    def validate_unique_ips(self) -> "YamlRoot":
        all_ips: set[IPv4Address] = set()
        errors: list[str] = []

        for ref in self.iter_nodes():
            ip: IPv4Address = ref.node.ip
            if ip in all_ips:
                errors.append(
                    f"Duplicate IP address found across configuration: '{ip}'"
                )
            else:
                all_ips.add(ip)

        if errors:
            raise ValueError("\n".join(errors))

        return self

    @model_validator(mode="after")
    def validate_unique_macs(self) -> "YamlRoot":
        # Same reasoning as the IP check above, with a sharper failure: two nodes
        # sharing a MAC is a copy-paste, and `labops wake` would silently power on
        # whichever machine actually owns it.
        seen: dict[str, str] = {}
        errors: list[str] = []

        for ref in self.iter_nodes():
            mac: Optional[str] = ref.node.mac
            if mac is None:
                continue
            where: str = " → ".join(ref.path)
            if mac in seen:
                errors.append(
                    f"Duplicate MAC address found across configuration: '{mac}' "
                    f"is claimed by both '{seen[mac]}' and '{where}'."
                )
            else:
                seen[mac] = where

        if errors:
            raise ValueError("\n".join(errors))

        return self

    @model_validator(mode="after")
    def validate_unique_names(self) -> "YamlRoot":
        """A node's name is how every command addresses it, so it must name one node.

        Tree-wide, not per level. This used to check hosts and their *direct*
        lxc/vm children only, and guests nested deeper were left to collide — which
        made a name an id that sometimes matched two machines, and every lookup
        carry a branch for it. Depth is not something a user states when they type
        a name, so it cannot be what makes one unambiguous.

        Checked on the *effective* name — the node's `name` where it set one,
        otherwise its key. Keys alone cannot collide, but an override can collide
        with another node's key or override. Runs after propagate_host_names and
        Host.propagate_lxc_vm_names, which are what populate `name`.

        Looks like validate_unique_dns_names below and is not redundant with it:
        that one sees published labels, and `dns_name` / `dns: false` take a node
        out of its view while leaving it perfectly addressable here.
        """
        owners: dict[str, str] = {}
        errors: list[str] = []

        for ref in self.iter_nodes():
            where: str = " → ".join(ref.path)
            name: str = ref.node.name
            if name in owners:
                errors.append(
                    f"Duplicate name found across configuration: '{name}' is "
                    f"claimed by both '{owners[name]}' and '{where}'."
                )
            else:
                owners[name] = where

        if errors:
            raise ValueError("\n".join(errors))

        return self

    @model_validator(mode="after")
    def validate_unique_proxy_names(self) -> "YamlRoot":
        # A proxy_name becomes a hostname, so it must be unique across the whole
        # config — two services claiming one name is not resolvable.
        all_proxy_names: set[str] = set()
        errors: list[str] = []

        for ref in self.iter_web_services():
            proxy_name: Optional[str] = ref.web_service.proxy_name
            if not proxy_name:
                continue
            if proxy_name in all_proxy_names:
                errors.append(
                    f"Duplicate proxy_name found across configuration: '{proxy_name}'"
                )
            else:
                all_proxy_names.add(proxy_name)

        if errors:
            raise ValueError("\n".join(errors))

        return self

    # ─── DNS ──────────────────────────────────────────────────────────────────
    #
    # Both checks are gated on settings.dns: without it no records are derived, so
    # a name like 'proxmox_test' is inert and rejecting it would be noise. They run
    # after propagate_host_names, which is what populates node.name.

    @model_validator(mode="after")
    def validate_dns_node_names(self) -> "YamlRoot":
        """A published node name becomes a DNS label, so it must be a legal one.

        A node carrying an explicit ``dns_name`` is exempt — its own name is never
        published, so it may be anything (``proxmox_test``, a serial number).
        """
        if self.settings.dns is None:
            return self

        errors: list[str] = []
        for ref in self.iter_nodes():
            node = ref.node
            if not node.dns or node.dns_name:
                continue
            try:
                validate_hostname_label(node.name, "node name", "settings.dns.suffix")
            except ValueError as e:
                errors.append(
                    f"{e} Rename the node, set 'dns_name' on it, or exclude it "
                    "with 'dns: false'."
                )

        if errors:
            raise ValueError("\n".join(errors))

        return self

    @model_validator(mode="after")
    def validate_unique_dns_names(self) -> "YamlRoot":
        """Two nodes may not publish the same DNS label.

        Every record shares the one ``suffix``, so duplicate labels are
        duplicate hostnames — a name resolving to two addresses, which is a typo
        far more often than it is intent.
        """
        if self.settings.dns is None:
            return self

        owners: dict[str, str] = {}
        errors: list[str] = []
        for ref in self.iter_nodes():
            where: str = " → ".join(ref.path)
            for label in node_dns_labels(ref.node):
                if label in owners:
                    errors.append(
                        f"Duplicate DNS name '{label}' found across configuration: "
                        f"claimed by both '{owners[label]}' and '{where}'."
                    )
                else:
                    owners[label] = where

        if errors:
            raise ValueError("\n".join(errors))

        return self

    @model_validator(mode="after")
    def validate_target_names(self) -> "YamlRoot":
        """Every `under` in a named target set must name a real node.

        A named set is curated config that gets run months later, so a typo in
        it is invisible: the selection quietly matches nothing and the run looks
        like a success. Catch it at validation time instead. Ad-hoc CLI
        selectors get the same check at call time, where the error is immediate.
        """
        errors: list[str] = []

        for set_name, sel in self.settings.targets.items():
            for missing in unknown_under_names(self.hosts, sel.under):
                errors.append(
                    f"Target set '{set_name}' references unknown node "
                    f"'{missing}' in 'under'."
                )
            for missing in unknown_under_names(self.hosts, sel.exclude):
                errors.append(
                    f"Target set '{set_name}' references unknown node "
                    f"'{missing}' in 'exclude'."
                )

        if errors:
            raise ValueError("\n".join(errors))

        return self

    @model_validator(mode="after")
    def validate_proxy_deploy_target(self) -> "YamlRoot":
        """`settings.proxy.deploy.target` must name a node in this config.

        Same reasoning as validate_target_names above: it is written once and read
        months later, and nothing between load and `proxy sync` / `deploy` /
        `reload` ever looks at it — so a typo used to surface as a failed deploy
        instead of a failed load.

        Checkable here because there is nothing else the field can be: deploy
        resolves it through `connection_for`, which is `find_node` and no fallback.
        `settings.dns.pihole` is checkable on the same grounds now that `target:`
        must name a node — see validate_dns_pihole_location below.

        Runs the real lookup rather than a copy of it, so the message is word for
        word the one `proxy deploy` used to print, and cannot drift from it.
        NodeNotFound is a ValueError, which is what pydantic wants.
        """
        deploy = self.settings.proxy.deploy if self.settings.proxy else None
        if deploy is not None:
            find_node(self.hosts, deploy.target, "settings.proxy.deploy.target")

        return self

    @model_validator(mode="after")
    def validate_dns_pihole_location(self) -> "YamlRoot":
        """`settings.dns.pihole` must name something that exists.

        Same reasoning as validate_proxy_deploy_target above, and checkable for the
        same reason: `target:` resolves through `connection_for` and nothing else,
        so there is no second shape a miss could still turn out to be. That was not
        true while the field could also hold a bare address — a typo and a
        deliberate off-config IP were the same string, so the check had to wait for
        `dns sync`. Requiring `os: unmanaged` instead is what makes it decidable
        here.

        `docker_stack:` is checked the same way, through the same messages the
        resolver uses (models/docker/lookup.py), so a name that loads is a name that
        resolves.

        Not checked: whether the Pi-hole is reachable, or whether the node really
        runs one. Those need the network, and a config that cannot be loaded
        offline would make `dns list` depend on the server it exists to avoid.
        """
        dns = self.settings.dns
        pihole = dns.pihole if dns is not None else None
        if pihole is None:
            return self

        check_location(
            self.hosts, "settings.dns.pihole", pihole.target, pihole.docker_stack
        )

        return self

    @model_validator(mode="after")
    def validate_logging_references(self) -> "YamlRoot":
        """Per-node ``logging:`` needs ``settings.logging`` (the endpoints), is not
        allowed on unmanaged nodes (labops cannot install an agent there), and
        ``pve_exporter`` belongs on a Proxmox host only."""
        logging = self.settings.logging
        if logging is not None:
            for key, endpoint in (
                ("loki", logging.loki),
                ("prometheus", logging.prometheus),
            ):
                if endpoint is None:
                    continue
                check_location(
                    self.hosts,
                    f"settings.logging.{key}",
                    endpoint.target,
                    endpoint.docker_stack,
                )
        for ref in self.iter_nodes():
            node = ref.node
            cfg = node.logging
            if cfg is None:
                continue
            where: str = " → ".join(ref.path)
            if self.settings.logging is None:
                raise ValueError(
                    f"'{where}' has a logging block but settings.logging is missing. "
                    "Configure settings.logging (loki, ...)."
                )
            if node.os == "unmanaged":
                raise ValueError(
                    f"'{where}': logging is not allowed when os is 'unmanaged'."
                )
            if cfg.journal and node.os == "alpine":
                raise ValueError(
                    f"'{where}': logging.journal is not available on alpine "
                    "(no systemd journal)."
                )
            agent = cfg.agent or ("vector" if node_kind(node) == "lxc" else "alloy")
            if cfg.metrics and agent == "vector":
                raise ValueError(
                    f"'{where}': logging.metrics is not available with the vector "
                    "agent (LXC default); it ships logs only."
                )
            if (
                cfg.pve_exporter is not None
                and getattr(node, "hypervisor", None) != "proxmox"
            ):
                raise ValueError(
                    f"'{where}': logging.pve_exporter needs hypervisor: proxmox."
                )
        return self

    @model_validator(mode="after")
    def validate_access_references(self) -> "YamlRoot":
        """
        Ensure every web_service is routable and its access lists are usable:
        - if any web_services exist, settings.proxy must be configured;
        - every name in a web_service's `access` is a key in
          settings.proxy.access_lists;
        - a service naming several lists names none that carries a `deny`.

        The last one is about what a union means. `access: [local, vpn]` unions
        both lists' `accept` *and* their `deny`, so `local`'s LAN-scoped deny
        would silently ban that address on the VPN route too — a statement about
        one network turned into a global one. Rather than guess, reject it.
        """
        errors: list[str] = []
        known_lists: dict[str, AccessList] = (
            self.settings.proxy.access_lists if self.settings.proxy else {}
        )
        has_web_services = False

        for ref in self.iter_web_services():
            has_web_services = True
            ws = ref.web_service
            where = " → ".join(ref.path)
            named = ws.access or []
            for name in named:
                if name not in known_lists:
                    errors.append(
                        f"web_service '{ws.proxy_name or ws.port}' on '{where}' references "
                        f"unknown access list '{name}'. Define it under "
                        f"settings.proxy.access_lists."
                    )
            if len(named) > 1:
                for name in named:
                    al = known_lists.get(name)
                    if al is not None and al.deny:
                        errors.append(
                            f"web_service '{ws.proxy_name or ws.port}' on '{where}' names "
                            f"several access lists, and '{name}' carries a 'deny'. A union "
                            f"applies that deny to every listed range, so it would block "
                            f"the address on routes it was never meant to cover. Give the "
                            f"service its own access list instead."
                        )

        if has_web_services and self.settings.proxy is None:
            errors.insert(
                0,
                "web_services are defined but settings.proxy is missing. "
                "Configure settings.proxy (proxy_suffix, access_lists, default_access) "
                "to route them.",
            )

        if errors:
            raise ValueError("\n".join(errors))

        return self
