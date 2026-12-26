import os
import time
from pathlib import Path
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, Mock, patch

from scribeflow.cloud_worker import main, run_job
from scribeflow.cloud_grant import ConnectionRevoked, ConnectionCheckFailed
from scribeflow.linked_drive import DriveCredential


class CloudWorkerTests(unittest.TestCase):
    def setUp(self):
        self.audio_id = "audio_" + "a" * 25
        self.env = {
            "SCRIBEFLOW_SOURCE_FILE_ID": self.audio_id,
            "SCRIBEFLOW_LINKED_DRIVE_ENVELOPE": "sealed",
            "SCRIBEFLOW_REQUEST_OWNER": "google-user",
            "OPENAI_API_KEY": "fake",
        }

    def test_invalid_request_stops_before_transcription(self):
        for overrides in (
            {"SCRIBEFLOW_SOURCE_FILE_ID": "../file"},
            {"SCRIBEFLOW_KEYWORDS_JSON": '{"not": "a list"}'},
            {"SCRIBEFLOW_LINKED_DRIVE_ENVELOPE": ""},
            {"SCRIBEFLOW_REQUEST_OWNER": ""},
        ):
            with self.subTest(overrides=overrides), patch.dict(
                os.environ, {**self.env, **overrides}, clear=True
            ), patch("scribeflow.cloud_worker.transcribe_drive") as transcribe:
                with self.assertRaises(ValueError):
                    run_job()
                transcribe.assert_not_called()

    def test_context_and_target_reach_direct_drive_transcription(self):
        credential = object()
        check = Mock()
        with patch.dict(os.environ, {
            **self.env,
            "SCRIBEFLOW_KEYWORDS_JSON": '["Kubernetes", "OAuth"]',
            "SCRIBEFLOW_PROMPT": "Technical discussion",
            "SCRIBEFLOW_LANGUAGE": "en",
            "SCRIBEFLOW_REPLACE_EXISTING": "true",
            "SCRIBEFLOW_OUTPUT_FORMAT": "md",
            "SCRIBEFLOW_TRANSCRIPT_FILE_ID": "text_" + "b" * 25,
        }, clear=True), patch(
            "scribeflow.cloud_worker.DriveCredential.open", return_value=credential
        ) as open_credential, patch("scribeflow.cloud_worker._job_authorization", return_value=nullcontext(check)), patch(
            "scribeflow.cloud_worker.transcribe_drive", return_value={"ok": True}
        ) as transcribe:
            self.assertTrue(run_job()["ok"])
            open_credential.assert_called_once_with("sealed", self.audio_id)
            private = transcribe.call_args.args[2]
            transcribe.assert_called_once_with(
                credential, self.audio_id, private,
                keywords=("Kubernetes", "OAuth"), prompt="Technical discussion",
                language="en", replace_existing=True, output_format="md",
                transcript_file_id="text_" + "b" * 25, authorization_check=check,
                binary_transfer=ANY,
            )
            self.assertFalse(private.exists())

    def test_gemini_uses_worker_identity_not_openai_key(self):
        env = {**self.env, "SCRIBEFLOW_REQUEST_MODEL": "gemini-3.5-transcribe", "SCRIBEFLOW_REQUEST_DETAIL": "speakers"}
        env.pop("OPENAI_API_KEY")
        with patch.dict(os.environ, env, clear=True), \
             patch("scribeflow.cloud_worker._job_authorization", return_value=nullcontext(Mock())), \
             patch("scribeflow.cloud_worker.DriveCredential.open", return_value=object()), \
             patch("scribeflow.cloud_worker.transcribe_drive", return_value={"ok":True}) as transcribe:
            self.assertTrue(run_job()["ok"])
            self.assertEqual(transcribe.call_args.kwargs["model"], "gemini-3.5-transcribe")
            self.assertEqual(transcribe.call_args.kwargs["detail"], "speakers")

    def test_revoked_or_unbound_production_job_stops_before_drive_or_inference(self):
        binding = "sf-oauth-v2-" + "a" * 64 + "__" + "b" * 43
        live = DriveCredential("fake", int(time.time()) + 3600, binding, "google-user")
        legacy = DriveCredential("fake", int(time.time()) + 3600)
        wrong = DriveCredential("fake", int(time.time()) + 3600, binding, "another-user")
        env = {**self.env, "GOOGLE_CLOUD_PROJECT": "demo-synthetic", "CLOUD_RUN_JOB": "worker"}
        with patch.dict(os.environ, env, clear=True), \
             patch("scribeflow.cloud_worker.transcribe_drive") as transcribe, \
             patch("google.auth.default", return_value=(object(), None)), \
             patch("google.auth.transport.requests.AuthorizedSession"), \
             patch("scribeflow.cloud_worker.GrantCheckpoint") as checkpoint:
            for invalid in (legacy, wrong):
                with patch("scribeflow.cloud_worker.DriveCredential.open", return_value=invalid):
                    with self.assertRaises(ConnectionCheckFailed):
                        run_job()
            checkpoint.assert_not_called()
            checkpoint.return_value.side_effect = ConnectionRevoked("fake grant revoked")
            with patch("scribeflow.cloud_worker.DriveCredential.open", return_value=live):
                with self.assertRaises(ConnectionRevoked):
                    run_job()
            transcribe.assert_not_called()

    def test_bound_worker_passes_checkpoints_to_drive_workflow(self):
        binding = "sf-oauth-v2-" + "a" * 64 + "__" + "b" * 43
        live = DriveCredential("fake", int(time.time()) + 3600, binding, "google-user")
        env = {**self.env, "GOOGLE_CLOUD_PROJECT": "demo-synthetic", "CLOUD_RUN_JOB": "worker"}
        with patch.dict(os.environ, env, clear=True), \
             patch("scribeflow.cloud_worker.DriveCredential.open", return_value=live), \
             patch("google.auth.default", return_value=(object(), None)), \
             patch("google.auth.transport.requests.AuthorizedSession") as session, \
             patch("scribeflow.cloud_worker.GrantCheckpoint") as checkpoint, \
             patch("scribeflow.cloud_worker.transcribe_drive", return_value={"ok": True}) as transcribe:
            self.assertTrue(run_job()["ok"])
            checkpoint.assert_called_once_with("demo-synthetic", session.return_value.__enter__.return_value, binding)
            checkpoint.return_value.assert_called_once_with()
            self.assertIs(transcribe.call_args.kwargs["authorization_check"], checkpoint.return_value)

    def test_reuse_only_without_provider_key_uses_bound_workflow_and_records_mode(self):
        from scribeflow.cloud_worker import _result_summary
        env = {**self.env, "SCRIBEFLOW_REUSE_ONLY":"true"}
        env.pop("OPENAI_API_KEY")
        result = {"ok": True, "status": "reuse_not_found", "output_format": "txt"}
        with patch.dict(os.environ, env, clear=True), \
             patch("scribeflow.cloud_worker.DriveCredential.open", return_value=object()), \
             patch("scribeflow.cloud_worker._job_authorization", return_value=nullcontext(Mock())), \
             patch("scribeflow.cloud_worker.transcribe_drive", return_value=result) as transcribe:
            self.assertEqual(run_job(), result)
            self.assertTrue(transcribe.call_args.kwargs["reuse_only"])
            self.assertTrue(_result_summary(result)["reuse_only"])
            transcribe.reset_mock()
            for overrides in ({"SCRIBEFLOW_REUSE_ONLY":"invalid"},{"SCRIBEFLOW_REPLACE_EXISTING":"true"}):
                with patch.dict(os.environ, overrides), self.assertRaises(ValueError):
                    run_job()
            transcribe.assert_not_called()

    def test_old_envelope_is_rejected_before_any_drive_or_inference(self):
        import json
        from cryptography.fernet import Fernet
        key = Fernet.generate_key()
        old = Fernet(key).encrypt(json.dumps([self.audio_id, "synthetic", int(time.time()) + 3600]).encode()).decode()
        with patch.dict(os.environ, {**self.env, "SCRIBEFLOW_DRIVE_JOB_KEY": key.decode(),
                                     "SCRIBEFLOW_LINKED_DRIVE_ENVELOPE": old}, clear=True), \
             patch("scribeflow.cloud_worker.GrantCheckpoint") as check, \
             patch("scribeflow.cloud_worker.transcribe_drive") as transcribe:
            with self.assertRaises(PermissionError):
                run_job()
            check.assert_not_called()
            transcribe.assert_not_called()
            with self.assertRaises(PermissionError):
                DriveCredential("synthetic", int(time.time()) + 3600).seal(self.audio_id)

    def test_job_error_does_not_log_secret(self):
        with patch("scribeflow.cloud_worker.run_job", side_effect=RuntimeError("API KEY SECRET")):
            with patch("sys.stdout") as stream:
                self.assertEqual(main(), 1)
            self.assertNotIn("API KEY SECRET", "".join(str(c) for c in stream.write.call_args_list))

    def test_refusals_by_all_providers_reach_the_receipt(self):
        from scribeflow.models import ProviderRefused, ProvidersUnavailable
        error = ProvidersUnavailable([ProviderRefused("OpenAI", "credits_exhausted"), ProviderRefused("Google", "access_denied")])
        with patch("scribeflow.cloud_worker.run_job", side_effect=error), \
             patch("scribeflow.cloud_worker._publish_result") as publish:
            self.assertEqual(main(), 1)
        summary = publish.call_args.args[0]
        self.assertEqual(summary["error_code"], "providers_unavailable")
        self.assertEqual([item["reason"] for item in summary["provider_refusals"]], ["credits_exhausted", "access_denied"])

    def test_every_account_uses_its_connection_for_the_cli_transfer(self):
        from scribeflow.drive_mcp import DriveMCP, DriveMCPError
        credential = SimpleNamespace(access_token="synthetic")
        with patch.dict(os.environ, self.env, clear=True), \
             patch("scribeflow.cloud_worker._job_authorization", return_value=nullcontext(Mock())), \
             patch("scribeflow.cloud_worker.DriveCredential.open", return_value=credential), \
             patch("scribeflow.cloud_worker.transcribe_drive", return_value={"ok": True}) as transcribe:
            self.assertTrue(run_job()["ok"])
            self.assertIs(transcribe.call_args.args[0], credential)
            private = transcribe.call_args.args[2]
            self.assertFalse(private.exists())
            # A Worker without a real scratch disk stops before the CLI or inference.
            drive = DriveMCP(credential, binary_transfer=transcribe.call_args.kwargs["binary_transfer"])
            with patch("subprocess.run") as cli, self.assertRaises(DriveMCPError):
                drive.download_to({"id": self.audio_id, "fileSize": "1", "etag": "e"}, private / "audio")
            cli.assert_not_called()

    def test_failure_code_names_the_failed_stage(self):
        from scribeflow.drive_mcp import DriveMCPError
        for reason, code in (("workspace_cli_unavailable", "google_workspace_cli_unavailable"),
                             ("workspace_cli_transfer_error", "google_workspace_cli_error"),
                             ("scratch_capacity", "cloud_scratch_capacity"),
                             ("provider_internal_error", "google_mcp_error")):
            with self.subTest(reason=reason), \
                 patch("scribeflow.cloud_worker.run_job", side_effect=DriveMCPError("safe", reason=reason)), \
                 patch("scribeflow.cloud_worker._publish_result") as publish, patch("sys.stdout"), patch("sys.stderr"):
                self.assertEqual(main(), 1)
                self.assertIn(code, str(publish.call_args))

    def test_receipt_names_the_connection_that_created_it(self):
        from scribeflow.cloud_grant import denial_key
        with patch("scribeflow.cloud_worker.DriveCredential.open", return_value=MagicMock(connection_grant="grant")), \
             patch.dict("os.environ", {"SCRIBEFLOW_LINKED_DRIVE_ENVELOPE": "sealed", "SCRIBEFLOW_SOURCE_FILE_ID": "a" * 25}), \
             patch("scribeflow.cloud_worker.run_job", return_value={"ok": True, "status": "created"}), \
             patch("scribeflow.cloud_worker._publish_result") as publish, patch("sys.stdout"):
            self.assertEqual(main(), 0)
        self.assertEqual(publish.call_args.args[1], denial_key("grant"))

    def test_result_record_failure_does_not_invalidate_saved_transcript(self):
        file_id = "text_" + "a" * 25
        with patch("scribeflow.cloud_worker.run_job", return_value={"ok": True, "status": "created", "output_format": "md", "transcript_file_id": file_id}), \
             patch("scribeflow.cloud_worker._publish_result", side_effect=RuntimeError("private error")) as publish, \
             patch("sys.stdout"), patch("sys.stderr"):
            self.assertEqual(main(), 0)
        self.assertEqual(publish.call_args.args[0]["transcript_file_id"], file_id)



if __name__ == "__main__":
    unittest.main()
