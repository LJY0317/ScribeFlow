"""Discover deployed ScribeFlow resources using gcloud; never read secret payloads."""

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

SERVICE = "scribeflow-mcp"
JOB = "scribeflow-transcribe"
REPOSITORY = "scribeflow"
PROJECT = os.environ["GCP_PROJECT"]


def release_gate(primary_update=None):
    """Do not allow an incomplete migration candidate to mutate production."""
    try:
        status = json.loads(Path(__file__).with_name("cloud-release-status.json").read_text())
    except (OSError, ValueError):
        sys.exit("Production release status is missing or invalid; no deployment allowed.")
    if primary_update is not None:
        previous, candidate = primary_update
        worker_candidate = status.get("worker_grant_candidate", {})
        if worker_candidate.get("image") == candidate and worker_candidate.get("deployed") is not True:
            sys.exit("Worker grant candidate requires the reviewed staged transition; ordinary update blocked.")
        review = status.get("compatible_primary_update", {})
        primary = status.get("primary_verification", {})
        immutable = r"ghcr\.io/[a-z0-9._/-]+@sha256:[a-f0-9]{64}"
        if (primary.get("image") == previous
                and review.get("from_image") == previous
                and review.get("to_image") == candidate
                and previous != candidate
                and re.fullmatch(immutable, previous)
                and re.fullmatch(immutable, candidate)
                and review.get("authorized") is True
                and isinstance(review.get("ci_run"), int)
                and review["ci_run"] > 0):
            print("Reviewed compatible update of the existing primary deployment only.")
            return
        sys.exit("Primary update blocked: exact reviewed immutable image pair required.")
    if (not isinstance(status, dict) or status.get("production_ready") is not True
            or status.get("blockers") != []):
        sys.exit("Production release blocked: verify all migration release conditions before deploying.")


def query(*args):
    return json.loads(subprocess.check_output(
        ["gcloud", *args, f"--project={PROJECT}", "--format=json"],
        text=True,
    ))


def region(resource):
    return resource["metadata"]["labels"]["cloud.googleapis.com/location"]


def gateways(*args):
    return [
        service for service in query(
            "run", "services", "list", f"--filter=metadata.name={SERVICE}", *args,
        )
        if service["metadata"]["name"] == SERVICE
    ]


def gateway_route(service):
    container = service["spec"]["template"]["spec"]["containers"][0]
    env = {item["name"]: item.get("value") for item in container.get("env", [])}
    worker_region = env.get("SCRIBEFLOW_REGION", "asia-northeast3")
    job = env.get("SCRIBEFLOW_JOB", JOB)
    return worker_region or "", job or "", container["image"]


def selected_target():
    selected = os.environ.get("SCRIBEFLOW_REGION")
    services = gateways(*([f"--region={selected}"] if selected else []))
    if len(services) != 1:
        sys.exit(
            "Expected one existing scribeflow-mcp Gateway. For multiple regions, "
            "select SCRIBEFLOW_REGION; for a new installation, use deploy-cloud-run.sh."
        )
    service = services[0]
    worker_region, job, image = gateway_route(service)
    if not worker_region or not job:
        sys.exit("The existing Gateway Job configuration is incomplete.")
    if os.environ.get("SCRIBEFLOW_WORKER_REGION") not in (None, "", worker_region):
        sys.exit(
            f"SCRIBEFLOW_WORKER_REGION differs from the existing Gateway target "
            f"({worker_region}). Change Job routing explicitly before updating."
        )
    return service, worker_region, job, image


def target():
    service, worker_region, job, image = selected_target()
    print(region(service), worker_region, job, image)


def rollout_plan(expected=None):
    """Inspect the current rollback anchors without modifying the deployment."""
    service, worker_region, job, image = selected_target()
    gateway_region = region(service)
    if expected is not None and tuple(expected) != (gateway_region, worker_region, job, image):
        sys.exit("Deployment target changed during preflight; no update allowed.")
    status = service.get("status", {})
    current = status.get("latestReadyRevisionName")
    traffic = status.get("traffic", [])
    if (not current or len(traffic) != 1 or traffic[0].get("revisionName") != current
            or traffic[0].get("percent") != 100 or traffic[0].get("tag")):
        sys.exit("Expected one ready Gateway revision with all traffic and no tagged routes; no update allowed.")
    worker = query("run", "jobs", "describe", job, f"--region={worker_region}")
    containers = worker["spec"]["template"]["spec"]["template"]["spec"]["containers"]
    if len(containers) != 1 or containers[0].get("image") != image:
        sys.exit("Gateway/Worker image mismatch or unexpected containers; no update allowed.")
    if not any(c.get("type") == "Ready" and c.get("status") == "True"
               for c in worker.get("status", {}).get("conditions", [])):
        sys.exit("Worker is not confirmed ready; no update allowed.")
    revision = query("run", "revisions", "describe", current, f"--region={gateway_region}")
    digest = revision.get("status", {}).get("imageDigest", "")
    if (revision.get("metadata", {}).get("name") != current
            or not re.fullmatch(r"[^\s]+@sha256:[a-f0-9]{64}", digest)):
        sys.exit("Cannot verify the serving Gateway image digest; no update allowed.")
    require_idle_worker(worker_region, job)
    print(f"Rollback Gateway revision: {current}")
    print(f"Serving Gateway image digest: {digest}")
    print(f"Current Worker image reference: {image}")
    print("Worker ready; no active or unconfirmed executions.")
    print("Read-only preflight only. Registry availability and actual rollback remain to be verified.")


def oauth_activation_plan(apply=False, *, baseline=None):
    """Activate local revocation only from a reviewed, guard-only deployment.

    The default is read-only. All legacy revisions must already have been
    retired after a verified guard rollout; deleting them is a separate
    operator action. A guard-only revision is the subsequent rollback target.
    """
    try:
        release = json.loads(Path(__file__).with_name("cloud-release-status.json").read_text())
        checkpoint = json.loads(Path(baseline).read_text())
    except (OSError, TypeError, ValueError):
        sys.exit("OAuth activation requires a reviewed release and private recovery checkpoint.")
    review = release.get("oauth_activation_review", {})
    service, worker_region, job, image = selected_target()
    gateway_region = region(service)
    current = service.get("status", {}).get("latestReadyRevisionName")
    digest = review.get("guard_digest", "")
    primary = release.get("primary_verification", {})
    if (review.get("authorized") is not True or review.get("emulator_verified") is not True
            or not isinstance(review.get("ci_run"), int) or review["ci_run"] <= 0
            or review["ci_run"] != primary.get("ci_run")
            or not re.fullmatch(r"ghcr\.io/[^@]+@sha256:[a-f0-9]{64}", image)
            or review.get("image") != image or primary.get("image") != image
            or not current or review.get("guard_revision") != current
            or not re.fullmatch(r"[^\s]+@sha256:[a-f0-9]{64}", digest)):
        sys.exit("OAuth activation blocked: exact verified guard image, revision, digest and CI review required.")
    expected = {"phase": "verified_current_baseline", "project": PROJECT,
                "gateway": SERVICE, "worker": job, "gateway_region": gateway_region,
                "worker_region": worker_region, "gateway_revision": current, "image": image}
    if any(checkpoint.get(k) != v for k, v in expected.items()):
        sys.exit("OAuth activation blocked: recovery checkpoint does not match current guard revision.")
    containers = service["spec"]["template"]["spec"]["containers"]
    mode = [e for e in containers[0].get("env", []) if e.get("name") == "SCRIBEFLOW_OAUTH_LOCAL_REVOCATION"]
    if len(containers) != 1 or len(mode) > 1 or (mode and mode[0].get("value") != "0"):
        sys.exit("OAuth activation requires a guard-only Gateway (mode absent or 0).")
    rollout_plan((gateway_region, worker_region, job, image))
    revisions = query("run", "revisions", "list", f"--service={SERVICE}", f"--region={gateway_region}")
    if (not any(r.get("metadata", {}).get("name") == current for r in revisions)
            or any(r.get("status", {}).get("imageDigest") != digest for r in revisions)):
        sys.exit("OAuth activation blocked: retire all unguarded revisions after live guard verification.")
    # Recheck the target immediately before the only permitted mutation.
    fresh, fresh_region, fresh_job, fresh_image = selected_target()
    if (fresh_region, fresh_job, fresh_image) != (worker_region, job, image) or fresh.get("spec") != service.get("spec") or fresh.get("status", {}).get("traffic") != service.get("status", {}).get("traffic") or fresh.get("status", {}).get("latestReadyRevisionName") != current:
        sys.exit("OAuth activation blocked: deployment changed during preflight.")
    print(f"Verified guard-only revision {current}; all retained revisions use its guarded image.")
    print("Keep this revision as the rollback target. Never route traffic to an older unguarded image.")
    if apply:
        mutate("run", "services", "update", SERVICE, f"--region={gateway_region}",
               "--update-env-vars=SCRIBEFLOW_OAUTH_LOCAL_REVOCATION=1")
        print("Local OAuth revocation enabled; verify new revision, OAuth discovery and existing connections.")
    else:
        print("Dry run: no Cloud resources changed.")


def worker_grant_transition(stage, apply=False, *, baseline=None):
    """Three reviewed, independently verifiable steps; never auto-roll back."""
    mode_key = "SCRIBEFLOW_JOB_GRANT_MODE"
    deadline_key = "SCRIBEFLOW_JOB_GRANT_TRANSITION_UNTIL"
    try:
        release = json.loads(Path(__file__).with_name("cloud-release-status.json").read_text())
        checkpoint = json.loads(Path(baseline).read_text())
    except (OSError, TypeError, ValueError):
        sys.exit("Worker grant transition requires a reviewed release and recovery checkpoint.")
    candidate = release.get("worker_grant_candidate", {})
    review = release.get("worker_grant_transition_review", {})
    old, new = review.get("from_image", ""), review.get("to_image", "")
    ci = review.get("ci_run")
    deadline = review.get("deadline")
    immutable = r"ghcr\.io/[a-z0-9._/-]+@sha256:[a-f0-9]{64}"
    if (stage not in {"prepare", "switch", "enforce"}
            or review.get("authorized") is not True
            or candidate.get("ci_status") != "completed" or candidate.get("ci_conclusion") != "success"
            or any(candidate.get("ci_jobs", {}).get(k, {}).get("conclusion") != "success" for k in ("unittest", "firestore-emulator", "image"))
            or not isinstance(ci, int) or ci <= 0 or candidate.get("ci_run") != ci
            or candidate.get("image") != new or old == new
            or not re.fullmatch(immutable, old) or not re.fullmatch(immutable, new)
            or release.get("primary_verification", {}).get("image") != old
            or type(deadline) is not int or deadline <= 0):
        sys.exit("Worker grant transition blocked: exact reviewed CI and immutable image pair required.")
    if stage != "enforce" and not 60 < deadline - time.time() <= 1800:
        sys.exit("Worker grant transition blocked: deadline must be within 30 minutes with time remaining.")

    service, worker_region, job, gateway_image = selected_target()
    gateway_region = region(service)
    status = service.get("status", {})
    current = status.get("latestReadyRevisionName")
    traffic = status.get("traffic", [])
    if (not current or len(traffic) != 1 or traffic[0].get("revisionName") != current
            or traffic[0].get("percent") != 100 or traffic[0].get("tag")
            or status.get("latestCreatedRevisionName", current) != current):
        sys.exit("Worker grant transition blocked: Gateway must have one fully ready untagged traffic target.")
    containers = service["spec"]["template"]["spec"]["containers"]
    if len(containers) != 1 or [e.get("value") for e in containers[0].get("env", []) if e.get("name") == "SCRIBEFLOW_OAUTH_LOCAL_REVOCATION"] != ["1"]:
        sys.exit("Worker grant transition blocked: active OAuth revocation must be preserved.")
    expected = {"phase": "verified_current_baseline", "project": PROJECT, "gateway": SERVICE,
                "worker": job, "gateway_region": gateway_region, "worker_region": worker_region,
                "gateway_revision": review.get("from_revision"), "image": old,
                "oauth_revocation_mode": "1", "gateway_digest": review.get("from_digest")}
    if (not re.fullmatch(r"[^\s]+@sha256:[a-f0-9]{64}", str(review.get("from_digest", "")))
            or not review.get("from_revision") or any(checkpoint.get(k) != v for k, v in expected.items())):
        sys.exit("Worker grant transition blocked: original verified recovery checkpoint mismatch.")

    worker = query("run", "jobs", "describe", job, f"--region={worker_region}")
    ws = worker_spec(worker)
    if (len(ws["containers"]) != 1 or not any(c.get("type") == "Ready" and c.get("status") == "True"
            for c in worker.get("status", {}).get("conditions", []))):
        sys.exit("Worker grant transition blocked: Worker is not ready.")
    wc = ws["containers"][0]
    env = {e["name"]: e.get("value") for e in wc.get("env", [])}
    expected_gateway = new if stage == "enforce" else old
    expected_worker = old if stage == "prepare" else new
    if gateway_image != expected_gateway or wc.get("image") != expected_worker:
        sys.exit("Worker grant transition blocked: image pair does not match requested stage.")
    if stage == "prepare":
        if mode_key in env or deadline_key in env:
            sys.exit("Worker grant transition blocked: unexpected existing transition settings.")
    elif (env.get(mode_key) != "transition" or env.get(deadline_key) != str(deadline)):
        sys.exit("Worker grant transition blocked: exact temporary settings required.")
    revision = query("run", "revisions", "describe", current, f"--region={gateway_region}")
    digest = revision.get("status", {}).get("imageDigest", "")
    if revision.get("metadata", {}).get("name") != current:
        sys.exit("Worker grant transition blocked: unexpected Gateway revision metadata.")
    if stage == "enforce":
        live = review.get("verified_gateway", {})
        if (live.get("revision") != current or live.get("digest") != digest
                or not re.fullmatch(r"[^\s]+@sha256:[a-f0-9]{64}", digest)
                or live.get("profile_history_verified") is not True or live.get("oauth_verified") is not True):
            sys.exit("Worker grant transition blocked: verify the new live Gateway before strict enforcement.")
    elif current != review["from_revision"] or digest != review["from_digest"]:
        sys.exit("Worker grant transition blocked: original Gateway revision changed.")
    require_idle_worker(worker_region, job)
    fresh, fr, fj, fi = selected_target()
    fresh_worker = query("run", "jobs", "describe", job, f"--region={worker_region}")
    if ((fr, fj, fi) != (worker_region, job, gateway_image) or fresh.get("spec") != service.get("spec")
            or fresh.get("status", {}).get("traffic") != traffic
            or fresh.get("status", {}).get("latestReadyRevisionName") != current
            or fresh.get("status", {}).get("latestCreatedRevisionName", current) != current
            or fresh_worker.get("spec") != worker.get("spec")):
        sys.exit("Worker grant transition blocked: deployment changed during preflight.")
    if stage != "enforce" and not 60 < deadline - time.time() <= 1800:
        sys.exit("Worker grant transition blocked: deadline changed or too little time remains.")
    print(f"Worker grant transition: {stage}; verified image pair and idle Worker.")
    if not apply:
        print("Dry run: no Cloud resources changed.")
        return
    if stage == "prepare":
        mutate("run", "jobs", "update", job, f"--region={worker_region}", f"--image={new}",
               f"--update-env-vars={mode_key}=transition,{deadline_key}={deadline}")
    elif stage == "switch":
        mutate("run", "services", "update", SERVICE, f"--region={gateway_region}", f"--image={new}")
    else:
        mutate("run", "jobs", "update", job, f"--region={worker_region}",
               f"--remove-env-vars={mode_key},{deadline_key}")
    print("Stage applied; verify current settings and readiness before proceeding. No automatic rollback.")


def native_profile_config():
    """Validate the operator-selected, existing private profile store."""
    bucket = os.environ.get("SCRIBEFLOW_PROFILE_BUCKET", "")
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]", bucket):
        sys.exit("Set SCRIBEFLOW_PROFILE_BUCKET to the dedicated existing profile bucket name.")
    # Reuse the runtime parser, without importing or opening credential files.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from scribeflow.cloud_transfer import configured_native_profiles
    try:
        if os.environ.get("SCRIBEFLOW_REMOTE_TRANSFER") != "official-cli":
            raise ValueError
        profiles = configured_native_profiles()
    except ValueError:
        sys.exit("Set SCRIBEFLOW_REMOTE_TRANSFER=official-cli and a valid SCRIBEFLOW_GWSCLI_PROFILES mapping.")
    if not profiles:
        sys.exit("At least one authorized native CLI profile is required.")
    owned = query("storage", "buckets", "list")
    if not any(b.get("name") == bucket for b in owned):
        sys.exit("Profile bucket must belong to the selected Cloud project.")
    metadata = query("storage", "buckets", "describe", "gs://" + bucket)
    if (metadata.get("name") != bucket
            or metadata.get("uniform_bucket_level_access") is not True
            or metadata.get("public_access_prevention") != "enforced"):
        sys.exit("Profile bucket must enforce uniform access and public access prevention.")
    print(f"Private profile bucket: {bucket}")
    print(f"Configured native profile count: {len(profiles)}")
    print("No credentials or profile contents read.")
    return profiles


def native_migration_plan():
    """Read-only prerequisite check for an explicit incompatible upgrade."""
    profiles = native_profile_config()
    service, worker_region, job, image = selected_target()
    container = service["spec"]["template"]["spec"]["containers"][0]
    env = {v["name"]: v.get("value", "") for v in container.get("env", [])}
    additional = len(set(env.get("SCRIBEFLOW_GOOGLE_ADDITIONAL_EMAILS", "").split()))
    print(f"Existing allowed accounts: {1 + additional}; enrolled profile count: {len(profiles)}")
    if len(profiles) < 1 + additional:
        print("Existing account coverage is incomplete: large files need a separately authorized profile for each account.")
    worker = query("run", "jobs", "describe", job, f"--region={worker_region}")
    spec = worker["spec"]["template"]["spec"]["template"]["spec"]
    print("Existing Worker volume count:", len(spec.get("volumes", [])))
    rollout_plan()
    print("Migration settings: existing /profile bucket mount, 10 GiB /scratch,")
    print("matching native profile maps, scoped bucket objectUser and Job run.viewer.")
    print("Preserve the existing MCP URL and OAuth seed; use the reviewed agent OAuth client.")
    print("No service, job, IAM or credential changes made.")


def profile_buckets(spec):
    return {v["csi"]["volumeAttributes"]["bucketName"]
            for v in spec.get("volumes", [])
            if v.get("csi", {}).get("volumeAttributes", {}).get("bucketName")}


def worker_spec(worker):
    spec = worker["spec"]["template"]["spec"]
    return spec.get("template", {}).get("spec", spec)


def native_bucket(spec):
    container = spec["containers"][0]
    env = {item["name"]: item.get("value") for item in container.get("env", [])}
    if env.get("SCRIBEFLOW_REMOTE_TRANSFER") != "official-cli":
        return None
    mounts = {m["name"] for m in container.get("volumeMounts", [])
              if m.get("mountPath") == "/profile"}
    buckets = {v["csi"]["volumeAttributes"]["bucketName"]
               for v in spec.get("volumes", []) if v["name"] in mounts
               and v.get("csi", {}).get("volumeAttributes", {}).get("bucketName")}
    if len(buckets) != 1:
        sys.exit("Native profile mount is ambiguous; inspect before uninstalling.")
    return buckets.pop()


def inventory():
    # All regions: uninstall must find leftover jobs even after a Gateway is gone.
    routes = set()
    rows = []
    for service in gateways():
        worker_region, job, image = gateway_route(service)
        routes.add((worker_region, job))
        rows.append(("gateway", region(service), SERVICE, image,
                     service.get("status", {}).get("latestReadyRevisionName", ""),
                     worker_region, job))
    workers = query("run", "jobs", "list")
    native_buckets = set()
    owned_workers = set()
    for worker in workers:
        name = worker["metadata"]["name"]
        location = region(worker)
        if name != JOB and (location, name) not in routes:
            continue
        spec = worker_spec(worker)
        container = spec["containers"][0]
        secret = next((
            item.get("valueFrom", {}).get("secretKeyRef", {}).get("name", "")
            for item in container.get("env", []) if item["name"] == "OPENAI_API_KEY"
        ), "")
        # A manually routed custom Job is removable only if it uses the
        # dedicated ScribeFlow worker account. Standard names are reserved.
        owned = name == JOB or spec.get("serviceAccountName") == (
            f"scribeflow-worker@{PROJECT}.iam.gserviceaccount.com"
        )
        rows.append(("worker" if owned else "external-worker", location,
                     name, container["image"], secret if owned else ""))
        if owned:
            owned_workers.add((location, name))
            if bucket := native_bucket(spec):
                native_buckets.add(bucket)
    # The installation contract requires a dedicated profile bucket. An
    # explicit bucket also permits resuming after a Worker was already removed.
    explicit_bucket = os.environ.get("SCRIBEFLOW_PROFILE_BUCKET")
    if explicit_bucket:
        if native_buckets and explicit_bucket not in native_buckets:
            sys.exit("Explicit profile bucket differs from the Worker mount.")
        native_buckets.add(explicit_bucket)
    if native_buckets:
        owned_buckets = {b["name"] for b in query("storage", "buckets", "list")}
        if not native_buckets <= owned_buckets:
            sys.exit("Profile bucket must belong to the selected Cloud project.")
        other_mounts = set()
        for worker in workers:
            if (region(worker), worker["metadata"]["name"]) not in owned_workers:
                other_mounts.update(profile_buckets(worker_spec(worker)))
        for service in query("run", "services", "list"):
            if service["metadata"]["name"] != SERVICE:
                other_mounts.update(profile_buckets(service["spec"]["template"]["spec"]))
        if native_buckets & other_mounts:
            sys.exit("Profile bucket is also mounted by another service or job; remove its ScribeFlow profiles separately.")
        rows.extend(("profile", "storage", bucket) for bucket in sorted(native_buckets))
    # Standard GHCR installations need not enable Artifact Registry at all.
    # Do not trigger API activation during a read-only inventory.
    enabled = query("services", "list", "--enabled",
                    "--filter=config.name=artifactregistry.googleapis.com")
    if any(s.get("config", {}).get("name") == "artifactregistry.googleapis.com"
           for s in enabled):
        for repo in query("artifacts", "repositories", "list", "--location=all"):
            parts = repo["name"].split("/")
            if parts[-1] == REPOSITORY:
                rows.append(("registry", parts[-3], REPOSITORY))
    for row in sorted(rows):
        print("|".join(row))


# Expiry-bearing SDK collections and ScribeFlow's own operation/result records.
TTL_FIELDS = {
    "scribeflow_job_claims": "expires_at",
    "mcp-authorization-codes": "delete_at",
    "mcp-consent-csrf-tokens": "delete_at",
    "mcp-jti-mappings": "delete_at",
    "mcp-oauth-transactions": "delete_at",
    "mcp-refresh-tokens": "delete_at",
    "mcp-upstream-tokens": "delete_at",
    "mcp-rotated-refresh-tokens": "delete_at",
}


def mutate(*args):
    subprocess.run(["gcloud", *args, f"--project={PROJECT}", "--quiet"], check=True)


def retention():
    """Configure platform TTL once; no periodic application sweeper."""
    existing = query("firestore", "fields", "ttls", "list", "--database=scribeflow-oauth")
    configured = {field["name"].split("/collectionGroups/")[-1] for field in existing
                  if field.get("ttlConfig", {}).get("state") in {"ACTIVE", "CREATING"}}
    for collection, field in TTL_FIELDS.items():
        if f"{collection}/fields/{field}" not in configured:
            mutate("firestore", "fields", "ttls", "update", field,
                   f"--collection-group={collection}", "--database=scribeflow-oauth",
                   "--enable-ttl", "--async")
    print("Native Firestore TTL configured; activation/deletion is asynchronous.")


def require_idle_worker(location, job):
    """Never remove shared application state while a worker can still use it."""
    executions = query("run", "jobs", "executions", "list", f"--job={job}", f"--region={location}")
    if not isinstance(executions, list) or any(not isinstance(e, dict) or
            not isinstance(e.get("status"), dict) or
            not e["status"].get("completionTime") for e in executions):
        sys.exit(f"Worker {job} ({location}) has active or unconfirmed executions; shared data retained.")


def disconnect_all(apply=False):
    """Explicit full-account reset for a dedicated single-owner deployment.

    The operator first disconnects all hosts and revokes the Google account's
    grant. Leave the Gateway private until a fresh native login and connection.
    Never revoke a shared upstream Google grant for one host implicitly.
    """
    service, worker_region, job, image = selected_target()
    gateway_region = region(service)
    spec = service["spec"]["template"]["spec"]
    env = {e["name"]: e.get("value", "") for e in spec["containers"][0].get("env", [])}
    if not env.get("SCRIBEFLOW_GOOGLE_EMAIL") or env.get("SCRIBEFLOW_GOOGLE_ADDITIONAL_EMAILS", "").strip():
        sys.exit("Full-account reset requires an explicitly single-owner deployment.")
    if os.environ.get("SCRIBEFLOW_PROFILE_BUCKET"):
        sys.exit("Disconnect uses the deployed profile mount, not an override.")
    worker = query("run", "jobs", "describe", job, f"--region={worker_region}")
    ws = worker_spec(worker)
    if (ws.get("serviceAccountName") != f"scribeflow-worker@{PROJECT}.iam.gserviceaccount.com"
            or spec.get("serviceAccountName") != f"scribeflow-gateway@{PROJECT}.iam.gserviceaccount.com"
            or ws["containers"][0]["image"] != image):
        sys.exit("Unexpected deployment identity or incompatible images.")
    bucket = native_bucket(ws)
    if bucket is not None:
        profile_map = json.loads(env.get("SCRIBEFLOW_GWSCLI_PROFILES") or "{}")
        if not isinstance(profile_map, dict) or len(profile_map) != 1:
            sys.exit("Full-account reset requires one enrolled profile.")
        if not any(b["name"] == bucket for b in query("storage", "buckets", "list")):
            sys.exit("Profile bucket must belong to the selected project.")
        metadata = query("storage", "buckets", "describe", "gs://" + bucket)
        if (metadata.get("name") != bucket or not metadata.get("uniform_bucket_level_access")
                or metadata.get("public_access_prevention") != "enforced"
                or int(metadata.get("soft_delete_policy", {}).get("retentionDurationSeconds", -1)) != 0):
            sys.exit("Profile bucket must be private with soft delete disabled for immediate reset.")
        for other in query("run", "services", "list"):
            if (region(other), other["metadata"]["name"]) != (gateway_region, SERVICE):
                if bucket in profile_buckets(other["spec"]["template"]["spec"]):
                    sys.exit("Profile bucket is shared by another service.")
        for other in query("run", "jobs", "list"):
            if (region(other), other["metadata"]["name"]) != (worker_region, job):
                if bucket in profile_buckets(worker_spec(other)):
                    sys.exit("Profile bucket is shared by another job.")
    require_idle_worker(worker_region, job)
    print("Account-wide reset only: disconnect ALL hosts and revoke the Google account grant first.")
    print(f"Keep {SERVICE}, {job}, app configuration, dedicated DB and profile bucket.")
    print("Remove all documents in the app-only scribeflow-oauth database, including old OAuth namespaces; remove completed execution records.")
    if bucket:
        print(f"Remove all object versions inside dedicated gs://{bucket}; keep the bucket.")
    print("Keep the Gateway private until the account is enrolled again. No Drive files are modified.")
    if not apply:
        print("Dry-run only. Use disconnect-all --apply --google-grant-revoked after the actual user revocation.")
        return
    mutate("run", "services", "update", SERVICE, f"--region={gateway_region}", "--ingress=internal")
    require_idle_worker(worker_region, job)
    # All known clients have been disconnected and their Google grant revoked.
    # Delete finished execution overrides containing encrypted job credentials.
    for execution in query("run", "jobs", "executions", "list", f"--job={job}", f"--region={worker_region}"):
        if not execution.get("status", {}).get("completionTime"):
            sys.exit("Execution became active; Gateway remains private.")
        mutate("run", "jobs", "executions", "delete", execution["metadata"]["name"], f"--region={worker_region}")
    mutate("firestore", "bulk-delete", "--database=scribeflow-oauth")
    if bucket:
        # List metadata only, never read profile contents. Avoid rm's
        # no-match failure on an already empty store.
        objects = subprocess.check_output(
            ["gcloud", "storage", "ls", "--recursive", "--all-versions", "gs://" + bucket + "/",
             f"--project={PROJECT}"], text=True)
        if any(line.startswith("gs://") and not line.endswith(":") for line in objects.splitlines()):
            mutate("storage", "rm", "--all-versions", "gs://" + bucket + "/**")
    print("Dedicated account state reset. Gateway remains private; re-enroll before reopening.")


def prune(apply=False, *, baseline=None, verified_revision=None, keep_revisions=(), registry=False):
    """Prune only after live verification and preservation of rollback anchors."""
    service, worker_region, job, image = selected_target()
    gateway_region = region(service)
    worker = query("run", "jobs", "describe", job, f"--region={worker_region}")
    spec = worker["spec"]["template"]["spec"]["template"]["spec"]
    if spec["containers"][0]["image"] != image:
        sys.exit("Gateway/Worker image mismatch: no resources deleted.")
    status = service.get("status", {})
    current = status.get("latestReadyRevisionName")
    traffic = status.get("traffic", [])
    if not current or not any(t.get("revisionName") == current and t.get("percent") == 100 for t in traffic):
        sys.exit("Gateway has not completed deployment to one current revision.")
    protected = {t.get("revisionName") for t in traffic if t.get("percent", 0) or t.get("tag")}
    protected.add(current)
    executions = query("run", "jobs", "executions", "list", f"--job={job}", f"--region={worker_region}")
    if any(not e.get("status", {}).get("completionTime") for e in executions):
        sys.exit("Transcription is active; finish it before pruning release artifacts.")
    revisions = query("run", "revisions", "list", f"--service={SERVICE}", f"--region={gateway_region}")
    by_name = {r["metadata"]["name"]: r for r in revisions}
    baseline_image = None
    if baseline:
        checkpoint = json.loads(Path(baseline).read_text())
        if (checkpoint.get("phase") != "verified_current_baseline"
                or checkpoint.get("project") != PROJECT
                or checkpoint.get("gateway") != SERVICE
                or checkpoint.get("worker") != job
                or checkpoint.get("gateway_region") != gateway_region
                or checkpoint.get("worker_region") != worker_region):
            sys.exit("Recovery checkpoint does not describe the selected deployment.")
        baseline_revision = checkpoint.get("gateway_revision")
        baseline_image = checkpoint.get("image")
        if not baseline_revision or not re.fullmatch(r"ghcr\.io/[^@]+@sha256:[a-f0-9]{64}", baseline_image or ""):
            sys.exit("Recovery checkpoint must contain an immutable image and revision.")
        protected.add(baseline_revision)
    protected.update(keep_revisions)
    if not protected <= set(by_name):
        sys.exit("A protected revision is missing; no resources deleted.")
    # A valid checkpoint and the operator's exact verified revision are
    # required before removing any rollback revision. Otherwise retain all.
    if not baseline or verified_revision != current:
        protected.update(by_name)
        print("No matching verified revision and recovery checkpoint; retaining all Gateway revisions.")
    cutoff = datetime.now(timezone.utc) - timedelta(days=7)
    targets = [
        ("revision", r["metadata"]["name"], gateway_region)
        for r in revisions if r["metadata"]["name"] not in protected
    ]
    targets.extend(
        ("execution", e["metadata"]["name"], worker_region)
        for e in executions if datetime.fromisoformat(
            e["status"]["completionTime"].replace("Z", "+00:00")) < cutoff
    )
    registry_args = None
    if registry:
        if apply and (not baseline or verified_revision != current):
            sys.exit("Registry deletion requires the verified current revision and recovery checkpoint.")
        match = re.fullmatch(r"ghcr\.io/([^/@]+/[^/@]+)@(sha256:[a-f0-9]{64})", image)
        if not match:
            sys.exit("Registry pruning requires the deployed immutable GHCR image.")
        repository, live_digest = match.groups()
        digests = {live_digest}
        if baseline_image:
            if not baseline_image.startswith("ghcr.io/" + repository + "@"):
                sys.exit("Recovery image belongs to a different repository.")
            digests.add(baseline_image.rsplit("@", 1)[1])
        for name in protected:
            rev = by_name[name]
            reference = rev.get("status", {}).get("imageDigest") or rev["spec"]["containers"][0]["image"]
            if not re.fullmatch(r".+@sha256:[a-f0-9]{64}", reference):
                sys.exit("Cannot identify a protected revision's manifest.")
            if f"/ghcr.io/{repository}@" not in reference and not reference.startswith("ghcr.io/" + repository + "@"):
                sys.exit("Protected revision references another registry; inspect it before pruning.")
            digests.add(reference.rsplit("@", 1)[1])
        registry_args = [sys.executable, str(Path(__file__).with_name("prune-ghcr.py")), "--repo", repository]
        for digest in sorted(digests):
            registry_args.extend(["--keep-digest", digest])
        # Verify all preserved registry dependencies before touching Cloud Run.
        subprocess.run(registry_args, check=True)
    print(f"Keeping Gateway revisions {sorted(protected)} and Worker image {image}.")
    for kind, name, location in targets:
        print(f"{'Deleting' if apply else 'Would delete'} {kind} {name} ({location})", flush=True)
        if apply:
            args = ("run", "revisions", "delete") if kind == "revision" else ("run", "jobs", "executions", "delete")
            mutate(*args, name, f"--region={location}")
    if apply and registry_args:
        # Don't prune a registry build until the Cloud revision is absent.
        fresh, fresh_region, fresh_job, fresh_image = selected_target()
        if (fresh_region, fresh_job, fresh_image) != (worker_region, job, image):
            sys.exit("Deployment changed during cleanup; registry left intact.")
        fresh_names = {r["metadata"]["name"] for r in query(
            "run", "revisions", "list", f"--service={SERVICE}", f"--region={gateway_region}")}
        if fresh_names != protected:
            sys.exit("Revision inventory changed; registry left intact.")
        subprocess.run([*registry_args, "--apply"], check=True)
    print(f"{len(targets)} obsolete Cloud resources {'removed' if apply else 'identified'}.")


if __name__ == "__main__":
    if sys.argv[1:] == ["release-gate"]:
        release_gate()
    elif len(sys.argv) == 4 and sys.argv[1] == "primary-update-gate":
        release_gate(sys.argv[2:])
    elif sys.argv[1:] == ["target"]:
        target()
    elif sys.argv[1:] == ["rollout-plan"]:
        rollout_plan()
    elif len(sys.argv) == 6 and sys.argv[1] == "rollout-check":
        rollout_plan(sys.argv[2:])
    elif len(sys.argv) >= 2 and sys.argv[1] == "oauth-activate":
        parser = argparse.ArgumentParser(description="Activate reviewed local OAuth revocation; default dry run.")
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--baseline", required=True)
        options = parser.parse_args(sys.argv[2:])
        oauth_activation_plan(options.apply, baseline=options.baseline)
    elif len(sys.argv) >= 2 and sys.argv[1] == "worker-grant-transition":
        parser = argparse.ArgumentParser(description="Migrate encrypted job envelopes in reviewed stages; default dry run.")
        parser.add_argument("stage", choices=("prepare", "switch", "enforce"))
        parser.add_argument("--baseline", required=True)
        parser.add_argument("--apply", action="store_true")
        options = parser.parse_args(sys.argv[2:])
        worker_grant_transition(options.stage, options.apply, baseline=options.baseline)
    elif sys.argv[1:] == ["native-profile-config"]:
        native_profile_config()
    elif sys.argv[1:] == ["native-migration-plan"]:
        native_migration_plan()
    elif sys.argv[1:] == ["inventory"]:
        inventory()
    elif sys.argv[1:] == ["retention"]:
        retention()
    elif len(sys.argv) == 4 and sys.argv[1] == "require-idle-worker":
        require_idle_worker(sys.argv[2], sys.argv[3])
    elif sys.argv[1:] == ["disconnect-all"]:
        disconnect_all()
    elif sys.argv[1:] == ["disconnect-all", "--apply", "--google-grant-revoked"]:
        disconnect_all(True)
    elif len(sys.argv) >= 2 and sys.argv[1] == "prune":
        parser = argparse.ArgumentParser(description="Remove obsolete release resources; default is dry run.")
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--registry", action="store_true")
        parser.add_argument("--baseline")
        parser.add_argument("--verified-revision")
        parser.add_argument("--keep-revision", action="append", default=[])
        options = parser.parse_args(sys.argv[2:])
        prune(options.apply, baseline=options.baseline,
              verified_revision=options.verified_revision,
              keep_revisions=options.keep_revision, registry=options.registry)
    else:
        sys.exit("Usage: cloud-run-resources.py release-gate|primary-update-gate CURRENT_IMAGE TARGET_IMAGE|target|rollout-plan|rollout-check GATEWAY_REGION WORKER_REGION JOB IMAGE|oauth-activate --baseline PATH [--apply]|worker-grant-transition prepare|switch|enforce --baseline PATH [--apply]|native-profile-config|native-migration-plan|inventory|retention|require-idle-worker REGION JOB|disconnect-all [--apply --google-grant-revoked]|prune [--apply] [--registry] [--baseline PATH --verified-revision NAME --keep-revision NAME]")
