#!/usr/bin/env python3
"""Checks a patched IPA: verify_ipa.py ORIGINAL PATCHED DYLIB [PREVIOUS]

Fails on lost files, changed bundle IDs / Info.plists / entitlements, tweaks
injected twice, or missing dependencies. PREVIOUS (the build installed now) is
compared so that an in-place update keeps the app's identity.
"""
import collections, hashlib, plistlib, posixpath, re, struct, sys, zipfile

LOADS = {0x0C: 'strong', 0x80000018: 'weak', 0x8000001F: 'reexport', 0x80000023: 'upward'}
# Names the tweak looks for. Missing ones only warn: the feature then does nothing.
TARGETS = ['IGSundialUFIButton', 'IGSundialUFIButtonWithCount', 'IGSundialCommonUISwiftShared',
           'IGSundialViewerUserButton', 'IGSundialViewerUserAttributionView',
           'IGCoreTextView', 'IGStyledString', 'profilePictureImageView', 'userNameLabel']
errors = []


def fail(msg):
    errors.append(msg)
    print('::error::' + msg)


def macho(data):
    """Return (loads, entitlements, encrypted) for the arm64 slice, or None."""
    if data[:4] in (b'\xca\xfe\xba\xbe', b'\xca\xfe\xba\xbf'):
        wide = data[3] == 0xBF
        fmt = '>IIQQII' if wide else '>IIIII'
        for i in range(struct.unpack('>I', data[4:8])[0]):
            arch = struct.unpack_from(fmt, data, 8 + i * struct.calcsize(fmt))
            if arch[0] == 0x0100000C:
                data = data[arch[2]:arch[2] + arch[3]]
                break
    if data[:4] != b'\xcf\xfa\xed\xfe':
        return None
    loads, ents, encrypted, pos = [], None, False, 32
    for _ in range(struct.unpack_from('<I', data, 16)[0]):
        cmd, size = struct.unpack_from('<II', data, pos)
        if cmd in LOADS:
            off = struct.unpack_from('<I', data, pos + 8)[0]
            loads.append((data[pos + off:pos + size].split(b'\0')[0].decode(), LOADS[cmd]))
        elif cmd == 0x2C:
            encrypted = struct.unpack_from('<I', data, pos + 16)[0] != 0
        elif cmd == 0x1D:
            base = struct.unpack_from('<I', data, pos + 8)[0]
            if data[base:base + 4] == b'\xfa\xde\x0c\xc0':
                for j in range(struct.unpack_from('>I', data, base + 8)[0]):
                    blob = base + struct.unpack_from('>II', data, base + 12 + j * 8)[1]
                    magic, length = struct.unpack_from('>II', data, blob)
                    if magic == 0xFADE7171 and length > 8:
                        ents = plistlib.loads(data[blob + 8:blob + length])
        pos += size
    return loads, ents, encrypted


class Ipa:
    def __init__(self, path):
        self.zip = zipfile.ZipFile(path)
        names = self.zip.namelist()
        dup = [n for n, c in collections.Counter(names).items() if c > 1]
        if dup:
            fail(f'{path}: duplicate zip entries {dup[:5]}')
        self.files = {n for n in names if not n.endswith('/')}
        main = [n for n in names if re.fullmatch(r'Payload/[^/]+\.app/Info\.plist', n)]
        assert len(main) == 1, 'expected exactly one app'
        self.root = main[0][:-len('Info.plist')]
        self.bundles = {}
        for n in sorted(self.files):
            if n == main[0] or n.endswith('.appex/Info.plist'):
                info = plistlib.loads(self.zip.read(n))
                exe = posixpath.dirname(n) + '/' + info['CFBundleExecutable']
                self.bundles[n[len(self.root):]] = (info, exe, macho(self.zip.read(exe)))

    def crc(self, n):
        return self.zip.getinfo(n).CRC


def basename(p):
    return posixpath.basename(p)


def main(orig, out, dylib, prev=None):
    a, b = Ipa(orig), Ipa(out)
    info = b.bundles['Info.plist'][0]
    print('App:', info['CFBundleIdentifier'], info['CFBundleShortVersionString'],
          'min iOS', info.get('MinimumOSVersion'))

    lost = a.files - b.files
    if lost:
        fail(f'files lost: {sorted(lost)[:10]}')
    print('Added:', sorted(b.files - a.files))
    exes = {v[1] for v in b.bundles.values()}
    changed = {n for n in a.files & b.files if a.crc(n) != b.crc(n)}
    other = changed - exes - {b.root + 'Frameworks/CommentPrivacy.dylib'}
    if other:
        fail(f'unexpected changes: {sorted(other)[:10]}')

    # Identity and data access must be exactly what the source IPA had.
    for key, (ainfo, _, am) in a.bundles.items():
        binfo, _, bm = b.bundles[key]
        if ainfo != binfo:
            fail(f'{key}: Info.plist changed')
        if am[1] != bm[1]:
            fail(f'{key}: entitlements changed')
        if bm[2]:
            fail(f'{key}: executable is encrypted')
    print(f'Bundle IDs, Info.plists and entitlements compared on {len(a.bundles)} bundles')
    print('Entitlements (app):', b.bundles['Info.plist'][2][1])

    # Each tweak once, as one file and one load command.
    libs = {n: b.zip.read(n) for n in b.files if n.endswith('.dylib')}
    for what, count in (('name', collections.Counter(map(basename, libs))),
                        ('content', collections.Counter(hashlib.sha256(d).hexdigest() for d in libs.values()))):
        dup = [k for k, c in count.items() if c > 1]
        if dup:
            fail(f'same dylib present twice (by {what}): {dup}')
    print('Dylibs:', sorted(basename(n) for n in libs))
    if libs.get(b.root + 'Frameworks/CommentPrivacy.dylib') != open(dylib, 'rb').read():
        fail('CommentPrivacy.dylib in the IPA is not the compiled one')
    main_loads = [n for n, _ in b.bundles['Info.plist'][2][0]]
    for tweak in ('CommentPrivacy.dylib', 'RyukGram.dylib'):
        if sum(basename(n) == tweak for n in main_loads) != 1:
            fail(f'{tweak} is not loaded exactly once')

    # Every bundled dependency has to exist, for the apps and the tweaks.
    images = {v[1]: v[2] for v in b.bundles.values()}
    images.update({n: macho(d) for n, d in libs.items()})
    for image, parsed in images.items():
        if not parsed:
            continue
        names = [n for n, _ in parsed[0]]
        dup = [n for n, c in collections.Counter(names).items() if c > 1]
        if dup:
            fail(f'{basename(image)}: duplicate load commands {dup}')
        for name, kind in parsed[0]:
            if not name.startswith('@') or basename(name) == basename(image):
                continue
            tail = name.split('/', 1)[1].split('Frameworks/')[-1]
            if any(n.endswith('/' + tail) for n in b.files) or basename(tail).startswith('libswift'):
                continue
            msg = f'{basename(image)}: {kind} dependency not bundled: {name}'
            print('::warning::' + msg) if kind == 'weak' else fail(msg)

    def targets(ipa):
        blob = [ipa.bundles['Info.plist'][1]] + [n for n in ipa.files if '.framework/' in n and
                basename(n) == posixpath.dirname(n).split('/')[-1][:-len('.framework')]]
        found = set()
        for n in blob:
            data = ipa.zip.read(n)
            found |= {t for t in TARGETS if t.encode() in data}
        return found
    found = targets(b)
    print('Tweak targets found:', sorted(found))
    if set(TARGETS) - found:
        print('::warning::Not in this Instagram version:', sorted(set(TARGETS) - found))

    if prev:
        p = Ipa(prev)
        pi = p.bundles['Info.plist'][0]
        print('\nPrevious build:', pi['CFBundleIdentifier'], pi['CFBundleShortVersionString'])
        print('Previous targets found:', sorted(targets(p)))
        ids = lambda i: {k: v[0]['CFBundleIdentifier'] for k, v in i.bundles.items()}
        if pi['CFBundleIdentifier'] != info['CFBundleIdentifier']:
            fail('bundle ID differs from the previous build')
        for k in sorted(set(ids(p)) | set(ids(b))):
            if ids(p).get(k) != ids(b).get(k):
                print('Extension differs:', k, ids(p).get(k), '->', ids(b).get(k))
        pe, be = p.bundles['Info.plist'][2][1] or {}, b.bundles['Info.plist'][2][1] or {}
        for k in sorted(set(pe) | set(be)):
            if pe.get(k) != be.get(k):
                print('Entitlement differs:', k, pe.get(k), '->', be.get(k))
        for k in ('com.apple.security.application-groups', 'keychain-access-groups', 'application-identifier'):
            if pe.get(k) != be.get(k):
                fail(f'{k} differs from the previous build')
        same = [n for n in map(basename, (x for x in p.files if x.endswith('.dylib')))]
        print('Previous dylibs:', sorted(same))
        pc = p.root + 'Frameworks/CommentPrivacy.dylib'
        print('CommentPrivacy identical to previous build:',
              pc in p.files and p.zip.read(pc) == open(dylib, 'rb').read())

    print('\nRESULT:', 'FAILED' if errors else 'OK')
    return bool(errors)


if __name__ == '__main__':
    sys.exit(main(*sys.argv[1:]))
