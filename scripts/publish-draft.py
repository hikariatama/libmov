#!/usr/bin/env python3
"""Draft release of the current VERSION. Each subcommand is one step of the job "Draft release".

find     decide what this run does: create the draft, update it, or nothing once the version is published
prepare  check the downloaded packages against release-assets.json and write SHA256SUMS
create   create the draft; its title and notes are written only here, so later edits stay
upload   replace the assets of the draft, remove stale ones and point the draft at this commit
check    confirm the release is still a draft at this commit with exactly the local assets

The workflow never publishes a release and never creates a tag: the tag appears when the owner publishes the draft.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import urllib.error
import urllib.parse
import urllib.request

APP = 'libmov'
SUMS = 'SHA256SUMS'


class GitHub:
    def __init__(self, repository, token, api_url='https://api.github.com'):
        self.repository = repository
        self.token = token
        self.api_url = api_url.rstrip('/')

    def request(self, method, path, data=None, *, upload=None):
        url = path if path.startswith('https://') else self.api_url + '/repos/' + self.repository + path
        headers = {'Authorization': 'Bearer ' + self.token, 'Accept': 'application/vnd.github+json',
                   'X-GitHub-Api-Version': '2022-11-28'}
        if upload is not None:
            payload = upload.read_bytes()
            headers['Content-Type'] = 'application/octet-stream'
        else:
            payload = json.dumps(data).encode() if data is not None else None
            headers['Content-Type'] = 'application/json'
        request = urllib.request.Request(url, data=payload, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=600) as response:
                raw = response.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
            raise RuntimeError(f'GitHub {method} request failed: HTTP {error.code}') from None

    def pages(self, path):
        page = 1
        while True:
            rows = self.request('GET', path + f'?per_page=100&page={page}')
            if not isinstance(rows, list):
                raise RuntimeError('GitHub did not return a list')
            yield from rows
            if len(rows) < 100:
                break
            page += 1


def tag_of(version):
    if not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', version):
        raise ValueError('VERSION must be X.Y.Z')
    return 'v' + version


def check_sha(sha):
    if not re.fullmatch(r'[0-9a-f]{40}', sha):
        raise ValueError('Invalid commit')
    return sha


def notes(version, sha):
    return (f'{APP} v{version}, built from {sha[:7]} on main.\n'
            '\n'
            'Download the DMG for your Mac:\n'
            f'- {APP}-{version}-macos-arm64.dmg — Apple silicon\n'
            f'- {APP}-{version}-macos-x86_64.dmg — Intel\n'
            '\n'
            f'Open the DMG and drag {APP}.app to Applications. The app is not notarized, so before the first launch run:\n'
            f'sudo xattr -cr /Applications/{APP}.app\n'
            '\n'
            f'{SUMS} lists the checksums of all assets.')


def find(github, version, sha, ref='refs/heads/main'):
    """Return ('none', None, notice), ('create', None, None) or ('update', release_id, None)."""
    tag = tag_of(version)
    check_sha(sha)
    if ref != 'refs/heads/main':
        raise ValueError('Drafts are built only from main')
    # GitHub can detach a draft from a tag that does not exist yet (tag_name becomes untagged-...); such a draft
    # of this version is still ours, and upload gives it the tag name back.
    releases = [r for r in github.pages('/releases') if r.get('tag_name') == tag or (
        r.get('draft') is True and str(r.get('tag_name', '')).startswith('untagged-') and r.get('name') == f'{APP} {tag}')]
    if any(r.get('draft') is not True for r in releases):
        return 'none', None, f'{tag} is already published; bump VERSION to release this commit'
    refs = github.request('GET', '/git/matching-refs/tags/' + tag) or []
    if any(r.get('ref') == 'refs/tags/' + tag for r in refs):
        raise RuntimeError(f'Tag {tag} exists without a published release')
    if len(releases) > 1:
        raise RuntimeError(f'Several drafts of {tag}; delete all but one')
    head = github.request('GET', '/git/ref/heads/main')
    if not head or head['object']['sha'] != sha:
        return 'none', None, 'main has a newer commit; its run replaces the draft'
    if releases:
        return 'update', releases[0]['id'], None
    return 'create', None, None


def local_assets(directory, expected):
    """Map each expected package and SHA256SUMS to its file; anything else in the directory is an error."""
    files = {}
    for path in Path(directory).rglob('*'):
        if path.is_symlink():
            raise ValueError('Distribution contains a symlink: ' + path.name)
        if not path.is_file() or path.name == SUMS:
            continue
        if path.name in files:
            raise ValueError('Distribution contains a duplicate file: ' + path.name)
        if path.stat().st_size == 0:
            raise ValueError('Distribution contains an empty file: ' + path.name)
        files[path.name] = path
    if set(files) != set(expected):
        missing = sorted(set(expected) - set(files))
        extra = sorted(set(files) - set(expected))
        raise ValueError(f'Distribution mismatch: missing={missing}, unexpected={extra}')
    return files


def prepare(directory, expected):
    files = local_assets(directory, expected)
    sums = Path(directory) / SUMS
    sums.write_text(''.join(hashlib.sha256(files[name].read_bytes()).hexdigest() + '  ' + name + '\n'
                            for name in sorted(files)))
    files[SUMS] = sums
    return files


def assets_with_sums(directory, expected):
    files = local_assets(directory, expected)
    sums = Path(directory) / SUMS
    if not sums.is_file():
        raise ValueError(SUMS + ' is missing; run prepare first')
    files[SUMS] = sums
    return files


def require_draft(github, release_id):
    release = github.request('GET', f'/releases/{release_id}')
    if not release or release.get('draft') is not True:
        raise RuntimeError('The release is no longer a draft; refusing further changes')
    return release


def create(github, version, sha):
    tag = tag_of(version)
    check_sha(sha)
    release = github.request('POST', '/releases', {
        'tag_name': tag, 'target_commitish': sha, 'name': f'{APP} {tag}', 'body': notes(version, sha),
        'draft': True, 'prerelease': False})
    if not release or release.get('draft') is not True:
        raise RuntimeError('GitHub did not create a draft')
    return release['id']


def upload(github, release_id, tag, sha, files):
    check_sha(sha)
    release = require_draft(github, release_id)
    remote = {a['name']: a for a in github.pages(f'/releases/{release_id}/assets')}
    base = release['upload_url'].split('{', 1)[0]
    uploaded = []
    for name, path in sorted(files.items()):
        require_draft(github, release_id)
        if name in remote:
            github.request('DELETE', f"/releases/assets/{remote[name]['id']}")
        asset = github.request('POST', base + '?name=' + urllib.parse.quote(name), upload=path)
        digest = 'sha256:' + hashlib.sha256(path.read_bytes()).hexdigest()
        if not asset or asset.get('size') != path.stat().st_size or asset.get('digest', digest) != digest:
            raise RuntimeError('Uploaded asset verification failed: ' + name)
        uploaded.append(asset)
    for asset in github.pages(f'/releases/{release_id}/assets'):
        if asset['name'] not in files:
            require_draft(github, release_id)
            print('removing stale asset ' + asset['name'])
            github.request('DELETE', f"/releases/assets/{asset['id']}")
    require_draft(github, release_id)
    # Only the tag name and target are set: the title and notes of an existing draft stay as the owner left them.
    # The tag name goes with every update, or GitHub detaches the draft from its future tag.
    release = github.request('PATCH', f'/releases/{release_id}', {'tag_name': tag, 'target_commitish': sha})
    if not release or release.get('draft') is not True:
        raise RuntimeError('The release is no longer a draft')
    return uploaded


def check(github, release_id, tag, sha, files):
    release = github.request('GET', f'/releases/{release_id}')
    if (not release or release.get('draft') is not True or release.get('tag_name') != tag
            or release.get('target_commitish') != sha):
        state = release and (release.get('draft'), release.get('tag_name'), release.get('target_commitish'))
        raise RuntimeError(f'Release {release_id} is not the draft {tag} at {sha}: {state}')
    remote = {a['name']: (a.get('size'), a.get('state')) for a in github.pages(f'/releases/{release_id}/assets')}
    local = {name: (path.stat().st_size, 'uploaded') for name, path in files.items()}
    if remote != local:
        raise RuntimeError(f'Draft assets differ from the local ones: missing={sorted(set(local) - set(remote))}, '
                           f'unexpected={sorted(set(remote) - set(local))}, '
                           f'different={sorted(n for n in set(local) & set(remote) if local[n] != remote[n])}')
    return release


def write_env(name, pairs):
    target = os.environ.get(name)
    if target:
        with open(target, 'a') as output:
            for key, value in pairs.items():
                output.write(f'{key}={value}\n')


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('command', choices=['find', 'prepare', 'create', 'upload', 'check'])
    parser.add_argument('directory', nargs='?', default='artifacts')
    args = parser.parse_args()

    root = Path(__file__).resolve().parents[1]
    version = (root / 'VERSION').read_text().strip()
    tag = tag_of(version)
    expected = [x['name'].replace('{version}', version)
                for x in json.loads((root / 'scripts/release-assets.json').read_text())]
    if args.command == 'prepare':
        files = prepare(args.directory, expected)
        print((Path(args.directory) / SUMS).read_text(), end='')
        return

    sha = os.environ['GITHUB_SHA']
    github = GitHub(os.environ['GITHUB_REPOSITORY'], os.environ['GH_TOKEN'])
    if args.command == 'find':
        action, release_id, notice = find(github, version, sha, os.environ.get('GITHUB_REF', ''))
        if notice:
            print('::notice::' + notice)
        write_env('GITHUB_OUTPUT', {'action': action})
        write_env('GITHUB_ENV', {'TAG': tag, **({'RELEASE_ID': release_id} if release_id else {})})
        print(f'{tag}: {action}' + (f' draft {release_id}' if release_id else ''))
    elif args.command == 'create':
        release_id = create(github, version, sha)
        write_env('GITHUB_ENV', {'RELEASE_ID': release_id})
        print(f'created draft {tag} ({release_id}) at {sha}')
    elif args.command == 'upload':
        uploaded = upload(github, os.environ['RELEASE_ID'], tag, sha, assets_with_sums(args.directory, expected))
        print(f'uploaded {len(uploaded)} assets to draft {tag}')
    else:
        files = assets_with_sums(args.directory, expected)
        release = check(github, os.environ['RELEASE_ID'], tag, sha, files)
        summary = os.environ.get('GITHUB_STEP_SUMMARY')
        if summary:
            with open(summary, 'a') as output:
                output.write(f"### [{release['name']}]({release['html_url']}) · draft at {sha[:7]}\n\n")
                output.write('| Asset | Bytes |\n| --- | ---: |\n')
                for name, path in sorted(files.items()):
                    output.write(f'| {name} | {path.stat().st_size} |\n')
        print(f'draft {tag} at {sha}: {len(files)} assets')


if __name__ == '__main__':
    main()
