#!/usr/bin/env python3
# Copyright 2026 Google LLC.
# SPDX-License-Identifier: Apache-2.0

import argparse
import ast
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
from typing import Any
import zipfile

ROOT = Path(__file__).resolve().parent
DIST_DIR = ROOT / 'dist'
WORKFLOW_FILE = 'build.yml'
XZ_MAGIC = b'\xfd7zXZ\x00'
ZIP_MAGIC = b'PK\x03\x04'


def die(msg: str) -> None:
    print(f'Error: {msg}', file=sys.stderr)
    sys.exit(1)


def run_capture(cmd: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=ROOT, text=True, capture_output=True, check=check)


def gh_json(args: list[str]) -> Any:
    res = run_capture(['gh', *args], check=False)
    if res.returncode != 0:
        detail = res.stderr.strip() or res.stdout.strip()
        die(f"'gh {' '.join(args)}' failed:\n{detail}")
    return json.loads(res.stdout)


def load_build_versions(repo: str, commit_sha: str) -> tuple[str, str, str]:
    """Read OUTPUT_VERSION, NDK_VERSION, and RUST_VERSION from build.py at commit_sha."""
    res = run_capture(['git', 'show', f'{commit_sha}:build.py'], check=False)
    if res.returncode == 0:
        source = res.stdout
    else:
        api = run_capture([
            'gh', 'api',
            '-H', 'Accept: application/vnd.github.raw+json',
            f'repos/{repo}/contents/build.py?ref={commit_sha}',
        ], check=False)
        if api.returncode != 0:
            detail = api.stderr.strip() or api.stdout.strip()
            die(f'Could not read build.py at commit {commit_sha[:12]}:\n{detail}')
        source = api.stdout

    tree = ast.parse(source, filename=f'{commit_sha[:12]}:build.py')
    values: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if (
                isinstance(target, ast.Name)
                and target.id in {'OUTPUT_VERSION', 'NDK_VERSION', 'RUST_VERSION'}
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            ):
                values[target.id] = node.value.value

    missing = [k for k in ('OUTPUT_VERSION', 'NDK_VERSION', 'RUST_VERSION') if k not in values]
    if missing:
        die(f'Could not find {", ".join(missing)} in build.py at {commit_sha[:12]}')
    return values['OUTPUT_VERSION'], values['NDK_VERSION'], values['RUST_VERSION']


def get_commit_subject(commit_sha: str) -> str | None:
    res = run_capture(['git', 'log', '-1', '--format=%s', commit_sha], check=False)
    return res.stdout.strip() if res.returncode == 0 else None


def get_repo_name() -> str:
    data = gh_json(['repo', 'view', '--json', 'nameWithOwner'])
    return data['nameWithOwner']


def fetch_workflow_run(run_id: int | None) -> dict[str, Any]:
    if run_id is None:
        runs = gh_json([
            'run', 'list',
            '--workflow', WORKFLOW_FILE,
            '--limit', '1',
            '--json', 'databaseId',
        ])
        if not runs:
            die(f'No workflow runs found for {WORKFLOW_FILE}')
        run_id = runs[0]['databaseId']

    return gh_json([
        'run', 'view', str(run_id),
        '--json', 'databaseId,headSha,headBranch,status,conclusion,url,jobs',
    ])


def fetch_run_artifacts(repo: str, run_id: int) -> list[dict[str, Any]]:
    pages = gh_json([
        'api', '--paginate', '--slurp',
        f'repos/{repo}/actions/runs/{run_id}/artifacts',
    ])
    artifacts = [a for page in pages for a in page.get('artifacts', [])]

    # Keep the newest entry per artifact name in case jobs were re-run across attempts.
    by_name: dict[str, dict[str, Any]] = {}
    for artifact in artifacts:
        name = artifact['name']
        prev = by_name.get(name)
        if prev is None or artifact.get('created_at', '') > prev.get('created_at', ''):
            by_name[name] = artifact

    selected = [by_name[name] for name in sorted(by_name)]
    expired = [a['name'] for a in selected if a.get('expired')]
    if expired:
        die(f'Run #{run_id} has expired artifacts: {", ".join(expired)}')

    return selected


def check_release_and_tag(repo: str, tag: str, target_sha: str) -> None:
    rel = run_capture(['gh', 'release', 'view', tag, '--json', 'url'], check=False)
    if rel.returncode == 0:
        url = json.loads(rel.stdout).get('url', tag)
        die(f'Release {tag!r} already exists: {url}')

    ref = run_capture(['gh', 'api', f'repos/{repo}/git/ref/tags/{tag}'], check=False)
    if ref.returncode == 0:
        obj = json.loads(ref.stdout)['object']
        tag_sha = obj['sha']
        if obj.get('type') == 'tag':
            tag_obj = gh_json(['api', f'repos/{repo}/git/tags/{tag_sha}'])
            tag_sha = tag_obj['object']['sha']
        if tag_sha != target_sha:
            die(
                f'Remote tag {tag!r} already exists on commit {tag_sha[:12]}, '
                f'which does not match run commit {target_sha[:12]}.'
            )


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def verify_cached_artifact(dest: Path, artifact: dict[str, Any]) -> bool:
    if not dest.is_file():
        return False
    expected_size = artifact.get('size_in_bytes')
    if expected_size is not None and dest.stat().st_size != expected_size:
        return False
    digest = artifact.get('digest') or ''
    if digest.startswith('sha256:'):
        return sha256_file(dest) == digest.removeprefix('sha256:')
    return False


def download_artifact(repo: str, artifact: dict[str, Any], out_dir: Path) -> Path:
    name = artifact['name']
    dest = out_dir / name
    size_mib = artifact.get('size_in_bytes', 0) / (1024 * 1024)

    if verify_cached_artifact(dest, artifact):
        print(f'  [cached] {name} ({size_mib:.1f} MiB)', flush=True)
        return dest

    print(f'  [downloading] {name} ({size_mib:.1f} MiB)...', flush=True)
    part = dest.with_name(f'{name}.part')
    part.unlink(missing_ok=True)

    proc = subprocess.Popen(
        ['gh', 'api', f'repos/{repo}/actions/artifacts/{artifact["id"]}/zip'],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdout is not None and proc.stderr is not None

    hasher = hashlib.sha256()
    written = 0
    try:
        with part.open('wb') as f:
            while chunk := proc.stdout.read(1024 * 1024):
                f.write(chunk)
                hasher.update(chunk)
                written += len(chunk)
    finally:
        proc.stdout.close()

    stderr_text = proc.stderr.read().decode(errors='replace').strip()
    proc.stderr.close()
    rc = proc.wait()
    if rc != 0:
        part.unlink(missing_ok=True)
        raise RuntimeError(f'Failed to download {name}: {stderr_text or f"exit code {rc}"}')

    expected_size = artifact.get('size_in_bytes')
    if expected_size is not None and written != expected_size:
        part.unlink(missing_ok=True)
        raise RuntimeError(f'Size mismatch for {name}: got {written}, expected {expected_size}')

    digest = artifact.get('digest') or ''
    if digest.startswith('sha256:'):
        expected_sha = digest.removeprefix('sha256:')
        actual_sha = hasher.hexdigest()
        if actual_sha != expected_sha:
            part.unlink(missing_ok=True)
            raise RuntimeError(f'SHA-256 mismatch for {name}: got {actual_sha}, expected {expected_sha}')

    with part.open('rb') as f:
        magic = f.read(6)

    if magic.startswith(ZIP_MAGIC) and name.endswith('.tar.xz'):
        # Fallback if a workflow ever uploads zipped artifacts (archive: true).
        with zipfile.ZipFile(part) as zf:
            members = [m for m in zf.namelist() if m.endswith('.tar.xz')]
            if len(members) != 1:
                part.unlink(missing_ok=True)
                raise RuntimeError(f'Unexpected zip contents in artifact {name}: {zf.namelist()}')
            extracted = dest.with_name(f'{name}.extracted')
            with zf.open(members[0]) as src, extracted.open('wb') as dst:
                shutil.copyfileobj(src, dst, length=1024 * 1024)
            extracted.replace(dest)
            part.unlink(missing_ok=True)
    else:
        if name.endswith('.tar.xz') and magic != XZ_MAGIC:
            part.unlink(missing_ok=True)
            raise RuntimeError(f'Downloaded file {name} does not have valid xz header: {magic!r}')
        part.replace(dest)

    print(f'  [done] {name} ({size_mib:.1f} MiB)', flush=True)
    return dest


def download_all_artifacts(repo: str, artifacts: list[dict[str, Any]], out_dir: Path) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    paths_by_name: dict[str, Path] = {}
    max_workers = min(len(artifacts), 3)
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {
            pool.submit(download_artifact, repo, artifact, out_dir): artifact['name']
            for artifact in artifacts
        }
        for fut in as_completed(futures):
            name = futures[fut]
            paths_by_name[name] = fut.result()

    return [paths_by_name[name] for name in sorted(paths_by_name)]


def parse_source_properties(text: str) -> dict[str, str]:
    props: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        k, v = line.split('=', 1)
        props[k.strip()] = v.strip()
    return props


def read_ndk_revision_from_archives(archives: list[Path], output_version: str, ndk_version: str) -> str:
    target = f'ondk-{output_version}/source.properties'
    # Prefer darwin archives first: source.properties sits before toolchains/ on APFS.
    ordered = sorted(archives, key=lambda p: (0 if 'darwin' in p.name else 1, p.name))

    for archive in ordered:
        with tarfile.open(archive, mode='r|xz') as tf:
            for member in tf:
                if member.name.lstrip('./') == target:
                    f = tf.extractfile(member)
                    if f is None:
                        continue
                    props = parse_source_properties(f.read().decode('utf-8'))
                    release_name = props.get('Pkg.ReleaseName')
                    if release_name and release_name != ndk_version:
                        die(
                            f'NDK version mismatch: build.py has {ndk_version!r}, '
                            f'but {archive.name} contains {release_name!r}'
                        )
                    base_rev = props.get('Pkg.BaseRevision') or props.get('Pkg.Revision', '').split('-', 1)[0]
                    if base_rev:
                        return base_rev
                    die(f'Could not find Pkg.BaseRevision or Pkg.Revision in {target} of {archive.name}')

    die(f'Could not locate {target} in downloaded artifacts')
    raise AssertionError('unreachable')


def format_release_notes(ndk_version: str, ndk_revision: str, rust_version: str, run_url: str) -> str:
    return (
        f'Android NDK: {ndk_version} ({ndk_revision})\n'
        f'Rust: {rust_version}\n'
        f'Assets generated by action: {run_url}'
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description='Verify the latest ONDK workflow run, download its artifacts, and publish a GitHub release.',
    )
    parser.add_argument(
        '--run-id', type=int, default=None,
        help=f'Use a specific workflow run ID instead of the latest {WORKFLOW_FILE} run',
    )
    parser.add_argument(
        '--draft', action='store_true',
        help='Create the GitHub release as a draft instead of publishing immediately',
    )
    parser.add_argument(
        '--dry-run', action='store_true',
        help='Run all checks and print planned release details without downloading or publishing',
    )
    parser.add_argument(
        '--keep-artifacts', action='store_true',
        help='Keep downloaded artifacts under dist/ after creating the release',
    )
    args = parser.parse_args()

    if shutil.which('gh') is None:
        die('GitHub CLI (gh) is required but not found in PATH')

    repo = get_repo_name()

    print('Fetching workflow run...')
    run = fetch_workflow_run(args.run_id)
    run_id: int = run['databaseId']
    run_sha: str = run['headSha']
    run_url: str = run['url']
    output_version, ndk_version, rust_version = load_build_versions(repo, run_sha)
    subject = get_commit_subject(run_sha)
    commit_desc = f'{run_sha[:12]} ({subject})' if subject else run_sha[:12]

    print(f'  Repository:     {repo}')
    print(f'  Run #{run_id}: {run_url}')
    print(f'  Run commit:     {commit_desc} (branch: {run.get("headBranch", "?")})')
    print(f'  Release target: ONDK {output_version} (NDK {ndk_version}, Rust {rust_version})')

    print('\nChecking build status and artifacts...')
    jobs: list[dict[str, Any]] = run.get('jobs', [])
    if not jobs:
        die(f'Workflow run #{run_id} has no jobs')

    failed_or_pending: list[str] = []
    for job in sorted(jobs, key=lambda j: j['name']):
        status = job.get('status') or 'unknown'
        conclusion = job.get('conclusion') or status
        print(f'  [{conclusion}] {job["name"]}')
        if status != 'completed' or conclusion != 'success':
            failed_or_pending.append(f'{job["name"]} ({status}/{conclusion})')

    if run.get('status') != 'completed':
        die(f'Workflow run #{run_id} is not completed yet (status: {run.get("status")})')
    if run.get('conclusion') != 'success' or failed_or_pending:
        detail = '; '.join(failed_or_pending) if failed_or_pending else f'run conclusion: {run.get("conclusion")}'
        die(f'Not all builds succeeded in run #{run_id}: {detail}')

    artifacts = fetch_run_artifacts(repo, run_id)
    if not artifacts:
        die(f'No artifacts found for workflow run #{run_id}')
    if len(artifacts) != len(jobs):
        die(
            f'Expected {len(jobs)} artifacts (one per build job), '
            f'but found {len(artifacts)}: {", ".join(a["name"] for a in artifacts)}'
        )

    expected_prefix = f'ondk-{output_version}-'
    bad_names = [a['name'] for a in artifacts if not (a['name'].startswith(expected_prefix) and a['name'].endswith('.tar.xz'))]
    if bad_names:
        die(
            f'Artifact names do not match OUTPUT_VERSION={output_version!r}: '
            f'{", ".join(bad_names)}'
        )

    print(f'  Found {len(artifacts)} valid artifacts:')
    for a in artifacts:
        print(f'    - {a["name"]} ({a.get("size_in_bytes", 0) / (1024 * 1024):.1f} MiB)')

    check_release_and_tag(repo, output_version, run_sha)

    if args.dry_run:
        notes = format_release_notes(ndk_version, '<from source.properties>', rust_version, run_url)
        print('\nDry run summary:')
        print(f'  Tag:    {output_version}')
        print(f'  Title:  ONDK {output_version}')
        print(f'  Target: {run_sha}')
        print(f'  Draft:  {args.draft}')
        print('  Notes:')
        for line in notes.splitlines():
            print(f'    {line}')
        return

    download_dir = DIST_DIR / f'release-{run_id}'
    print(f'\nDownloading artifacts to {download_dir.relative_to(ROOT)}...')
    try:
        downloaded = download_all_artifacts(repo, artifacts, download_dir)
    except RuntimeError as e:
        die(str(e))

    print('\nInspecting source.properties from downloaded archive...')
    ndk_revision = read_ndk_revision_from_archives(downloaded, output_version, ndk_version)
    notes = format_release_notes(ndk_version, ndk_revision, rust_version, run_url)
    title = f'ONDK {output_version}'

    print('\nCreating GitHub release and uploading artifacts...')
    print(f'  Tag:    {output_version}')
    print(f'  Title:  {title}')
    print(f'  Target: {run_sha}')
    print('  Notes:')
    for line in notes.splitlines():
        print(f'    {line}')
    print()

    cmd = [
        'gh', 'release', 'create', output_version,
        *(str(p) for p in downloaded),
        '--target', run_sha,
        '--title', title,
        '--notes', notes,
    ]
    if args.draft:
        cmd.append('--draft')

    subprocess.run(cmd, cwd=ROOT, check=True)

    if not args.keep_artifacts:
        shutil.rmtree(download_dir, ignore_errors=True)
        # Remove dist/ if it is now empty.
        try:
            DIST_DIR.rmdir()
        except OSError:
            pass


if __name__ == '__main__':
    main()
