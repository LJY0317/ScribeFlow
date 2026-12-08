import os
import time
from pathlib import Path
import unittest
from unittest.mock import patch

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
        ) as open_credential, patch(
            "scribeflow.cloud_worker.transcribe_drive", return_value={"ok": True}
        ) as transcribe:
            self.assertTrue(run_job()["ok"])
            open_credential.assert_called_once_with("sealed", self.audio_id)
            private = transcribe.call_args.args[2]
            transcribe.assert_called_once_with(
                credential, self.audio_id, private,
                keywords=("Kubernetes", "OAuth"), prompt="Technical discussion",
                language="en", replace_existing=True, output_format="md",
                transcript_file_id="text_" + "b" * 25,
            )
            self.assertFalse(private.exists())

    def test_gemini_uses_worker_identity_not_openai_key(self):
        env = {**self.env, "SCRIBEFLOW_REQUEST_MODEL": "gemini-3.5-transcribe", "SCRIBEFLOW_REQUEST_DETAIL": "speakers"}
        env.pop("OPENAI_API_KEY")
        with patch.dict(os.environ, env, clear=True), \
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

    def test_transition_accepts_legacy_but_never_bypasses_bound_grant(self):
        from cryptography.fernet import Fernet
        from scribeflow.cloud_worker import _job_authorization
        binding = "sf-oauth-v2-" + "a" * 64 + "__" + "b" * 43
        legacy = DriveCredential("synthetic", int(time.time()) + 3600)
        bound = DriveCredential("synthetic", int(time.time()) + 3600, binding, "google-user")
        env = {**self.env, "GOOGLE_CLOUD_PROJECT": "demo-synthetic", "CLOUD_RUN_JOB": "worker",
               "SCRIBEFLOW_DRIVE_JOB_KEY": Fernet.generate_key().decode(),
               "SCRIBEFLOW_JOB_GRANT_TRANSITION_UNTIL": str(int(time.time()) + 900)}
        with patch.dict(os.environ, env, clear=True), \
             patch("google.auth.default", return_value=(object(), None)), \
             patch("google.auth.transport.requests.AuthorizedSession"), \
             patch("scribeflow.cloud_worker.GrantCheckpoint") as checkpoint:
            for mode, accepts_legacy in (("transition", True), ("required", False), ("invalid", False)):
                with self.subTest(mode=mode), patch.dict(os.environ, {"SCRIBEFLOW_JOB_GRANT_MODE": mode}):
                    old = DriveCredential.open(legacy.seal(self.audio_id), self.audio_id)
                    new = DriveCredential.open(bound.seal(self.audio_id), self.audio_id)
                    if accepts_legacy:
                        with _job_authorization(old, "google-user") as guard:
                            self.assertTrue(callable(guard))
                            guard()
                            with patch("scribeflow.cloud_worker.time.time", return_value=int(env["SCRIBEFLOW_JOB_GRANT_TRANSITION_UNTIL"]) + 1):
                                with self.assertRaises(ConnectionCheckFailed):
                                    guard()
                    else:
                        with self.assertRaises(ConnectionCheckFailed), _job_authorization(old, "google-user"):
                            self.fail("Unbound execution was accepted")
                    checkpoint.return_value.side_effect = ConnectionRevoked("synthetic revoked")
                    with self.assertRaises(ConnectionCheckFailed if mode == "invalid" else ConnectionRevoked), \
                         _job_authorization(new, "google-user"):
                        self.fail("Revoked execution was accepted")
            checkpoint.return_value.side_effect = None
            for mode in ("transition", "required"):
                with patch.dict(os.environ, {"SCRIBEFLOW_JOB_GRANT_MODE": mode}), \
                     _job_authorization(new, "google-user") as guard:
                    self.assertIs(guard, checkpoint.return_value)
            for deadline in ("", "invalid", str(int(time.time()) - 1), str(int(time.time()) + 3600)):
                with patch.dict(os.environ, {"SCRIBEFLOW_JOB_GRANT_MODE": "transition", "SCRIBEFLOW_JOB_GRANT_TRANSITION_UNTIL": deadline}):
                    with self.assertRaises(ConnectionCheckFailed), _job_authorization(old, "google-user"):
                        self.fail("Unbounded or expired transition was accepted")
                    with _job_authorization(new, "google-user") as guard:
                        self.assertIs(guard, checkpoint.return_value)

    def test_job_error_does_not_log_secret(self):
        with patch("scribeflow.cloud_worker.run_job", side_effect=RuntimeError("API KEY SECRET")):
            with patch("sys.stdout") as stream:
                self.assertEqual(main(), 1)
            self.assertNotIn("API KEY SECRET", "".join(str(c) for c in stream.write.call_args_list))

    def test_remote_transfer_is_explicit_and_uses_bound_job_credential(self):
        credential = object()
        with patch.dict(os.environ, {**self.env, "SCRIBEFLOW_REMOTE_TRANSFER": "official-cli",
                                     "SCRIBEFLOW_GWSCLI_PROFILES": '{"google-user":"native-profile"}'}, clear=True), \
             patch("scribeflow.cloud_worker.DriveCredential.open", return_value=credential), \
             patch("scribeflow.cloud_worker.CloudWorkspaceTransfer") as transfer, \
             patch("scribeflow.cloud_worker.transcribe_drive", return_value={"ok": True}) as transcribe:
            self.assertTrue(run_job()["ok"])
            private = transcribe.call_args.args[2]
            transfer.assert_called_once_with(credential, self.audio_id, private, Path("/profile/native-profile"))
            self.assertIs(transcribe.call_args.kwargs["binary_transfer"], transfer.return_value)
            self.assertFalse(private.exists())

    def test_unenrolled_account_uses_only_its_own_direct_mcp_grant(self):
        credential = object()
        with patch.dict(os.environ, {**self.env, "SCRIBEFLOW_REMOTE_TRANSFER": "official-cli",
                                     "SCRIBEFLOW_GWSCLI_PROFILES": '{"other-user":"native-profile"}'}, clear=True), \
             patch("scribeflow.cloud_worker.DriveCredential.open", return_value=credential), \
             patch("scribeflow.cloud_worker.CloudWorkspaceTransfer") as transfer, \
             patch("scribeflow.cloud_worker.transcribe_drive", return_value={"ok": True}) as transcribe:
            self.assertTrue(run_job()["ok"])
            transfer.assert_not_called()
            self.assertNotIn("binary_transfer", transcribe.call_args.kwargs)

    def test_result_record_failure_does_not_invalidate_saved_transcript(self):
        file_id = "text_" + "a" * 25
        with patch("scribeflow.cloud_worker.run_job", return_value={"ok": True, "status": "created", "output_format": "md", "transcript_file_id": file_id}), \
             patch("scribeflow.cloud_worker._publish_result", side_effect=RuntimeError("private error")) as publish, \
             patch("sys.stdout"), patch("sys.stderr"):
            self.assertEqual(main(), 0)
        self.assertEqual(publish.call_args.args[0]["transcript_file_id"], file_id)



if __name__ == "__main__":
    unittest.main()
