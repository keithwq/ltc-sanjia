"""Standalone aiohttp server for Anqiao's multi-organization RBAC LTC Anti-Fake-Assessment platform."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from aiohttp import web

from .auth import SESSION_COOKIE_NAME, get_enabled_modules, list_demo_accounts_public
from .core import list_profiles_public
from .demo_service import DemoPlatformService, normalize_role, normalize_sku
from .device_runtime import RealDeviceRuntime

WEB_DIR = Path(__file__).resolve().parent / "web"
SERVICE_KEY = web.AppKey("service", DemoPlatformService)
LIVE_KEY = web.AppKey("live", RealDeviceRuntime)


def _json_error(status: int, message: str, *, code: str = "ERROR") -> web.Response:
    return web.json_response({"ok": False, "code": code, "error": message}, status=status)


def create_app(
    data_root: Path,
    *,
    default_device: str = "ASH01202",
    enable_live: bool = True,
) -> web.Application:
    service = DemoPlatformService(Path(data_root))
    service.ensure_seeded(force_recompute=False)
    live = RealDeviceRuntime(service, default_device=default_device, enable_live=enable_live)

    app = web.Application()
    app[SERVICE_KEY] = service
    app[LIVE_KEY] = live

    async def _on_startup(_app: web.Application) -> None:
        await live.start()

    async def _on_cleanup(_app: web.Application) -> None:
        await live.stop()
        service.db.close()

    app.on_startup.append(_on_startup)
    app.on_cleanup.append(_on_cleanup)

    def _extract_token(request: web.Request) -> str:
        cookie_tok = request.cookies.get(SESSION_COOKIE_NAME, "").strip()
        if cookie_tok:
            return cookie_tok
        auth_hdr = request.headers.get("Authorization", "").strip()
        if auth_hdr.lower().startswith("bearer "):
            return auth_hdr[7:].strip()
        return ""

    def _current_user(request: web.Request) -> dict[str, Any] | None:
        tok = _extract_token(request)
        if not tok:
            return None
        return service.db.get_session_user(tok)

    def _require_user(request: web.Request) -> dict[str, Any] | web.Response:
        user = _current_user(request)
        if user is None:
            return _json_error(401, "未登录或会话已过期，请先使用对应机构账号登录", code="UNAUTHORIZED")
        return user

    def _require_any_perm(user: dict[str, Any], *perm_keys: str, reason: str = "") -> web.Response | None:
        perms = user.get("permissions") or {}
        if any(bool(perms.get(k)) for k in perm_keys):
            return None
        msg = reason or f"越权拦截：当前岗位（{user.get('role_label', user.get('role', ''))}）无权执行该操作"
        return _json_error(403, msg, code="FORBIDDEN")

    # ---- Static & Health (Public) ----
    async def handle_index(_request: web.Request) -> web.Response:
        html_path = WEB_DIR / "index.html"
        return web.Response(
            text=html_path.read_text(encoding="utf-8"),
            content_type="text/html",
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
        )

    async def handle_static(request: web.Request) -> web.StreamResponse:
        name = request.match_info.get("name", "")
        if not name or "/" in name or "\\" in name or ".." in name:
            raise web.HTTPNotFound()
        target = WEB_DIR / name
        if not target.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(target)

    async def handle_health(_request: web.Request) -> web.Response:
        cases = service.db.list_cases()
        real_n = sum(1 for c in cases if c.get("source_type") == "real_device")
        return web.json_response(
            {
                "ok": True,
                "service": "sanjia-platform",
                "auth_enabled": True,
                "enabled_modules": get_enabled_modules(),
                "cases_count": len(cases),
                "real_device_cases": real_n,
                "live_device": live.device_id,
                "device_sku": live.device_sku,
                "engine_backend": getattr(live.pipe, "active_backend", "heuristic"),
            }
        )

    # ---- Multi-Organization Authentication ----
    async def handle_auth_me(request: web.Request) -> web.Response:
        user = _current_user(request)
        return web.json_response(
            {
                "ok": True,
                "authenticated": user is not None,
                "user": user,
                "enabled_modules": get_enabled_modules(),
                "demo_accounts": list_demo_accounts_public(),
            }
        )

    async def handle_auth_login(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return _json_error(400, "请求格式错误，需要 JSON 账号密码")
        if not isinstance(body, dict):
            return _json_error(400, "请求体必须是 JSON 对象")
        username = str(body.get("username") or "").strip()
        password = str(body.get("password") or "")
        user = service.db.authenticate_user(username, password)
        if user is None:
            return _json_error(401, "账号或密码错误，请核对后重试", code="INVALID_CREDENTIALS")
        token = service.db.create_session(user["username"])
        resp = web.json_response({"ok": True, "user": user})
        resp.set_cookie(
            SESSION_COOKIE_NAME,
            token,
            httponly=True,
            samesite="Lax",
            max_age=24 * 3600,
        )
        return resp

    async def handle_auth_logout(request: web.Request) -> web.Response:
        tok = _extract_token(request)
        if tok:
            service.db.delete_session(tok)
        resp = web.json_response({"ok": True})
        resp.del_cookie(SESSION_COOKIE_NAME)
        return resp

    # ---- Authenticated Metadata ----
    async def handle_profiles(request: web.Request) -> web.Response:
        user = _require_user(request)
        if isinstance(user, web.Response):
            return user
        return web.json_response({"profiles": list_profiles_public()})

    async def handle_capabilities(request: web.Request) -> web.Response:
        user = _require_user(request)
        if isinstance(user, web.Response):
            return user
        return web.json_response(service.get_capabilities())

    async def handle_assessors_list(request: web.Request) -> web.Response:
        user = _require_user(request)
        if isinstance(user, web.Response):
            return user
        deny = _require_any_perm(user, "can_dispatch", reason="仅派单调度员或医保终审员可查询现场评估员列表")
        if deny:
            return deny
        return web.json_response({"assessors": service.db.list_assessors()})

    # ---- Role-Isolated Overview, Cases & Cross-Org Workflow ----
    async def handle_overview(request: web.Request) -> web.Response:
        user = _require_user(request)
        if isinstance(user, web.Response):
            return user
        sku = normalize_sku(request.query.get("device_sku") or live.device_sku)
        return web.json_response(service.get_overview_for_user(user, device_sku=sku))

    async def handle_cases(request: web.Request) -> web.Response:
        user = _require_user(request)
        if isinstance(user, web.Response):
            return user
        items = service.list_cases_for_user(
            user,
            verdict=request.query.get("verdict"),
            pillar=request.query.get("pillar"),
            order_type=request.query.get("order_type"),
            source_type=request.query.get("source_type"),
            device_sku=request.query.get("device_sku"),
            workflow_state=request.query.get("workflow_state"),
        )
        return web.json_response({"role": user["role"], "org_code": user["org_code"], "cases": items})

    async def handle_case_detail(request: web.Request) -> web.Response:
        user = _require_user(request)
        if isinstance(user, web.Response):
            return user
        order_code = request.match_info["order_code"]
        try:
            detail = service.get_case_detail_for_user(order_code, user)
        except PermissionError as exc:
            return _json_error(403, str(exc), code="FORBIDDEN")
        if detail is None:
            return _json_error(404, f"未找到评估工单：{order_code}", code="NOT_FOUND")
        return web.json_response(detail)

    async def handle_task_dispatch(request: web.Request) -> web.Response:
        user = _require_user(request)
        if isinstance(user, web.Response):
            return user
        deny = _require_any_perm(user, "can_dispatch", reason="当前岗位无权新建或派发失能评估任务")
        if deny:
            return deny
        try:
            body = await request.json()
        except Exception:
            return _json_error(400, "Invalid JSON payload")
        payload = body if isinstance(body, dict) else {}
        try:
            detail = service.dispatch_assessment_task(user, payload)
        except PermissionError as exc:
            return _json_error(403, str(exc), code="FORBIDDEN")
        except ValueError as exc:
            return _json_error(400, str(exc), code="BAD_REQUEST")
        return web.json_response({"ok": True, "case": detail})

    async def handle_case_checkin(request: web.Request) -> web.Response:
        user = _require_user(request)
        if isinstance(user, web.Response):
            return user
        deny = _require_any_perm(user, "can_checkin_submit", reason="仅现场评估员岗位可执行实名定位签到")
        if deny:
            return deny
        order_code = request.match_info["order_code"]
        try:
            body = await request.json()
        except Exception:
            body = {}
        payload = body if isinstance(body, dict) else {}
        try:
            detail = service.assessor_checkin(
                order_code,
                user,
                location=str(payload.get("location") or "").strip(),
                method=str(payload.get("method") or "实名定位 + NFC 打卡").strip(),
            )
        except PermissionError as exc:
            return _json_error(403, str(exc), code="FORBIDDEN")
        except KeyError as exc:
            return _json_error(404, str(exc), code="NOT_FOUND")
        except ValueError as exc:
            return _json_error(400, str(exc), code="BAD_REQUEST")
        return web.json_response({"ok": True, "case": detail})

    async def handle_case_submit(request: web.Request) -> web.Response:
        user = _require_user(request)
        if isinstance(user, web.Response):
            return user
        deny = _require_any_perm(user, "can_checkin_submit", reason="仅现场评估员岗位可提交采集结果")
        if deny:
            return deny
        order_code = request.match_info["order_code"]
        try:
            body = await request.json()
        except Exception:
            body = {}
        payload = body if isinstance(body, dict) else {}
        note = str(payload.get("note") or "").strip()
        try:
            loop = asyncio.get_running_loop()
            detail = await loop.run_in_executor(
                None,
                lambda: service.assessor_submit(order_code, user, note=note),
            )
        except PermissionError as exc:
            return _json_error(403, str(exc), code="FORBIDDEN")
        except KeyError as exc:
            return _json_error(404, str(exc), code="NOT_FOUND")
        except ValueError as exc:
            return _json_error(400, str(exc), code="BAD_REQUEST")
        return web.json_response({"ok": True, "case": detail})

    async def handle_case_reevaluate(request: web.Request) -> web.Response:
        user = _require_user(request)
        if isinstance(user, web.Response):
            return user
        deny = _require_any_perm(user, "can_med_audit", reason="仅医保基金稽核终审员可重算核验门槛")
        if deny:
            return deny
        order_code = request.match_info["order_code"]
        try:
            body = await request.json()
        except Exception:
            body = {}
        payload = body if isinstance(body, dict) else {}
        profile_id = payload.get("profile_id")
        audit_mode = payload.get("audit_mode")
        cog_raw = payload.get("cognitive_exempt")
        cognitive_exempt = bool(cog_raw) if cog_raw is not None else None
        try:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(
                None,
                lambda: service.reevaluate_case(
                    order_code,
                    role=user["stakeholder_view"],
                    profile_id=profile_id,
                    audit_mode=audit_mode,
                    cognitive_exempt=cognitive_exempt,
                ),
            )
            detail = service.get_case_detail_for_user(order_code, user)
        except KeyError as exc:
            return _json_error(404, str(exc), code="NOT_FOUND")
        except PermissionError as exc:
            return _json_error(403, str(exc), code="FORBIDDEN")
        return web.json_response(detail)

    async def handle_case_review(request: web.Request) -> web.Response:
        user = _require_user(request)
        if isinstance(user, web.Response):
            return user
        deny = _require_any_perm(
            user,
            "can_qc_review",
            "can_med_audit",
            reason="当前岗位（含管理层只读、派单员、现场评估员）无权执行审单裁定操作",
        )
        if deny:
            return deny
        order_code = request.match_info["order_code"]
        try:
            body = await request.json()
        except Exception:
            return _json_error(400, "Invalid JSON payload")
        if not isinstance(body, dict):
            return _json_error(400, "JSON object required")
        action_code = str(body.get("action_code") or "").strip()
        note = str(body.get("note") or "").strip()
        try:
            res = service.apply_workflow_action(
                order_code,
                user=user,
                action_code=action_code,
                note=note,
            )
        except PermissionError as exc:
            return _json_error(403, str(exc), code="FORBIDDEN")
        except KeyError as exc:
            return _json_error(404, str(exc), code="NOT_FOUND")
        except ValueError as exc:
            return _json_error(400, str(exc), code="BAD_REQUEST")
        return web.json_response(res)

    async def handle_beneficiaries_list(request: web.Request) -> web.Response:
        user = _require_user(request)
        if isinstance(user, web.Response):
            return user
        deny = _require_any_perm(
            user,
            "can_edit_beneficiary",
            "can_view_rebound_and_audit",
            reason="现场评估员无权浏览全局参保人档案库",
        )
        if deny:
            return deny
        return web.json_response({"beneficiaries": service.list_beneficiaries()})

    async def handle_beneficiary_update(request: web.Request) -> web.Response:
        user = _require_user(request)
        if isinstance(user, web.Response):
            return user
        deny = _require_any_perm(user, "can_edit_beneficiary", reason="仅调度员或医保终审员可修改参保人失智豁免配置")
        if deny:
            return deny
        case_code = request.match_info["case_code"]
        try:
            body = await request.json()
        except Exception:
            return _json_error(400, "Invalid JSON")
        payload = body if isinstance(body, dict) else {}
        cog_raw = payload.get("cognitive_exempt")
        updated = service.update_beneficiary_profile(
            case_code,
            disability_level=payload.get("disability_level"),
            cognitive_exempt=bool(cog_raw) if cog_raw is not None else None,
        )
        if updated is None:
            return _json_error(404, f"Unknown beneficiary: {case_code}", code="NOT_FOUND")
        return web.json_response({"ok": True, "beneficiary": updated})

    async def handle_demo_reset(request: web.Request) -> web.Response:
        user = _require_user(request)
        if isinstance(user, web.Response):
            return user
        deny = _require_any_perm(user, "can_med_audit", reason="仅医保基金稽核终审员可重置演示案件库")
        if deny:
            return deny
        loop = asyncio.get_running_loop()
        res = await loop.run_in_executor(None, service.reset_demo)
        return web.json_response(res)

    async def handle_report_html(request: web.Request) -> web.Response:
        user = _require_user(request)
        if isinstance(user, web.Response):
            return user
        deny = _require_any_perm(
            user,
            "can_export_pdf",
            reason="防串通权限拦截：现场评估员与调度员无权导出完整三方核验报告",
        )
        if deny:
            return deny
        order_code = str(request.query.get("order_code") or request.query.get("id") or "").strip()
        role = str(request.query.get("role") or user.get("stakeholder_view") or "all").strip()
        if not order_code:
            return _json_error(400, "order_code parameter required")
        try:
            if order_code == "live":
                doc = live.render_live_report_html(role=role)
            else:
                row = service.db.get_case(order_code)
                if row is None:
                    raise KeyError(f"Unknown order_code: {order_code}")
                service._assert_case_access(row, user)
                doc = service.render_case_report_html(order_code, role=role)
        except PermissionError as exc:
            return _json_error(403, str(exc), code="FORBIDDEN")
        except KeyError as exc:
            return _json_error(404, str(exc), code="NOT_FOUND")
        return web.Response(text=doc, content_type="text/html")

    # ---- Real Devices Read-Only Status & Live Penetration (Med Auditor + Executive Read-Only) ----
    async def handle_devices_list(request: web.Request) -> web.Response:
        user = _require_user(request)
        if isinstance(user, web.Response):
            return user
        deny = _require_any_perm(
            user,
            "can_live_penetrate",
            "can_view_board",
            "can_dispatch",
            reason="当前岗位无权读取设备在线清单",
        )
        if deny:
            return deny
        return web.json_response({"active_device": live.device_id, "devices": live.devices.list()})

    async def handle_devices_health(request: web.Request) -> web.Response:
        user = _require_user(request)
        if isinstance(user, web.Response):
            return user
        deny = _require_any_perm(user, "can_live_penetrate", "can_view_board", reason="仅医保监管端可查看真机在线健康度")
        if deny:
            return deny
        res = await live.probe_devices_health()
        return web.json_response(res)

    async def handle_live_status(request: web.Request) -> web.Response:
        user = _require_user(request)
        if isinstance(user, web.Response):
            return user
        deny = _require_any_perm(user, "can_live_penetrate", "can_view_board", reason="仅医保监管端可查看真机实况穿透")
        if deny:
            return deny
        return web.json_response(live.get_status())

    async def handle_live_device(request: web.Request) -> web.Response:
        user = _require_user(request)
        if isinstance(user, web.Response):
            return user
        deny = _require_any_perm(user, "can_live_penetrate", reason="仅医保基金稽核终审员可切换真机监管终端")
        if deny:
            return deny
        try:
            body = await request.json()
        except Exception:
            return _json_error(400, "Invalid JSON")
        dev = str((body or {}).get("device_id") or "").strip()
        try:
            status = await live.switch_device(dev)
        except ValueError as exc:
            return _json_error(400, str(exc))
        return web.json_response(status)

    async def handle_live_profile(request: web.Request) -> web.Response:
        user = _require_user(request)
        if isinstance(user, web.Response):
            return user
        deny = _require_any_perm(user, "can_live_penetrate", reason="仅医保基金稽核终审员可配置真机穿透参数")
        if deny:
            return deny
        try:
            body = await request.json()
        except Exception:
            body = {}
        payload = body if isinstance(body, dict) else {}
        cog_raw = payload.get("cognitive_exempt")
        status = live.set_profile_options(
            device_sku=payload.get("device_sku"),
            view_mode=payload.get("view_mode"),
            cognitive_exempt=bool(cog_raw) if cog_raw is not None else None,
            disability_level=payload.get("disability_level"),
        )
        return web.json_response(status)

    async def handle_live_session_start(request: web.Request) -> web.Response:
        user = _require_user(request)
        if isinstance(user, web.Response):
            return user
        deny = _require_any_perm(user, "can_live_penetrate", reason="仅医保基金稽核终审员可启动远程穿透留证")
        if deny:
            return deny
        try:
            body = await request.json()
        except Exception:
            body = {}
        mode = str((body or {}).get("mode") or "assessment_order").strip()
        try:
            status = live.start_session(mode)
        except ValueError as exc:
            return _json_error(400, str(exc))
        return web.json_response(status)

    async def handle_live_create_order(request: web.Request) -> web.Response:
        user = _require_user(request)
        if isinstance(user, web.Response):
            return user
        deny = _require_any_perm(user, "can_live_penetrate", reason="仅医保基金稽核终审员可签发真机核验工单")
        if deny:
            return deny
        try:
            body = await request.json()
        except Exception:
            body = {}
        payload = body if isinstance(body, dict) else {}
        mode = str(payload.get("mode") or live._session_mode or "assessment_order").strip()
        role = normalize_role(payload.get("role") or user.get("stakeholder_view"))
        profile_id = str(payload.get("profile_id") or "demo_quick").strip()
        try:
            res = await live.create_work_order_from_device(mode=mode, role=role, profile_id=profile_id)
        except RuntimeError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=409)
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=500)
        return web.json_response(res)

    async def handle_radar_today(request: web.Request) -> web.Response:
        user = _require_user(request)
        if isinstance(user, web.Response):
            return user
        deny = _require_any_perm(user, "can_live_penetrate", "can_view_board", reason="仅医保监管端可查看 K6 雷达体征曲线")
        if deny:
            return deny
        if live.device_sku == "portable_ir_service":
            return web.json_response(
                {"ok": True, "disabled_by_sku": True, "points": [], "summary": {}}
            )
        dev = request.query.get("device_id") or request.query.get("device") or live.device_id
        win_raw = request.query.get("window", "180").strip()
        win = int(win_raw) if win_raw.isdigit() else 180
        res = await live.get_radar_today(dev, window_minutes=win)
        return web.json_response(res)

    async def handle_live_frame_jpg(request: web.Request) -> web.Response:
        user = _require_user(request)
        if isinstance(user, web.Response):
            return user
        deny = _require_any_perm(user, "can_live_penetrate", "can_view_board", reason="仅医保监管端可查看无隐私真机实况")
        if deny:
            return deny
        return web.Response(
            body=live.latest_jpeg(),
            content_type="image/jpeg",
            headers={"Cache-Control": "no-store"},
        )

    async def handle_ws_live(request: web.Request) -> web.StreamResponse:
        user = _require_user(request)
        if isinstance(user, web.Response):
            return user
        deny = _require_any_perm(user, "can_live_penetrate", "can_view_board", reason="仅医保监管端可订阅真机实况流")
        if deny:
            return deny
        ws = web.WebSocketResponse(heartbeat=20.0)
        await ws.prepare(request)
        slot = live.register_viewer(ws)
        try:
            async for _msg in ws:
                pass
        finally:
            live.unregister_viewer(slot)
        return ws

    # ---- Clean Multi-Organization RBAC Route Table (Zero Engineering Debug Routes) ----
    app.router.add_get("/", handle_index)
    app.router.add_get("/static/{name}", handle_static)
    app.router.add_get("/api/health", handle_health)

    app.router.add_get("/api/auth/me", handle_auth_me)
    app.router.add_post("/api/auth/login", handle_auth_login)
    app.router.add_post("/api/auth/logout", handle_auth_logout)

    app.router.add_get("/api/profiles", handle_profiles)
    app.router.add_get("/api/capabilities", handle_capabilities)
    app.router.add_get("/api/assessors", handle_assessors_list)

    app.router.add_get("/api/overview", handle_overview)
    app.router.add_get("/api/cases", handle_cases)
    app.router.add_get("/api/cases/{order_code}", handle_case_detail)
    app.router.add_post("/api/tasks/dispatch", handle_task_dispatch)
    app.router.add_post("/api/cases/{order_code}/checkin", handle_case_checkin)
    app.router.add_post("/api/cases/{order_code}/submit", handle_case_submit)
    app.router.add_post("/api/cases/{order_code}/reevaluate", handle_case_reevaluate)
    app.router.add_post("/api/cases/{order_code}/review", handle_case_review)
    app.router.add_get("/api/beneficiaries", handle_beneficiaries_list)
    app.router.add_post("/api/beneficiaries/{case_code}", handle_beneficiary_update)
    app.router.add_post("/api/demo/reset", handle_demo_reset)
    app.router.add_get("/api/compliance/report.html", handle_report_html)

    app.router.add_get("/api/devices", handle_devices_list)
    app.router.add_get("/api/devices/health", handle_devices_health)

    app.router.add_get("/api/live/status", handle_live_status)
    app.router.add_post("/api/live/device", handle_live_device)
    app.router.add_post("/api/live/profile", handle_live_profile)
    app.router.add_post("/api/live/session/start", handle_live_session_start)
    app.router.add_post("/api/live/session/stop", handle_live_create_order)
    app.router.add_post("/api/live/create_order", handle_live_create_order)
    app.router.add_get("/api/live/frame.jpg", handle_live_frame_jpg)
    app.router.add_get("/ws/live", handle_ws_live)
    app.router.add_get("/api/radar/today", handle_radar_today)

    return app
