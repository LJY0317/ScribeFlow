"""Deployment helpers use mock commands; no real Cloud resources are changed."""

import json
import importlib.util
import shutil
from unittest.mock import patch
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
IMAGE = "ghcr.io/example/scribeflow:sha-" + "a" * 40


class CloudDeploymentTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.scripts = self.root / "scripts"
        shutil.copytree(SCRIPTS, self.scripts)
        self.release_status = self.scripts / "cloud-release-status.json"
        self.release_status.write_text(json.dumps({"production_ready": True, "blockers": []}))
        self.calls = self.root / "calls"
        self.service = {
            "metadata": {"name": "scribeflow-mcp", "labels": {"cloud.googleapis.com/location": "asia-northeast3"}},
            "status": {"latestReadyRevisionName": "current", "traffic": [{"revisionName": "current", "percent": 100}]},
            "spec": {"template": {"spec": {"containers": [{
                "image": "old-gateway",
                "env": [
                    {"name": "SCRIBEFLOW_REGION", "value": "us-central1"},
                    {"name": "SCRIBEFLOW_JOB", "value": "scribeflow-transcribe"},
                    {"name": "SCRIBEFLOW_GOOGLE_ADDITIONAL_EMAILS", "value": "private@example.org"},
                    {"name": "SCRIBEFLOW_GOOGLE_CLIENT_SECRET", "valueFrom": {"secretKeyRef": {"name": "private-secret"}}},
                ],
            }]}}},
        }
        self.fixture = self.root / "services.json"
        self.fixture.write_text(json.dumps([self.service]))
        self.workers = self.root / "jobs.json"
        self.workers.write_text(json.dumps([
            self.worker("scribeflow-transcribe", "us-central1"),
            self.worker("scribeflow-transcribe", "asia-northeast1"),
            self.worker("another-job", "asia-northeast3"),
        ]))
        self.repositories = self.root / "repositories.json"
        self.repositories.write_text(json.dumps([
            {"name": "projects/example-project/locations/us-central1/repositories/scribeflow"},
            {"name": "projects/example-project/locations/asia-northeast3/repositories/another-repo"},
        ]))
        stub = self.root / "gcloud"
        stub.write_text(
            """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_CLOUD_LOG"
case "$1 $2 $3" in
    "run services list")
        case "$*" in
            *--format=json*) cat "$FAKE_SERVICES" ;;
            *) printf '%s' "${FAKE_EXISTING_SERVICE:-}" ;;
        esac ;;
    "run jobs list")
        case "$*" in
            *--format=json*)
                if [ "${FAKE_INVENTORY_FAILURE:-}" = 1 ]; then exit 8; fi
                cat "$FAKE_JOBS" ;;
            *) printf '%s' "${FAKE_EXISTING_JOB:-}" ;;
        esac ;;
    "run jobs executions")
        if [ "${FAKE_EXECUTION_QUERY_FAILURE:-}" = 1 ]; then exit 8; fi
        if [ "${FAKE_ACTIVE_EXECUTION:-}" = 1 ]; then
            echo '[{"status":{}}]'
        elif [ "${FAKE_RACING_EXECUTION:-}" = 1 ] && grep -q '^run services delete ' "$FAKE_CLOUD_LOG"; then
            echo '[{"status":{}}]'
        else
            echo '[{"status":{"completionTime":"2026-01-01T00:00:00Z"}}]'
        fi ;;
    "services list --enabled")
        if [ "${FAKE_REGISTRY_ENABLED:-}" = 1 ]; then
            echo '[{"config":{"name":"artifactregistry.googleapis.com"}}]'
        else
            echo '[]'
        fi ;;
    "artifacts repositories list") cat "$FAKE_REPOSITORIES" ;;
    "storage buckets list") echo '[{"name":"example-profile"}]' ;;
    "storage rm --recursive") : ;;
    "artifacts docker images"|"artifacts repositories list-cleanup-policies") echo '[]' ;;
    "logging buckets describe") echo 'retentionDays: 30' ;;
    "run services delete"|"run jobs delete")
        if [ "${FAKE_DELETE_FAILURE:-}" = 1 ] && [ "$2" = jobs ]; then exit 7; fi ;;
    "artifacts repositories delete"|"projects remove-iam-policy-binding "*|"secrets remove-iam-policy-binding "*|    "iam service-accounts describe"|"iam service-accounts delete"|    "secrets describe "*|"secrets delete "*|"firestore databases describe"|"firestore databases delete") : ;;
    "run jobs describe")
        case "$*" in
            *--format=json*)
                if [ "${FAKE_WORKER_MISMATCH:-}" = 1 ]; then image=old-worker; else image=old-gateway; fi
                printf '{"spec":{"template":{"spec":{"template":{"spec":{"containers":[{"image":"%s"}]}}}}},"status":{"conditions":[{"type":"Ready","status":"True"}]}}\n' "$image" ;;
            *) echo old-worker ;;
        esac ;;
    "run revisions describe")
        echo '{"metadata":{"name":"current"},"status":{"imageDigest":"ghcr.io/example/scribeflow@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}}' ;;
    "run jobs update"|"run services update"|"services enable "*) : ;;
    *) echo "Unexpected command: $*" >&2; exit 9 ;;
esac
"""
        )
        stub.chmod(0o755)

    @staticmethod
    def worker(name, location):
        return {
            "metadata": {"name": name, "labels": {"cloud.googleapis.com/location": location}},
            "spec": {"template": {"spec": {"template": {"spec": {
                "serviceAccountName": "scribeflow-worker@example-project.iam.gserviceaccount.com",
                "containers": [{
                    "image": "old-worker",
                    "env": [{"name": "OPENAI_API_KEY", "valueFrom": {
                        "secretKeyRef": {"name": "existing-user-key"}
                    }}],
                }],
            }}}}},
        }

    def run_script(self, script="update-cloud-run.sh", *args, **overrides):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("SCRIBEFLOW_") and k != "OPENAI_BASE_URL"}
        env.update({
            "PATH": str(self.root) + os.pathsep + os.environ["PATH"],
            "FAKE_CLOUD_LOG": str(self.calls),
            "FAKE_SERVICES": str(self.fixture),
            "FAKE_JOBS": str(self.workers),
            "FAKE_REPOSITORIES": str(self.repositories),
            "GCP_PROJECT": "example-project",
            "SCRIBEFLOW_IMAGE": IMAGE,
        })
        env.update(overrides)
        self.calls.unlink(missing_ok=True)
        result = subprocess.run(["bash", str(self.scripts / script), *args],
                                env=env, capture_output=True, text=True, timeout=20)
        calls = self.calls.read_text().splitlines() if self.calls.exists() else []
        return result, calls

    def test_incomplete_release_blocks_production_writes_but_not_dry_run(self):
        self.release_status.write_text(json.dumps({"production_ready": False, "blockers": ["unverified transfer"]}))
        for script in ("update-cloud-run.sh", "deploy-cloud-run.sh"):
            result, calls = self.run_script(script)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Production release blocked", result.stderr)
            self.assertFalse(any(" update " in c or " deploy " in c or "services enable" in c for c in calls))
        result, calls = self.run_script("update-cloud-run.sh", "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(" update " in c or " deploy " in c for c in calls))

    def test_reviewed_primary_update_requires_exact_immutable_pair(self):
        previous = "ghcr.io/example/scribeflow@sha256:" + "a" * 64
        candidate = "ghcr.io/example/scribeflow@sha256:" + "b" * 64
        self.release_status.write_text(json.dumps({
            "production_ready": False, "blockers": ["pending full release"],
            "primary_verification": {"image": previous},
            "compatible_primary_update": {
                "from_image": previous, "to_image": candidate,
                "authorized": True, "ci_run": 123,
            },
        }))
        command = ["python3", str(self.scripts / "cloud-run-resources.py")]
        env = {**os.environ, "GCP_PROJECT": "example-project"}
        for args, allowed in (
            (["primary-update-gate", previous, candidate], True),
            (["primary-update-gate", candidate, previous], False),
            (["primary-update-gate", previous, IMAGE], False),
            (["release-gate"], False),
        ):
            with self.subTest(args=args):
                result = subprocess.run(command + args, env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode == 0, allowed, result.stderr)

    def test_missing_release_status_fails_closed(self):
        self.release_status.unlink()
        result, calls = self.run_script("deploy-cloud-run.sh")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("missing or invalid", result.stderr)
        self.assertEqual(calls, [])

    def test_oauth_activation_requires_guarded_inventory_and_exact_checkpoint(self):
        with patch.dict(os.environ, {"GCP_PROJECT": "example-project"}):
            spec = importlib.util.spec_from_file_location("activation_resources", self.scripts / "cloud-run-resources.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        image = "ghcr.io/example/scribeflow@sha256:" + "b" * 64
        digest = "cache.example/ghcr.io/example/scribeflow@sha256:" + "c" * 64
        self.service["spec"]["template"]["spec"]["containers"][0]["image"] = image
        target = (self.service, "us-central1", "scribeflow-transcribe", image)
        baseline = self.root / "checkpoint.json"
        checkpoint = {"phase":"verified_current_baseline", "project":"example-project", "gateway":"scribeflow-mcp",
                      "worker":"scribeflow-transcribe", "gateway_region":"asia-northeast3", "worker_region":"us-central1",
                      "gateway_revision":"current", "image":image}
        baseline.write_text(json.dumps(checkpoint))
        self.release_status.write_text(json.dumps({"production_ready":False,
            "primary_verification":{"image":image,"ci_run":123},
            "oauth_activation_review":{"authorized":True,"emulator_verified":True,"ci_run":123,
                                       "guard_revision":"current","guard_digest":digest,"image":image}}))
        ready = {"metadata":{"name":"current"},"status":{"imageDigest":digest}}
        legacy = {"metadata":{"name":"old"},"status":{"imageDigest":digest.replace("c" * 64,"a" * 64)}}
        with patch.object(module,"selected_target",return_value=target), patch.object(module,"rollout_plan") as rollout, \
             patch.object(module,"query",return_value=[ready,legacy]) as query, patch.object(module,"mutate") as mutate:
            with self.assertRaises(SystemExit):
                module.oauth_activation_plan(True,baseline=baseline)
            mutate.assert_not_called()
            query.return_value=[ready]
            module.oauth_activation_plan(baseline=baseline)
            mutate.assert_not_called()
            module.oauth_activation_plan(True,baseline=baseline)
            mutate.assert_called_once_with("run","services","update","scribeflow-mcp","--region=asia-northeast3",
                                           "--update-env-vars=SCRIBEFLOW_OAUTH_LOCAL_REVOCATION=1")
            mutate.reset_mock()
            baseline.write_text(json.dumps({**checkpoint,"gateway_revision":"old"}))
            with self.assertRaises(SystemExit):
                module.oauth_activation_plan(True,baseline=baseline)
            mutate.assert_not_called()

    def test_default_updates_only_images_at_existing_regions(self):
        result, calls = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([c for c in calls if " update " in c], [
            f"run jobs update scribeflow-transcribe --image {IMAGE} --project=example-project --region=us-central1",
            f"run services update scribeflow-mcp --image {IMAGE} --project=example-project --region=asia-northeast3",
        ])
        self.assertNotIn("private@example.org", result.stdout)
        self.assertNotIn("private-secret", result.stdout)

    def test_worker_grant_transition_gates_each_stage_and_never_weakens_oauth(self):
        with patch.dict(os.environ, {"GCP_PROJECT": "example-project"}):
            spec = importlib.util.spec_from_file_location("grant_resources", self.scripts / "cloud-run-resources.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        old = "ghcr.io/example/scribeflow@sha256:" + "a" * 64
        new = "ghcr.io/example/scribeflow@sha256:" + "b" * 64
        old_digest = "cache.example/scribeflow@sha256:" + "c" * 64
        new_digest = "cache.example/scribeflow@sha256:" + "d" * 64
        deadline = int(time.time()) + 900
        gateway = self.service["spec"]["template"]["spec"]["containers"][0]
        gateway["image"] = old
        gateway["env"].append({"name":"SCRIBEFLOW_OAUTH_LOCAL_REVOCATION", "value":"1"})
        worker = self.worker("scribeflow-transcribe", "us-central1")
        wc = module.worker_spec(worker)["containers"][0]
        wc["image"] = old
        worker["status"] = {"conditions":[{"type":"Ready","status":"True"}]}
        baseline = self.root / "checkpoint.json"
        baseline.write_text(json.dumps({"phase":"verified_current_baseline", "project":"example-project", "gateway":"scribeflow-mcp",
            "worker":"scribeflow-transcribe", "gateway_region":"asia-northeast3", "worker_region":"us-central1",
            "gateway_revision":"current", "image":old, "oauth_revocation_mode":"1", "gateway_digest":old_digest}))
        release = {"primary_verification":{"image":old},
            "worker_grant_candidate":{"image":new,"ci_run":123,"ci_status":"completed","ci_conclusion":"success",
                "ci_jobs":{k:{"conclusion":"success"} for k in ("unittest","firestore-emulator","image")}},
            "worker_grant_transition_review":{"authorized":True,"from_image":old,"to_image":new,"ci_run":123,
                "from_revision":"current","from_digest":old_digest,"deadline":deadline}}
        self.release_status.write_text(json.dumps(release))
        def target():
            return self.service, "us-central1", "scribeflow-transcribe", gateway["image"]
        def query(*args):
            if args[:3] == ("run","jobs","describe"):
                return worker
            if args[:3] == ("run","revisions","describe"):
                return {"metadata":{"name":args[3]},"status":{"imageDigest":old_digest if args[3]=="current" else new_digest}}
            raise AssertionError(args)
        with patch.object(module,"selected_target",side_effect=target), patch.object(module,"query",side_effect=query), \
             patch.object(module,"require_idle_worker") as idle, patch.object(module,"mutate") as mutate:
            module.worker_grant_transition("prepare", baseline=baseline)
            mutate.assert_not_called()
            with self.assertRaises(SystemExit):
                module.worker_grant_transition("switch", True, baseline=baseline)
            mutate.assert_not_called()
            idle.side_effect = SystemExit("active")
            with self.assertRaises(SystemExit):
                module.worker_grant_transition("prepare", True, baseline=baseline)
            mutate.assert_not_called()
            idle.side_effect = None
            module.worker_grant_transition("prepare", True, baseline=baseline)
            mutate.assert_called_once_with("run","jobs","update","scribeflow-transcribe","--region=us-central1", f"--image={new}",
                f"--update-env-vars=SCRIBEFLOW_JOB_GRANT_MODE=transition,SCRIBEFLOW_JOB_GRANT_TRANSITION_UNTIL={deadline}")
            mutate.reset_mock()
            wc["image"] = new
            wc["env"] += [{"name":"SCRIBEFLOW_JOB_GRANT_MODE","value":"transition"},
                          {"name":"SCRIBEFLOW_JOB_GRANT_TRANSITION_UNTIL","value":str(deadline)}]
            module.worker_grant_transition("switch", True, baseline=baseline)
            mutate.assert_called_once_with("run","services","update","scribeflow-mcp","--region=asia-northeast3",f"--image={new}")
            mutate.reset_mock()
            gateway["image"] = new
            self.service["status"] = {"latestReadyRevisionName":"new", "traffic":[{"revisionName":"new","percent":100}]}
            with self.assertRaises(SystemExit):
                module.worker_grant_transition("enforce", True, baseline=baseline)
            mutate.assert_not_called()
            release["worker_grant_transition_review"]["verified_gateway"] = {"revision":"new","digest":new_digest,
                "profile_history_verified":True,"oauth_verified":True}
            self.release_status.write_text(json.dumps(release))
            gateway["env"][-1]["value"] = "0"
            with self.assertRaises(SystemExit):
                module.worker_grant_transition("enforce", True, baseline=baseline)
            mutate.assert_not_called()
            gateway["env"][-1]["value"] = "1"
            with patch.object(module.time,"time",return_value=deadline+1):
                module.worker_grant_transition("enforce", True, baseline=baseline)
            mutate.assert_called_once_with("run","jobs","update","scribeflow-transcribe","--region=us-central1",
                "--remove-env-vars=SCRIBEFLOW_JOB_GRANT_MODE,SCRIBEFLOW_JOB_GRANT_TRANSITION_UNTIL")

    def test_update_requires_idle_consistent_current_deployment(self):
        for problem in ("FAKE_ACTIVE_EXECUTION", "FAKE_EXECUTION_QUERY_FAILURE", "FAKE_WORKER_MISMATCH"):
            with self.subTest(problem=problem):
                result, calls = self.run_script(**{problem: "1"})
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(any(" update " in c for c in calls))

    def test_update_rejects_split_or_tagged_traffic(self):
        for traffic in ([{"revisionName": "current", "percent": 90}, {"revisionName": "old", "percent": 10}],
                        [{"revisionName": "current", "percent": 100, "tag": "preview"}]):
            with self.subTest(traffic=traffic):
                self.service["status"]["traffic"] = traffic
                self.fixture.write_text(json.dumps([self.service]))
                result, calls = self.run_script()
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(any(" update " in c for c in calls))

    def test_dry_run_is_read_only_without_oauth_configuration(self):
        result, calls = self.run_script("preflight-cloud-run.sh")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("old-gateway", result.stdout)
        self.assertIn("old-worker", result.stdout)
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[0].startswith("run services list "))
        self.assertTrue(calls[1].startswith("run jobs describe "))
        self.assertIn("--region=us-central1", calls[1])

    def test_ambiguous_or_missing_gateway_does_not_update_anything(self):
        for services in ([], [self.service, self.service]):
            with self.subTest(count=len(services)):
                self.fixture.write_text(json.dumps(services))
                result, calls = self.run_script()
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(len(calls), 1)

    def test_explicit_gateway_selection_and_conflicting_worker_region(self):
        result, calls = self.run_script(SCRIBEFLOW_REGION="asia-northeast3",
                                        SCRIBEFLOW_WORKER_REGION="asia-northeast3")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(calls), 1)
        self.assertIn("--region=asia-northeast3", calls[0])
        self.assertIn("differs from the existing Gateway target", result.stderr)

    def test_native_profile_preflight_reads_only_the_selected_private_bucket(self):
        with patch.dict(os.environ, {
                "GCP_PROJECT": "example-project",
                "SCRIBEFLOW_PROFILE_BUCKET": "example-profile",
                "SCRIBEFLOW_REMOTE_TRANSFER": "official-cli",
                "SCRIBEFLOW_GWSCLI_PROFILES": '{"owner-a":"native-profile"}',
        }):
            spec = importlib.util.spec_from_file_location("resources", SCRIPTS / "cloud-run-resources.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            good = {"name": "example-profile", "uniform_bucket_level_access": True,
                    "public_access_prevention": "enforced"}
            with patch.object(module, "query", side_effect=[[{"name": "example-profile"}], good]) as query:
                self.assertEqual(module.native_profile_config(), {"owner-a": Path("/profile/native-profile")})
                self.assertEqual([call.args for call in query.call_args_list], [
                    ("storage", "buckets", "list"),
                    ("storage", "buckets", "describe", "gs://example-profile"),
                ])
            for metadata in ({**good, "public_access_prevention": "inherited"},
                             {**good, "uniform_bucket_level_access": False}):
                with patch.object(module, "query", side_effect=[[{"name": "example-profile"}], metadata]):
                    with self.assertRaises(SystemExit):
                        module.native_profile_config()
            with patch.object(module, "query", return_value=[]) as query:
                with self.assertRaises(SystemExit):
                    module.native_profile_config()
                query.assert_called_once_with("storage", "buckets", "list")

    def test_prune_preserves_current_tagged_and_recent_resources(self):
        from datetime import datetime, timedelta, timezone
        with patch.dict(os.environ, {"GCP_PROJECT": "example-project"}):
            spec = importlib.util.spec_from_file_location("resources", SCRIPTS / "cloud-run-resources.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        self.service["status"] = {
            "latestReadyRevisionName": "current",
            "traffic": [{"revisionName": "current", "percent": 100},
                        {"revisionName": "tagged", "tag": "preview", "percent": 0}],
        }
        self.service["spec"]["template"]["spec"]["containers"][0]["image"] = IMAGE
        worker = self.worker("scribeflow-transcribe", "us-central1")
        worker["spec"]["template"]["spec"]["template"]["spec"]["containers"][0]["image"] = IMAGE
        def execution(name, days):
            return {"metadata": {"name": name}, "status": {
                "completionTime": (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()}}
        executions = [execution("recent", 1), execution("expired", 8)]
        revisions = [{"metadata": {"name": name}} for name in ("current", "tagged", "rollback", "obsolete")]
        checkpoint = self.root / "baseline.json"
        checkpoint.write_text(json.dumps({
            "phase": "verified_current_baseline", "project": "example-project",
            "gateway": "scribeflow-mcp", "worker": "scribeflow-transcribe",
            "gateway_region": "asia-northeast3", "worker_region": "us-central1",
            "gateway_revision": "rollback",
            "image": "ghcr.io/example/scribeflow@sha256:" + "b" * 64,
        }))
        with patch.object(module, "gateways", return_value=[self.service]), \
             patch.object(module, "query", side_effect=[worker, executions, revisions]), \
             patch.object(module, "mutate") as mutate:
            module.prune(True, baseline=checkpoint, verified_revision="current")
        self.assertEqual([c.args for c in mutate.call_args_list], [
            ("run", "revisions", "delete", "obsolete", "--region=asia-northeast3"),
            ("run", "jobs", "executions", "delete", "expired", "--region=us-central1"),
        ])
        with patch.object(module, "gateways", return_value=[self.service]), \
             patch.object(module, "query", side_effect=[worker, executions, revisions]), \
             patch.object(module, "mutate") as mutate:
            module.prune(True)
        self.assertEqual([c.args for c in mutate.call_args_list], [
            ("run", "jobs", "executions", "delete", "expired", "--region=us-central1"),
        ])

    def test_disconnect_all_preserves_infra_and_only_resets_single_owner(self):
        with patch.dict(os.environ, {"GCP_PROJECT": "example-project"}):
            spec = importlib.util.spec_from_file_location("resources", SCRIPTS / "cloud-run-resources.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        gateway = self.service["spec"]["template"]["spec"]
        gateway["serviceAccountName"] = "scribeflow-gateway@example-project.iam.gserviceaccount.com"
        gateway["containers"][0]["image"] = IMAGE
        gateway["containers"][0]["env"] = [
            {"name": "SCRIBEFLOW_GOOGLE_EMAIL", "value": "owner@example.org"},
            {"name": "SCRIBEFLOW_GWSCLI_PROFILES", "value": '{"owner":"native-profile"}'},
        ]
        worker = self.worker("scribeflow-transcribe", "us-central1")
        ws = module.worker_spec(worker)
        ws["containers"][0]["image"] = IMAGE
        ws["containers"][0]["env"].append({"name":"SCRIBEFLOW_REMOTE_TRANSFER","value":"official-cli"})
        ws["containers"][0]["volumeMounts"] = [{"name":"profile","mountPath":"/profile"}]
        ws["volumes"] = [{"name":"profile","csi":{"volumeAttributes":{"bucketName":"example-profile"}}}]
        execution = {"metadata":{"name":"finished"}, "status":{"completionTime":"2026-01-01T00:00:00Z"}}
        metadata = {"name":"example-profile","uniform_bucket_level_access":True,
                    "public_access_prevention":"enforced","soft_delete_policy":{"retentionDurationSeconds":"0"}}
        def lookup(*args):
            key = args[:3]
            if key == ("run","jobs","describe"): return worker
            if key == ("storage","buckets","list"): return [{"name":"example-profile"}]
            if key == ("storage","buckets","describe"): return metadata
            if key == ("run","services","list"): return [self.service]
            if key == ("run","jobs","list"): return [worker]
            if key == ("run","jobs","executions"): return [execution]
            raise AssertionError(args)
        with patch.object(module, "selected_target", return_value=(self.service,"us-central1","scribeflow-transcribe",IMAGE)), \
             patch.object(module, "query", side_effect=lookup), \
             patch.object(module, "mutate") as mutate, \
             patch.object(module.subprocess, "check_output", return_value="gs://example-profile/native-profile/state#1\n"):
            module.disconnect_all()
            mutate.assert_not_called()
            module.disconnect_all(True)
            self.assertEqual([c.args for c in mutate.call_args_list], [
                ("run","services","update","scribeflow-mcp","--region=asia-northeast3","--ingress=internal"),
                ("run","jobs","executions","delete","finished","--region=us-central1"),
                ("firestore","bulk-delete","--database=scribeflow-oauth"),
                ("storage","rm","--all-versions","gs://example-profile/**"),
            ])
            mutate.reset_mock()
            gateway["containers"][0]["env"].append(
                {"name":"SCRIBEFLOW_GOOGLE_ADDITIONAL_EMAILS","value":"other@example.org"})
            with self.assertRaises(SystemExit):
                module.disconnect_all(True)
            mutate.assert_not_called()

    def test_initial_install_does_not_overwrite_existing_resources(self):
        for existing in ({"FAKE_EXISTING_SERVICE": "scribeflow-mcp"},
                         {"FAKE_EXISTING_JOB": "scribeflow-transcribe"}):
            with self.subTest(existing=existing):
                result, calls = self.run_script("deploy-cloud-run.sh", **existing)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("update-cloud-run.sh", result.stderr)
                self.assertEqual(len(calls), 3)
                self.assertTrue(calls[0].startswith("services enable run.googleapis.com "))
                self.assertTrue(calls[1].startswith("run services list "))
                self.assertTrue(calls[2].startswith("run jobs list "))

    def test_audit_uses_deployed_regions_and_does_not_require_registry_api(self):
        result, calls = self.run_script("audit-cloud-storage.sh",
                                        SCRIBEFLOW_WORKER_REGION="asia-northeast3")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Worker target: scribeflow-transcribe (us-central1)", result.stdout)
        self.assertIn("Worker scribeflow-transcribe (asia-northeast1)", result.stdout)
        self.assertIn("No legacy Artifact Registry", result.stdout)
        self.assertNotIn("another-job", result.stdout)
        self.assertNotIn("existing-user-key", result.stdout)
        self.assertEqual(len(calls), 4)
        self.assertFalse(any(call.startswith("artifacts ") for call in calls))

    def test_uninstall_preview_finds_leftover_workers_without_gateway(self):
        self.fixture.write_text("[]")
        result, calls = self.run_script("uninstall-cloud-run.sh",
                                        FAKE_REGISTRY_ENABLED="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("worker scribeflow-transcribe (us-central1)", result.stdout)
        self.assertIn("worker scribeflow-transcribe (asia-northeast1)", result.stdout)
        self.assertIn("registry scribeflow (us-central1)", result.stdout)
        self.assertNotIn("another-job", result.stdout)
        self.assertNotIn("another-repo", result.stdout)
        self.assertIn("Dry-run only", result.stdout)
        self.assertEqual(len(calls), 4)
        self.assertTrue(all(" list " in call for call in calls))

    def test_uninstall_apply_removes_owned_resources_in_actual_regions(self):
        result, calls = self.run_script("uninstall-cloud-run.sh", "--apply",
                                        FAKE_REGISTRY_ENABLED="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        deletions = [c for c in calls if c.startswith(("run jobs delete ", "run services delete "))]
        self.assertEqual(deletions, [
            "run services delete scribeflow-mcp --project=example-project --region=asia-northeast3 --quiet",
            "run jobs delete scribeflow-transcribe --project=example-project --region=asia-northeast1 --quiet",
            "run jobs delete scribeflow-transcribe --project=example-project --region=us-central1 --quiet",
        ])
        self.assertIn("artifacts repositories delete scribeflow --project=example-project --location=us-central1 --quiet", calls)
        self.assertTrue(any(c.startswith("secrets remove-iam-policy-binding existing-user-key ") for c in calls))
        self.assertFalse(any("another-job" in c or "another-repo" in c for c in calls))
        self.assertFalse(any(c.startswith("secrets delete existing-user-key ") for c in calls))
        self.assertFalse(any("secrets versions access" in c for c in calls))

    def test_uninstall_discovers_and_removes_dedicated_native_profile_bucket(self):
        workers = json.loads(self.workers.read_text())
        spec = workers[0]["spec"]["template"]["spec"]["template"]["spec"]
        spec["volumes"] = [{"name": "profile", "csi": {"volumeAttributes": {
            "bucketName": "example-profile"}}}]
        spec["containers"][0]["volumeMounts"] = [{"name": "profile", "mountPath": "/profile"}]
        spec["containers"][0]["env"].append(
            {"name": "SCRIBEFLOW_REMOTE_TRANSFER", "value": "official-cli"})
        self.workers.write_text(json.dumps(workers))
        preview, calls = self.run_script("uninstall-cloud-run.sh")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertIn("profile example-profile", preview.stdout)
        self.assertFalse(any(c.startswith("storage rm ") for c in calls))
        result, calls = self.run_script("uninstall-cloud-run.sh", "--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        deletion = "storage rm --recursive gs://example-profile --project=example-project --quiet"
        self.assertIn(deletion, calls)
        self.assertGreater(calls.index(deletion), max(i for i,c in enumerate(calls)
                            if c.startswith("run jobs delete ")))
        # An unrelated Job sharing the bucket must stop removal before writes.
        other = workers[-1]["spec"]["template"]["spec"]["template"]["spec"]
        other["volumes"] = spec["volumes"]
        self.workers.write_text(json.dumps(workers))
        blocked, calls = self.run_script("uninstall-cloud-run.sh", "--apply")
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("also mounted", blocked.stderr)
        self.assertFalse(any(" delete " in c or c.startswith("storage rm ") for c in calls))

    def test_uninstall_discovery_or_worker_deletion_failure_stops_shared_cleanup(self):
        for failure in ("FAKE_INVENTORY_FAILURE", "FAKE_DELETE_FAILURE"):
            with self.subTest(failure=failure):
                result, calls = self.run_script("uninstall-cloud-run.sh", "--apply",
                                                **{failure: "1"})
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(any(c.startswith(("secrets ", "iam ", "firestore ", "projects remove-")) for c in calls))
                if failure == "FAKE_INVENTORY_FAILURE":
                    self.assertTrue(all(" list " in c for c in calls))


    def test_uninstall_rejects_active_or_unconfirmed_worker_before_mutation(self):
        for problem in ("FAKE_ACTIVE_EXECUTION", "FAKE_EXECUTION_QUERY_FAILURE"):
            with self.subTest(problem=problem):
                result, calls = self.run_script("uninstall-cloud-run.sh", "--apply", **{problem: "1"})
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(any(" delete " in c or " remove-iam-policy-binding " in c for c in calls))
                self.assertTrue(any(c.startswith("run jobs executions list ") for c in calls))

    def test_uninstall_preserves_workers_and_shared_data_if_job_started_during_shutdown(self):
        result, calls = self.run_script("uninstall-cloud-run.sh", "--apply", FAKE_RACING_EXECUTION="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(any(c.startswith("run services delete ") for c in calls))
        self.assertFalse(any(c.startswith(("run jobs delete ", "secrets ", "iam ", "firestore ", "projects remove-")) for c in calls))


if __name__ == "__main__":
    unittest.main()
