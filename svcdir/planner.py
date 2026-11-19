"""Compose client onboarding planner.

The input is the normalized JSON produced by ``docker compose config --format json``
plus a directory snapshot (``{service: "host:port"}`` pinned to one committed
directory version.  The planner:

1. parses the Compose document into the network facts it needs (which service
   answers to which hostnames on which bridge networks, and which TCP container
   ports each service declares);
2. enforces isolation (the client must never share a network with a service the
   operator marked as forbidden);
3. searches, among at most 12 candidate bridge networks, for the subset of
   *new* networks (networks the client does not already join) that lets every
   requested hostname resolve to exactly one service declaring the required
   TCP container port, minimizing the number of newly added networks;
4. renders a Compose override that, merged with the original configuration, can
   only add networks to the client service while preserving every existing
   network attachment (including the implicit ``default`` network).

Nothing here performs I/O: the module is pure logic so it can be unit-tested
deterministically.  Re-validating a stored plan against a fresh directory
snapshot at download time lives here too.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from itertools import combinations
from typing import Any, Iterable

from . import yaml_lite
from .errors import InputError, NoSolutionError

MAX_CANDIDATE_NETWORKS = 12
MAX_SERVICES = 500
MAX_NETWORKS = 200
MAX_ALIASES = 64
MAX_UPLOAD_BYTES = 8 * 1024 * 1024
OVERLAY_FORMAT = "svcdir-compose-overlay-v1"


# ---------------------------------------------------------------------------
# Address handling


@dataclass(frozen=True)
class AddressBinding:
    """One directory entry reduced to the hostname/port a client would dial."""

    directory_service: str
    raw_address: str
    host: str
    port: int


def parse_address(directory_service: str, raw_address: str) -> AddressBinding:
    if not isinstance(raw_address, str) or not raw_address.strip():
        raise InputError(f"目录服务 {directory_service} 的地址为空，无法规划")
    text = raw_address.strip()
    host, sep, port_text = text.rpartition(":")
    if not sep or not host or not port_text:
        raise InputError(
            f"目录服务 {directory_service} 的地址 {raw_address!r} 不是 host:port 形式"
        )
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        port = int(port_text)
    except ValueError:
        raise InputError(
            f"目录服务 {directory_service} 的地址端口 {port_text!r} 不是整数"
        ) from None
    if not 1 <= port <= 65535:
        raise InputError(f"目录服务 {directory_service} 的端口 {port} 超出 1-65535")
    return AddressBinding(directory_service, raw_address, host, port)


def _is_ip_literal(host: str) -> bool:
    # Docker DNS only resolves names; a plan cannot create name resolution for
    # an IP literal, and directory addresses here are service hostnames.
    pieces = host.split(".")
    if len(pieces) == 4 and all(p.isdigit() and 0 <= int(p) <= 255 for p in pieces):
        return True
    if ":" in host:  # IPv6
        return True
    return False


# ---------------------------------------------------------------------------
# Parsed Compose model


@dataclass(frozen=True)
class ServiceFacts:
    name: str
    networks: frozenset[str]
    # hostname -> set of networks on which the service answers to that name
    hostnames: Mapping[str, frozenset[str]]
    tcp_ports: frozenset[int]
    network_mode: str | None


@dataclass(frozen=True)
class ComposeModel:
    services: Mapping[str, ServiceFacts]
    networks: Mapping[str, Mapping[str, Any]]

    def bridge_candidates(self, exclude: Iterable[str]) -> list[str]:
        # Only networks the client is forbidden from joining are excluded.
        # Networks it already joins stay in the candidate universe: the
        # zero-new-network subset must be able to resolve hostnames through
        # them, even though they can never appear in an *added* subset.
        excluded = set(exclude)
        names = [
            name
            for name, cfg in self.networks.items()
            if name not in excluded and _is_bridge_network(cfg)
        ]
        return sorted(names)

    def facts(self, service: str) -> ServiceFacts:
        try:
            return self.services[service]
        except KeyError:
            raise InputError(f"Compose 配置中不存在服务 {service!r}") from None


def _is_bridge_network(network_config: Mapping[str, Any] | None) -> bool:
    """Whether a top-level network is a bridge network the client could join.

    A declared network with no explicit driver uses Compose's default driver
    (``bridge``); ``host``/``none`` and explicitly non-bridge drivers cannot
    host DNS-based service discovery, and an external network whose driver is
    not declared here cannot be verified, so it is excluded.
    """
    if not isinstance(network_config, Mapping):
        return False
    driver = network_config.get("driver")
    if driver is None:
        # An external network is managed outside this document; its driver is
        # unknown, so joining it cannot be part of a computed plan.
        return not bool(network_config.get("external"))
    return driver == "bridge"


def _as_str_list(raw: Any, field_name: str, service: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise InputError(f"服务 {service!r} 的 {field_name} 必须是字符串列表")
    if len(raw) > MAX_ALIASES:
        raise InputError(f"服务 {service!r} 的 {field_name} 数量超过上限 {MAX_ALIASES}")
    return tuple(raw)


def _declared_tcp_ports(service: str, spec: Mapping[str, Any]) -> frozenset[int]:
    ports: set[int] = set()

    def add_port(raw: Any, source: str) -> None:
        if isinstance(raw, int):
            ports.add(raw)
            return
        if isinstance(raw, str):
            text = raw.strip()
            if "/" in text:
                number, protocol = text.rsplit("/", 1)
                if protocol.lower() != "tcp":
                    return
                text = number
            # Long/short syntax may carry a host part ("127.0.0.1:8080:80");
            # only the trailing container port matters.
            text = text.rsplit(":", 1)[-1]
            try:
                ports.add(int(text))
            except ValueError:
                raise InputError(
                    f"服务 {service!r} 的 {source} 包含无法解析的端口 {raw!r}"
                ) from None
            return
        if isinstance(raw, Mapping):
            target = raw.get("target")
            protocol = str(raw.get("protocol", "tcp")).lower()
            if protocol != "tcp":
                return
            if not isinstance(target, int):
                raise InputError(
                    f"服务 {service!r} 的 {source} 长语法缺少整数 target"
                )
            ports.add(int(target))
            return
        raise InputError(f"服务 {service!r} 的 {source} 含有无法识别的端口项 {raw!r}")

    for item in spec.get("expose") or []:
        add_port(item, "expose")
    for item in spec.get("ports") or []:
        add_port(item, "ports")
    return frozenset(p for p in ports if 1 <= p <= 65535)


def _service_networks(service: str, spec: Mapping[str, Any]) -> Mapping[str, Mapping[str, Any]]:
    raw = spec.get("networks")
    if raw is None:
        # Normalized config normally fills in the implicit default network,
        # but tolerate documents that do not.
        return {"default": {}}
    if isinstance(raw, list):
        if not all(isinstance(item, str) for item in raw):
            raise InputError(f"服务 {service!r} 的 networks 列表必须全部是网络名")
        return {name: {} for name in raw}
    if isinstance(raw, Mapping):
        for name, cfg in raw.items():
            if cfg is not None and not isinstance(cfg, Mapping):
                raise InputError(f"服务 {service!r} 的 networks.{name} 配置格式不正确")
        return {name: (cfg or {}) for name, cfg in raw.items()}
    raise InputError(f"服务 {service!r} 的 networks 必须是列表或映射")


def parse_compose_config(config: Any) -> ComposeModel:
    """Validate and reduce a ``docker compose config --format json`` document."""
    if not isinstance(config, Mapping):
        raise InputError("上传内容必须是 JSON 对象（docker compose config --format json 的输出）")
    services = config.get("services")
    if not isinstance(services, Mapping) or not services:
        raise InputError("Compose 配置中没有任何服务")
    if len(services) > MAX_SERVICES:
        raise InputError(f"服务数量超过上限 {MAX_SERVICES}")
    networks = config.get("networks") or {}
    if not isinstance(networks, Mapping):
        raise InputError("顶层 networks 必须是映射")
    if len(networks) > MAX_NETWORKS:
        raise InputError(f"网络数量超过上限 {MAX_NETWORKS}")

    facts: dict[str, ServiceFacts] = {}
    for name, spec in services.items():
        if not isinstance(name, str) or not isinstance(spec, Mapping):
            raise InputError("services 必须是 服务名 -> 配置对象 的映射")
        mode = spec.get("network_mode")
        if mode is not None and not isinstance(mode, str):
            raise InputError(f"服务 {name!r} 的 network_mode 必须是字符串")
        service_nets = _service_networks(name, spec)
        if not mode:
            # A service using host/none networking does not participate in
            # user-defined networks; Compose ignores its networks block, so do
            # not validate references for it.
            unknown = sorted(set(service_nets) - set(networks))
            if unknown:
                raise InputError(
                    f"服务 {name!r} 引用了未在顶层 networks 声明的网络: {', '.join(unknown)}"
                )

        # hostname -> networks where Docker DNS will publish it
        hostname_nets: dict[str, set[str]] = {}

        def register(hostname: Any, network: str) -> None:
            if not isinstance(hostname, str) or not hostname:
                raise InputError(f"服务 {name!r} 的网络名/别名包含空值")
            hostname_nets.setdefault(hostname, set()).add(network)

        for network, net_cfg in service_nets.items():
            register(name, network)
            for alias in _as_str_list(net_cfg.get("aliases"), "网络别名", name):
                register(alias, network)

        facts[name] = ServiceFacts(
            name=name,
            networks=frozenset(service_nets),
            hostnames={host: frozenset(nets) for host, nets in hostname_nets.items()},
            tcp_ports=_declared_tcp_ports(name, spec),
            network_mode=mode,
        )
    return ComposeModel(services=facts, networks=dict(networks))


# ---------------------------------------------------------------------------
# Planning


@dataclass(frozen=True)
class PlannedAddress:
    directory_service: str
    address: str
    hostname: str
    port: int
    matched_service: str
    via_networks: tuple[str, ...]


@dataclass(frozen=True)
class Plan:
    client: str
    directory_version: int
    wanted_services: tuple[str, ...]
    forbidden_services: tuple[str, ...]
    existing_client_networks: tuple[str, ...]
    candidate_networks: tuple[str, ...]
    added_networks: tuple[str, ...]
    addresses: tuple[PlannedAddress, ...]
    isolated_networks: tuple[str, ...]
    reason_rejected: bool = False
    reasons: tuple[str, ...] = ()
    overlay: str | None = None
    overlay_format: str = OVERLAY_FORMAT
    # The exact entries the plan relies on; re-checked verbatim at download.
    directory_snapshot: Mapping[str, str] = field(default_factory=dict)


def _build_bindings(directory: Mapping[str, str], wanted: Iterable[str]) -> list[AddressBinding]:
    bindings: list[AddressBinding] = []
    seen_hosts: set[str] = set()
    for service in wanted:
        if service not in directory:
            raise InputError(f"所选目录服务 {service!r} 在当前目录版本中不存在")
        binding = parse_address(service, directory[service])
        if _is_ip_literal(binding.host):
            raise InputError(
                f"目录服务 {service!r} 的地址主机 {binding.host!r} 是 IP 字面量，"
                "入网规划只能为服务名/别名建立 DNS 解析"
            )
        if binding.host in seen_hosts:
            raise InputError(
                f"所选目录服务中有多个条目使用同一主机名 {binding.host!r}，"
                "一个主机名在客户端网络中只能唯一指向一个服务"
            )
        seen_hosts.add(binding.host)
        bindings.append(binding)
    return bindings


def _forbidden_networks(model: ComposeModel, forbidden: Iterable[str]) -> frozenset[str]:
    nets: set[str] = set()
    for name in forbidden:
        nets.update(model.facts(name).networks)
    return frozenset(nets)


def _hostname_matches(
    model: ComposeModel, hostname: str, attached: frozenset[str]
) -> list[tuple[ServiceFacts, frozenset[str]]]:
    """Every service that answers for ``hostname`` on a network the client joins."""
    matches: list[tuple[ServiceFacts, frozenset[str]]] = []
    for facts in model.services.values():
        shared = facts.hostnames.get(hostname)
        if shared is not None:
            hit = shared & attached
            if hit:
                matches.append((facts, frozenset(hit)))
    return matches


def _evaluate_subset(
    model: ComposeModel,
    bindings: list[AddressBinding],
    attached: frozenset[str],
) -> tuple[bool, list[str], dict[str, tuple[ServiceFacts, frozenset[str]]]]:
    """Check every requested hostname against one concrete set of client nets."""
    reasons: list[str] = []
    resolved: dict[str, tuple[ServiceFacts, frozenset[str]]] = {}
    for binding in bindings:
        matches = _hostname_matches(model, binding.host, attached)
        if not matches:
            reasons.append(
                f"主机名 {binding.host!r}（目录服务 {binding.directory_service}）"
                "在客户端加入的任何网络中都无法解析"
            )
            continue
        if len(matches) > 1:
            names = ", ".join(sorted(facts.name for facts, _ in matches))
            reasons.append(
                f"主机名 {binding.host!r} 同时指向不同服务 {names}，存在同名冲突"
            )
            continue
        facts, via = matches[0]
        if binding.port not in facts.tcp_ports:
            declared = ", ".join(str(p) for p in sorted(facts.tcp_ports)) or "无"
            reasons.append(
                f"主机名 {binding.host!r} 唯一指向服务 {facts.name!r}，"
                f"但该服务未声明 TCP 容器端口 {binding.port}（已声明: {declared}）"
            )
            continue
        resolved[binding.host] = (facts, via)
    return (not reasons), reasons, resolved


def build_overlay(
    client: str,
    existing_networks: Iterable[str],
    added_networks: Iterable[str],
    *,
    directory_version: int,
) -> str:
    """Render the override document.

    Merging this with the original configuration can only *add* networks to
    the client service, by construction: the document contains **only** the
    newly added networks.  Every pre-existing attachment (including the
    implicit ``default`` network) is absent from the override and therefore
    survives the Compose deep-merge untouched, no matter how its per-network
    options (aliases, driver options, ...) were configured.  No other service
    and no other setting appears in the document.
    """
    added = sorted(set(added_networks) - set(existing_networks))
    service_networks = {name: None for name in added}
    document = {"services": {client: {"networks": service_networks}}}
    preserved = ", ".join(sorted(existing_networks)) or "无"
    header = (
        f"svcdir 自动生成的 Compose 覆盖文件（格式 {OVERLAY_FORMAT}）\n"
        f"与原配置合并后只会为客户端服务 {client} 新增网络；"
        f"原有网络（{preserved}，含隐式 default）不出现在本文件中，合并时原样保留\n"
        f"依据目录版本 {directory_version} 生成；下载时已重新核对目录条目"
    )
    return yaml_lite.dumps(document, header=header)


def plan_onboarding(
    config: Mapping[str, Any],
    directory: Mapping[str, str],
    *,
    directory_version: int,
    client: str,
    wanted_services: Iterable[str],
    forbidden_services: Iterable[str] = (),
) -> Plan:
    """Compute the minimum-new-network onboarding plan or raise an error."""
    model = parse_compose_config(config)
    wanted = tuple(dict.fromkeys(wanted_services))
    forbidden = tuple(dict.fromkeys(forbidden_services))
    if not wanted:
        raise InputError("请至少选择一个客户端要访问的目录服务")
    if client in forbidden:
        raise InputError("客户端不能同时被选为禁止共网的服务")
    client_facts = model.facts(client)
    if client_facts.network_mode:
        raise InputError(
            f"客户端 {client!r} 使用 network_mode={client_facts.network_mode!r}，"
            "无法通过加入 bridge 网络入网"
        )
    for name in forbidden:
        other = model.facts(name)
        if other.network_mode:
            raise InputError(
                f"禁止共网服务 {name!r} 使用 network_mode={other.network_mode!r}，"
                "它不参与 bridge 网络，无法按网络隔离"
            )

    bindings = _build_bindings(directory, wanted)
    existing = frozenset(client_facts.networks)
    forbidden_nets = _forbidden_networks(model, forbidden)

    hard_reasons: list[str] = []
    overlap = sorted(existing & forbidden_nets)
    if overlap:
        hard_reasons.append(
            f"客户端 {client!r} 已与禁止共网服务同处网络 {', '.join(overlap)}，"
            "客户端不得与所选隔离服务共网"
        )

    # The candidate universe is every eligible bridge network the client is
    # not forbidden from, including ones it already joins; only the latter
    # distinction decides whether a subset adds a new network.
    candidates = model.bridge_candidates(exclude=forbidden_nets)
    if len(candidates) > MAX_CANDIDATE_NETWORKS:
        raise InputError(
            f"可供选择的候选 bridge 网络有 {len(candidates)} 个，"
            f"超过上限 {MAX_CANDIDATE_NETWORKS}；请减少 Compose 文件中的自定义 bridge 网络"
        )
    addable = [name for name in candidates if name not in existing]

    all_reasons: list[str] = list(hard_reasons)
    best: tuple[frozenset[str], dict[str, tuple[ServiceFacts, frozenset[str]]]] | None = None

    # Empty subset first (zero new networks), then subsets of *addable*
    # networks in increasing size; candidate order is the sorted network name
    # order, giving a deterministic tie-break between plans that add the same
    # number of networks.
    subsets: list[frozenset[str]] = [frozenset()]
    for size in range(1, len(addable) + 1):
        for combo in combinations(addable, size):
            subsets.append(frozenset(combo))
    for subset in subsets:
        # Subsets are ordered by size, so the first feasible one adds the
        # minimum number of networks; nothing larger can improve on it.
        if best is not None:
            break
        attached = existing | subset
        ok, reasons, resolved = _evaluate_subset(model, bindings, attached)
        for reason in reasons:
            if reason not in all_reasons:
                all_reasons.append(reason)
        if ok:
            best = (subset, resolved)

    if hard_reasons or best is None:
        if not all_reasons:
            all_reasons.append("不存在满足全部约束的网络组合")
        raise NoSolutionError(
            "没有可行的入网方案", reasons=all_reasons[:MAX_CANDIDATE_NETWORKS + 4]
        )

    added, resolved = best
    added_ordered = tuple(sorted(added))
    planned_addresses = tuple(
        PlannedAddress(
            directory_service=binding.directory_service,
            address=binding.raw_address,
            hostname=binding.host,
            port=binding.port,
            matched_service=resolved[binding.host][0].name,
            via_networks=tuple(sorted(resolved[binding.host][1])),
        )
        for binding in bindings
    )
    overlay = build_overlay(
        client,
        existing,
        added_ordered,
        directory_version=directory_version,
    )
    return Plan(
        client=client,
        directory_version=directory_version,
        wanted_services=wanted,
        forbidden_services=forbidden,
        existing_client_networks=tuple(sorted(existing)),
        candidate_networks=tuple(candidates),
        added_networks=added_ordered,
        addresses=planned_addresses,
        isolated_networks=tuple(sorted(forbidden_nets)),
        overlay=overlay,
        directory_snapshot={binding.directory_service: binding.raw_address for binding in bindings},
    )


def verify_plan_entries(
    plan: Plan, current_version: int, current_directory: Mapping[str, str]
) -> dict[str, str]:
    """Re-check the directory entries a stored plan depends on.

    Raises :class:`NoSolutionError`-style :class:`PlanStaleError` when an entry
    was deleted or its address changed since planning.  An unchanged entry at a
    newer directory version is still valid.
    """
    problems: list[str] = []
    for service, planned_address in plan.directory_snapshot.items():
        if service not in current_directory:
            problems.append(f"目录服务 {service!r} 已被删除")
        elif current_directory[service] != planned_address:
            problems.append(
                f"目录服务 {service!r} 的地址已由 {planned_address!r} "
                f"变为 {current_directory[service]!r}"
            )
    if problems:
        from .errors import PlanStaleError

        raise PlanStaleError(
            "目录已变化，下载被拒绝，请重新计算入网方案",
            details=problems,
        )
    return {
        "planned_version": plan.directory_version,
        "current_version": current_version,
        "entries": dict(plan.directory_snapshot),
    }


def summarize_config(config: Mapping[str, Any]) -> dict[str, Any]:
    """Lightweight parse result used to populate the web form's selectors."""
    model = parse_compose_config(config)
    return {
        "services": [
            {
                "name": facts.name,
                "networks": sorted(facts.networks),
                "tcp_ports": sorted(facts.tcp_ports),
                "network_mode": facts.network_mode,
            }
            for facts in sorted(model.services.values(), key=lambda f: f.name)
        ],
        "networks": [
            {
                "name": name,
                "driver": cfg.get("driver", "bridge(default)"),
                "bridge": _is_bridge_network(cfg),
                "external": bool(cfg.get("external")),
            }
            for name, cfg in sorted(model.networks.items())
        ],
    }
