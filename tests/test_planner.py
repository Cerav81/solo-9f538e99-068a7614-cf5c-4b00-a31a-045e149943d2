"""Tests for the Compose client onboarding planner and its HTTP workflow."""

from __future__ import annotations

import json

import pytest

from svcdir import DirectoryStore, create_app
from svcdir.errors import (
    InputError,
    NoSolutionError,
    PlanStaleError,
)
from svcdir.planner import (
    MAX_CANDIDATE_NETWORKS,
    build_overlay,
    parse_compose_config,
    plan_onboarding,
    verify_plan_entries,
)
from svcdir.yaml_lite import dumps as yaml_dumps


# ---------------------------------------------------------------------------
# Fixtures / sample configurations (normalized `docker compose config` output)


def net_cfg(driver=None, external=False):
    cfg = {}
    if driver:
        cfg["driver"] = driver
    if external:
        cfg["external"] = True
    return cfg


def service(networks, *, ports=None, expose=None, aliases=None, network_mode=None):
    spec = {"networks": {}}
    for item in networks:
        if isinstance(item, tuple):
            name, item_aliases = item
            spec["networks"][name] = {"aliases": list(item_aliases)}
        else:
            spec["networks"].setdefault(item, {})
    if aliases:  # shorthand applied to every network without explicit aliases
        for name, cfg in spec["networks"].items():
            cfg.setdefault("aliases", list(aliases))
    if ports is not None:
        spec["ports"] = ports
    if expose is not None:
        spec["expose"] = expose
    if network_mode:
        spec["network_mode"] = network_mode
    return spec


def make_config(services, networks=None):
    if networks is None:
        used = set()
        for spec in services.values():
            used.update(spec.get("networks", {}))
        networks = {name: {"driver": "bridge"} for name in sorted(used)}
        networks.setdefault("default", {"driver": "bridge"})
    return {"services": services, "networks": networks}


@pytest.fixture()
def store(tmp_path):
    s = DirectoryStore(tmp_path / "dir.sqlite3")
    s.upsert("orders-api", "orders:8080")
    s.upsert("billing", "billing:9000")
    s.upsert("metrics", "metrics.example:9100")
    return s


@pytest.fixture()
def directory(store):
    return store.resolve()["services"]


# ---------------------------------------------------------------------------
# Parsing


def test_parse_rejects_non_object():
    with pytest.raises(InputError):
        parse_compose_config(["nope"])
    with pytest.raises(InputError):
        parse_compose_config({"services": {}})


def test_parse_rejects_undeclared_network_reference():
    config = make_config({"web": service(["ghostnet"])})
    config["networks"] = {"default": {"driver": "bridge"}}
    with pytest.raises(InputError, match="未在顶层 networks 声明"):
        parse_compose_config(config)


def test_declared_tcp_ports_cover_ports_and_expose_forms():
    config = make_config({
        "a": service(["default"], ports=["8080:80/tcp", "5353:53/udp"], expose=["9000"]),
        "b": service(["default"], ports=[{"target": 8443, "published": 1443, "protocol": "tcp"}]),
        "c": service(["default"], expose=[7000, "7001/udp"]),
    })
    model = parse_compose_config(config)
    assert model.services["a"].tcp_ports == frozenset({80, 9000})
    assert model.services["b"].tcp_ports == frozenset({8443})
    assert model.services["c"].tcp_ports == frozenset({7000})


def test_service_name_and_aliases_become_hostnames_per_network():
    config = make_config({
        "svc": service([("n1", ["alias1", "alias2"]), ("n2", ["alias3"])]),
    })
    model = parse_compose_config(config)
    facts = model.services["svc"]
    assert facts.hostnames["svc"] == frozenset({"n1", "n2"})
    assert facts.hostnames["alias1"] == frozenset({"n1"})
    assert facts.hostnames["alias3"] == frozenset({"n2"})


def test_non_bridge_and_external_networks_are_not_candidates():
    config = {
        "services": {
            "client": service(["default"]),
            "hostonly": service(["hostnet"], network_mode="host"),
        },
        "networks": {
            "default": {"driver": "bridge"},
            "hostnet": {"driver": "host"},
            "ext": {"external": True},
            "macvlan1": {"driver": "macvlan"},
        },
    }
    model = parse_compose_config(config)
    candidates = model.bridge_candidates(exclude=set())
    assert candidates == ["default"]


# ---------------------------------------------------------------------------
# Basic planning


def test_plan_with_zero_new_networks_when_client_already_connected(directory):
    config = make_config({
        "client": service(["appnet"], expose=[8080]),
        "orders": service(["appnet"], expose=[8080]),
    })
    plan = plan_onboarding(
        config, directory, directory_version=3,
        client="client", wanted_services=["orders-api"],
    )
    assert plan.added_networks == ()
    # The candidate universe includes the network the client already joins.
    assert tuple(plan.candidate_networks) == ("appnet", "default")
    assert set(plan.candidate_networks) & set(plan.added_networks) == set()
    addr = plan.addresses[0]
    assert (addr.hostname, addr.port, addr.matched_service) == ("orders", 8080, "orders")
    assert addr.via_networks == ("appnet",)


def test_plan_picks_minimum_new_networks(directory):
    # orders lives only on n1; billing only on n2. The client starts on
    # default and needs both, so two new networks are unavoidable.
    config = make_config({
        "client": service(["default"]),
        "orders": service(["n1"], expose=[8080]),
        "billing-svc": service([("n2", ["billing"])], expose=[9000]),
    })
    plan = plan_onboarding(
        config, directory, directory_version=3,
        client="client", wanted_services=["orders-api", "billing"],
    )
    assert set(plan.added_networks) == {"n1", "n2"}
    assert len(plan.added_networks) == 2
    matched = {a.hostname: a.matched_service for a in plan.addresses}
    assert matched == {"orders": "orders", "billing": "billing-svc"}


def test_plan_prefers_one_network_covering_multiple_hostnames(directory):
    # Both targets are on shared, but each also has a private network; the
    # planner must add just `shared`, not two private networks.
    config = make_config({
        "client": service(["default"]),
        "orders": service(["shared", "n1"], expose=[8080]),
        "billing-svc": service([("shared", ["billing"]), ("n2", ["billing"])], expose=[9000]),
    })
    plan = plan_onboarding(
        config, directory, directory_version=3,
        client="client", wanted_services=["orders-api", "billing"],
    )
    assert plan.added_networks == ("shared",)


def test_alias_match_counts_as_hostname(directory):
    config = make_config({
        "client": service(["default"]),
        "worker": service([("n1", ["orders"])], expose=[8080]),
    })
    plan = plan_onboarding(
        config, directory, directory_version=3,
        client="client", wanted_services=["orders-api"],
    )
    assert plan.added_networks == ("n1",)
    assert plan.addresses[0].matched_service == "worker"


def test_missing_port_declaration_is_no_solution_with_reason(directory):
    config = make_config({
        "client": service(["default"]),
        "orders": service(["n1"], expose=[9999]),  # declares a different TCP port
    })
    with pytest.raises(NoSolutionError) as exc:
        plan_onboarding(
            config, directory, directory_version=3,
            client="client", wanted_services=["orders-api"],
        )
    message = " ".join(exc.value.details)
    assert "8080" in message and "orders" in message


def test_udp_only_port_does_not_satisfy_tcp_requirement(directory):
    config = make_config({
        "client": service(["default"]),
        "orders": service(["n1"], ports=["8080:8080/udp"]),
    })
    with pytest.raises(NoSolutionError):
        plan_onboarding(
            config, directory, directory_version=3,
            client="client", wanted_services=["orders-api"],
        )


def test_unresolvable_hostname_is_no_solution(directory):
    config = make_config({
        "client": service(["default"]),
        "other": service(["n1"], expose=[8080]),
    })
    with pytest.raises(NoSolutionError) as exc:
        plan_onboarding(
            config, directory, directory_version=3,
            client="client", wanted_services=["orders-api"],
        )
    assert "无法解析" in " ".join(exc.value.details)


# ---------------------------------------------------------------------------
# Same-name conflicts


def test_same_hostname_pointing_to_two_services_conflicts_even_without_port(directory):
    config = make_config({
        "client": service(["default", "n1"]),
        "orders-a": service([("n1", ["orders"])], expose=[8080]),
        "orders-b": service([("n1", ["orders"])]),  # alias but no port declared
    })
    with pytest.raises(NoSolutionError) as exc:
        plan_onboarding(
            config, directory, directory_version=3,
            client="client", wanted_services=["orders-api"],
        )
    assert "同名冲突" in " ".join(exc.value.details)


def test_conflict_can_be_avoided_by_network_choice(directory):
    # On n1 the name `orders` is duplicated; n2 has a single unambiguous
    # provider. The planner must choose n2.
    config = make_config({
        "client": service(["default"]),
        "orders-a": service([("n1", ["orders"])], expose=[8080]),
        "orders-b": service([("n1", ["orders"])], expose=[8080]),
        "orders-clean": service([("n2", ["orders"])], expose=[8080]),
    })
    plan = plan_onboarding(
        config, directory, directory_version=3,
        client="client", wanted_services=["orders-api"],
    )
    assert plan.added_networks == ("n2",)
    assert plan.addresses[0].matched_service == "orders-clean"


# ---------------------------------------------------------------------------
# Isolation


def test_client_already_sharing_network_with_forbidden_service_is_no_solution(directory):
    config = make_config({
        "client": service(["appnet"]),
        "orders": service(["appnet"], expose=[8080]),
        "secret": service(["appnet"]),
    })
    with pytest.raises(NoSolutionError) as exc:
        plan_onboarding(
            config, directory, directory_version=3,
            client="client", wanted_services=["orders-api"],
            forbidden_services=["secret"],
        )
    assert "不得与所选隔离服务共网" in " ".join(exc.value.details)


def test_forbidden_networks_are_never_added(directory):
    # n1 holds both the target and the secret; n2 holds the target alone.
    # Only n2 may be selected.
    config = make_config({
        "client": service(["default"]),
        "orders": service(["n1", "n2"], expose=[8080]),
        "secret": service(["n1"]),
    })
    plan = plan_onboarding(
        config, directory, directory_version=3,
        client="client", wanted_services=["orders-api"],
        forbidden_services=["secret"],
    )
    assert plan.added_networks == ("n2",)
    assert "n1" in plan.isolated_networks


def test_candidate_networks_capped_at_twelve(directory):
    nets = {f"n{i}": {"driver": "bridge"} for i in range(MAX_CANDIDATE_NETWORKS + 1)}
    nets["default"] = {"driver": "bridge"}
    services = {"client": service(["default"])}
    for i in range(MAX_CANDIDATE_NETWORKS + 1):
        services[f"s{i}"] = service([f"n{i}"], expose=[8080])
    config = {"services": services, "networks": nets}
    with pytest.raises(InputError, match="12"):
        plan_onboarding(
            config, directory, directory_version=1,
            client="client", wanted_services=["orders-api"],
        )


# ---------------------------------------------------------------------------
# Address validation


def test_bad_directory_addresses_are_rejected():
    config = make_config({"client": service(["default"]), "orders": service(["n1"])})
    for bad in ["no-port", "orders:", ":80", "orders:notaport", "orders:0", "orders:70000"]:
        with pytest.raises(InputError):
            plan_onboarding(
                config, {"x": bad}, directory_version=1,
                client="client", wanted_services=["x"],
            )


def test_ip_literal_host_is_rejected(directory):
    config = make_config({"client": service(["default"])})
    with pytest.raises(InputError, match="IP 字面量"):
        plan_onboarding(
            config, {"ip": "10.0.0.5:80"}, directory_version=1,
            client="client", wanted_services=["ip"],
        )


def test_wanted_service_missing_from_directory_is_rejected(directory):
    config = make_config({"client": service(["default"])})
    with pytest.raises(InputError, match="不存在"):
        plan_onboarding(
            config, directory, directory_version=3,
            client="client", wanted_services=["ghost"],
        )


def test_list_style_service_networks_are_supported(directory):
    config = {
        "services": {
            "client": {"networks": ["default", "n1"], "expose": [80]},
            "orders": {"networks": {"n1": {"aliases": ["orders"]}}, "expose": ["8080"]},
        },
        "networks": {"default": {"driver": "bridge"}, "n1": {"driver": "bridge"}},
    }
    model = parse_compose_config(config)
    assert model.services["client"].networks == frozenset({"default", "n1"})
    plan = plan_onboarding(
        config, directory, directory_version=3,
        client="client", wanted_services=["orders-api"],
    )
    # The client already joins n1, so no new network is needed.
    assert plan.added_networks == ()


def test_two_directory_entries_sharing_one_hostname_are_rejected():
    config = make_config({"client": service(["default"])})
    with pytest.raises(InputError, match="同一主机名"):
        plan_onboarding(
            config, {"a": "h:1", "b": "h:2"}, directory_version=1,
            client="client", wanted_services=["a", "b"],
        )


# ---------------------------------------------------------------------------
# Overlay semantics


def test_overlay_only_adds_client_networks_and_keeps_default(directory):
    config = make_config({
        "client": service(["default", "oldnet"]),
        "orders": service(["n1"], expose=[8080]),
        "billing-svc": service([("n2", ["billing"])], expose=[9000]),
    })
    plan = plan_onboarding(
        config, directory, directory_version=3,
        client="client", wanted_services=["orders-api", "billing"],
    )
    overlay = json.loads(json.dumps(_yaml_to_jsonable(plan.overlay)))
    assert set(overlay) == {"services"}
    assert set(overlay["services"]) == {"client"}
    networks = overlay["services"]["client"]["networks"]
    # Only the newly added networks appear; existing attachments (default,
    # oldnet) are absent so the merge cannot alter them.
    assert networks == {"n1": None, "n2": None}
    assert "default" not in networks and "oldnet" not in networks
    # The header records what is preserved.
    assert "default" in plan.overlay and "oldnet" in plan.overlay


def test_overlay_is_identical_when_no_new_network_is_needed(directory):
    config = make_config({
        "client": service(["default", "appnet"]),
        "orders": service(["appnet"], expose=[8080]),
    })
    plan = plan_onboarding(
        config, directory, directory_version=3,
        client="client", wanted_services=["orders-api"],
    )
    overlay = _yaml_to_jsonable(plan.overlay)
    # No new networks: an empty mapping that cannot change any attachment.
    assert overlay["services"]["client"]["networks"] == {}


def test_build_overlay_sorts_and_dedupes_networks():
    text = build_overlay("c", ["zeta", "default"], ["alpha", "zeta"], directory_version=7)
    overlay = _yaml_to_jsonable(text)
    # Only added networks (zeta was already existing, so it drops out).
    assert list(overlay["services"]["c"]["networks"]) == ["alpha"]


def _yaml_to_jsonable(text):
    """Minimal parser for the emitter's fixed-shape output (quoted scalars)."""
    decoder = json.JSONDecoder()
    result: dict = {}
    stack = [(-1, result)]
    for raw_line in text.splitlines():
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        line = raw_line.strip()
        key, end = decoder.raw_decode(line)
        value = line[end:].lstrip()
        if value.startswith(":"):
            value = value[1:].strip()
        while stack and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]
        if value == "":
            child: dict = {}
            parent[key] = child
            stack.append((indent, child))
        elif value == "null":
            parent[key] = None
        elif value == "{}":
            parent[key] = {}
        else:
            parent[key] = json.loads(value)
    return result


def test_yaml_lite_quotes_scalars_safely():
    text = yaml_dumps({"services": {"a b": {"networks": {"n:1": None}}}})
    assert '"a b"' in text and '"n:1"' in text and "null" in text
    # Round-trips through a real YAML parser if one is ever added.
    assert _yaml_to_jsonable(text) == {"services": {"a b": {"networks": {"n:1": None}}}}


# ---------------------------------------------------------------------------
# Download-time re-verification


class _StoredPlan:
    def __init__(self, version, snapshot):
        self.directory_version = version
        self.directory_snapshot = snapshot


def test_verify_passes_when_entries_unchanged_even_at_newer_version():
    plan = _StoredPlan(3, {"orders-api": "orders:8080"})
    result = verify_plan_entries(plan, current_version=9,
                                 current_directory={"orders-api": "orders:8080"})
    assert result["current_version"] == 9


def test_verify_rejects_changed_address():
    plan = _StoredPlan(3, {"orders-api": "orders:8080"})
    with pytest.raises(PlanStaleError, match="重新计算"):
        verify_plan_entries(plan, 4, {"orders-api": "orders:9999"})


def test_verify_rejects_deleted_service():
    plan = _StoredPlan(3, {"orders-api": "orders:8080"})
    with pytest.raises(PlanStaleError) as exc:
        verify_plan_entries(plan, 4, {})
    assert "已被删除" in " ".join(exc.value.details)


# ---------------------------------------------------------------------------
# HTTP workflow


@pytest.fixture()
def client(tmp_path):
    app = create_app(DirectoryStore(tmp_path / "web.sqlite3"))
    app.config.update(TESTING=True)
    return app.test_client()


def seed_directory(client):
    client.post("/api/services", json={"service": "orders-api", "address": "orders:8080"})
    client.post("/api/services", json={"service": "billing", "address": "billing:9000"})


def sample_config():
    return make_config({
        "client": service(["default"]),
        "orders": service(["n1", "n2"], expose=[8080]),
        "billing-svc": service([("n2", ["billing"])], expose=[9000]),
        "secret": service(["n1"]),
    })


def test_parse_endpoint_returns_selectors(client):
    resp = client.post("/api/compose/parse", json={"config": sample_config()})
    assert resp.status_code == 200
    body = resp.get_json()
    assert {s["name"] for s in body["services"]} == {"client", "orders", "billing-svc", "secret"}
    assert any(n["name"] == "n1" and n["bridge"] for n in body["networks"])


def test_full_plan_and_download_flow_with_recheck(client):
    seed_directory(client)
    resp = client.post("/api/compose/plans", json={
        "config": sample_config(),
        "client": "client",
        "wanted_services": ["orders-api", "billing"],
        "forbidden_services": ["secret"],
    })
    assert resp.status_code == 201
    plan = resp.get_json()
    # n1 is forbidden (secret lives there); n2 alone covers both targets.
    assert plan["added_networks"] == ["n2"]
    assert plan["directory_version"] >= 2
    assert {a["matched_service"] for a in plan["addresses"]} == {"orders", "billing-svc"}

    download = client.get(plan["download_url"])
    assert download.status_code == 200
    assert download.mimetype == "application/yaml"
    assert "attachment" in download.headers["Content-Disposition"]
    overlay = _yaml_to_jsonable(download.get_data(as_text=True))
    assert set(overlay["services"]) == {"client"}
    # Only the newly added network appears; default is preserved by omission.
    assert overlay["services"]["client"]["networks"] == {"n2": None}

    # Detail endpoint exists and does not leak the overlay body.
    detail = client.get(f"/api/compose/plans/{plan['plan_id']}")
    assert detail.status_code == 200
    assert "overlay" not in detail.get_json()


def test_download_refused_after_directory_address_changes(client):
    seed_directory(client)
    created = client.post("/api/compose/plans", json={
        "config": sample_config(),
        "client": "client",
        "wanted_services": ["orders-api"],
        "forbidden_services": ["secret"],
    }).get_json()
    client.post("/api/services", json={"service": "orders-api", "address": "orders:9999"})
    resp = client.get(created["download_url"])
    assert resp.status_code == 409
    assert resp.get_json()["error"]["code"] == "plan_stale"
    assert "orders:8080" in " ".join(resp.get_json()["error"]["details"])


def test_download_refused_after_service_deleted(client):
    seed_directory(client)
    created = client.post("/api/compose/plans", json={
        "config": sample_config(),
        "client": "client",
        "wanted_services": ["billing"],
    }).get_json()
    client.delete("/api/services/billing")
    resp = client.get(created["download_url"])
    assert resp.status_code == 409
    assert resp.get_json()["error"]["code"] == "plan_stale"


def test_plan_endpoint_returns_no_solution_with_only_reasons(client):
    seed_directory(client)
    config = make_config({
        "client": service(["default"]),
        "orders": service(["n1"], expose=[7000]),  # wrong port
    })
    resp = client.post("/api/compose/plans", json={
        "config": config, "client": "client", "wanted_services": ["orders-api"],
    })
    assert resp.status_code == 422
    body = resp.get_json()
    assert body["error"]["code"] == "no_solution"
    assert body["error"]["details"]


def test_plan_endpoint_validates_input(client):
    seed_directory(client)
    resp = client.post("/api/compose/plans", json={
        "config": sample_config(), "client": "client", "wanted_services": [],
    })
    assert resp.status_code == 400
    resp = client.post("/api/compose/plans", json={"config": {"services": {}}})
    assert resp.status_code == 400
    resp = client.post("/api/compose/parse", json={"config": ["not", "an", "object"]})
    assert resp.status_code == 400


def test_multipart_upload_workflow(client):
    import io

    seed_directory(client)
    resp = client.post(
        "/api/compose/plans",
        data={
            "config": (io.BytesIO(json.dumps(sample_config()).encode()), "compose.json"),
            "client": "client",
            "wanted_services": ["orders-api"],
            "forbidden_services": ["secret"],
        },
        content_type="multipart/form-data",
    )
    assert resp.status_code == 201
    assert resp.get_json()["added_networks"] == ["n2"]


def test_oversized_upload_is_rejected(client, monkeypatch):
    import io

    from svcdir import web as web_module

    monkeypatch.setattr(web_module, "MAX_UPLOAD_BYTES", 64)
    big = {"services": {"client": service(["default" * 20])}}
    resp = client.post(
        "/api/compose/parse",
        data={"config": (io.BytesIO(json.dumps(big).encode()), "big.json")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 413
    assert resp.get_json()["error"]["code"] == "payload_too_large"


def test_compose_html_page_renders(client):
    page = client.get("/compose")
    assert page.status_code == 200
    text = page.get_data(as_text=True)
    assert "Compose 客户端入网规划" in text
    assert "compose.js" in text
    # No inline scripts beyond the JSON data island.
    assert "<script>" not in text


def test_plans_survive_store_reopen(tmp_path, directory):
    db = tmp_path / "persist.sqlite3"
    store = DirectoryStore(db)
    for name, addr in directory.items():
        store.upsert(name, addr)
    config = make_config({
        "client": service(["default"]),
        "orders": service(["n1"], expose=[8080]),
    })
    with store.read_view() as view:
        plan = plan_onboarding(
            config, view.resolve()["services"], directory_version=view.version,
            client="client", wanted_services=["orders-api"],
        )
    saved = store.save_compose_plan({
        "directory_version": plan.directory_version,
        "client": plan.client,
        "wanted_services": list(plan.wanted_services),
        "forbidden_services": list(plan.forbidden_services),
        "existing_networks": list(plan.existing_client_networks),
        "candidate_networks": list(plan.candidate_networks),
        "added_networks": list(plan.added_networks),
        "isolated_networks": list(plan.isolated_networks),
        "addresses": [vars(a) for a in plan.addresses],
        "directory_snapshot": dict(plan.directory_snapshot),
        "overlay": plan.overlay,
        "source_sha256": "0" * 64,
    })
    reopened = DirectoryStore(db)  # exercises the additive table migration
    record = reopened.get_compose_plan(saved["plan_id"])
    assert record["client"] == "client"
    assert record["added_networks"] == ["n1"]
    assert record["overlay"] == plan.overlay


def test_unknown_plan_id_is_404(client):
    assert client.get("/api/compose/plans/nope/download").status_code == 404
    assert client.get("/api/compose/plans/nope").status_code == 404
