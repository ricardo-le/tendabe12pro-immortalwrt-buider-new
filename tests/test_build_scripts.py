"""Offline regressions for config preparation and firmware publication."""
import contextlib
import hashlib
import io
import json
import pathlib
import shutil
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'scripts'))
import check_config
import collect_outputs
import derive_honk_config
import fetch_luci
import fetch_maofan
import prepare
import release_notes
import stage_release
import variants


class Workspace(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)

    def quiet(self):
        stack = contextlib.ExitStack()
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        return stack


class ConfigTests(Workspace):
    def test_committed_honk_snapshot_matches_base_config(self):
        target = self.root / 'honk.config'
        with self.quiet():
            derive_honk_config.main(REPO / 'tendabe12pro.config', target)
        self.assertEqual(target.read_bytes(), (REPO / 'tendabe12pro-honk.config').read_bytes())

    def test_derivation_overrides_disabled_packages_without_duplicate_symbols(self):
        source = self.root / 'source.config'
        target = self.root / 'honk.config'
        source.write_text('# CONFIG_PACKAGE_kmod-veth is not set\n'
                          'CONFIG_PACKAGE_luci-app-honk=m\n'
                          'CONFIG_PACKAGE_xray-core=y\n')
        with self.quiet():
            derive_honk_config.main(source, target)
        lines = target.read_text().splitlines()
        self.assertIn('CONFIG_PACKAGE_kmod-veth=y', lines)
        self.assertIn('CONFIG_PACKAGE_luci-app-honk=y', lines)
        self.assertNotIn('# CONFIG_PACKAGE_kmod-veth is not set', lines)
        self.assertNotIn('CONFIG_PACKAGE_luci-app-honk=m', lines)
        self.assertIn('# CONFIG_PACKAGE_xray-core is not set', lines)

    def test_derivation_enables_honk_kernel_prerequisites(self):
        source, target = self.root / 'source', self.root / 'target'
        source.write_text('# CONFIG_KERNEL_DEBUG_INFO is not set\n'
                          '# CONFIG_KERNEL_CGROUPS is not set\n'
                          '# CONFIG_KERNEL_CGROUP_BPF is not set\n'
                          'CONFIG_KERNEL_DEBUG_INFO_REDUCED=y\n'
                          'CONFIG_KERNEL_DEBUG_INFO_BTF=y\n')
        with self.quiet():
            derive_honk_config.main(source, target)
        lines = target.read_text().splitlines()
        for line in ('CONFIG_KERNEL_DEBUG_INFO=y', 'CONFIG_KERNEL_CGROUPS=y',
                     'CONFIG_KERNEL_CGROUP_BPF=y',
                     '# CONFIG_KERNEL_DEBUG_INFO_REDUCED is not set',
                     '# CONFIG_KERNEL_DEBUG_INFO_BTF is not set'):
            self.assertIn(line, lines)

    def test_passwall_rejects_honk_payload(self):
        config = self.root / '.config'
        config.write_text('\n'.join(variants.VARIANTS['passwall']['required']) +
                          '\nCONFIG_PACKAGE_honk=y\n')
        with self.quiet(), self.assertRaises(SystemExit):
            check_config.check(config, 'passwall')


class ImageTests(Workspace):
    KERNEL_OPTIONS = '''CONFIG_BPF=y
CONFIG_BPF_SYSCALL=y
CONFIG_BPF_JIT=y
CONFIG_CGROUP_BPF=y
CONFIG_NET_SCHED=y
CONFIG_NET_CLS_ACT=y
CONFIG_NET_XGRESS=y
CONFIG_NET_NS=y
CONFIG_NF_TABLES=m
CONFIG_NF_TABLES_INET=y
CONFIG_NFT_CT=m
CONFIG_NFT_QUEUE=m
CONFIG_NETFILTER_NETLINK_QUEUE=m
CONFIG_DEBUG_INFO=y
'''

    def kernel_config(self, text, version='6.18.60'):
        path = self.root / f'build_dir/target-aarch64/linux-mediatek_filogic/linux-{version}/.config'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def test_honk_kernel_accepts_module_dependencies(self):
        self.kernel_config(self.KERNEL_OPTIONS)
        info = collect_outputs.check_kernel(self.root, 'honk')
        self.assertEqual(info['kernel_version'], '6.18.60')
        self.assertTrue(info['cgroup_bpf'])

    def test_honk_kernel_rejects_missing_datapath_capability(self):
        self.kernel_config(self.KERNEL_OPTIONS.replace('CONFIG_NET_XGRESS=y\n', ''))
        with self.quiet(), self.assertRaises(SystemExit):
            collect_outputs.check_kernel(self.root, 'honk')

    def test_honk_kernel_rejects_unsupported_version(self):
        self.kernel_config(self.KERNEL_OPTIONS, version='6.6.100')
        with self.quiet(), self.assertRaises(SystemExit):
            collect_outputs.check_kernel(self.root, 'honk')

    def image(self, members):
        path = self.root / 'sysupgrade.bin'
        with tarfile.open(path, 'w') as archive:
            for name, data, kind in members:
                entry = tarfile.TarInfo('sysupgrade-tenda_be12-pro/' + name)
                entry.type = kind
                entry.size = len(data)
                archive.addfile(entry, io.BytesIO(data))
        return path

    def test_valid_sysupgrade_kernel(self):
        path = self.image([('kernel', b'kernel', tarfile.REGTYPE),
                           ('root', b'rootfs', tarfile.REGTYPE)])
        self.assertEqual(collect_outputs.kernel_size(path), 6)

    def test_rejects_empty_duplicate_or_nonregular_kernel(self):
        for members in (
            [('kernel', b'', tarfile.REGTYPE), ('root', b'root', tarfile.REGTYPE)],
            [('kernel', b'x', tarfile.REGTYPE), ('kernel', b'x', tarfile.REGTYPE),
             ('root', b'root', tarfile.REGTYPE)],
            [('kernel', b'', tarfile.SYMTYPE), ('root', b'root', tarfile.REGTYPE)],
            [('kernel', b'x', tarfile.REGTYPE)],
        ):
            with self.subTest(members=members):
                self.assertIsNone(collect_outputs.kernel_size(self.image(members)))

    def test_installed_manifest_checks_variant_packages(self):
        manifest = self.root / 'device.manifest'
        # A valid honk manifest must not contain Xray even if .config was clean.
        names = ['honk', 'luci-app-honk', 'luci-lib-daeuniverse',
                 'vmlinux-btf-local', 'kmod-veth', 'kmod-nft-queue',
                 'kmod-nfnetlink-queue', 'kmod-sched-bpf', 'kmod-sched-core',
                 'v2ray-geoip', 'v2ray-geosite', 'openssh-sftp-server',
                 'luci-theme-maofan', 'luci-app-maofan', 'maofan-data', 'maofan-stun', 'nlbwmon']
        manifest.write_text(''.join(f'{name} - 1-r1\n' for name in names))
        collect_outputs.check_manifest(manifest, 'honk')
        manifest.write_text(manifest.read_text() + 'xray-core - 1-r1\n')
        with self.quiet(), self.assertRaises(SystemExit):
            collect_outputs.check_manifest(manifest, 'honk')
        manifest.write_text('honk - 1-r1\n')
        with self.quiet(), self.assertRaises(SystemExit):
            collect_outputs.check_manifest(manifest, 'honk')


class CollectTests(Workspace):
    def buildroot(self, kernel_bytes):
        prebuilt = self.root / 'xray-prebuilt'
        prebuilt.mkdir(exist_ok=True)
        (prebuilt / 'release.json').write_text(json.dumps({
            'tag': 'v1', 'binary_sha256': hashlib.sha256(b'xray').hexdigest()}))
        binary = self.root / 'staging_dir/target-aarch64/root-mediatek/usr/bin/xray'
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_bytes(b'xray')
        images = self.root / 'bin/targets/mediatek/filogic'
        images.mkdir(parents=True, exist_ok=True)
        image = images / 'immortalwrt-tenda_be12-pro-sysupgrade.bin'
        with tarfile.open(image, 'w') as archive:
            for name, data in [('kernel', b'k' * kernel_bytes), ('root', b'rootfs')]:
                member = tarfile.TarInfo('sysupgrade-tenda_be12-pro/' + name)
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))
        (images / 'immortalwrt-tenda_be12-pro.manifest').write_text(
            'luci-app-passwall - 1-r1\nxray-core - 1-r1\nopenssh-sftp-server - 1-r1\n'
            'luci-theme-maofan - 1.3.6-r1\nluci-app-maofan - 1.3.6-r1\n'
            'maofan-data - 1.3.6-r1\nmaofan-stun - 1.3.1-r1\nnlbwmon - 2025-06-02-r2\n')
        (self.root / 'source-commit.txt').write_text('abc\n')
        (self.root / 'source-metadata.json').write_text('{"variant":"passwall"}\n')
        return image

    def test_kernel_exactly_fits_partition(self):
        image = self.buildroot(6 * 1024 * 1024)
        with self.quiet():
            collect_outputs.collect(self.root, self.root / 'output', 'passwall')
        self.assertTrue((self.root / 'output' / image.name).is_file())

    def test_kernel_overflow_is_not_collected(self):
        self.buildroot(6 * 1024 * 1024 + 1)
        with self.quiet(), self.assertRaises(SystemExit):
            collect_outputs.collect(self.root, self.root / 'output', 'passwall')
        self.assertFalse((self.root / 'output').exists())


class ReleaseTests(Workspace):
    def artifact(self, variant='passwall', flat=False):
        directory = self.root / 'release'
        if not flat:
            directory /= 'firmware-' + variant
        directory.mkdir(parents=True, exist_ok=True)
        payload = 'xray' if variant == 'passwall' else 'honk'
        image = 'immortalwrt-tenda_be12-pro-sysupgrade.bin'
        record = {'variant': variant, 'payload': payload, 'images': [image]}
        source = {'variant': variant, 'immortalwrt_branch': 'master',
                  'immortalwrt_commit': 'abc', 'input_config_sha256': '123',
                  'passwall_version': '1', 'feeds': {}}
        for name, data in [('variant.json', record), ('source-metadata.json', source),
                           (payload + '-release.json', {'tag': 'v1', 'asset': 'asset',
                                                       'binary_size': 1024})]:
            (directory / name).write_text(json.dumps(data))
        (directory / image).write_bytes(b'firmware')
        (directory / 'immortalwrt-commit.txt').write_text('abc\n')
        (directory / 'device.manifest').write_text(payload + ' - 1-r1\n')
        return directory, image

    def test_complete_variant_has_prefixed_assets_and_correct_checksums(self):
        directory, image = self.artifact()
        with self.quiet():
            stage_release.main(self.root / 'release', self.root / 'upload')
        self.assertEqual((self.root / 'upload' / ('passwall-' + image)).read_bytes(), b'firmware')
        for line in (self.root / 'upload/SHA256SUMS').read_text().splitlines():
            digest, name = line.split('  ')
            self.assertEqual(digest, hashlib.sha256((self.root / 'upload' / name).read_bytes()).hexdigest())
        self.assertEqual(list(release_notes.load(self.root / 'release')), ['passwall'])

    def test_partial_download_is_not_published_or_listed_in_notes(self):
        self.artifact()
        directory, image = self.artifact('honk')
        (directory / image).unlink()
        with self.quiet():
            stage_release.main(self.root / 'release', self.root / 'upload')
            notes = release_notes.load(self.root / 'release')
        self.assertEqual(list(notes), ['passwall'])
        self.assertFalse(any(p.name.startswith('honk-') for p in (self.root / 'upload').iterdir()))

    def test_mislabelled_artifact_is_not_published(self):
        directory, _ = self.artifact()
        record = json.loads((directory / 'variant.json').read_text())
        record['variant'] = 'honk'
        (directory / 'variant.json').write_text(json.dumps(record))
        with self.quiet(), self.assertRaises(SystemExit):
            stage_release.main(self.root / 'release', self.root / 'upload')

    def test_single_flat_download_still_works(self):
        self.artifact(flat=True)
        with self.quiet():
            stage_release.main(self.root / 'release', self.root / 'upload')
        self.assertEqual(list(release_notes.load(self.root / 'release')), ['passwall'])

    def test_empty_downloads_fail(self):
        (self.root / 'release').mkdir()
        with self.quiet(), self.assertRaises(SystemExit):
            stage_release.main(self.root / 'release', self.root / 'upload')


class LuciTests(Workspace):
    def test_staging_into_source_repository_is_rejected(self):
        # Before any download/deletion, catch accidental use of the builder
        # itself as the buildroot. The vendored files must survive unchanged.
        source = self.root / 'package/luci-app-honk/Makefile'
        for name in fetch_luci.PACKAGES:
            shutil.copytree(REPO / 'package' / name, self.root / 'package' / name)
        baseline = source.read_text()
        with mock.patch.object(fetch_luci, '_stage_upstream', side_effect=RuntimeError('offline')):
            with self.quiet(), self.assertRaises((SystemExit, ValueError)):
                fetch_luci.stage(self.root, self.root)
        self.assertTrue(source.is_file())
        self.assertEqual(source.read_text(), baseline)

    def test_explicit_pin_does_not_silently_fall_back(self):
        with mock.patch.object(fetch_luci, '_stage_upstream', side_effect=RuntimeError('no such ref')):
            with self.quiet(), self.assertRaises((RuntimeError, SystemExit)):
                fetch_luci.stage(self.root, REPO, ref='missing-pinned-commit')
        self.assertFalse((self.root / 'luci-apps.json').exists())

    def test_default_fallback_replaces_stale_files(self):
        stale = self.root / 'package/luci-app-honk/stale.js'
        stale.parent.mkdir(parents=True)
        stale.write_text('stale upstream file')
        with mock.patch.object(fetch_luci, '_stage_upstream', side_effect=RuntimeError('offline')):
            with self.quiet(), mock.patch.dict('os.environ', {}, clear=True):
                result = fetch_luci.stage(self.root, REPO)
        self.assertEqual(result['source'], 'vendored')
        self.assertFalse(stale.exists())
        helper = self.root / 'package/luci-lib-daeuniverse/root/usr/libexec/daeuniverse-pkg'
        self.assertTrue(helper.stat().st_mode & 0o111)


class PasswallPatchTests(Workspace):
    BROKEN_MAKEFILE = (
        'PKG_NAME:=shadowsocks-rust\n'
        'PKG_VERSION:=1.24.0\n'
        'PKG_RELEASE:=2\n'
        'PKG_SOURCE:=$(PKG_NAME)-$(PKG_VERSION)-vendor.tar.zst\n'
        'PKG_SOURCE_PROTO:=cargo-vendor-github\n'
        'PKG_VENDOR_HASH:=a89865d1c5203de1b732017dd032e85f943d1592e8d3152eb7d2c4f3fca387bf\n'
        'PKG_HASH:=27ab5b2afac5dbd037e08767efada6ca38a6a64e72ce05358f7ca7fe9e4ca895\n'
    )

    def write_makefile(self, content):
        makefile = self.root / 'feeds/packages/net/shadowsocks-rust/Makefile'
        makefile.parent.mkdir(parents=True, exist_ok=True)
        makefile.write_text(content)
        return makefile

    def test_patches_broken_shadowsocks_rust_vendor_hash_once(self):
        makefile = self.write_makefile(self.BROKEN_MAKEFILE)
        with self.quiet():
            self.assertTrue(prepare.patch_shadowsocks_rust(self.root))
            self.assertFalse(prepare.patch_shadowsocks_rust(self.root))
        updated = makefile.read_text()
        self.assertIn('PKG_HASH:=skip\n', updated)
        self.assertIn(
            'PKG_VENDOR_HASH:=a89865d1c5203de1b732017dd032e85f943d1592e8d3152eb7d2c4f3fca387bf\n',
            updated,
        )

    def test_leaves_fixed_or_newer_shadowsocks_rust_untouched(self):
        fixed = self.BROKEN_MAKEFILE.replace(
            prepare.SHADOWSOCKS_RUST_BROKEN_HASH,
            '542396b6facd6af130920fe792a57df2c6d8be08e5eadcf5e87806ee4d6c30f9',
        )
        newer = self.BROKEN_MAKEFILE.replace('PKG_VERSION:=1.24.0', 'PKG_VERSION:=1.25.0')
        for content in (fixed, newer):
            makefile = self.write_makefile(content)
            with self.quiet():
                self.assertFalse(prepare.patch_shadowsocks_rust(self.root))
            self.assertEqual(makefile.read_text(), content)

    def test_missing_shadowsocks_rust_makefile_is_noop(self):
        with self.quiet():
            self.assertFalse(prepare.patch_shadowsocks_rust(self.root))


class MaofanTests(Workspace):
    def make_tarball(self, extra=None, skip=()):
        buf = io.BytesIO()
        prefix = 'luci-theme-maofan-1.3.6/packages/'
        with tarfile.open(fileobj=buf, mode='w:gz') as tf:
            for rel in fetch_maofan.REQUIRED:
                if rel in skip:
                    continue
                content = (b'PKG_VERSION:=1.3.6\n' if rel == 'luci-theme-maofan/Makefile'
                           else b'#!/bin/sh\nexit 0\n')
                info = tarfile.TarInfo(prefix + rel)
                info.size = len(content)
                info.mode = 0o644
                tf.addfile(info, io.BytesIO(content))
            # Hardware-specific package that must be ignored
            ignored = b'screen'
            info = tarfile.TarInfo(prefix + 'maofan-screen/Makefile')
            info.size = len(ignored)
            tf.addfile(info, io.BytesIO(ignored))
            for name, content in (extra or {}).items():
                info = tarfile.TarInfo(name)
                info.size = len(content)
                tf.addfile(info, io.BytesIO(content))
        return buf.getvalue()

    def test_extracts_required_packages_sets_modes_and_activation_script(self):
        archive = self.make_tarball()
        with mock.patch.object(fetch_maofan, 'latest_tag', return_value=('v1.3.6', '2026-12-30T03:34:09Z')), \
                mock.patch.object(fetch_maofan, 'fetch', return_value=archive):
            with self.quiet():
                meta = fetch_maofan.stage(self.root)
        self.assertEqual(meta['ref'], 'v1.3.6')
        self.assertEqual(meta['version'], '1.3.6')
        self.assertFalse((self.root / 'package/maofan/maofan-screen').exists())
        activate = self.root / 'package/maofan/luci-theme-maofan/root/etc/uci-defaults/99-luci-theme-maofan'
        self.assertTrue(activate.is_file())
        self.assertTrue(activate.stat().st_mode & 0o111)
        script = activate.read_text()
        self.assertIn("uci -q set luci.main.mediaurlbase='/luci-static/maofan'", script)
        self.assertIn('[ "${PKG_UPGRADE:-0}" = "1" ] && exit 0', script)
        for exec_rel in (
            'luci-theme-maofan/root/etc/uci-defaults/30-luci-theme-maofan',
            'maofan-data/root/etc/init.d/maofan-collector',
            'maofan-data/root/usr/libexec/maofan-run',
            'maofan-data/root/usr/libexec/maofan-upgrade.sh',
            'maofan-data/root/usr/libexec/rpcd/maofan',
        ):
            self.assertTrue((self.root / 'package/maofan' / exec_rel).stat().st_mode & 0o111, exec_rel)
        self.assertTrue((self.root / 'maofan.json').is_file())

    def test_rejects_unsafe_tarball_paths_and_missing_required_files(self):
        unsafe = self.make_tarball(extra={'../escape': b'bad'})
        with self.assertRaises(RuntimeError):
            fetch_maofan.extract_packages(unsafe, self.root / 'out')
        incomplete = self.make_tarball(skip=('maofan-stun/src/maofan-stun.c',))
        with self.assertRaises(RuntimeError):
            fetch_maofan.extract_packages(incomplete, self.root / 'out')

    def test_explicit_pin_does_not_fall_back(self):
        with mock.patch.object(fetch_maofan, 'fetch', side_effect=RuntimeError('404')):
            with self.quiet(), self.assertRaises(RuntimeError):
                fetch_maofan.stage(self.root, ref='v9.9.9')

    def test_api_failure_falls_back_to_default_tag(self):
        archive = self.make_tarball()
        with mock.patch.object(fetch_maofan, 'latest_tag', side_effect=RuntimeError('rate limited')), \
                mock.patch.object(fetch_maofan, 'fetch', return_value=archive) as fetch_mock:
            with self.quiet():
                meta = fetch_maofan.stage(self.root)
        self.assertTrue(meta['fallback'])
        self.assertEqual(meta['ref'], fetch_maofan.DEFAULT_TAG)
        self.assertIn(fetch_maofan.DEFAULT_TAG, fetch_mock.call_args[0][0])


if __name__ == '__main__':
    unittest.main()
