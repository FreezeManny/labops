"""Logging and metrics agents: what ships a node's logs to Loki and its metrics
to Prometheus.

Two layers, like the rest of the config. ``settings.logging`` says *where* data
goes (the Loki and Prometheus endpoints) and what the defaults are; a node's own
``logging:`` block opts that node in and says *what* it collects. A node without
the block runs no agent.

Which agent runs is decided by the kind of node, not written per node:

* host / VM (reached over SSH) -> **Grafana Alloy** - logs and metrics;
* Proxmox host                 -> Alloy, plus the PVE exporter (placeholder for now);
* LXC (reached with ``pct``)   -> **Vector** - logs only.

``agent`` overrides that for the odd node that needs the other one.
"""

import re
from typing import Literal, Optional

from pydantic import Field, field_validator, model_validator

from .custom_types import StrictModel

Agent = Literal["alloy", "vector"]

class ConfigSafePatterns:
    """Regexes that keep a config value from becoming config syntax.

    Everything validated here ends up inside a generated Alloy or Vector config,
    in a quoted string. Rejecting the characters that could end that string
    (quotes, backslash, newlines) at load time is what stops a value from turning
    into config syntax.
    """

    PATH = r'^/[^"\\\x00-\x1f\x7f]*$'
    JOB = r"^[A-Za-z0-9_][A-Za-z0-9_.:\-]*$"
    LABEL_NAME = r"[a-zA-Z_][a-zA-Z0-9_]*"
    LABEL_VALUE = r'[^"\\\x00-\x1f\x7f]*'
    # Go duration, as Alloy parses it: one or more <number><unit> parts.
    DURATION = r"^(\d+(\.\d+)?(ns|us|ms|s|m|h))+$"


_RESERVED_LABELS = {"job", "host", "instance_name", "__path__"}


class LogEndpoint(StrictModel):
    """Where Loki or Prometheus runs — located like ``settings.dns.pihole``.

    Exactly one of ``target`` (a node it is installed on) or ``docker_stack`` (the
    stack running it) says where; the address is that node's ``ip``, so it is not
    repeated here and cannot drift from the inventory.
    """

    target: Optional[str] = Field(
        None,
        description=(
            "The machine it is installed on — a host, VM or LXC in this config, "
            "by name or IP. Use `docker_stack` for a containerised one."
        ),
    )
    docker_stack: Optional[str] = Field(
        None,
        description=(
            "The docker stack running it. The address is that of the node "
            "hosting the stack."
        ),
    )
    port: int = Field(..., ge=1, le=65535, description="Port it listens on.")
    https: bool = Field(
        False, description="Set when the endpoint is served over HTTPS."
    )

    @model_validator(mode="after")
    def _exactly_one_location(self) -> "LogEndpoint":
        # Blank counts as unset, as in Pihole: normalised so nothing downstream
        # dispatches on an empty string.
        self.target = (self.target or "").strip() or None
        self.docker_stack = (self.docker_stack or "").strip() or None
        if bool(self.target) == bool(self.docker_stack):
            raise ValueError(
                "needs exactly one of target: (the node it runs on, by name or IP) "
                "or docker_stack: (the stack running it)."
            )
        return self


class Loki(LogEndpoint):
    port: int = Field(3100, ge=1, le=65535, description="Port Loki listens on.")


class Prometheus(LogEndpoint):
    port: int = Field(
        9090,
        ge=1,
        le=65535,
        description=(
            "Port Prometheus listens on. It needs `--web.enable-remote-write-receiver`."
        ),
    )


class LoggingDefaults(StrictModel):
    """``settings.logging.defaults`` - what nodes collect unless they override it."""

    scrape_interval: str = Field(
        "15s",
        pattern=ConfigSafePatterns.DURATION,
        description=(
            "How often Alloy scrapes node and container metrics, as a duration "
            "such as `15s` or `1m`."
        ),
    )
    journal_max_age: str = Field(
        "12h",
        pattern=ConfigSafePatterns.DURATION,
        description=(
            "How far back Alloy reads the journal when it first starts, as a "
            "duration such as `12h` (Go syntax: no `d`; use `24h`)."
        ),
    )
    docker: bool = Field(
        True,
        description=(
            "Default for nodes with a `docker:` block: collect container logs and "
            "cAdvisor metrics. A node's own `logging.docker` overrides it."
        ),
    )
    journal: bool = Field(
        True,
        description=(
            "Default for collecting the systemd journal. A node's own "
            "`logging.journal` overrides it."
        ),
    )
    metrics: bool = Field(
        True,
        description=(
            "Default for shipping node metrics to Prometheus (Alloy only). A node's "
            "own `logging.metrics` overrides it."
        ),
    )

    def merged(self, overrides: "LoggingOverrides") -> "LoggingDefaults":
        """These defaults with every override that is set applied on top."""
        set_values = {
            k: v
            for k in type(self).model_fields
            if (v := getattr(overrides, k)) is not None
        }
        return self.model_copy(update=set_values)


class LoggingOverrides(StrictModel):
    """The ``LoggingDefaults`` keys, each optional: unset follows the default.

    A node's ``logging:`` block inherits these, so a node overrides a default by
    writing the same key.
    """

    scrape_interval: Optional[str] = Field(
        None,
        pattern=ConfigSafePatterns.DURATION,
        description="Override `settings.logging.defaults.scrape_interval` for this node.",
    )
    journal_max_age: Optional[str] = Field(
        None,
        pattern=ConfigSafePatterns.DURATION,
        description="Override `settings.logging.defaults.journal_max_age` for this node.",
    )
    docker: Optional[bool] = Field(
        None,
        description=(
            "Collect container logs and cAdvisor metrics. Unset follows "
            "`settings.logging.defaults.docker`. Only has an effect on a node with a "
            "`docker:` block, and only with Alloy."
        ),
    )
    journal: Optional[bool] = Field(
        None,
        description=(
            "Collect the systemd journal. Unset follows "
            "`settings.logging.defaults.journal`."
        ),
    )
    metrics: Optional[bool] = Field(
        None,
        description=(
            "Ship node metrics to Prometheus. Alloy only; Vector ships logs only. "
            "Unset follows `settings.logging.defaults.metrics`."
        ),
    )


class LoggingSettings(StrictModel):
    """``settings.logging`` - where the agents send data, and shared defaults."""

    loki: Loki = Field(..., description="Where Loki runs. Logs are pushed here.")
    prometheus: Optional[Prometheus] = Field(
        None,
        description="Where Prometheus runs. Omit to ship logs only.",
    )
    defaults: LoggingDefaults = Field(
        LoggingDefaults(),
        description="Shared defaults for every node's `logging:` block.",
    )


class LogFile(StrictModel):
    """A log file to tail, in addition to the systemd journal."""

    path: str = Field(
        ...,
        pattern=ConfigSafePatterns.PATH,
        description=(
            "Absolute path, or a glob, of the file(s) to tail. No quotes, "
            "backslashes or control characters."
        ),
    )
    job: str = Field(
        ...,
        pattern=ConfigSafePatterns.JOB,
        description=(
            "The `job` label the lines are stored under: letters, digits, "
            "`_`, `.`, `:` and `-`."
        ),
    )
    labels: dict[str, str] = Field(
        {},
        description=(
            "Extra labels attached to every line from this file. Names are "
            "letters, digits and `_`; values may not contain quotes, backslashes "
            "or control characters. `job`, `host` and `instance_name` are reserved."
        ),
    )

    @field_validator("labels")
    @classmethod
    def _labels_are_safe(cls, labels: dict[str, str]) -> dict[str, str]:
        for name, value in labels.items():
            if not re.fullmatch(ConfigSafePatterns.LABEL_NAME, name):
                raise ValueError(
                    f"label name {name!r} must match [a-zA-Z_][a-zA-Z0-9_]*."
                )
            if name in _RESERVED_LABELS:
                raise ValueError(f"label {name!r} is set by labops; pick another.")
            if not re.fullmatch(ConfigSafePatterns.LABEL_VALUE, value):
                raise ValueError(
                    f"label {name!r}: value may not contain quotes, backslashes "
                    "or control characters."
                )
        return labels


class PveExporter(StrictModel):
    """prometheus-pve-exporter on a Proxmox host.

    A placeholder: the playbook exists and runs, but only prints a message. The
    fields are accepted now so configs written today keep loading once the
    exporter is implemented.
    """

    enabled: bool = Field(True, description="Set `false` to skip the exporter.")
    token_env: str = Field(
        "PVE_EXPORTER_TOKEN",
        description="Name of the variable in the secret store holding the PVE API token.",
    )
    port: int = Field(9221, description="Port the exporter listens on.")
    verify_ssl: bool = Field(False, description="Verify the Proxmox API certificate.")


class NodeLogging(LoggingOverrides):
    """A node's ``logging:`` block. Its presence opts the node in.

    An empty block is an error: say what you want, or write ``defaults: true`` to
    take everything from ``settings.logging``.
    """

    defaults: bool = Field(
        False,
        description=(
            "Take every setting from `settings.logging` (and the built-in "
            "defaults). Required for an otherwise empty block: `logging: {}` is an "
            "error. Other keys set alongside it still override."
        ),
    )
    agent: Optional[Agent] = Field(
        None,
        description=(
            "Force the agent. Unset picks by node kind: `vector` for an LXC, "
            "`alloy` for everything else."
        ),
    )
    files: list[LogFile] = Field([], description="Log files to tail.")
    groups: list[str] = Field(
        [],
        description=(
            "Extra groups the agent's user joins so it can read those logs, "
            "e.g. `pihole`."
        ),
    )
    pve_exporter: Optional[PveExporter] = Field(
        None,
        description="prometheus-pve-exporter (placeholder). Proxmox hosts only.",
    )

    @model_validator(mode="after")
    def _not_empty(self) -> "NodeLogging":
        if not self.defaults and not (self.model_fields_set - {"defaults"}):
            raise ValueError(
                "an empty `logging:` block is ambiguous: set `defaults: true` to take "
                "the defaults from `settings.logging`, or say what to collect "
                "(`files`, `journal`, ...)."
            )
        return self

    @model_validator(mode="after")
    def _vector_is_logs_only(self) -> "NodeLogging":
        if self.agent == "vector":
            if self.docker:
                raise ValueError("`docker` collection needs `agent: alloy`.")
            if self.pve_exporter is not None:
                raise ValueError("`pve_exporter` needs `agent: alloy`.")
        return self


# A node's field. Opt-in: a node runs an agent only if it has this block
# (`logging: {defaults: true}` takes everything from settings).
NodeLoggingField = Optional[NodeLogging]
