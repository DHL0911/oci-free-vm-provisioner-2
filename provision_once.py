"""Always Free OCI A1.Flex VM provisioner loop for GitHub Actions."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from http.client import HTTPException
import json
import os
from pathlib import Path
import random
import re
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import oci


TARGET_NAME = "pingme-arm"
SHAPE = "VM.Standard.A1.Flex"
WORKFLOW_FILE = "oci-provision.yml"
KST = timezone(timedelta(hours=9))
MAX_FREE_OCPUS = 2.0
MAX_FREE_MEMORY_GB = 12.0
MAX_FREE_STORAGE_GB = 200
BOOT_VOLUME_SIZE_GB = 50
CANDIDATES = (
    {"ocpus": 2.0, "memory_in_gbs": 12.0},
    {"ocpus": 1.0, "memory_in_gbs": 6.0},
)
BASE_INTERVAL_SECONDS = 90.0
JITTER_MAX_SECONDS = 10.0
RATE_LIMIT_BASE_SECONDS = 180.0
RATE_LIMIT_MAX_SECONDS = 600.0
RUNNING_WAIT_TIMEOUT_SECONDS = 180.0
RUNNING_POLL_INTERVAL_SECONDS = 5.0
RUNNING_429_BASE_SECONDS = 10.0
RUNNING_429_MAX_SECONDS = 60.0
_WEBHOOK_RE = re.compile(
    r"https://hooks\.slack\.com/services/[A-Za-z0-9]+/[A-Za-z0-9]+/[A-Za-z0-9]+"
)


def log(event: dict) -> None:
    now = datetime.now(KST).isoformat(timespec="seconds")
    print(json.dumps({"ts_kst": now, **event}, ensure_ascii=False), flush=True)


def write_private_file(path: Path, content: str) -> None:
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try:
        os.write(fd, content.encode("utf-8"))
    finally:
        os.close(fd)


def paginate_all(func, *args, **kwargs) -> list:
    items = []
    next_page = None
    while True:
        call_kwargs = dict(kwargs)
        if next_page is not None:
            call_kwargs["page"] = next_page
        resp = func(*args, **call_kwargs)
        items.extend(resp.data or [])
        next_page = getattr(resp, "next_page", None)
        if not next_page:
            break
    return items


def eligible_candidates(
    remaining_ocpus: float,
    remaining_memory_gb: float,
    remaining_storage_gb: int,
) -> list[dict]:
    if remaining_storage_gb < BOOT_VOLUME_SIZE_GB:
        return []
    spec = (os.environ.get("TARGET_SPEC") or "auto").strip().lower()
    if spec == "2c12g":
        pool = [CANDIDATES[0]]
    elif spec == "1c6g":
        pool = [CANDIDATES[1]]
    else:
        pool = list(CANDIDATES)
    return [
        cfg
        for cfg in pool
        if cfg["ocpus"] <= remaining_ocpus + 1e-6 and cfg["memory_in_gbs"] <= remaining_memory_gb + 1e-6
    ]


def notify_slack(header: str, summary: str, body_lines: list[str], footer: str) -> str:
    webhook = (os.environ.get("SLACK_WEBHOOK_URL") or "").strip()
    if not _WEBHOOK_RE.fullmatch(webhook):
        return "webhook_missing_or_invalid"
    now_kst = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S KST")
    payload = {
        "text": f"{header} | {summary}",
        "mrkdwn": False,
        "parse": "none",
        "unfurl_links": False,
        "unfurl_media": False,
        "blocks": [
            {
                "type": "header",
                "text": {"type": "plain_text", "text": header, "emoji": True},
            },
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "\n".join(body_lines),
                    "verbatim": True,
                },
            },
            {
                "type": "context",
                "elements": [{"type": "mrkdwn", "text": f"🕒 {now_kst}  ·  {footer}"}],
            },
        ],
    }
    req = Request(
        webhook,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(req, timeout=10) as resp:
            if resp.status == 200 and resp.read(16).strip() == b"ok":
                return "accepted"
        return "unexpected_response"
    except Exception:
        return "send_failed"


def disable_self_workflow() -> str:
    token = os.environ.get("GITHUB_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        return "skipped_no_github_env"
    url = f"https://api.github.com/repos/{repo}/actions/workflows/{WORKFLOW_FILE}/disable"
    req = Request(
        url,
        data=b"",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        method="PUT",
    )
    try:
        with urlopen(req, timeout=10) as resp:
            return "disabled" if resp.status in (200, 204) else f"http_{resp.status}"
    except HTTPError as err:
        return f"http_{err.code}"
    except (URLError, TimeoutError, OSError, HTTPException):
        return "network_error"


def finalize_stop(
    *,
    header: str,
    summary: str,
    body_lines: list[str],
    footer_prefix: str,
    event_payload: dict,
    force_error: bool = False,
) -> int:
    disable_status = disable_self_workflow()
    disable_failed = bool(os.environ.get("GITHUB_REPOSITORY")) and disable_status != "disabled"
    if disable_status == "disabled":
        disable_note = "워크플로우 자동 비활성화 완료"
    elif disable_status == "skipped_no_github_env":
        disable_note = "로컬 실행(워크플로우 비활성화 생략)"
    else:
        disable_note = f"워크플로우 자동 비활성화 실패({disable_status}) — 수동 중지 필요"
    footer = f"{footer_prefix} · {disable_note}" if footer_prefix else disable_note
    slack_status = notify_slack(header, summary, body_lines, footer)
    log({
        **event_payload,
        "workflow_disable": disable_status,
        "slack_notify": slack_status,
    })
    if force_error or disable_failed or slack_status != "accepted":
        return 1
    return 0


def verify_home_region(identity_cli, tenancy_id: str, configured_region: str) -> bool:
    subscriptions = paginate_all(identity_cli.list_region_subscriptions, tenancy_id)
    home_regions = [sub.region_name for sub in subscriptions if getattr(sub, "is_home_region", False)]
    return configured_region in home_regions


def active_compartment_ids(identity_cli, tenancy_id: str) -> list[str]:
    compartments = [tenancy_id]
    sub = paginate_all(
        identity_cli.list_compartments,
        tenancy_id,
        compartment_id_in_subtree=True,
        lifecycle_state="ACTIVE",
    )
    for item in sub:
        if item.id and item.id not in compartments:
            compartments.append(item.id)
    return compartments


def active_availability_domains(identity_cli, tenancy_id: str) -> list[str]:
    ads = paginate_all(identity_cli.list_availability_domains, tenancy_id)
    names = [getattr(ad, "name", None) for ad in ads]
    # Dropping even one unnamed domain would omit its boot volumes.
    if not names or any(not isinstance(name, str) or not name.strip() for name in names):
        raise ValueError("incomplete_usage_metadata:availability_domains")
    return list(dict.fromkeys(names))


def _require_positive_number(value, label: str) -> float:
    if type(value) not in (int, float) or value <= 0:
        raise ValueError(f"incomplete_usage_metadata:{label}")
    return float(value)


def inspect_free_tier_state(
    compute_cli,
    blockstorage_cli,
    compartment_ids: list[str],
    ad_names: list[str],
) -> tuple[object | None, float, float, int]:
    target = None
    used_ocpus = 0.0
    used_mem = 0.0
    used_storage_gb = 0

    for cid in compartment_ids:
        for inst in paginate_all(compute_cli.list_instances, cid):
            if inst.lifecycle_state in ("TERMINATED", "TERMINATING"):
                continue
            if inst.display_name == TARGET_NAME and target is None:
                target = inst
            if inst.shape == SHAPE:
                shape_cfg = getattr(inst, "shape_config", None)
                if shape_cfg is None:
                    raise ValueError("incomplete_usage_metadata:shape_config")
                used_ocpus += _require_positive_number(getattr(shape_cfg, "ocpus", None), "ocpus")
                used_mem += _require_positive_number(getattr(shape_cfg, "memory_in_gbs", None), "memory_in_gbs")

        for ad in ad_names:
            for bv in paginate_all(
                blockstorage_cli.list_boot_volumes,
                availability_domain=ad,
                compartment_id=cid,
            ):
                if bv.lifecycle_state not in ("TERMINATED", "TERMINATING"):
                    used_storage_gb += int(_require_positive_number(getattr(bv, "size_in_gbs", None), "boot_volume_size"))

        for vol in paginate_all(blockstorage_cli.list_volumes, compartment_id=cid):
            if vol.lifecycle_state not in ("TERMINATED", "TERMINATING"):
                used_storage_gb += int(_require_positive_number(getattr(vol, "size_in_gbs", None), "block_volume_size"))

    return target, used_ocpus, used_mem, used_storage_gb


def _is_rate_limit(err: oci.exceptions.ServiceError) -> bool:
    return err.status == 429 or err.code == "TooManyRequests"


def _normalize_state(value: object) -> str:
    state = value.strip() if isinstance(value, str) else ""
    if not state or state == "UNKNOWN_ENUM_VALUE":
        return "UNCONFIRMED_STATE"
    return state


def wait_until_running(compute_cli, instance_id: str, initial_state: str | None) -> str:
    state = _normalize_state(initial_state)
    unconfirmed_reason: str | None = None
    consecutive_429 = 0
    wait_deadline = time.monotonic() + RUNNING_WAIT_TIMEOUT_SECONDS
    delay = RUNNING_POLL_INTERVAL_SECONDS

    while state not in ("RUNNING", "TERMINATED", "TERMINATING"):
        remaining = wait_deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(delay, remaining))
        try:
            instance = compute_cli.get_instance(instance_id).data
            state = _normalize_state(getattr(instance, "lifecycle_state", None))
            unconfirmed_reason = None
            consecutive_429 = 0
            delay = RUNNING_POLL_INTERVAL_SECONDS
        except oci.exceptions.ServiceError as err:
            log({"phase": "wait_running", "http_status": err.status, "code": err.code})
            if err.status == 404:
                # 404 may indicate insufficient read permission or eventual consistency, not termination.
                unconfirmed_reason = "UNCONFIRMED_404"
                consecutive_429 = 0
                delay = RUNNING_POLL_INTERVAL_SECONDS
            elif err.status in (401, 403):
                return "UNCONFIRMED_AUTH"
            elif _is_rate_limit(err):
                unconfirmed_reason = "UNCONFIRMED_429"
                consecutive_429 += 1
                delay = min(RUNNING_429_MAX_SECONDS, RUNNING_429_BASE_SECONDS * (2 ** (consecutive_429 - 1)))
            else:
                unconfirmed_reason = "UNCONFIRMED_ERROR"
                consecutive_429 = 0
                delay = RUNNING_POLL_INTERVAL_SECONDS
        except Exception as err:
            log({"phase": "wait_running", "error": type(err).__name__})
            unconfirmed_reason = "UNCONFIRMED_NETWORK"
            consecutive_429 = 0
            delay = RUNNING_POLL_INTERVAL_SECONDS

    if state not in ("RUNNING", "TERMINATED", "TERMINATING") and unconfirmed_reason is not None:
        return unconfirmed_reason
    return state


def run_loop(
    *,
    identity_cli,
    compute_cli,
    blockstorage_cli,
    tenancy_id: str,
    region: str,
    ad: str,
    subnet_id: str,
    image_id: str,
    ssh_pub: str,
    max_run_seconds: int,
) -> int:
    deadline = time.monotonic() + max_run_seconds
    run_number = int(os.environ.get("GITHUB_RUN_NUMBER") or "1")

    try:
        if not verify_home_region(identity_cli, tenancy_id, region):
            return finalize_stop(
                header="⚠️ 홈 리전 불일치로 중단",
                summary=f"설정 리전 {region}은 Always Free 홈 리전이 아닙니다",
                body_lines=[
                    f"• *설정 리전*: `{region}`",
                    "",
                    "Always Free 인스턴스는 홈 리전에서만 무료입니다. 과금 방지를 위해 중단했습니다.",
                ],
                footer_prefix="홈 리전 검증 실패",
                event_payload={"status": "non_home_region", "region": region},
                force_error=True,
            )
    except oci.exceptions.ServiceError as err:
        log({"phase": "verify_home_region", "http_status": err.status, "code": err.code})
        if err.status in (401, 403):
            return 1
        if _is_rate_limit(err):
            time.sleep(RATE_LIMIT_BASE_SECONDS)
        return 0
    except Exception as err:
        log({"phase": "verify_home_region", "error": type(err).__name__})
        return 0

    attempt = 0
    consecutive_429 = 0
    while True:
        try:
            compartment_ids = active_compartment_ids(identity_cli, tenancy_id)
            ad_names = active_availability_domains(identity_cli, tenancy_id)
            # "all" rotates through every availability domain of the region.
            target_ads = ad_names if ad == "all" else [name.strip() for name in ad.split(",")]
            if not all(name in ad_names for name in target_ads):
                raise ValueError("incomplete_usage_metadata:target_availability_domain")
            target, used_ocpus, used_mem, used_storage_gb = inspect_free_tier_state(
                compute_cli, blockstorage_cli, compartment_ids, ad_names
            )
        except oci.exceptions.ServiceError as err:
            log({"phase": "preflight_usage", "attempt": attempt + 1, "http_status": err.status, "code": err.code})
            if err.status in (401, 403):
                return 1
            if _is_rate_limit(err):
                consecutive_429 += 1
                sleep_seconds = min(RATE_LIMIT_MAX_SECONDS, RATE_LIMIT_BASE_SECONDS * (2 ** (consecutive_429 - 1)))
                time.sleep(sleep_seconds)
                if time.monotonic() >= deadline:
                    return 0
                continue
            sleep_seconds = BASE_INTERVAL_SECONDS + random.uniform(0, JITTER_MAX_SECONDS)
            if time.monotonic() + sleep_seconds >= deadline:
                return 0
            time.sleep(sleep_seconds)
            continue
        except Exception as err:
            log({"phase": "preflight_usage", "attempt": attempt + 1, "error": type(err).__name__, "detail": str(err)})
            sleep_seconds = BASE_INTERVAL_SECONDS + random.uniform(0, JITTER_MAX_SECONDS)
            if time.monotonic() + sleep_seconds >= deadline:
                return 0
            time.sleep(sleep_seconds)
            continue

        if target is not None:
            return finalize_stop(
                header="ℹ️ OCI 목표 VM 이미 존재",
                summary=f"{target.display_name} ({target.shape}, {target.lifecycle_state})",
                body_lines=[
                    f"• *이름*: `{target.display_name}`",
                    f"• *스펙*: `{target.shape}`",
                    f"• *상태*: `{target.lifecycle_state}`",
                    f"• *리전*: `{region}`",
                    "",
                    "기존 목표 인스턴스가 확인되어 자동 재시도를 중단했습니다.",
                ],
                footer_prefix="기존 인스턴스 확인",
                event_payload={
                    "status": "already_exists",
                    "name": target.display_name,
                    "shape": target.shape,
                    "lifecycle_state": target.lifecycle_state,
                },
            )

        remaining_ocpus = max(0.0, MAX_FREE_OCPUS - used_ocpus)
        remaining_mem = max(0.0, MAX_FREE_MEMORY_GB - used_mem)
        remaining_storage_gb = max(0, MAX_FREE_STORAGE_GB - used_storage_gb)
        candidates = eligible_candidates(remaining_ocpus, remaining_mem, remaining_storage_gb)
        if not candidates:
            return finalize_stop(
                header="⚠️ OCI 무료 한도 부족으로 중단",
                summary=f"잔여 {remaining_ocpus:g} OCPU / {remaining_mem:g}GB / 스토리지 {remaining_storage_gb}GB",
                body_lines=[
                    f"• *현재 A1 사용량*: {used_ocpus:g} OCPU / {used_mem:g}GB (한도 {MAX_FREE_OCPUS:g} OCPU / {MAX_FREE_MEMORY_GB:g}GB)",
                    f"• *현재 볼륨 사용량*: {used_storage_gb}GB (한도 {MAX_FREE_STORAGE_GB}GB, 필요 {BOOT_VOLUME_SIZE_GB}GB)",
                    f"• *리전*: `{region}`",
                    "",
                    "무료 한도 초과 과금을 막기 위해 자동 생성을 중단했습니다.",
                ],
                footer_prefix="무료 한도 검증",
                event_payload={
                    "status": "free_tier_limit_reached",
                    "used_ocpus": used_ocpus,
                    "used_memory_gb": used_mem,
                    "used_storage_gb": used_storage_gb,
                    "remaining_ocpus": remaining_ocpus,
                    "remaining_memory_gb": remaining_mem,
                    "remaining_storage_gb": remaining_storage_gb,
                },
            )

        shape_cfg = candidates[(run_number + attempt) % len(candidates)]
        target_ad = target_ads[(run_number + attempt) % len(target_ads)]
        attempt += 1
        try:
            response = compute_cli.launch_instance(
                oci.core.models.LaunchInstanceDetails(
                    availability_domain=target_ad,
                    compartment_id=tenancy_id,
                    display_name=TARGET_NAME,
                    shape=SHAPE,
                    shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(**shape_cfg),
                    source_details=oci.core.models.InstanceSourceViaImageDetails(
                        source_type="image",
                        image_id=image_id,
                        boot_volume_size_in_gbs=BOOT_VOLUME_SIZE_GB,
                    ),
                    create_vnic_details=oci.core.models.CreateVnicDetails(
                        subnet_id=subnet_id,
                        assign_public_ip=True,
                    ),
                    metadata={"ssh_authorized_keys": ssh_pub},
                )
            )
        except oci.exceptions.ServiceError as err:
            msg = (err.message or "").strip()
            rate_limited = _is_rate_limit(err)
            if rate_limited:
                consecutive_429 += 1
                sleep_seconds = min(RATE_LIMIT_MAX_SECONDS, RATE_LIMIT_BASE_SECONDS * (2 ** (consecutive_429 - 1)))
            else:
                consecutive_429 = 0
                sleep_seconds = BASE_INTERVAL_SECONDS + random.uniform(0, JITTER_MAX_SECONDS)
            log({
                "status": "retry_later",
                "attempt": attempt,
                "shape": SHAPE,
                "shape_config": shape_cfg,
                "availability_domain_index": target_ads.index(target_ad) + 1,
                "remaining_free": {
                    "ocpus": remaining_ocpus,
                    "memory_in_gbs": remaining_mem,
                    "storage_gb": remaining_storage_gb,
                },
                "http_status": err.status,
                "code": err.code,
                "capacity_full": "Out of host capacity" in msg or "Out of capacity" in msg,
                "next_sleep_seconds": round(sleep_seconds, 1),
            })
            if err.status in (401, 403):
                return 1
            if rate_limited:
                # Honor 429 backoff even past deadline so concurrency blocks immediate next run.
                time.sleep(sleep_seconds)
                if time.monotonic() >= deadline:
                    return 0
                continue
            if time.monotonic() + sleep_seconds >= deadline:
                return 0
            time.sleep(sleep_seconds)
            continue

        inst = response.data
        final_state = wait_until_running(compute_cli, inst.id, getattr(inst, "lifecycle_state", None))
        if final_state == "TERMINATED":
            log({
                "status": "launch_failed_after_accept",
                "attempt": attempt,
                "shape": SHAPE,
                "shape_config": shape_cfg,
                "lifecycle_state": final_state,
            })
            sleep_seconds = BASE_INTERVAL_SECONDS + random.uniform(0, JITTER_MAX_SECONDS)
            if time.monotonic() + sleep_seconds >= deadline:
                return 0
            time.sleep(sleep_seconds)
            continue

        spec_text = f"{int(shape_cfg['ocpus'])} OCPU / {int(shape_cfg['memory_in_gbs'])}GB"
        if final_state == "RUNNING":
            header = "🎉 OCI 무료 VM 생성 완료 (RUNNING)"
            footer_prefix = "RUNNING 확인 완료"
            status_code = "created"
            needs_manual = False
        elif final_state.startswith("UNCONFIRMED_"):
            header = "⚠️ OCI VM 생성 접수됨 (상태 확인 실패 — 수동 확인 필요)"
            footer_prefix = f"상태 조회 불가({final_state}) · 중복 생성 방지 중단"
            status_code = "created_unconfirmed"
            needs_manual = True
        else:
            header = "⏳ OCI 무료 VM 생성 중 (상태 확인 필요)"
            footer_prefix = f"현재 상태 {final_state}"
            status_code = "created_pending"
            needs_manual = False

        return finalize_stop(
            header=header,
            summary=f"{SHAPE} ({spec_text}, {final_state})",
            body_lines=[
                f"• *이름*: `{TARGET_NAME}`",
                f"• *스펙*: `{SHAPE}` ({spec_text}, {BOOT_VOLUME_SIZE_GB}GB)",
                f"• *상태*: `{final_state}`",
                f"• *리전*: `{region}`",
                "",
                "OCI 콘솔에서 인스턴스 상태와 공인 IP를 확인하세요.",
            ],
            footer_prefix=footer_prefix,
            event_payload={
                "status": status_code,
                "attempt": attempt,
                "name": inst.display_name,
                "shape": inst.shape,
                "shape_config": shape_cfg,
                "lifecycle_state": final_state,
            },
            force_error=needs_manual,
        )


def main() -> int:
    cfg_path = Path("/tmp/oci_config")
    key_path = Path("/tmp/oci_api_key.pem")
    max_run_seconds = max(10, int(os.environ.get("MAX_RUN_SECONDS") or "810"))

    try:
        write_private_file(cfg_path, os.environ["OCI_CONFIG"])
        write_private_file(key_path, os.environ["OCI_API_KEY_PEM"])
        ssh_pub = os.environ["OCI_SSH_PUBLIC_KEY"].strip()
        ad = os.environ["OCI_AD"].strip()
        subnet_id = os.environ["OCI_SUBNET_ID"].strip()
        image_id = os.environ["OCI_IMAGE_ID"].strip()

        cfg = oci.config.from_file(file_location=str(cfg_path))
        tenancy_id = cfg["tenancy"]
        region = cfg.get("region", "unknown")
        no_retry = oci.retry.NoneRetryStrategy()
        identity_cli = oci.identity.IdentityClient(cfg, retry_strategy=no_retry)
        compute_cli = oci.core.ComputeClient(cfg, retry_strategy=no_retry)
        blockstorage_cli = oci.core.BlockstorageClient(cfg, retry_strategy=no_retry)

        return run_loop(
            identity_cli=identity_cli,
            compute_cli=compute_cli,
            blockstorage_cli=blockstorage_cli,
            tenancy_id=tenancy_id,
            region=region,
            ad=ad,
            subnet_id=subnet_id,
            image_id=image_id,
            ssh_pub=ssh_pub,
            max_run_seconds=max_run_seconds,
        )
    finally:
        for path in (cfg_path, key_path):
            try:
                path.unlink()
            except FileNotFoundError:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
