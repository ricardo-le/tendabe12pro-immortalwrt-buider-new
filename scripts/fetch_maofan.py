#!/usr/bin/env python3
"""Stage the MaoFan LuCI theme and dashboard packages from upstream.

Downloads the latest published release tarball of huladabang/luci-theme-maofan
(or an explicit ref via MAOFAN_REF) and installs the four router-agnostic
packages under <immortalwrt-root>/package/maofan/:

  - luci-theme-maofan  (theme shell, CSS, login page, ucode templates)
  - luci-app-maofan    (home dashboard page linked by the theme header)
  - maofan-data        (collector daemon, rpcd backend, UCI config)
  - maofan-stun        (lightweight C RFC 5780 STUN helper)

Hardware-specific maofan-screen (GL.iNet GL-VB7200BE LCD) is excluded.
nlbwmon is selected alongside these packages in the firmware configs for
monthly per-device traffic accounting.

Upstream's 30-luci-theme-maofan only registers the theme without activating
it. This script also installs 99-luci-theme-maofan so the firmware boots with
MaoFan as the active default LuCI theme instead of Bootstrap (which stays
installed only as a luci-light dependency / failsafe fallback).
"""

import io
import json
import os
import pathlib
import re
import shutil
import sys
import tarfile
import time
import urllib.error
import urllib.request

PROJECT = 'huladabang/luci-theme-maofan'
API = f'https://api.github.com/repos/{PROJECT}'
DEFAULT_TAG = 'v1.3.6'

PACKAGES = ('luci-theme-maofan', 'luci-app-maofan', 'maofan-data', 'maofan-stun')
TAG_PATTERN = re.compile(r'^v\d+\.\d+\.\d+')

REQUIRED = (
    'luci-theme-maofan/Makefile',
    'luci-theme-maofan/root/etc/uci-defaults/30-luci-theme-maofan',
    'luci-theme-maofan/ucode/template/themes/maofan/header.ut',
    'luci-theme-maofan/ucode/template/themes/maofan/footer.ut',
    'luci-theme-maofan/ucode/template/themes/maofan/sysauth.ut',
    'luci-app-maofan/Makefile',
    'luci-app-maofan/root/usr/share/luci/menu.d/zzz-luci-app-maofan.json',
    'luci-app-maofan/root/usr/share/rpcd/acl.d/luci-app-maofan.json',
    'maofan-data/Makefile',
    'maofan-data/root/etc/config/maofan',
    'maofan-data/root/etc/init.d/maofan-collector',
    'maofan-data/root/usr/libexec/maofan-run',
    'maofan-data/root/usr/libexec/maofan-upgrade.sh',
    'maofan-data/root/usr/libexec/rpcd/maofan',
    'maofan-data/root/usr/share/maofan/collector.uc',
    'maofan-stun/Makefile',
    'maofan-stun/src/maofan-stun.c',
)

EXECUTABLE_PREFIXES = (
    'etc/uci-defaults/',
    'etc/init.d/',
    'usr/libexec/rpcd/',
)
EXECUTABLE_FILES = frozenset({
    'usr/libexec/maofan-run',
    'usr/libexec/maofan-upgrade.sh',
})

# Runs after 30-luci-theme-maofan, 30_luci-theme-bootstrap and
# 99-default-settings(-chinese) on first boot, so MaoFan becomes the active
# default theme while preserving a user's manual choice on in-place package
# upgrades (PKG_UPGRADE=1).
ACTIVATE_SCRIPT = """#!/bin/sh
[ -n "$IPKG_INSTROOT" ] && exit 0
[ "${PKG_UPGRADE:-0}" = "1" ] && exit 0
if [ -d /www/luci-static/maofan ]; then
	uci -q set luci.themes.Maofan='/luci-static/maofan'
	uci -q set luci.main.mediaurlbase='/luci-static/maofan'
	uci -q commit luci
fi
exit 0
"""


def fetch(url, attempts=4, timeout=60):
    """GET url, retrying transient failures."""
    headers = {'User-Agent': 'tenda-be12-pro-firmware'}
    if url.startswith('https://api.github.com/'):
        headers['Accept'] = 'application/vnd.github+json'
        token = os.environ.get('GITHUB_TOKEN')
        if token:
            headers['Authorization'] = f'Bearer {token}'
    error = None
    for attempt in range(1, attempts + 1):
        try:
            request = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            if exc.code < 500:
                raise RuntimeError(f'{url}: HTTP {exc.code}') from exc
            error = exc
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            error = exc
        if attempt < attempts:
            time.sleep(2 * attempt)
    raise RuntimeError(f'{url}: {error}')


def latest_tag():
    """Return the newest non-draft, non-prerelease version tag."""
    payload = json.loads(fetch(f'{API}/releases/latest'))
    tag = payload.get('tag_name') or ''
    if payload.get('draft') or payload.get('prerelease') or not TAG_PATTERN.match(tag):
        raise RuntimeError(f'unexpected latest release tag for {PROJECT}: {tag!r}')
    return tag, payload.get('published_at') or ''


def tarball_url(ref):
    if re.fullmatch(r'[0-9a-f]{40}', ref):
        return f'https://codeload.github.com/{PROJECT}/tar.gz/{ref}'
    if TAG_PATTERN.match(ref):
        return f'https://codeload.github.com/{PROJECT}/tar.gz/refs/tags/{ref}'
    return f'https://codeload.github.com/{PROJECT}/tar.gz/{ref}'


def is_executable(rel_within_pkg):
    return (rel_within_pkg in EXECUTABLE_FILES
            or any(rel_within_pkg.startswith(prefix) for prefix in EXECUTABLE_PREFIXES))


def extract_packages(archive_bytes, destination):
    """Extract only the allowed MaoFan packages from a GitHub source tarball."""
    files = {}
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode='r:gz') as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            parts = pathlib.PurePosixPath(member.name).parts
            if any(part in ('..', '') or part.startswith('/') for part in parts):
                raise RuntimeError(f'unsafe path in MaoFan tarball: {member.name!r}')
            # GitHub tarballs wrap files in a single top-level directory: <repo>-<ref>/...
            if len(parts) < 4 or parts[1] != 'packages' or parts[2] not in PACKAGES:
                continue
            rel = '/'.join(parts[2:])
            data = tf.extractfile(member).read()
            files[rel] = data

    missing = sorted(set(REQUIRED) - set(files))
    if missing:
        raise RuntimeError('upstream MaoFan tarball is missing: ' + ', '.join(missing))

    if destination.exists():
        shutil.rmtree(destination)
    for rel, data in sorted(files.items()):
        target = destination / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        # Package path is <pkg>/root/<path-in-rootfs> for runtime scripts.
        parts = rel.split('/', 2)
        exec_rel = parts[2] if len(parts) == 3 and parts[1] == 'root' else ''
        target.chmod(0o755 if is_executable(exec_rel) else 0o644)

    activate = destination / 'luci-theme-maofan/root/etc/uci-defaults/99-luci-theme-maofan'
    activate.parent.mkdir(parents=True, exist_ok=True)
    activate.write_text(ACTIVATE_SCRIPT)
    activate.chmod(0o755)

    return sorted(files)


def read_theme_version(destination):
    makefile = (destination / 'luci-theme-maofan/Makefile').read_text()
    match = re.search(r'^PKG_VERSION:=([^\s]+)$', makefile, re.MULTILINE)
    return match.group(1) if match else ''


def stage(root, ref=None):
    """Fetch MaoFan packages into <root>/package/maofan and record metadata."""
    root = pathlib.Path(root).resolve()
    pinned_ref = ref or os.environ.get('MAOFAN_REF')
    fallback_used = False
    published_at = ''

    if pinned_ref:
        resolved_ref = pinned_ref
    else:
        try:
            resolved_ref, published_at = latest_tag()
        except Exception as exc:  # noqa: BLE001 - fall back to known-good tag
            print(f'warning: cannot resolve latest {PROJECT} release ({exc}); '
                  f'falling back to {DEFAULT_TAG}', file=sys.stderr)
            resolved_ref = DEFAULT_TAG
            fallback_used = True

    url = tarball_url(resolved_ref)
    print(f'maofan: fetching {PROJECT}@{resolved_ref}')
    archive = fetch(url)

    destination = root / 'package/maofan'
    extracted = extract_packages(archive, destination)
    version = read_theme_version(destination)

    metadata = {
        'project': PROJECT,
        'ref': resolved_ref,
        'version': version,
        'published_at': published_at,
        'fallback': fallback_used,
        'packages': list(PACKAGES),
        'default_theme': '/luci-static/maofan',
        'file_count': len(extracted),
    }
    (root / 'maofan.json').write_text(json.dumps(metadata, indent=2) + '\n')
    print(json.dumps(metadata, indent=2))
    return metadata


if __name__ == '__main__':
    if len(sys.argv) < 2:
        sys.exit('usage: fetch_maofan.py <immortalwrt-root> [ref]')
    stage(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None)
