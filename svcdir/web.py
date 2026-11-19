"""Flask application: HTML directory editor plus the ``/resolve`` API."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from flask import (
    Flask,
    Response,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

from .errors import (
    DirectoryError,
    InputError,
    PayloadTooLarge,
)
from .planner import (
    MAX_UPLOAD_BYTES,
    OVERLAY_FORMAT,
    Plan,
    plan_onboarding,
    summarize_config,
    verify_plan_entries,
)
from .store import DirectoryStore


def _store_from_env() -> DirectoryStore:
    db_path = os.environ.get("SVCDIR_DB", str(Path("data") / "directory.sqlite3"))
    lease = float(os.environ.get("SVCDIR_RESTORE_LEASE_SECONDS", "30"))
    return DirectoryStore(db_path, restore_lease_seconds=lease)


def create_app(store: DirectoryStore | None = None, *, config: dict | None = None) -> Flask:
    app = Flask(__name__)
    app.config.update(
        SVCDIR_TESTING=False,
        JSON_AS_ASCII=False,
    )
    if config:
        app.config.update(config)
    app.json.ensure_ascii = False
    app.json.sort_keys = False
    store = store or _store_from_env()
    app.extensions["svcdir"] = store
    store.initialize()

    @app.after_request
    def security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data:; form-action 'self'; frame-ancestors 'none'; "
            "base-uri 'none'",
        )
        return response

    # -- error handling ---------------------------------------------------

    @app.errorhandler(DirectoryError)
    def handle_directory_error(exc: DirectoryError):
        if _wants_json():
            return jsonify({"ok": False, "error": exc.to_dict()}), exc.status_code
        return (
            render_template(
                "error.html",
                title="操作未完成",
                status=exc.status_code,
                error=exc.to_dict(),
            ),
            exc.status_code,
        )

    @app.errorhandler(404)
    def handle_404(exc):
        if _wants_json():
            return (
                jsonify({"ok": False, "error": {"code": "not_found", "message": "接口不存在"}}),
                404,
            )
        return render_template("error.html", title="未找到", status=404,
                               error={"code": "not_found", "message": "页面或接口不存在"}), 404

    @app.errorhandler(405)
    def handle_405(exc):
        if _wants_json():
            return (
                jsonify({"ok": False, "error": {"code": "method_not_allowed", "message": "方法不允许"}}),
                405,
            )
        return render_template("error.html", title="方法不允许", status=405,
                               error={"code": "method_not_allowed", "message": "请求方法不被允许"}), 405

    @app.errorhandler(500)
    def handle_500(exc):
        original = getattr(exc, "original_exception", None) or exc
        app.logger.error("unhandled error: %s", original, exc_info=original)
        if _wants_json():
            return (
                jsonify({"ok": False, "error": {"code": "internal_error", "message": "服务器内部错误"}}),
                500,
            )
        return render_template("error.html", title="服务器错误", status=500,
                               error={"code": "internal_error", "message": "服务器内部错误"}), 500

    def _wants_json() -> bool:
        if request.path.startswith("/api/") or request.path == "/resolve":
            return True
        return request.accept_mimetypes["application/json"] > request.accept_mimetypes["text/html"]

    # -- API --------------------------------------------------------------

    @app.get("/healthz")
    def healthz():
        store.ping()
        return jsonify({"ok": True})

    @app.get("/resolve")
    def resolve():
        name = request.args.get("name")
        with store.read_view() as view:
            result = view.resolve(name)
        body = {
            "ok": True,
            "version": result["version"],
            "restore_in_progress": result["restore_in_progress"],
        }
        if "address" in result:
            body["name"] = result["name"]
            body["address"] = result["address"]
        else:
            body["count"] = result["count"]
            body["services"] = result["services"]
        return jsonify(body)

    @app.get("/api/state")
    def api_state():
        return jsonify({"ok": True, **store.snapshot()})

    @app.get("/api/backups")
    def api_backups():
        return jsonify({"ok": True, "backups": store.list_backups()})

    @app.post("/api/services")
    def api_upsert():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            raise InputError("请求体必须是 JSON 对象")
        result = store.upsert(
            payload.get("service"), payload.get("address"), payload.get("note", "")
        )
        return jsonify({"ok": True, **result}), 200

    @app.delete("/api/services/<path:service>")
    def api_delete(service: str):
        return jsonify({"ok": True, **store.delete(service)})

    @app.post("/api/backups")
    def api_create_backup():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            raise InputError("请求体必须是 JSON 对象")
        result = store.create_backup(payload.get("name"))
        return jsonify({"ok": True, **result}), 201

    @app.get("/api/backups/<path:name>/validate")
    def api_validate_backup(name: str):
        return jsonify({"ok": True, **store.validate_backup(name)})

    @app.post("/api/backups/<path:name>/restore")
    def api_restore_backup(name: str):
        result = store.restore_backup(name)
        return jsonify({"ok": True, **result})

    # -- Compose onboarding planner --------------------------------------

    def _read_compose_payload() -> dict:
        """Extract the uploaded ``docker compose config --format json`` document.

        Accepts either a multipart/form-data file upload (the web form) or a
        raw JSON body with an explicit ``config`` field (API clients/tests).
        """
        if request.content_type and request.content_type.startswith("multipart/form-data"):
            upload = request.files.get("config")
            if upload is None:
                raise InputError("请上传 docker compose config --format json 的输出文件")
            raw = upload.read(MAX_UPLOAD_BYTES + 1)
            if len(raw) > MAX_UPLOAD_BYTES:
                raise PayloadTooLarge(f"上传文件超过 {MAX_UPLOAD_BYTES // (1024 * 1024)} MiB 上限")
        else:
            payload = request.get_json(silent=True)
            if not isinstance(payload, dict) or "config" not in payload:
                raise InputError(
                    "请求体必须是 JSON 对象，且包含 docker compose config --format json "
                    "输出的 config 字段"
                )
            config = payload["config"]
            if not isinstance(config, dict):
                raise InputError("config 字段必须是 JSON 对象")
            raw = json.dumps(config, ensure_ascii=False).encode("utf-8")
            if len(raw) > MAX_UPLOAD_BYTES:
                raise PayloadTooLarge(f"配置超过 {MAX_UPLOAD_BYTES // (1024 * 1024)} MiB 上限")
            return config
        if not raw.strip():
            raise InputError("上传的文件为空")
        try:
            config = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise InputError(f"上传内容不是合法 JSON: {exc}") from None
        if not isinstance(config, dict):
            raise InputError("上传的 JSON 顶层必须是对象")
        return config

    def _str_list(payload: dict, field: str) -> list[str]:
        value = payload.get(field, [])
        if value is None:
            return []
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise InputError(f"{field} 必须是字符串列表")
        return value

    @app.post("/api/compose/parse")
    def api_compose_parse():
        config = _read_compose_payload()
        return jsonify({"ok": True, **summarize_config(config)})

    @app.post("/api/compose/plans")
    def api_compose_plan():
        config = _read_compose_payload()
        if request.content_type and request.content_type.startswith("multipart/form-data"):
            client = request.form.get("client", "")
            wanted = request.form.getlist("wanted_services")
            forbidden = request.form.getlist("forbidden_services")
        else:
            payload = request.get_json(silent=True)
            client = payload.get("client") if isinstance(payload, dict) else None
            wanted = _str_list(payload, "wanted_services")
            forbidden = _str_list(payload, "forbidden_services")
        if not isinstance(client, str) or not client.strip():
            raise InputError("请选择一个客户端 Compose 服务")
        client = client.strip()

        with store.read_view() as view:
            version = view.version
            directory = view.resolve()["services"]
        plan = plan_onboarding(
            config,
            directory,
            directory_version=version,
            client=client,
            wanted_services=wanted,
            forbidden_services=forbidden,
        )
        source_sha = hashlib.sha256(
            json.dumps(config, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        record = {
            "directory_version": plan.directory_version,
            "client": plan.client,
            "wanted_services": list(plan.wanted_services),
            "forbidden_services": list(plan.forbidden_services),
            "existing_networks": list(plan.existing_client_networks),
            "candidate_networks": list(plan.candidate_networks),
            "added_networks": list(plan.added_networks),
            "isolated_networks": list(plan.isolated_networks),
            "addresses": [vars(item) for item in plan.addresses],
            "directory_snapshot": dict(plan.directory_snapshot),
            "overlay": plan.overlay,
            "source_sha256": source_sha,
        }
        saved = store.save_compose_plan(record)
        return jsonify(
            {
                "ok": True,
                "plan_id": saved["plan_id"],
                "created_at": saved["created_at"],
                "directory_version": plan.directory_version,
                "client": plan.client,
                "wanted_services": list(plan.wanted_services),
                "forbidden_services": list(plan.forbidden_services),
                "existing_networks": list(plan.existing_client_networks),
                "candidate_networks": list(plan.candidate_networks),
                "added_networks": list(plan.added_networks),
                "isolated_networks": list(plan.isolated_networks),
                "addresses": [vars(item) for item in plan.addresses],
                "download_url": url_for(
                    "api_compose_download", plan_id=saved["plan_id"]
                ),
            }
        ), 201

    @app.get("/api/compose/plans/<plan_id>")
    def api_compose_plan_detail(plan_id: str):
        record = store.get_compose_plan(plan_id)
        record.pop("overlay", None)
        record.pop("current_directory", None)
        return jsonify({"ok": True, **record})

    @app.get("/api/compose/plans/<plan_id>/download")
    def api_compose_download(plan_id: str):
        record = store.get_compose_plan(plan_id)
        # Re-verify against the live directory before handing out the overlay.
        stored_plan = Plan(
            client=record["client"],
            directory_version=record["directory_version"],
            wanted_services=tuple(record["wanted_services"]),
            forbidden_services=tuple(record["forbidden_services"]),
            existing_client_networks=tuple(record["existing_networks"]),
            candidate_networks=tuple(record["candidate_networks"]),
            added_networks=tuple(record["added_networks"]),
            addresses=(),
            isolated_networks=tuple(record["isolated_networks"]),
            directory_snapshot=record["directory_snapshot"],
        )
        verify_plan_entries(
            stored_plan,
            record["current_version"],
            record["current_directory"],
        )
        filename = f"svcdir-overlay-{record['client']}-{plan_id[:8]}.yml"
        response = Response(record["overlay"], mimetype="application/yaml; charset=utf-8")
        response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        response.headers["X-Svcdir-Directory-Version"] = str(record["directory_version"])
        response.headers["X-Svcdir-Overlay-Format"] = OVERLAY_FORMAT
        return response

    # -- HTML -------------------------------------------------------------

    def _redirect_back(**kwargs):
        return redirect(url_for("index", **kwargs), code=303)

    @app.get("/")
    def index():
        snapshot = store.snapshot()
        return render_template("index.html", state=snapshot, message=request.args.get("message"),
                               error=request.args.get("error"))

    @app.get("/compose")
    def compose_page():
        snapshot = store.snapshot()
        return render_template("compose.html", state=snapshot)

    @app.post("/services")
    def form_upsert():
        try:
            result = store.upsert(
                request.form.get("service"), request.form.get("address"), request.form.get("note", "")
            )
        except DirectoryError as exc:
            return _redirect_back(error=exc.message)
        return _redirect_back(
            message=f"已保存 {result['service']} -> {result['address']}（目录版本 {result['version']}）"
        )

    @app.post("/services/<path:service>/delete")
    def form_delete(service: str):
        try:
            result = store.delete(service)
        except DirectoryError as exc:
            return _redirect_back(error=exc.message)
        return _redirect_back(message=f"已删除 {result['service']}（目录版本 {result['version']}）")

    @app.post("/backups")
    def form_create_backup():
        try:
            result = store.create_backup(request.form.get("name"))
        except DirectoryError as exc:
            return _redirect_back(error=exc.message)
        return _redirect_back(
            message=f"已创建备份 {result['name']}（{result['entry_count']} 条，版本 {result['version']}）"
        )

    @app.post("/backups/<path:name>/restore")
    def form_restore_backup(name: str):
        try:
            result = store.restore_backup(name)
        except DirectoryError as exc:
            return _redirect_back(error=exc.message)
        return _redirect_back(
            message=f"已从备份 {result['backup']} 恢复：{result['entry_count']} 条，"
                    f"新目录版本 {result['new_version']}"
        )

    return app
