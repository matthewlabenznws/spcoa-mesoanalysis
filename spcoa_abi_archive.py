#!/usr/bin/env python3
"""SPCOA V257: rolling GOES-East ABI archive from IEM current WMS.

Install: python -m pip install requests Pillow boto3
Local test (default; no AWS access): python spcoa_abi_archive.py --band 13
All bands locally: python spcoa_abi_archive.py
Publish once to S3: python spcoa_abi_archive.py --publish
Offline tests: python spcoa_abi_archive.py --self-test

Run once per five minutes externally. Use ONE writer (workflow concurrency).
IEM metadata is provider-reported, not a verified WMS scan timestamp.
No historical backfill: the archive accumulates as scheduled runs succeed.
"""
import argparse
import concurrent.futures as cf
import hashlib
import io
import json
import math
import os
import re
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import requests
from PIL import Image

UTC = timezone.utc
ROOT = 'https://mesonet.agron.iastate.edu'
WMS = ROOT + '/cgi-bin/wms/goes_east.cgi'
BOUNDS = [-125.0, 24.0, -66.0, 50.0]  # W, S, E, N
WIDTH = 2400
INTERVAL = 5
KEEP = 24
HISTORY_MINUTES = 120
MAX_METADATA_AGE = 30
SCHEMA = 'spcoa-abi-archive-v1'
NAMES = ['Blue Visible', 'Red Visible', 'Veggie Near-IR', 'Cirrus Near-IR',
         'Snow/Ice Near-IR', 'Cloud Particle Size', 'Shortwave Infrared',
         'Upper-Level Water Vapor', 'Mid-Level Water Vapor', 'Lower-Level Water Vapor',
         'Cloud-Top Phase', 'Ozone', 'Clean Infrared', 'Infrared Window',
         'Dirty Infrared Window', 'CO2 Longwave Infrared']
BANDS = [f'{i:02d}' for i in range(1, 17)]
IMAGE_RE = re.compile(r'B(0[1-9]|1[0-6])/\d{8}T\d{6}Z_[0-9a-f]{64}\.png\Z')


def now():
    return datetime.now(UTC)


def iso(dt):
    return dt.astimezone(UTC).isoformat(timespec='seconds').replace('+00:00', 'Z')


def parse(value):
    if not isinstance(value, str):
        raise ValueError('missing timestamp')
    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if dt.tzinfo is None:
        raise ValueError('timestamp lacks timezone')
    return dt.astimezone(UTC)


def slot(dt):
    # A grouping key only, NOT an inferred satellite scan time.
    return int(dt.timestamp()) // (INTERVAL * 60)


def merc(lon, lat):
    r = 6378137.0
    return r * math.radians(lon), r * math.log(math.tan(math.pi/4 + math.radians(lat)/2))


x0, y0 = merc(*BOUNDS[:2])
x1, y1 = merc(*BOUNDS[2:])
MERC_BOUNDS = [x0, y0, x1, y1]
HEIGHT = round(WIDTH * (y1 - y0) / (x1 - x0))


def log(msg):
    print(msg, flush=True)


def blank_manifest():
    return dict(schema=SCHEMA, satellite='GOES-East (GOES-19)', source='IEM GOES CONUS WMS',
                source_url=WMS, attribution='NOAA GOES / Iowa Environmental Mesonet',
                timestamp_status='provider_reported_wms_match_unverified',
                timestamp_note='IEM live metadata read before and after GetMap; exact scan time not independently verified.',
                crs='EPSG:3857', bounds_lonlat=BOUNDS, bounds_epsg3857=MERC_BOUNDS,
                width=WIDTH, height=HEIGHT, target_interval_minutes=INTERVAL,
                target_history_minutes=HISTORY_MINUTES, max_frames_per_band=KEEP,
                generated_utc=None, bands={b: {'name': NAMES[int(b)-1], 'frames': []} for b in BANDS})


def validate_manifest(m):
    expected = blank_manifest()
    for k in ('schema', 'crs', 'bounds_lonlat', 'bounds_epsg3857', 'width', 'height'):
        if m.get(k) != expected[k]:
            raise ValueError(f'Existing manifest has incompatible {k}; refusing to overwrite')
    if set(m['bands']) != set(BANDS):
        raise ValueError('Existing manifest has invalid band list')
    for b in BANDS:
        fs = m['bands'][b]['frames']
        if not isinstance(fs, list):
            raise ValueError('invalid frame list')
        times = []
        for f in fs:
            path = f['image_path']
            if not IMAGE_RE.fullmatch(path) or not path.startswith(f'B{b}/'):
                raise ValueError('unsafe or incompatible frame path')
            times.append(parse(f['provider_reported_utc']))
            if not re.fullmatch(r'[0-9a-f]{64}', f['pixel_sha256']):
                raise ValueError('invalid pixel checksum')
        if times != sorted(set(times)):
            raise ValueError('Existing frame times are not unique and ordered')
        if len({slot(t) for t in times}) != len(times):
            raise ValueError('Existing frames repeat a five-minute slot')
    return m


def get_valid(session, b):
    url = f'{ROOT}/data/gis/images/GOES/conus/channel{b}/GOES-19_C{b}.json'
    res = session.get(url, params={'_': time.time_ns()}, timeout=(10, 20))
    res.raise_for_status()
    data = res.json()
    metadata = data.get('meta') or {}
    dt = parse(metadata.get('valid') or data.get('valid') or data.get('time'))
    age = (now() - dt).total_seconds()/60
    if age < -2 or age > MAX_METADATA_AGE:
        raise ValueError(f'provider metadata not current ({age:.1f} min old): {iso(dt)}')
    return dt


def eligible(dt, frames):
    if not frames:
        return True
    last = parse(frames[-1]['provider_reported_utc'])
    return dt > last and slot(dt) > slot(last)


def decode_png(raw):
    if not raw.startswith(b'\x89PNG\r\n\x1a\n'):
        raise ValueError(f'WMS did not return PNG: {raw[:200]!r}')
    with Image.open(io.BytesIO(raw)) as im:
        if im.size != (WIDTH, HEIGHT):
            raise ValueError(f'unexpected dimensions: {im.size}')
        rgba = im.convert('RGBA')
        if rgba.getchannel('A').getextrema()[1] == 0:
            raise ValueError('WMS image entirely transparent')
        # Canonical decoded pixels, not PNG metadata/compression bytes.
        digest = hashlib.sha256(rgba.tobytes()).hexdigest()
    return digest


def capture(b, existing):
    """A worker returns data only; the main thread handles all archive writes."""
    with requests.Session() as session:
        session.headers.update({'User-Agent': 'SPCOA-ABI-archive/1.0', 'Cache-Control': 'no-cache'})
        # Retry once if the live metadata changes during the image request.
        for attempt in range(2):
            before = get_valid(session, b)
            if not eligible(before, existing):
                return None, f'no new five-minute slot ({iso(before)})'
            params = dict(SERVICE='WMS', VERSION='1.1.1', REQUEST='GetMap',
                          LAYERS=f'conus_ch{b}', STYLES='', FORMAT='image/png',
                          TRANSPARENT='TRUE', SRS='EPSG:3857',
                          BBOX=','.join(map(str, MERC_BOUNDS)), WIDTH=WIDTH, HEIGHT=HEIGHT,
                          _=time.time_ns())
            res = session.get(WMS, params=params, timeout=(15, 120))
            res.raise_for_status()
            raw = res.content
            captured = now()
            after = get_valid(session, b)
            if before != after:
                if attempt == 0:
                    time.sleep(1)
                    continue
                return None, 'metadata changed during both downloads; retry next run'
            pixel_hash = decode_png(raw)
            # Identical pixels may occur at night in visible channels; never fake motion.
            if any(f['pixel_sha256'] == pixel_hash for f in existing):
                return None, 'duplicate image pixels; no new frame stored'
            stamp = before.strftime('%Y%m%dT%H%M%SZ')
            f = dict(band=b, provider_reported_utc=iso(before), captured_utc=iso(captured),
                     scan_time_verified=False, five_minute_slot=slot(before),
                     image_path=f'B{b}/{stamp}_{pixel_hash}.png', bytes=len(raw),
                     sha256=hashlib.sha256(raw).hexdigest(), pixel_sha256=pixel_hash)
            return (f, raw), 'new'
    raise RuntimeError('unexpected capture exit')


def retain(frames):
    if not frames:
        return []
    ordered = sorted(frames, key=lambda f: parse(f['provider_reported_utc']))
    # Window relative to newest provider report for this band. Stale bands
    # retain prior imagery; the viewer can identify stale data using latest time.
    cutoff = parse(ordered[-1]['provider_reported_utc']) - timedelta(minutes=HISTORY_MINUTES)
    return [f for f in ordered if parse(f['provider_reported_utc']) > cutoff][-KEEP:]


def all_paths(m):
    return {f['image_path'] for b in BANDS for f in m['bands'][b]['frames']}


def encode(m):
    return (json.dumps(m, indent=2, allow_nan=False) + '\n').encode('utf-8')


class LocalStore:
    def __init__(self, folder):
        self.folder = Path(folder).resolve()
        self.folder.mkdir(parents=True, exist_ok=True)
        self.index = self.folder / 'manifest.json'
        self.etag = None

    def read(self):
        if not self.index.exists():
            return blank_manifest()
        raw = self.index.read_bytes()
        self.etag = hashlib.sha256(raw).hexdigest()
        return validate_manifest(json.loads(raw))

    def url(self, rel):
        return rel

    def atomic(self, path, raw):
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix='.abi-', dir=path.parent)
        try:
            with os.fdopen(fd, 'wb') as out:
                out.write(raw)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def put_image(self, rel, raw):
        self.atomic(self.folder / rel, raw)

    def commit(self, m):
        current = hashlib.sha256(self.index.read_bytes()).hexdigest() if self.index.exists() else None
        if current != self.etag:
            raise RuntimeError('local manifest changed; refusing concurrent overwrite')
        self.atomic(self.index, encode(m))

    def prune(self, live, removed):
        count = 0
        for rel in removed:
            if rel not in live and IMAGE_RE.fullmatch(rel):
                path = self.folder / rel
                if path.exists():
                    path.unlink()
                    count += 1
        # Clean orphaned local images only after a successful manifest commit.
        for p in self.folder.glob('B[0-1][0-9]/*.png'):
            rel = p.relative_to(self.folder).as_posix()
            if IMAGE_RE.fullmatch(rel) and rel not in live and time.time() - p.stat().st_mtime > 1800:
                p.unlink()
                count += 1
        return count

    def location(self):
        return str(self.index)


class S3Store:
    def __init__(self):
        import boto3
        from botocore.config import Config
        self.bucket = os.getenv('SPCOA_ABI_BUCKET', 'spcoa-mesoanalysis')
        self.region = os.getenv('AWS_DEFAULT_REGION') or os.getenv('AWS_REGION') or 'us-east-2'
        # Dedicated namespace; never clean up outside this prefix.
        self.prefix = 'spcoa/satellite/abi/v1/'
        self.key = self.prefix + 'manifest.json'
        self.s3 = boto3.client('s3', region_name=self.region,
                               config=Config(retries={'mode': 'standard', 'max_attempts': 3}))
        self.base = os.getenv('SPCOA_ABI_PUBLIC_BASE',
                              f'https://{self.bucket}.s3.{self.region}.amazonaws.com/{self.prefix.rstrip("/")}').rstrip('/')
        self.etag = None

    def read(self):
        from botocore.exceptions import ClientError
        try:
            res = self.s3.get_object(Bucket=self.bucket, Key=self.key)
        except ClientError as exc:
            if exc.response.get('Error', {}).get('Code') in ('NoSuchKey', '404', 'NotFound'):
                return blank_manifest()
            raise  # AccessDenied is NOT a missing manifest.
        self.etag = res['ETag']
        with res['Body'] as body:
            return validate_manifest(json.load(body))

    def url(self, rel):
        return self.base + '/' + quote(rel, safe='/')

    def put_image(self, rel, raw):
        self.s3.put_object(Bucket=self.bucket, Key=self.prefix + rel, Body=raw,
                           ContentType='image/png', CacheControl='public, max-age=86400, immutable')

    def commit(self, m):
        # A stale runner must not replace a newer manifest. Current boto3 required.
        condition = {'IfMatch': self.etag} if self.etag else {'IfNoneMatch': '*'}
        self.s3.put_object(Bucket=self.bucket, Key=self.key, Body=encode(m),
                           ContentType='application/json', CacheControl='no-cache, max-age=0, must-revalidate',
                           **condition)

    def prune(self, live, removed):
        # Only exact archive image paths are deletable. Previous committed frames
        # may be removed immediately; orphan uploads have a 30-minute grace period.
        keys = {self.prefix + rel for rel in removed if IMAGE_RE.fullmatch(rel) and rel not in live}
        cutoff = now() - timedelta(minutes=30)
        paginator = self.s3.get_paginator('list_objects_v2')
        for page in paginator.paginate(Bucket=self.bucket, Prefix=self.prefix):
            for obj in page.get('Contents', []):
                rel = obj['Key'][len(self.prefix):]
                if IMAGE_RE.fullmatch(rel) and rel not in live and obj['LastModified'] < cutoff:
                    keys.add(obj['Key'])
        ordered = sorted(keys)
        for i in range(0, len(ordered), 1000):
            res = self.s3.delete_objects(Bucket=self.bucket,
                  Delete={'Objects': [{'Key': k} for k in ordered[i:i+1000]], 'Quiet': True})
            if res.get('Errors'):
                raise RuntimeError(f'S3 cleanup failed: {res["Errors"]}')
        return len(ordered)

    def location(self):
        return self.url('manifest.json')


def run_archive(store, bands, workers, capture_fn=capture):
    start = time.perf_counter()
    m = store.read()  # Abort before downloading or writing if manifest cannot be read.
    old = all_paths(m)
    outcomes = {}
    added = skipped = failed = 0
    uploaded_bytes = 0
    log(f'GOES-East | {WIDTH} x {HEIGHT} | bands={",".join(bands)} | workers={workers}')
    with cf.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(capture_fn, b, m['bands'][b]['frames']): b for b in bands}
        for future in cf.as_completed(futures):
            b = futures[future]
            try:
                result, reason = future.result()
                if result is None:
                    outcomes[b] = {'status': 'skipped', 'detail': reason}
                    skipped += 1
                    log(f'B{b} SKIP: {reason}')
                    continue
                f, raw = result
                store.put_image(f['image_path'], raw)
                f['url'] = store.url(f['image_path'])
                frames = m['bands'][b]['frames']
                m['bands'][b]['frames'] = retain(frames + [f])
                outcomes[b] = {'status': 'added', 'detail': f['provider_reported_utc']}
                added += 1
                uploaded_bytes += len(raw)
                log(f'B{b} ADD: {f["provider_reported_utc"]} | {len(raw)/1e6:.3f} MB')
            except Exception as exc:
                # Preserve earlier good frames when an individual band fails.
                failed += 1
                outcomes[b] = {'status': 'failed', 'detail': str(exc)}
                log(f'B{b} FAIL: {exc}')
    if added or (old and skipped):
        # Publish once AFTER successful image uploads, BEFORE any deletes.
        m['generated_utc'] = iso(now())
        m['last_run'] = {'requested_bands': bands, 'added': added, 'skipped': skipped,
                         'failed': failed, 'outcomes': outcomes}
        for b in BANDS:
            band = m['bands'][b]
            band['frame_count'] = len(band['frames'])
            band['latest_provider_reported_utc'] = (band['frames'][-1]['provider_reported_utc']
                                                    if band['frames'] else None)
        validate_manifest(m)
        store.commit(m)  # If this fails, no pruning occurs.
        live = all_paths(m)
        deleted = store.prune(live, old - live)
        log(f'Manifest: {store.location()} | deleted {deleted} expired/orphan image(s)')
    else:
        log('No new frames; existing manifest and images left untouched.')
    retained = sum(len(m['bands'][b]['frames']) for b in BANDS)
    stored = sum(f['bytes'] for b in BANDS for f in m['bands'][b]['frames'])
    log('\n' + '='*70)
    log(f'Added: {added} | skipped: {skipped} | failed: {failed}')
    for b in BANDS:
        fs = m['bands'][b]['frames']
        latest = fs[-1]['provider_reported_utc'] if fs else 'none'
        log(f'B{b}: {len(fs):2d}/{KEEP} frames | latest provider time: {latest}')
    log(f'Retained: {retained}/{16*KEEP} frames | {stored/1e6:.3f} MB')
    log(f'New image data: {uploaded_bytes/1e6:.3f} MB | elapsed: {time.perf_counter()-start:.2f} s')
    # Nonzero on any failure, even when other bands successfully publish.
    return 1 if failed else 0


def self_test():
    """Offline fixture test: retention, duplicate slots, pixel checks and manifest order."""
    from contextlib import redirect_stdout
    from unittest.mock import Mock
    start = datetime(2026, 1, 1, tzinfo=UTC)
    def fixture(b, i):
        dt = start + timedelta(minutes=5*i)
        raw = f'fixture-{b}-{i}'.encode()
        h = hashlib.sha256(raw).hexdigest()
        f = dict(band=b, provider_reported_utc=iso(dt), captured_utc=iso(dt),
                 scan_time_verified=False, five_minute_slot=slot(dt),
                 image_path=f'B{b}/{dt:%Y%m%dT%H%M%SZ}_{h}.png', bytes=len(raw),
                 sha256=h, pixel_sha256=h)
        return f, raw
    # Real PNG decode / canonical pixel hash checks (no network).
    a = Image.new('RGBA', (WIDTH, HEIGHT), (1, 2, 3, 255))
    b1, b2 = io.BytesIO(), io.BytesIO()
    a.save(b1, format='PNG', compress_level=0)
    a.save(b2, format='PNG', compress_level=9)
    assert decode_png(b1.getvalue()) == decode_png(b2.getvalue())
    b3 = io.BytesIO()
    Image.new('RGBA', (WIDTH, HEIGHT), (0, 0, 0, 0)).save(b3, format='PNG')
    try:
        decode_png(b3.getvalue())
    except ValueError:
        pass
    else:
        raise AssertionError('transparent image accepted')
    assert not eligible(start + timedelta(minutes=4), [fixture('13', 0)[0]])
    assert eligible(start + timedelta(minutes=5), [fixture('13', 0)[0]])
    assert len(retain([fixture('13', i)[0] for i in range(30)])) == 24
    with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
        for i in range(26):
            assert run_archive(LocalStore(tmp), ['13'], 1,
                               lambda b, fs: (fixture(b, i), 'new')) == 0
        m = LocalStore(tmp).read()
        assert len(m['bands']['13']['frames']) == 24
        assert len(list(Path(tmp).glob('B13/*.png'))) == 24
        assert m['bands']['13']['frames'][0]['provider_reported_utc'] == iso(start + timedelta(minutes=10))
        assert run_archive(LocalStore(tmp), ['13'], 1, lambda b, fs: (None, 'duplicate')) == 0
        assert len(list(Path(tmp).glob('B13/*.png'))) == 24
        saved = (Path(tmp)/'manifest.json').read_bytes()
        def broken(b, fs):
            raise ValueError('synthetic metadata failure')
        assert run_archive(LocalStore(tmp), ['13'], 1, broken) == 1
        assert (Path(tmp)/'manifest.json').read_bytes() == saved
    # Simulated S3 contract: conditional manifest update and namespace isolation.
    store = S3Store.__new__(S3Store)
    store.bucket = 'test'; store.prefix = 'spcoa/satellite/abi/v1/'
    store.key = store.prefix + 'manifest.json'; store.etag = '"etag"'
    store.s3 = Mock()
    store.commit(blank_manifest())
    assert store.s3.put_object.call_args.kwargs['IfMatch'] == '"etag"'
    store.etag = None
    store.commit(blank_manifest())
    assert store.s3.put_object.call_args.kwargs['IfNoneMatch'] == '*'
    store.s3.get_paginator.return_value.paginate.return_value = [{'Contents': []}]
    store.s3.delete_objects.return_value = {}
    path = fixture('13', 0)[0]['image_path']
    assert store.prune(set(), {path, '../../other.png', 'manifest.json'}) == 1
    assert store.s3.delete_objects.call_args.kwargs['Delete']['Objects'] == [{'Key': store.prefix + path}]
    log('PASS: PNG validation, decoded-pixel hashing, five-minute slot filtering, 24-frame retention,')
    log('      local cleanup, duplicate/failure preservation, simulated S3 conditional writes and cleanup scope.')


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--band', type=int, choices=range(1,17), help='test one band; default is all 16')
    ap.add_argument('--workers', type=int, default=4, choices=range(1,5), help='parallel download workers (1–4)')
    ap.add_argument('--output-dir', default='abi_archive_local', help='persistent local archive for non-publish tests')
    ap.add_argument('--publish', action='store_true', help='explicitly enable real S3 writes/deletes')
    ap.add_argument('--self-test', action='store_true', help='offline tests; no IEM or AWS access')
    args = ap.parse_args(argv)
    if args.self_test:
        self_test()
        return 0
    bands = [f'{args.band:02d}'] if args.band else BANDS[:]
    store = S3Store() if args.publish else LocalStore(args.output_dir)
    log('MODE: ' + ('S3 PUBLISH (real writes/deletes in dedicated ABI prefix)' if args.publish else 'LOCAL ONLY (no AWS access)'))
    return run_archive(store, bands, min(args.workers, len(bands)))


if __name__ == '__main__':
    raise SystemExit(main())
