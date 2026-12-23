import time
from concurrent.futures import ThreadPoolExecutor

from django.core.cache import cache
from django.db import DatabaseError, close_old_connections, connections
from django.core.management.base import BaseCommand

from assets.inventory.xen import XEN_INTERVAL, inventory_due, refresh_host_resources, xen_key
from assets.models import PhysicalHost


class Command(BaseCommand):
    help = "每 3 小时采集物理机资源，Xen 宿主机随后同步虚拟机列表。"

    def process_host(self, host, now):
        key = xen_key(host.pk)
        snapshot = None
        try:
            if host.collection_disabled:
                return
            snapshot = cache.get(key) or {}
            if not inventory_due(snapshot, now):
                return
            if host.collection_type not in ("xen", "ubuntu") and not snapshot.get("resource_refresh"):
                return
            refresh_host_resources(host, due_at=now)
        except Exception as exc:
            self.stderr.write(f"主机 {host.pk} 采集失败：{type(exc).__name__}")
            message = str(exc)[:240]
            retry_seconds = 180 if "正在查询" in message else 60
            retry_at = time.time() + retry_seconds
            try:
                if snapshot is None:
                    return
                latest = cache.get(key) or {}
                if latest.get("next") != snapshot.get("next"):
                    return
                if cache.get(key + ":busy") and (cache.get(key + ":resource") or {}).get("state") == "running":
                    return
                latest.update(next=retry_at, interval=XEN_INTERVAL, retry=True)
                cache.set(key, latest, timeout=None)
                cache.set(key + ":resource", {"state": "failed", "error": message, "retry_at": retry_at}, timeout=None)
            except Exception as error:
                self.stderr.write(f"主机 {host.pk} 无法记录重试时间：{type(error).__name__}")
        finally:
            close_old_connections()

    def handle(self, *args, **options):
        while True:
            now = time.time()
            close_old_connections()
            try:
                hosts = [host for host in PhysicalHost.objects.all() if not host.collection_disabled]
            except DatabaseError as exc:
                self.stderr.write(f"读取主机列表失败，10 秒后重试：{type(exc).__name__}")
                connections.close_all()
                time.sleep(10)
                continue
            with ThreadPoolExecutor(max_workers=4, thread_name_prefix="xen-collect") as pool:
                futures = [pool.submit(self.process_host, host, now) for host in hosts]
                for future in futures:
                    future.result()
            time.sleep(10)
