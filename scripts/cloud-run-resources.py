"""Discover deployed ScribeFlow resources using gcloud; never read secret payloads."""

import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

SERVICE = "scribeflow-mcp"
JOB = "scribeflow-transcribe"
REPOSITORY = "scribeflow"
PROJECT = os.environ["GCP_PROJECT"]


def release_gate():
    """Do not allow an incomplete migration candidate to mutate production."""
    try:
        status = json.loads(Path(__file__).with_name("cloud-release-status.json").read_text())
    except (OSError, ValueError):
        sys.exit("Production release status is missing or invalid; no deployment allowed.")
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
    for worker in query("run", "jobs", "list"):
        name = worker["metadata"]["name"]
        location = region(worker)
        if name != JOB and (location, name) not in routes:
            continue
        spec = worker["spec"]["template"]["spec"]
        spec = spec.get("template", {}).get("spec", spec)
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


def prune(apply=False):
    """Remove only unreferenced revisions and expired completed executions."""
    services = gateways()
    if len(services) != 1:
        sys.exit("Pruning requires one verified Gateway deployment.")
    service = services[0]
    gateway_region = region(service)
    worker_region, job, image = gateway_route(service)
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
    print(f"Keeping current Gateway {current} and Worker image {image}.")
    for kind, name, location in targets:
        print(f"{'Deleting' if apply else 'Would delete'} {kind} {name} ({location})", flush=True)
        if apply:
            args = ("run", "revisions", "delete") if kind == "revision" else ("run", "jobs", "executions", "delete")
            mutate(*args, name, f"--region={location}")
    print(f"{len(targets)} obsolete resources {'removed' if apply else 'identified'}.")




if __name__ == "__main__":
    if sys.argv[1:] == ["release-gate"]:
        release_gate()
    elif sys.argv[1:] == ["target"]:
        target()
    elif sys.argv[1:] == ["rollout-plan"]:
        rollout_plan()
    elif len(sys.argv) == 6 and sys.argv[1] == "rollout-check":
        rollout_plan(sys.argv[2:])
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
    elif sys.argv[1:] in (["prune"], ["prune", "--apply"]):
        prune("--apply" in sys.argv)
    else:
        sys.exit("Usage: cloud-run-resources.py release-gate|target|rollout-plan|rollout-check GATEWAY_REGION WORKER_REGION JOB IMAGE|native-profile-config|native-migration-plan|inventory|retention|require-idle-worker REGION JOB|prune [--apply]")
