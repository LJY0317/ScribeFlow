#!/usr/bin/env python3
"""One-time Desktop OAuth consent with Drive-only access (no Cloud admin scope).

Run with Google's official google-auth-oauthlib, optionally using uv --with.
Keep both input and output outside Git. The loopback server binds to localhost
and exits after one callback or a short timeout; no tokens are printed.
"""

import argparse
import os
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--email", required=True, help="Expected Google account")
    args = parser.parse_args()
    from google_auth_oauthlib.flow import InstalledAppFlow
    from google.auth.transport.requests import Request
    from google.oauth2.id_token import verify_oauth2_token

    source = args.client.expanduser().resolve()
    destination = args.output.expanduser().resolve()
    if destination.exists():
        parser.error("Destination already exists; refusing to overwrite.")
    if not destination.parent.is_dir():
        parser.error("Create a private output directory first.")
    if source.stat().st_mode & 0o077 or destination.parent.stat().st_mode & 0o077:
        parser.error("Client file and destination directory must be private.")
    scopes = ["openid", "https://www.googleapis.com/auth/userinfo.email", "https://www.googleapis.com/auth/drive"]
    try:
        flow = InstalledAppFlow.from_client_secrets_file(
            str(source), scopes=scopes, autogenerate_code_verifier=True,
        )
        if flow.client_type != "installed":
            raise ValueError("Desktop client required")
        print("Complete Google consent in the local browser.", flush=True)
        credentials = flow.run_local_server(
            host="127.0.0.1", port=0, open_browser=True, timeout_seconds=180,
            authorization_prompt_message="", success_message="Google authorization received. Return to ScribeFlow.",
            prompt="consent select_account", login_hint=args.email, include_granted_scopes="false",
        )
        claims = verify_oauth2_token(credentials.id_token, Request(), audience=credentials.client_id)
        if (claims.get("email", "").casefold() != args.email.casefold()
                or claims.get("email_verified") is not True
                or not credentials.refresh_token
                or (credentials.granted_scopes is not None and not set(scopes).issubset(credentials.granted_scopes))):
            raise PermissionError("Unexpected account or incomplete authorization")
        fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(credentials.to_json())
        print("Verified account and saved private authorized-user credentials.")
        return 0
    except Exception as exc:
        print(f"Authorization not completed: {type(exc).__name__}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
