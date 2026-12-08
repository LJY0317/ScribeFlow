"""Plan or remove only generated GHCR builds that no live/rollback ref needs."""

import argparse
import json
import os
import re
import subprocess
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode
from urllib.request import Request, urlopen

SHA_TAG = re.compile(r"sha-([0-9a-f]{40})")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def gh(*args):
    return subprocess.check_output(["gh", "api", *args], text=True)


def pages(url):
    return json.loads(gh("--paginate", "--slurp", url))


def tags(version):
    return version["metadata"]["container"].get("tags", [])


def plan_versions(versions, links, protected, heads):
    """Keep live roots, branch-head builds, user tags and their descendants.

    Remove only obsolete generated roots and their exclusive manifest children.
    An independent untagged manifest may have an external digest consumer.
    """
    indexed = {v["name"]: v for v in versions}
    if len(indexed) != len(versions) or set(indexed) != set(links):
        raise ValueError("Incomplete package manifest inventory")
    if not protected or not set(protected) <= set(indexed):
        raise ValueError("A live or rollback digest is absent from the package")
    for children in links.values():
        if not set(children) <= set(indexed):
            raise ValueError("A referenced manifest is absent; no deletion allowed")
    tagged = {d for d, v in indexed.items() if tags(v)}
    generated = {d for d in tagged if all(SHA_TAG.fullmatch(t) for t in tags(indexed[d]))}
    branch_roots = {d for d in generated if any(t[4:] in heads for t in tags(indexed[d]))}
    def closure(roots):
        seen, pending = set(), list(roots)
        while pending:
            node = pending.pop()
            if node not in seen:
                seen.add(node)
                pending.extend(links[node])
        return seen
    # Cloud Run revisions can point directly at a platform child of an index.
    # Preserve its complete parent build, including provenance attestations.
    parents = {d for d in tagged if closure([d]) & set(protected)}
    known = closure(tagged)
    unknown_roots = set(indexed) - known
    keep = closure(set(protected) | parents | branch_roots |
                   (tagged - generated) | unknown_roots)
    remove = closure(generated - keep) - keep
    # Delete referring indexes before their children, not the reverse.
    order = []
    while remove:
        ready = sorted(d for d in remove
                       if not any(d in links[parent] for parent in remove))
        if not ready:
            raise ValueError("Cyclic manifest references; no deletion allowed")
        order.extend(ready)
        remove.difference_update(ready)
    return [indexed[d] for d in order], keep


def manifest_links(repo, versions):
    """Read public registry manifests; no user token or image download."""
    registry = "https://ghcr.io"
    repository = repo.lower()
    scope = urlencode({"service": "ghcr.io", "scope": "repository:" + repository + ":pull"})
    with urlopen(registry + "/token?" + scope, timeout=20) as response:
        token = json.load(response)["token"]
    headers = {
        "Authorization": "Bearer " + token,
        "Accept": ", ".join((
            "application/vnd.oci.image.index.v1+json",
            "application/vnd.docker.distribution.manifest.list.v2+json",
            "application/vnd.oci.image.manifest.v1+json",
            "application/vnd.docker.distribution.manifest.v2+json",
        )),
    }
    links = {}
    for version in versions:
        digest = version["name"]
        if not DIGEST.fullmatch(digest):
            raise ValueError("Unrecognized package digest")
        with urlopen(Request(f"{registry}/v2/{repository}/manifests/{digest}", headers=headers),
                     timeout=20) as response:
            if response.headers.get("Docker-Content-Digest") != digest:
                raise ValueError("Registry digest mismatch")
            manifest = json.load(response)
        children = {child["digest"] for child in manifest.get("manifests", [])}
        if manifest.get("subject"):
            children.add(manifest["subject"]["digest"])
        links[digest] = children
    return links


def prune(repo, protected, apply=False):
    owner, package = repo.split("/")
    owner_type = json.loads(gh(f"repos/{repo}"))["owner"]["type"]
    scope = "orgs" if owner_type == "Organization" else "users"
    endpoint = f"{scope}/{owner}/packages/container/{package.lower()}/versions"
    def inventory():
        return [v for page in pages(endpoint + "?per_page=100") for v in page]
    def heads():
        return {b["commit"]["sha"] for page in pages(f"repos/{repo}/branches?per_page=100")
                for b in page}
    def require_idle():
        # Include all nonterminal statuses, not just currently running jobs.
        for page in pages(f"repos/{repo}/actions/runs?per_page=100"):
            if any(r["status"] != "completed" for r in page["workflow_runs"]):
                raise ValueError("CI active or queued; finish it before pruning")
    versions = inventory()
    active_heads = heads()
    require_idle()
    delete, keep = plan_versions(versions, manifest_links(repo, versions), protected, active_heads)
    retained_shas = active_heads | {
        tag[4:] for v in versions if v["name"] in keep for tag in tags(v) if SHA_TAG.fullmatch(tag)
    }
    cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat(timespec="seconds")
    query = urlencode({"status": "completed", "created": "<" + cutoff, "per_page": 100})
    old_runs = [r for page in pages(f"repos/{repo}/actions/runs?{query}")
                for r in page["workflow_runs"] if r["head_sha"] not in retained_shas]
    if apply:
        require_idle()
        def identity(items):
            return {(v["id"], v["name"], tuple(sorted(tags(v)))) for v in items}
        if identity(inventory()) != identity(versions) or heads() != active_heads:
            raise ValueError("Package or branches changed during planning; run again")
    print(f"Keeping {len(keep)} required or independently owned manifests.")
    for v in delete:
        print("Deleting" if apply else "Would delete", "manifest", v["id"], tags(v), flush=True)
        if apply:
            gh("-X", "DELETE", f"{endpoint}/{v['id']}")
    for run in old_runs:
        print("Deleting" if apply else "Would delete", "expired CI run", run["id"])
        if apply:
            gh("-X", "DELETE", f"repos/{repo}/actions/runs/{run['id']}")
    if apply:
        remaining = {v["name"] for v in inventory()}
        if not keep <= remaining or remaining & {v["name"] for v in delete}:
            raise RuntimeError("Registry deletion result not verified")
    print(f"{len(delete)} obsolete manifests, {len(old_runs)} expired CI runs "
          f"{'removed' if apply else 'identified'}.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"), required=not os.environ.get("GITHUB_REPOSITORY"))
    parser.add_argument("--keep-digest", action="append", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    prune(args.repo, set(args.keep_digest), args.apply)
