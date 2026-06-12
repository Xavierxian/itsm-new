import json
import logging
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from pathlib import Path

from django.conf import settings
from django.core.cache import caches
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from assets.domain_scanner import (
    build_summary,
    scan_one,
    scan_result_from_dict,
    scan_result_to_dict,
    timeout_result,
)
from core.cache_helpers import cache_get, cache_set


logger = logging.getLogger(__name__)
JOB_DIR = Path(settings.BASE_DIR) / "runtime" / "domain_scan_jobs"
JOB_DIR.mkdir(parents=True, exist_ok=True)
JOB_CACHE_PREFIX = "domain_scan:job"
LATEST_JOB_CACHE_KEY = "domain_scan:latest_job_id"
JOB_CACHE_TIMEOUT = 60 * 60 * 24

JOB_STATUS_PENDING = "pending"
JOB_STATUS_RUNNING = "running"
JOB_STATUS_DONE = "done"
JOB_STATUS_FAILED = "failed"

_RUNNING_THREADS = {}
_LOCK = threading.Lock()
MAX_WORKERS = 16
NO_PROGRESS_TIMEOUT_SECONDS = 90
JOB_HARD_TIMEOUT_SECONDS = 20 * 60
STALE_RUNNING_JOB_SECONDS = NO_PROGRESS_TIMEOUT_SECONDS + 30
TERMINAL_JOB_STATUSES = {JOB_STATUS_DONE, JOB_STATUS_FAILED}


def _job_path(job_id):
    return JOB_DIR / f"{job_id}.json"


def _job_cache_key(job_id):
    return f"{JOB_CACHE_PREFIX}:{job_id}"


def _now_text():
    return timezone.localtime().strftime("%Y-%m-%d %H:%M:%S")


def _parse_job_time(value):
    if not value:
        return None
    parsed = parse_datetime(value)
    if parsed is None:
        try:
            parsed = timezone.datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, timezone.get_current_timezone())
    return parsed


def job_backend_label():
    backend = caches["default"]
    backend_path = f"{backend.__class__.__module__}.{backend.__class__.__name__}"
    if "redis" in backend_path.lower():
        return "Redis"
    return "本地缓存 + 文件兜底"


def _write_job_file(job):
    path = _job_path(job["id"])
    temp_path = JOB_DIR / f"{job['id']}.{uuid.uuid4().hex}.tmp"
    try:
        temp_path.write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")
        temp_path.replace(path)
    except OSError as exc:
        try:
            if temp_path.exists():
                temp_path.unlink()
        except OSError:
            pass
        logger.warning("Domain scan job file write skipped for %s: %s", job.get("id"), exc)


def _cleanup_job_temp_files(job_id):
    for temp_path in JOB_DIR.glob(f"{job_id}.*.tmp"):
        try:
            temp_path.unlink()
        except OSError:
            logger.debug("Domain scan temp file cleanup skipped for %s", temp_path)


def _read_job_file(job_id):
    if not job_id:
        return None
    path = _job_path(job_id)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def _write_job(job):
    job["updated_at"] = _now_text()
    job_cached = cache_set(_job_cache_key(job["id"]), job, timeout=JOB_CACHE_TIMEOUT)
    latest_cached = cache_set(LATEST_JOB_CACHE_KEY, job["id"], timeout=JOB_CACHE_TIMEOUT)
    should_write_file = (
        not job_cached
        or not latest_cached
        or job.get("status") in TERMINAL_JOB_STATUSES
        or not _job_path(job["id"]).exists()
    )
    if should_write_file:
        _write_job_file(job)


def _complete_stale_job(job):
    _cleanup_job_temp_files(job["id"])
    completed_domains = {
        (item.get("domain") or "").strip().lower()
        for item in job.get("results", [])
        if item.get("domain")
    }
    remaining_assets = [
        asset
        for asset in job.get("assets", [])
        if (asset.get("domain") or "").strip().lower() not in completed_domains
    ]
    for asset in remaining_assets:
        result = timeout_result(asset, "扫描任务长时间无进展，已自动跳过")
        job["results"].append(scan_result_to_dict(result))
    job["completed"] = len(job.get("results", []))
    summary = build_summary([scan_result_from_dict(item) for item in job.get("results", [])])
    job["ok"] = summary["ok"]
    job["warn"] = summary["warn"]
    job["error"] = summary["error"]
    job["status"] = JOB_STATUS_DONE
    job["finished_at"] = _now_text()
    job["message"] = f"扫描完成，{len(remaining_assets)} 个域名超时跳过"
    _write_job(job)
    return job


def _maybe_repair_stale_job(job):
    if not job:
        return job
    message = str(job.get("message") or "")
    if (
        job.get("status") == JOB_STATUS_FAILED
        and int(job.get("completed") or 0) < int(job.get("total") or 0)
        and ("PermissionError" in message or "WinError 5" in message)
    ):
        return _complete_stale_job(job)
    if job.get("status") not in {JOB_STATUS_PENDING, JOB_STATUS_RUNNING}:
        return job
    with _LOCK:
        running_thread = _RUNNING_THREADS.get(job.get("id"))
        if running_thread and running_thread.is_alive():
            return job
    last_update = _parse_job_time(job.get("updated_at") or job.get("started_at") or job.get("created_at"))
    if not last_update:
        return job
    elapsed = (timezone.now() - last_update).total_seconds()
    if elapsed >= STALE_RUNNING_JOB_SECONDS:
        return _complete_stale_job(job)
    return job


def read_job(job_id):
    if not job_id:
        return None
    cached_job = cache_get(_job_cache_key(job_id))
    if cached_job:
        return _maybe_repair_stale_job(cached_job)
    file_job = _read_job_file(job_id)
    if file_job:
        cache_set(_job_cache_key(job_id), file_job, timeout=JOB_CACHE_TIMEOUT)
    return _maybe_repair_stale_job(file_job)


def latest_job():
    latest_job_id = cache_get(LATEST_JOB_CACHE_KEY)
    if latest_job_id:
        job = read_job(latest_job_id)
        if job:
            return job

    jobs = []
    for path in JOB_DIR.glob("*.json"):
        job = read_job(path.stem)
        if job:
            jobs.append(job)
    if not jobs:
        return None
    job = sorted(jobs, key=lambda item: item.get("created_at", ""), reverse=True)[0]
    cache_set(LATEST_JOB_CACHE_KEY, job["id"], timeout=JOB_CACHE_TIMEOUT)
    return job


def create_job(assets):
    job_id = uuid.uuid4().hex
    job = {
        "id": job_id,
        "status": JOB_STATUS_PENDING,
        "created_at": _now_text(),
        "started_at": "",
        "finished_at": "",
        "total": len(assets),
        "completed": 0,
        "ok": 0,
        "warn": 0,
        "error": 0,
        "message": "等待开始扫描",
        "assets": assets,
        "results": [],
    }
    _write_job(job)
    start_job(job_id)
    return job


def start_job(job_id):
    with _LOCK:
        existing = _RUNNING_THREADS.get(job_id)
        if existing and existing.is_alive():
            return
        thread = threading.Thread(target=_run_job, args=(job_id,), daemon=True)
        _RUNNING_THREADS[job_id] = thread
        thread.start()


def is_job_thread_active(job_id):
    with _LOCK:
        thread = _RUNNING_THREADS.get(job_id)
        return bool(thread and thread.is_alive())


def ensure_job_running(job):
    if not job or job.get("status") not in {JOB_STATUS_PENDING, JOB_STATUS_RUNNING}:
        return job
    repaired_job = _maybe_repair_stale_job(job)
    if repaired_job and repaired_job.get("status") not in {JOB_STATUS_PENDING, JOB_STATUS_RUNNING}:
        return repaired_job
    job = repaired_job
    if not is_job_thread_active(job.get("id")):
        start_job(job["id"])
        return read_job(job["id"]) or job
    return job


def _run_job(job_id):
    job = read_job(job_id)
    if not job:
        return
    executor = None
    try:
        job["status"] = JOB_STATUS_RUNNING
        job["started_at"] = _now_text()
        job["message"] = "扫描中"
        _write_job(job)

        completed_domains = {
            (item.get("domain") or "").strip().lower()
            for item in job.get("results", [])
            if item.get("domain")
        }
        assets = [
            asset
            for asset in job.get("assets", [])
            if (asset.get("domain") or "").strip().lower() not in completed_domains
        ]
        job["completed"] = len(job.get("results", []))
        if not assets:
            job["status"] = JOB_STATUS_DONE
            job["finished_at"] = _now_text()
            job["message"] = "扫描完成"
            _write_job(job)
            return
        pending_by_future = {}
        started_at_monotonic = time.monotonic()
        last_progress_at = started_at_monotonic
        executor = ThreadPoolExecutor(max_workers=min(MAX_WORKERS, max(1, len(assets))))
        pending_by_future = {executor.submit(scan_one, asset): asset for asset in assets}
        timeout_count = 0
        while pending_by_future:
            done, _pending = wait(pending_by_future.keys(), timeout=2, return_when=FIRST_COMPLETED)
            if not done:
                now = time.monotonic()
                no_progress_timeout = now - last_progress_at >= NO_PROGRESS_TIMEOUT_SECONDS
                hard_timeout = now - started_at_monotonic >= JOB_HARD_TIMEOUT_SECONDS
                if no_progress_timeout or hard_timeout:
                    remaining_assets = list(pending_by_future.values())
                    timeout_count = len(remaining_assets)
                    for future in list(pending_by_future.keys()):
                        future.cancel()
                    pending_by_future.clear()
                    for asset in remaining_assets:
                        result = timeout_result(asset, "扫描超时，已自动跳过")
                        _append_result(job, result)
                    job["message"] = f"扫描完成，{timeout_count} 个域名超时跳过"
                    _write_job(job)
                    break
                continue

            for future in done:
                asset = pending_by_future.pop(future)
                try:
                    result = future.result(timeout=0)
                except Exception as exc:
                    result = timeout_result(asset, f"{type(exc).__name__}: {str(exc)[:160]}")
                _append_result(job, result)
                last_progress_at = time.monotonic()

        job["status"] = JOB_STATUS_DONE
        job["finished_at"] = _now_text()
        job["message"] = f"扫描完成，{timeout_count} 个域名超时跳过" if timeout_count else "扫描完成"
        _write_job(job)
    except Exception as exc:
        job["status"] = JOB_STATUS_FAILED
        job["finished_at"] = _now_text()
        job["message"] = f"{type(exc).__name__}: {str(exc)[:180]}"
        _write_job(job)
    finally:
        if executor:
            executor.shutdown(wait=False, cancel_futures=True)


def _append_result(job, result):
    job["results"].append(scan_result_to_dict(result))
    job["completed"] = len(job["results"])
    summary = build_summary([scan_result_from_dict(item) for item in job["results"]])
    job["ok"] = summary["ok"]
    job["warn"] = summary["warn"]
    job["error"] = summary["error"]
    job["message"] = f"扫描中：{result.domain}"
    _write_job(job)


def job_results(job):
    return [scan_result_from_dict(item) for item in (job or {}).get("results", [])]


def job_summary(job):
    if not job:
        return {"total": 0, "ok": 0, "warn": 0, "error": 0, "dns_error": 0, "ssl_warning": 0}
    summary = build_summary(job_results(job))
    summary["total"] = int(job.get("total") or summary["total"])
    return summary


def job_progress_percent(job):
    if not job:
        return 0
    total = int(job.get("total") or 0)
    if total <= 0:
        return 0
    completed = int(job.get("completed") or 0)
    return min(100, int(completed * 100 / total))
