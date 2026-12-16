from time import monotonic

from logs.utils import log_application_event, log_operation, log_security_event


def finish_request(request, response):
    match = getattr(request, "resolver_match", None)
    route = getattr(match, "view_name", "")
    module = getattr(match, "app_name", "") or "core"
    name = getattr(match, "url_name", "") or "unknown"
    user = request.user if getattr(getattr(request, "user", None), "is_authenticated", False) else None
    status = response.status_code
    form = (getattr(response, "context_data", None) or {}).get("form")
    errors = list(form.errors) if getattr(form, "is_bound", False) else []
    if name == "login" and errors and not getattr(request, "_login_failed", False):
        from logs.utils import log_login_attempt
        log_login_attempt(request, False, username=request.POST.get("username", ""), failure_reason="登录校验未通过")
    denied = status in (401, 403, 429) or getattr(request, "_audit_denied", False)
    login_redirect = (status in (301, 302, 303, 307, 308) and not user
                      and response.get("Location", "").split("?")[0] in ("/accounts/login/", "/admin/login/"))
    row = getattr(request, "_audit_operation", None)
    is_logout = name == "logout" or (row and row.action == "logout")
    failed = (status >= 400 or denied or bool(errors) or getattr(request, "_login_failed", False)
              or getattr(request, "_audit_failed", False) or (login_redirect and not is_logout))
    write = request.method not in ("GET", "HEAD", "OPTIONS")
    sensitive = any(part in name for part in ("credential", "export", "ssh-proxy", "host-user-auth", "bastion-delete", "bastion-restart"))
    sensitive = sensitive or "attachment" in response.get("Content-Disposition", "").lower()
    admin_change = (module == "admin" and write and name not in ("login", "logout")
                    and not name.startswith("logs_") and not getattr(request, "_audit_security_logged", False))
    if row and row.result in ("failed", "failure", "error"):
        failed = True
    if status >= 500:
        log_application_event(module, f"HTTP {status} · {route}", "error", getattr(request, "_audit_exception", "服务异常"))
    if getattr(request, "_login_failed", False) and not getattr(request, "_audit_security_logged", False):
        log_security_event("abnormal_login", "low", f"登录失败 · {route}", request, username=request._login_account)
    if denied and not getattr(request, "_audit_security_logged", False):
        log_security_event("privilege_violation" if status != 429 else "abnormal_login", "high",
                           f"请求被拒绝 · {request.method} {route} · HTTP {status}", request, user)
    elif not denied and (sensitive or admin_change) and not login_redirect:
        log_security_event("sensitive_action", "medium", f"{request.method} {route} · HTTP {status} · {'失败' if failed else '成功'}", request, user)
    fallback = row is None
    if fallback:
        page_read = user and match and name not in ("health", "domain-scan-progress", "service-status") and (
            sensitive or not name.endswith("-api") or module != "monitoring" or status >= 400)
        if not (write or denied or status >= 500 or page_read or (login_redirect and match and name != "home")):
            return
        action = getattr(request, "_audit_action", None) or (name if write or sensitive else "view")
        row = log_operation(user=user, module=module, action=action, request=request,
                            result="failed" if failed else "success", persist=False)
    audit = row.request_snapshot["_audit"]
    audit.update(http_status=status, duration_ms=round((monotonic() - request._audit_start) * 1000))
    if errors:
        audit["invalid_fields"] = errors
    if hasattr(request, "_audit_exception"):
        audit["exception"] = request._audit_exception
    if hasattr(request, "_audit_target"):
        audit["target"] = request._audit_target
    if failed:
        row.result = "failed"
    if fallback:
        row.save(force_insert=True)
        return
    # The view may have rolled back an earlier explicit audit insert.
    if not type(row).objects.filter(pk=row.pk, trace_id=request.trace_id).update(
            request_snapshot=row.request_snapshot, result=row.result):
        row.pk = None
        row.save(force_insert=True)
