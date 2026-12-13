import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / '.github/scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    import prepare_release as release
    import update_dependency_pins as updater


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        token = patch.dict(os.environ, GH_TOKEN='')
        token.start()
        self.addCleanup(token.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / 'poe2').mkdir()
        (self.root / 'manifest.json').write_text(json.dumps({'version': '1.1.0'}))
        (self.root / 'poe2/__init__.py').write_text("__version__ = '1.1.0'\n")
        (self.root / 'CHANGELOG.md').write_text('# Changelog\n\n## 1.1.0\n\n- New panel.\n\n## 1.0.0\n\n- Original release.\n')

    def test_notes_include_only_the_version_being_released(self):
        self.assertEqual(release.metadata(self.root), ('v1.1.0', '- New panel.\n'))

    def test_version_mismatch_blocks_release(self):
        (self.root / 'poe2/__init__.py').write_text("__version__ = '1.0.0'\n")
        with self.assertRaisesRegex(ValueError, 'versions must match'):
            release.metadata(self.root)

    def test_missing_notes_block_release(self):
        (self.root / 'CHANGELOG.md').write_text('# Changelog\n\n## Unreleased\n\n- New panel.\n')
        with self.assertRaisesRegex(ValueError, 'Add release notes'):
            release.metadata(self.root)

    def test_empty_notes_block_release(self):
        (self.root / 'CHANGELOG.md').write_text('# Changelog\n\n## 1.1.0\n\n## 1.0.0\n\n- Old release.\n')
        with self.assertRaisesRegex(ValueError, 'Add release notes'):
            release.metadata(self.root)

    def test_invalid_version_blocks_release(self):
        (self.root / 'manifest.json').write_text(json.dumps({'version': '1.1.0-beta'}))
        with self.assertRaisesRegex(ValueError, 'stable'):
            release.metadata(self.root)

    def upstream(self, tag, component, *, prerelease=False, draft=False):
        repo = updater.releases.REPOS[component]
        name = (f'PoB.Redux_{tag.removeprefix("v")}_amd64.AppImage' if component == 'pob_redux'
                else updater.releases.PINS[component]['name'])
        url = f'https://github.com/{repo}/releases/download/{tag}/{name}'
        payload = (component + tag).encode() * 1024
        assets = [{'name': name, 'size': len(payload), 'state': 'uploaded',
                   'digest': 'sha256:' + updater.digest(payload), 'browser_download_url': url}]
        if component == 'pob_redux':
            assets.append({'name': name.replace('amd64', 'aarch64')})
        return {
            'tag_name': tag, 'draft': draft, 'prerelease': prerelease, 'assets': assets,
        }, payload

    def run_update(self, optiscaler, scalpel, pob_redux=None, scalpel_beta=None):
        pins = self.root / 'poe2/release-pins.json'
        pins.write_text(json.dumps(updater.releases.PINS))
        if pob_redux is None:
            pob_redux = self.upstream(updater.releases.PINS['pob_redux']['tag'], 'pob_redux')
        if scalpel_beta is None:
            scalpel_beta = [self.upstream(updater.releases.PINS['scalpel_beta']['tag'], 'scalpel_beta', prerelease=True)]
        elif not isinstance(scalpel_beta, list):
            scalpel_beta = [scalpel_beta]
        latest_responses = {updater.releases.REPOS['optiscaler']: optiscaler,
                            updater.releases.REPOS['scalpel']: scalpel,
                            updater.releases.REPOS['pob_redux']: pob_redux}
        downloads = {metadata['assets'][0]['browser_download_url']: (metadata, payload)
                     for metadata, payload in [*latest_responses.values(), *scalpel_beta]}

        def fetch(url, limit, destination=None):
            if url == f"https://api.github.com/repos/{updater.releases.REPOS['scalpel_beta']}/releases?per_page=20":
                return json.dumps([metadata for metadata, _ in scalpel_beta]).encode()
            for repo, (metadata, _) in latest_responses.items():
                if url == f'https://api.github.com/repos/{repo}/releases/latest':
                    return json.dumps(metadata).encode()
            if url in downloads:
                metadata, payload = downloads[url]
                self.assertEqual(limit, metadata['assets'][0]['size'])
                destination.write_bytes(payload)
                return len(payload)
            self.fail(f'Unexpected download: {url}')

        with patch.object(updater.releases, 'fetch', side_effect=fetch) as network:
            changed = updater.update(self.root)
        return changed, json.loads(pins.read_text()), network.call_count

    def test_current_or_older_tags_do_not_download_assets_or_bump_version(self):
        current = updater.releases.PINS['optiscaler']['tag']
        changed, pins, requests = self.run_update(self.upstream(current, 'optiscaler'),
                                                  self.upstream('v0.0.1', 'scalpel'))
        self.assertFalse(changed)
        self.assertEqual(requests, 4)
        self.assertEqual(pins, updater.releases.PINS)
        self.assertEqual(release.metadata(self.root)[0], 'v1.1.0')

    def test_workflow_uses_gh_for_metadata_and_verifies_asset_separately(self):
        component = 'pob_redux'
        metadata, payload = self.upstream('v99.3.0', component)
        asset = metadata['assets'][0]

        def download(url, size, destination):
            destination.write_bytes(payload)
            return len(payload)

        with patch.dict(os.environ, GH_TOKEN='test-token'), \
                patch.object(updater.subprocess, 'check_output', return_value=json.dumps(metadata).encode()) as gh, \
                patch.object(updater.releases, 'fetch', side_effect=download) as fetch:
            pin = updater.new_pin(component, updater.releases.PINS[component])

        gh.assert_called_once_with(['gh', 'api', '--hostname', 'github.com',
                                    'repos/pobredux/pob-redux/releases/latest'])
        fetch.assert_called_once()
        self.assertEqual(fetch.call_args.args[:2], (asset['browser_download_url'], len(payload)))
        self.assertEqual(pin['sha256'], updater.digest(payload))

    def test_three_upstream_updates_create_one_patch_version(self):
        optiscaler = self.upstream('v99.1.0', 'optiscaler')
        scalpel = self.upstream('v99.2.0', 'scalpel')
        scalpel_beta = self.upstream('v99.3.0-rc1', 'scalpel_beta', prerelease=True)
        pob_redux = self.upstream('v99.3.0', 'pob_redux')
        changed, pins, requests = self.run_update(optiscaler, scalpel, pob_redux, scalpel_beta)
        self.assertTrue(changed)
        self.assertEqual(requests, 8)
        tag, notes = release.metadata(self.root)
        self.assertEqual(tag, 'v1.1.1')
        for component, (metadata, payload) in [('optiscaler', optiscaler), ('scalpel', scalpel),
                                                ('scalpel_beta', scalpel_beta), ('pob_redux', pob_redux)]:
            self.assertEqual(pins[component], {'tag': metadata['tag_name'], 'size': len(payload),
                                               'name': metadata['assets'][0]['name'], 'sha256': updater.digest(payload)})
            self.assertIn(metadata['tag_name'], notes)

    def test_scalpel_beta_tracks_rc_and_graduates_to_stable_while_ignoring_drafts(self):
        current_opti = self.upstream(updater.releases.PINS['optiscaler']['tag'], 'optiscaler')
        current_scalpel = self.upstream(updater.releases.PINS['scalpel']['tag'], 'scalpel')
        draft_beta = self.upstream('v100.0.0-rc1', 'scalpel_beta', prerelease=True, draft=True)
        rc2 = self.upstream('v99.0.0-rc2', 'scalpel_beta', prerelease=True)
        stable_99 = self.upstream('v99.0.0', 'scalpel_beta', prerelease=False)

        changed, pins, _ = self.run_update(current_opti, current_scalpel, scalpel_beta=[draft_beta, rc2])
        self.assertTrue(changed)
        self.assertEqual(pins['scalpel_beta']['tag'], 'v99.0.0-rc2')

        changed, pins, _ = self.run_update(current_opti, current_scalpel, scalpel_beta=[rc2, stable_99])
        self.assertTrue(changed)
        self.assertEqual(pins['scalpel_beta']['tag'], 'v99.0.0')

    def test_failed_asset_verification_leaves_pins_and_version_intact(self):
        optiscaler = self.upstream('v99.1.0', 'optiscaler')
        metadata, payload = self.upstream('v99.2.0', 'scalpel')
        with self.assertRaisesRegex(ValueError, 'failed size or SHA-256 verification'):
            self.run_update(optiscaler, (metadata, b'x' * len(payload)))
        self.assertEqual(json.loads((self.root / 'poe2/release-pins.json').read_text()), updater.releases.PINS)
        self.assertEqual(release.metadata(self.root)[0], 'v1.1.0')
