import hashlib
import importlib.util
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location('publish_draft', Path(__file__).with_name('publish-draft.py'))
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)
SHA = 'a' * 40
OLD = 'b' * 40


class FakeGitHub:
    """The subset of the GitHub REST API the publisher uses, with drafts, tags and assets in memory."""

    def __init__(self, releases=(), tags=(), head=SHA):
        self.repository = 'hikariatama/libmov'
        self.releases = {r['id']: {'upload_url': f"https://uploads.github.com/{r['id']}/assets{{?name}}",
                                   'html_url': 'https://github.com/r', 'name': 'libmov ' + r['tag_name'],
                                   'body': '', 'target_commitish': OLD, **r} for r in releases}
        self.assets = {r['id']: list(r.get('assets', [])) for r in releases}
        self.tags = list(tags)
        self.head = head
        self.mutations = []
        self.next_id = 100

    def pages(self, path):
        if path == '/releases':
            return iter(list(self.releases.values()))
        release_id = int(path.split('/')[2])
        return iter(list(self.assets[release_id]))

    def request(self, method, path, data=None, *, upload=None):
        if method == 'GET':
            if path.startswith('/git/matching-refs/tags/'):
                prefix = 'refs/tags/' + path.rsplit('/', 1)[1]
                return [{'ref': t} for t in self.tags if t.startswith(prefix)]
            if path == '/git/ref/heads/main':
                return {'object': {'sha': self.head}}
            return self.releases.get(int(path.rsplit('/', 1)[1]))
        self.mutations.append((method, path, data))
        if method == 'POST' and path == '/releases':
            self.next_id += 1
            self.releases[self.next_id] = {'id': self.next_id, 'html_url': 'https://github.com/r',
                                           'upload_url': f'https://uploads.github.com/{self.next_id}/assets{{?name}}', **data}
            self.assets[self.next_id] = []
            return self.releases[self.next_id]
        if method == 'PATCH':
            current = self.releases[int(path.rsplit('/', 1)[1])]
            current.update(data)
            if current['draft'] and 'tag_name' not in data:
                # GitHub detaches a draft whose update omits the tag name.
                current['tag_name'] = 'untagged-0123456789abcdef0123'
            return current
        if method == 'DELETE':
            asset_id = int(path.rsplit('/', 1)[1])
            for assets in self.assets.values():
                assets[:] = [a for a in assets if a['id'] != asset_id]
            return None
        if upload is not None:
            release_id = int(path.split('/')[3])
            self.next_id += 1
            asset = {'id': self.next_id, 'name': path.split('?name=', 1)[1], 'size': upload.stat().st_size,
                     'state': 'uploaded', 'digest': 'sha256:' + hashlib.sha256(upload.read_bytes()).hexdigest()}
            self.assets[release_id].append(asset)
            return asset
        raise AssertionError(f'unexpected {method} {path}')


def draft(release_id=1, tag='v0.0.2', **fields):
    return {'id': release_id, 'tag_name': tag, 'draft': True, **fields}


class FindTests(unittest.TestCase):
    def test_new_version_creates_a_draft(self):
        self.assertEqual(release.find(FakeGitHub(), '0.0.2', SHA), ('create', None, None))

    def test_existing_draft_is_updated(self):
        github = FakeGitHub([draft(7)])
        self.assertEqual(release.find(github, '0.0.2', SHA), ('update', 7, None))

    def test_published_version_only_notices(self):
        github = FakeGitHub([{'id': 1, 'tag_name': 'v0.0.2', 'draft': False}], tags=['refs/tags/v0.0.2'])
        action, _, notice = release.find(github, '0.0.2', SHA)
        self.assertEqual(action, 'none')
        self.assertEqual(notice, 'v0.0.2 is already published; bump VERSION to release this commit')

    def test_tag_without_published_release_fails(self):
        for releases in ([], [draft()]):
            with self.assertRaisesRegex(RuntimeError, 'without a published release'):
                release.find(FakeGitHub(releases, tags=['refs/tags/v0.0.2']), '0.0.2', SHA)

    def test_longer_tag_with_the_same_prefix_is_not_this_tag(self):
        github = FakeGitHub(tags=['refs/tags/v0.0.20'])
        self.assertEqual(release.find(github, '0.0.2', SHA)[0], 'create')

    def test_several_drafts_fail(self):
        with self.assertRaisesRegex(RuntimeError, 'Several drafts'):
            release.find(FakeGitHub([draft(1), draft(2)]), '0.0.2', SHA)

    def test_only_main_releases(self):
        with self.assertRaises(ValueError):
            release.find(FakeGitHub(), '0.0.2', SHA, 'refs/heads/feature')

    def test_superseded_commit_leaves_the_draft_to_the_newer_run(self):
        self.assertEqual(release.find(FakeGitHub(head=OLD), '0.0.2', SHA)[0], 'none')

    def test_draft_detached_from_its_tag_is_still_this_version(self):
        github = FakeGitHub([draft(7, tag='untagged-0123456789abcdef0123', name='libmov v0.0.2'),
                             draft(8, tag='untagged-fedcba9876543210fedc', name='libmov v0.0.3')])
        self.assertEqual(release.find(github, '0.0.2', SHA), ('update', 7, None))

    def test_find_never_mutates(self):
        github = FakeGitHub([draft()])
        release.find(github, '0.0.2', SHA)
        self.assertEqual(github.mutations, [])


class AssetTests(unittest.TestCase):
    def test_prepare_writes_checksums_of_exact_packages(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / 'one').mkdir()
            (Path(root) / 'one' / 'a.dmg').write_bytes(b'a')
            (Path(root) / 'b.zip').write_bytes(b'b')
            files = release.prepare(root, ['a.dmg', 'b.zip'])
            self.assertEqual(set(files), {'a.dmg', 'b.zip', 'SHA256SUMS'})
            self.assertEqual((Path(root) / 'SHA256SUMS').read_text(),
                             hashlib.sha256(b'a').hexdigest() + '  a.dmg\n' + hashlib.sha256(b'b').hexdigest() + '  b.zip\n')

    def test_missing_or_unexpected_packages_fail(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / 'a.dmg').write_bytes(b'a')
            with self.assertRaises(ValueError):
                release.prepare(root, ['a.dmg', 'b.zip'])
            with self.assertRaises(ValueError):
                release.prepare(root, [])

    def test_empty_package_fails(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / 'a.dmg').write_bytes(b'')
            with self.assertRaises(ValueError):
                release.prepare(root, ['a.dmg'])


class DraftTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        (Path(self.root.name) / 'libmov-0.0.2-macos-arm64.dmg').write_bytes(b'new build')
        self.files = release.prepare(self.root.name, ['libmov-0.0.2-macos-arm64.dmg'])

    def tearDown(self):
        self.root.cleanup()

    def test_new_draft_has_the_standard_title_and_notes(self):
        github = FakeGitHub()
        release_id = release.create(github, '0.0.2', SHA)
        created = github.releases[release_id]
        self.assertTrue(created['draft'])
        self.assertEqual((created['tag_name'], created['name'], created['target_commitish']), ('v0.0.2', 'libmov v0.0.2', SHA))
        self.assertTrue(created['body'].startswith('libmov v0.0.2, built from aaaaaaa on main.\n'))
        self.assertIn('- libmov-0.0.2-macos-arm64.dmg — Apple silicon\n', created['body'])
        self.assertIn('sudo xattr -cr /Applications/libmov.app\n', created['body'])
        self.assertFalse(any(path.startswith('/git/') for _, path, _ in github.mutations))

    def test_upload_replaces_assets_and_target_but_keeps_title_and_notes(self):
        stale = {'id': 50, 'name': 'libmov-mac-arm64.dmg', 'size': 3, 'state': 'uploaded'}
        same = {'id': 51, 'name': 'SHA256SUMS', 'size': 1, 'state': 'uploaded'}
        github = FakeGitHub([draft(1, name='edited title', body='edited notes', assets=[stale, same])])
        release.upload(github, 1, 'v0.0.2', SHA, self.files)
        current = github.releases[1]
        self.assertEqual((current['name'], current['body'], current['target_commitish']), ('edited title', 'edited notes', SHA))
        self.assertEqual(sorted(a['name'] for a in github.assets[1]), ['SHA256SUMS', 'libmov-0.0.2-macos-arm64.dmg'])
        self.assertIn(('DELETE', '/releases/assets/50', None), github.mutations)
        self.assertIn(('DELETE', '/releases/assets/51', None), github.mutations)
        self.assertIn(('PATCH', '/releases/1', {'tag_name': 'v0.0.2', 'target_commitish': SHA}), github.mutations)
        self.assertFalse(any(path.startswith('/git/') for _, path, _ in github.mutations))
        self.assertEqual(release.check(github, 1, 'v0.0.2', SHA, self.files)['id'], 1)

    def test_upload_reattaches_a_detached_draft_to_its_tag(self):
        github = FakeGitHub([draft(1, tag='untagged-0123456789abcdef0123', name='libmov v0.0.2')])
        release.upload(github, 1, 'v0.0.2', SHA, self.files)
        self.assertEqual(github.releases[1]['tag_name'], 'v0.0.2')
        release.check(github, 1, 'v0.0.2', SHA, self.files)
        github.releases[1]['tag_name'] = 'untagged-0123456789abcdef0123'
        with self.assertRaises(RuntimeError):
            release.check(github, 1, 'v0.0.2', SHA, self.files)

    def test_upload_stops_when_the_owner_published_meanwhile(self):
        github = FakeGitHub([{'id': 1, 'tag_name': 'v0.0.2', 'draft': False}])
        with self.assertRaisesRegex(RuntimeError, 'no longer a draft'):
            release.upload(github, 1, 'v0.0.2', SHA, self.files)
        self.assertEqual(github.mutations, [])

    def test_check_rejects_other_target_or_assets(self):
        github = FakeGitHub([draft(1)])
        release.upload(github, 1, 'v0.0.2', SHA, self.files)
        with self.assertRaises(RuntimeError):
            release.check(github, 1, 'v0.0.2', OLD, self.files)
        github.assets[1].append({'id': 99, 'name': 'extra.zip', 'size': 1, 'state': 'uploaded'})
        with self.assertRaisesRegex(RuntimeError, 'extra.zip'):
            release.check(github, 1, 'v0.0.2', SHA, self.files)
        github.releases[1]['draft'] = False
        with self.assertRaises(RuntimeError):
            release.check(github, 1, 'v0.0.2', SHA, self.files)


if __name__ == '__main__':
    unittest.main()
