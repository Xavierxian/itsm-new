from time import sleep
from uuid import UUID, uuid4

from django.contrib.auth.decorators import login_required, permission_required
from django.core.cache import cache
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.http import require_POST

from assets.models import PhysicalHost
from logs.utils import log_operation
from .xen import InventoryError, xen_key, xen_ssh


TRANSITIONS = {
    "start": ("halted", "running", "vm-start"),
    "shutdown": ("running", "halted", "vm-shutdown"),
    "force_reboot": ("running", "running", "vm-reboot --force"),
}


@login_required
@permission_required(("assets.view_physicalhost", "assets.change_xenpower"), raise_exception=True)
@require_POST
def guest_power(request, pk):
    host = get_object_or_404(PhysicalHost, pk=pk, purpose=PhysicalHost.XEN_PURPOSE)
    action = request.POST.get("action")
    try:
        uid = str(UUID(request.POST.get("uuid", "")))
        before, after, command = TRANSITIONS[action]
    except (ValueError, KeyError):
        return JsonResponse({"error": "虚拟机标识或操作无效。"}, status=400)
    key = xen_key(pk)
    lock = f"xen:power:{uid}"
    token = uuid4().hex
    if not cache.add(lock, token, timeout=160):
        return JsonResponse({"error": "这台虚拟机正在执行电源操作，请稍后再试。"}, status=409)
    result = "failed"
    try:
        snapshot = cache.get(key) or {}
        guests = [g for g in snapshot.get("guests", []) if g.get("uuid") == uid]
        if (not host.can_list_guests or len(guests) != 1 or guests[0].get("power_state") != before
                or request.POST.get("host") != host.server_ip or request.POST.get("name") != guests[0]["name"]):
            return JsonResponse({"error": "主机或虚拟机信息已变化，请刷新后再试。"}, status=409)
        selector = f"uuid={uid} is-control-domain=false is-a-template=false is-a-snapshot=false"
        with xen_ssh(host) as ssh:
            found = ssh.run(f"xe vm-list {selector} --minimal", timeout=8).stdout.strip()
            if found != uid:
                return JsonResponse({"error": "未在宿主机核实该虚拟机，已取消操作。"}, status=409)
            state_cmd = f"xe vm-param-get uuid={uid} param-name=power-state"
            state = ssh.run(state_cmd, timeout=8).stdout.strip().lower()
            completed = False
            if state == before:
                response = ssh.run(f"xe {command} {selector} power-state={before}", timeout=85, check=False)
                completed = response.exit_status == 0
                state = ssh.run(state_cmd, timeout=10).stdout.strip().lower()
        if not state:
            raise InventoryError("Missing power state")
        # Serialize only the snapshot merge with other updates and inventory collection.
        for _ in range(50):
            if cache.add(key + ":busy", token, timeout=10):
                break
            sleep(0.04)
        else:
            return JsonResponse({"power_state": state, "error": "采集中，状态未写入缓存，请刷新核实，勿重复提交。"}, status=409)
        try:
            latest = cache.get(key) or {}
            for guest in latest.get("guests", []):
                if guest.get("uuid") == uid:
                    guest["power_state"] = state
                    cache.set(key, latest, timeout=None)
                    break
        finally:
            if cache.get(key + ":busy") == token:
                cache.delete(key + ":busy")
        if not completed or state != after:
            return JsonResponse({"power_state": state, "error": "未确认操作成功，请刷新核实，勿重复提交。"}, status=409)
        result = "success"
        return JsonResponse({"power_state": state})
    except (InventoryError, OSError, EOFError, ValueError):
        return JsonResponse({"error": "连接或状态核验失败，请先刷新核实，勿重复提交。"}, status=502)
    finally:
        if cache.get(lock) == token:
            cache.delete(lock)
        log_operation(user=request.user, module="assets", action=f"vm_{action}:{uid}",
                      target=host, request=request, result=result)
