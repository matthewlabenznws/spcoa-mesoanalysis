#!/usr/bin/env python3
"""V215: observed MRMS QC composite reflectivity colored by time-matched HRRR ptype.
Uses the nearest available 15-minute HRRR valid time (max difference 30 min),
newest cycle first for equally close times. No MRMS PrecipFlag classification.
Nearby HRRR categories fill unclassified echoes within configurable limits.
Rain/snow boundaries are lightly smoothed; remaining unknown echoes are hidden by default (optional gray diagnostic mode).
Keeps the V206 workflow filename, S3 keys, and v1 manifest interface.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
from math import ceil
import gzip
from io import BytesIO
import json
import os
from pathlib import Path
import re
import tempfile
from urllib.parse import urljoin

import numpy as np
from PIL import Image
from scipy.ndimage import distance_transform_edt, gaussian_filter
from rasterio.crs import CRS
from rasterio.enums import Resampling
from rasterio.transform import from_bounds, Affine
from rasterio.vrt import WarpedVRT
from rasterio.warp import transform_bounds
import rasterio
import requests

UTC = timezone.utc
BASE = "https://mrms.ncep.noaa.gov/2D/"
MRMS_PRODUCT = "MergedReflectivityQCComposite"
HRRR_TYPES = {"CRAIN": 1, "CSNOW": 2, "CICEP": 3, "CFRZR": 4}
PTYPE_NAMES = {0: "Unclassified", 1: "Rain", 2: "Snow", 3: "Ice pellets", 4: "Freezing rain"}
# Each row is [dBZ, R, G, B]. Stops approximate the USER-SUPPLIED screenshot.
# They are NOT the source site's exact proprietary color table.
PALETTES = {
    0: [(5, 135, 144, 153), (65, 200, 205, 212)],
    1: [(5, 98, 253, 78), (15, 57, 204, 40), (25, 28, 110, 21),
        (35, 249, 207, 34), (45, 244, 116, 26), (55, 244, 42, 27), (65, 249, 36, 241)],
    2: [(5, 103, 234, 248), (15, 77, 203, 245), (25, 54, 133, 212),
        (35, 47, 91, 192), (45, 38, 52, 168), (55, 103, 96, 194), (65, 159, 126, 215)],
    3: [(5, 215, 197, 245), (15, 191, 155, 239), (25, 174, 100, 230),
        (35, 157, 60, 214), (45, 114, 21, 169), (55, 139, 86, 180), (65, 174, 133, 197)],
    4: [(5, 249, 190, 233), (15, 250, 144, 220), (25, 240, 92, 193),
        (35, 207, 31, 146), (45, 148, 19, 101), (55, 197, 117, 146), (65, 238, 196, 212)],
}


def timestamp_from_filename(name: str) -> datetime:
    match = re.search(r"_(\d{8})-(\d{6})\.grib2\.gz$", name)
    if not match:
        raise ValueError(f"Bad MRMS filename: {name}")
    return datetime.strptime(match.group(1) + match.group(2), "%Y%m%d%H%M%S").replace(tzinfo=UTC)


def list_mrms(product: str) -> list[tuple[datetime, str]]:
    url = urljoin(BASE, product + "/")
    r = requests.get(url, timeout=25, headers={"User-Agent": "SPCOA-MRMS-ptype/1.0"})
    r.raise_for_status()
    regex = re.compile(rf"MRMS_{re.escape(product)}_\d{{2}}\.\d{{2}}_\d{{8}}-\d{{6}}\.grib2\.gz")
    names = set(regex.findall(r.text))
    if not names:
        raise RuntimeError(f"No timestamped {product} GRIB files in {url}")
    return sorted(((timestamp_from_filename(name), urljoin(url, name)) for name in names), reverse=True)


def discover_mrms(now: datetime, max_age_min: int = 30):
    for stamp, url in list_mrms(MRMS_PRODUCT):
        if -5 <= (now - stamp).total_seconds() / 60 <= max_age_min:
            return stamp, url
    raise RuntimeError("No fresh MRMS composite reflectivity; not publishing stale data")


def download_grib(url: str, destination: Path) -> Path:
    r = requests.get(url, timeout=(20, 90), headers={"User-Agent": "SPCOA-MRMS-ptype/1.0"})
    r.raise_for_status()
    if not r.content.startswith(b"\x1f\x8b"):
        raise RuntimeError(f"MRMS download is not gzip: {url}")
    decoded = gzip.decompress(r.content)
    if not decoded.startswith(b"GRIB"):
        raise RuntimeError(f"MRMS payload is not GRIB2: {url}")
    destination.write_bytes(decoded)
    return destination


def hrrr_candidates(scan: datetime, now: datetime):
    """Rank by valid-time error, then most recent available initialization."""
    floor = scan.replace(minute=(scan.minute // 15) * 15, second=0, microsecond=0)
    times = [floor + timedelta(minutes=15 * i) for i in range(-2, 4)]
    times = sorted((t for t in times if abs((t-scan).total_seconds()) <= 1800),
                   key=lambda t: (abs((t-scan).total_seconds()), t))
    latest = now.replace(minute=0, second=0, microsecond=0)
    for valid in times:
        for lag in range(5):
            init = latest - timedelta(hours=lag)
            minutes = int((valid-init).total_seconds() / 60)
            if not 0 <= minutes <= 300:
                continue
            yield init, valid, minutes


def hrrr_search(minutes: int):
    if minutes == 0:
        label = "anl|analysis"
    elif minutes % 60 == 0:
        label = rf"{minutes} min fcst|{minutes//60} hour fcst"
    else:
        label = rf"{minutes} min fcst"
    return rf":(?:CSNOW|CICEP|CFRZR|CRAIN):surface:(?:{label})(?=:|$)"


def hrrr_matched_flags(scan: datetime, now: datetime, folder: Path):
    from herbie import Herbie
    errors = []
    unavailable = set()
    for init, valid, minutes in hrrr_candidates(scan, now):
        # A subhourly F02 file contains minutes 75, 90, 105, 120.
        product = "sfc" if minutes == 0 else "subh"
        fxx = ceil(minutes / 60)
        key = (init, product, fxx)
        if key in unavailable:
            continue
        try:
            h = Herbie(init.astimezone(UTC).replace(tzinfo=None), model="hrrr",
                       product=product, fxx=fxx, priority=["aws", "google"],
                       save_dir=folder, verbose=False)
            if not h.grib or not h.idx:
                unavailable.add(key)
                raise RuntimeError("GRIB or index not available")
            search = hrrr_search(minutes)
            result = h.download(search=search, overwrite=False)
            if result is None or not Path(result).is_file():
                raise RuntimeError("No matching HRRR subset")
            with rasterio.open(result) as check:
                elements = []
                for i in range(1, check.count+1):
                    tags = check.tags(i)
                    elements.append(str(tags.get("GRIB_ELEMENT", "")).upper())
                    # GDAL versions use either an integer or 'epoch sec UTC'.
                    raw = str(tags.get("GRIB_VALID_TIME", ""))
                    match = re.match(r"^\s*(\d+)(?:\s|$)", raw)
                    if not match or int(match.group(1)) != int(valid.timestamp()):
                        raise RuntimeError(f"Unexpected GRIB valid time {raw!r}; expected {valid.isoformat()}")
                if sorted(elements) != sorted(HRRR_TYPES):
                    raise RuntimeError(f"Expected exactly four HRRR ptype bands; got {elements}")
            return Path(result), init, valid, minutes
        except Exception as error:
            msg = f"{init.isoformat()} F{minutes:03d}min: {str(error)[:180]}"
            errors.append(msg)
            print("HRRR candidate unavailable:", msg, flush=True)
    raise RuntimeError("No HRRR ptype within 30 minutes of observed radar: " + "; ".join(errors))


def output_grid(bounds: tuple[float, float, float, float], width: int):
    west, south, east, north = bounds
    if not (-179 < west < east < 179 and -80 < south < north < 80):
        raise ValueError("Invalid W/S/E/N bounding box")
    xmin, ymin, xmax, ymax = transform_bounds("EPSG:4326", "EPSG:3857", *bounds)
    height = max(128, round(width * (ymax - ymin) / (xmax - xmin)))
    if width < 128 or width > 8192 or height > 8192 or height * width > 40_000_000:
        raise ValueError("Output too large; keep each side <=8192 px and total <=40 Mpx")
    return from_bounds(xmin, ymin, xmax, ymax, width, height), width, height


def warp_grib_band(src, index: int, transform, width: int, height: int) -> np.ndarray:
    if not src.crs:
        raise RuntimeError("GRIB has no usable CRS; refusing an unverified geospatial alignment")
    # NOAA MRMS GRIBs can encode CONUS longitudes in 0..360 rather than
    # -180..180. GDAL does NOT always wrap those into the Web-Mercator view.
    # Shift the source geotransform (not its pixels) if necessary.
    src_transform = src.transform
    if src.crs.is_geographic and src.bounds.left >= 180:
        src_transform = Affine(src_transform.a, src_transform.b, src_transform.c - 360,
                               src_transform.d, src_transform.e, src_transform.f)
    with WarpedVRT(src, crs=CRS.from_epsg(3857), src_transform=src_transform,
                   transform=transform, width=width, height=height,
                   resampling=Resampling.nearest) as vrt:
        values = vrt.read(index, masked=True)
        return np.asarray(values.filled(np.nan), dtype=np.float32)


def load_mrms_data(path: Path, transform, width: int, height: int) -> np.ndarray:
    with rasterio.open(path) as source:
        if source.count != 1:
            raise RuntimeError(f"Expected one MRMS field, got {source.count}: {path}")
        return warp_grib_band(source, 1, transform, width, height)


def load_hrrr_flags(path: Path, transform, width: int, height: int) -> dict[str, np.ndarray]:
    flags = {}
    with rasterio.open(path) as source:
        for band in range(1, source.count + 1):
            element = str(source.tags(band).get("GRIB_ELEMENT", "")).upper()
            if element in HRRR_TYPES:
                if element in flags:
                    raise RuntimeError(f"Duplicate HRRR GRIB band {element}; refusing ambiguous classification")
                flags[element] = warp_grib_band(source, band, transform, width, height)
    missing = sorted(set(HRRR_TYPES) - set(flags))
    if missing:
        raise RuntimeError(f"Missing HRRR ptype bands: {missing}")
    return flags


def echo_mask(refl):
    return np.isfinite(refl) & (refl >= 5) & (refl <= 85)


def classify(refl: np.ndarray, hrrr: dict[str, np.ndarray], transform,
             max_fill_km=150.0, ice_fill_km=15.0, sigma=2.5):
    """Return echo classes and gap-fill diagnostics. Distances are approximate
    ground km, using Web Mercator pixel distance corrected for target latitude.
    Use ALL model ptype seeds, even where radar has no echo. Never change dBZ.
    A max_fill_km of -1 allows unlimited rain/snow extrapolation (diagnostic).
    Zero disables extrapolation for that distance limit.
    """
    if set(hrrr) != set(HRRR_TYPES) or any(v.shape != refl.shape for v in hrrr.values()):
        raise ValueError("Incomplete HRRR flags or mismatched target grid")
    if not (np.isfinite(max_fill_km) and (max_fill_km >= 0 or max_fill_km == -1)
            and np.isfinite(ice_fill_km) and ice_fill_km >= 0
            and np.isfinite(sigma) and 0 <= sigma <= 10):
        raise ValueError("Invalid fill distances or smoothing sigma")
    echo = echo_mask(refl)
    coverage = np.ones(refl.shape, dtype=bool)
    raw = np.zeros(refl.shape, dtype=np.uint8)
    for key, category in HRRR_TYPES.items():
        v = hrrr[key]
        coverage &= np.isfinite(v) & (v >= 0) & (v <= 1.01)
        raw[np.isfinite(v) & (v >= 0.5) & (v <= 1.01)] = category
    raw[~coverage] = 0
    # In EPSG:3857, projected distances are inflated by sec(latitude).
    # Use local scale at each target row; nearest seeds are chosen in Mercator.
    # This is approximate, especially for very long extrapolation distances.
    y = transform.f + (np.arange(refl.shape[0]) + 0.5) * transform.e
    ground_scale = (1.0 / np.cosh(y / 6378137.0) / 1000.0)[:, None]
    sampling = (abs(transform.e), abs(transform.a))
    extended = raw.copy()
    fill_distance = np.full(refl.shape, np.nan, dtype=np.float32)
    if np.any(raw) and max_fill_km != 0:
        # First consider the nearest category of any type, applying the
        # smaller limit to inferred ice. Never extrapolate outside coverage.
        distance, indices = distance_transform_edt(raw == 0, sampling=sampling,
                                                  return_indices=True)
        distance *= ground_scale
        km = distance
        nearest = raw[tuple(indices)]
        within = np.ones(refl.shape, dtype=bool) if max_fill_km == -1 else km <= max_fill_km
        eligible = (raw == 0) & coverage & within & ((nearest <= 2) | (km <= ice_fill_km))
        extended[eligible] = nearest[eligible]
        fill_distance[eligible] = km[eligible]
        del distance, indices, km, nearest, within, eligible
        # If nearest seed was ice beyond its allowed radius, use the nearest
        # rain/snow seed instead, provided it is within the rain/snow limit.
        liquid_snow = (raw == 1) | (raw == 2)
        if np.any(liquid_snow) and np.any((extended == 0) & coverage):
            distance, indices = distance_transform_edt(~liquid_snow, sampling=sampling,
                                                      return_indices=True)
            distance *= ground_scale
            km = distance
            within = np.ones(refl.shape, dtype=bool) if max_fill_km == -1 else km <= max_fill_km
            eligible = (extended == 0) & coverage & within
            extended[eligible] = raw[tuple(indices)][eligible]
            fill_distance[eligible] = km[eligible]
            del distance, indices, km, within, eligible
    # Smooth rain/snow masks independently, then choose a discrete class.
    # Do not smooth away explicit ice categories, invent new coverage, or
    # blur the observed reflectivity. Only existing rain/snow pixels may flip.
    before_smooth = extended.copy()
    if sigma > 0:
        rain_score = gaussian_filter((extended == 1).astype(np.float32), sigma, mode="nearest")
        snow_score = gaussian_filter((extended == 2).astype(np.float32), sigma, mode="nearest")
        rain_snow = (extended == 1) | (extended == 2)
        extended[rain_snow & (rain_score > snow_score)] = 1
        extended[rain_snow & (snow_score > rain_score)] = 2
    types = np.where(echo, extended, 0).astype(np.uint8)
    direct = echo & (raw != 0)
    filled = echo & (raw == 0) & (types != 0)
    d = fill_distance[filled]
    n = int(echo.sum())
    unknown = int((echo & (types == 0)).sum())
    stats = {
        "echo_pixels": n, "direct_classified": int(direct.sum()),
        "unclassified_before": int((echo & (raw == 0)).sum()),
        "extrapolated": int(filled.sum()), "unclassified_after": unknown,
        "unclassified_after_pct": round(100 * unknown / max(n, 1), 2),
        "outside_model_coverage_echoes": int((echo & ~coverage).sum()),
        "smoothed_rain_snow_pixels": int((echo & (extended != before_smooth)).sum()),
        "approx_fill_distance_km_median": round(float(np.median(d)), 2) if d.size else None,
        "approx_fill_distance_km_p95": round(float(np.percentile(d, 95)), 2) if d.size else None,
        "extrapolated_echo_pixels_over_50km": int(np.count_nonzero(d > 50)),
        "approx_fill_distance_km_max": round(float(np.max(d)), 2) if d.size else None,
        "max_fill_km": max_fill_km, "ice_fill_km": ice_fill_km, "sigma_pixels": sigma,
    }
    return types, stats


def report_ptype_diagnostics(refl, flags, types, transform, refl_time, init, valid):
    from rasterio.warp import transform as project
    from rasterio.transform import rowcol
    echo = echo_mask(refl)
    print("\n=== MRMS PTYPE SOURCE DIAGNOSTICS ===", flush=True)
    print(f"MRMS {refl_time.isoformat()} | HRRR init {init.isoformat()} valid {valid.isoformat()} | offset {(valid-refl_time).total_seconds()/60:+.1f} min")
    print("Echo pixels:", int(echo.sum()))
    for k,v in flags.items():
        vals, counts = np.unique(v[echo & np.isfinite(v)], return_counts=True)
        print(f"{k}: values", {str(float(a)):int(n) for a,n in zip(vals,counts)} if len(vals)<=20 else f"{len(vals)} unique values")
    counts = {PTYPE_NAMES[k]:int((echo & (types==k)).sum()) for k in PTYPE_NAMES}
    print("Output echo pixels:", counts)
    print("Unclassified echoes (%):", round(100*counts["Unclassified"]/max(1,int(echo.sum())),1))
    points = {"Alliance":(-102.87,42.10),"Hyannis":(-101.76,42.00),"Mullen":(-101.04,42.04),"Thedford":(-100.58,41.98),"North Platte":(-100.76,41.14),"Broken Bow":(-99.64,41.40)}
    for name,(lon,lat) in points.items():
        x,y=project("EPSG:4326","EPSG:3857",[lon],[lat]); r,c=rowcol(transform,x[0],y[0])
        if 0<=r<refl.shape[0] and 0<=c<refl.shape[1]:
            print(f"{name}: dBZ={refl[r,c]:.1f}; " + ", ".join(f"{k}={v[r,c]:.1f}" for k,v in flags.items()) + f"; output={PTYPE_NAMES[int(types[r,c])] if echo[r,c] else 'no echo'}")
    print("=== END DIAGNOSTICS ===\n", flush=True)


def display_mask(refl: np.ndarray, classes: np.ndarray, rain_min_dbz: float = 10.0,
                 show_unclassified: bool = False):
    """Display filter only; winter echoes retain the 5 dBZ floor."""
    if refl.shape != classes.shape:
        raise ValueError("Shapes must match")
    if not np.isfinite(rain_min_dbz) or not 5 <= rain_min_dbz <= 85:
        raise ValueError("rain_min_dbz must be between 5 and 85")
    visible = echo_mask(refl) & ((classes != 1) | (refl >= rain_min_dbz))
    if not show_unclassified:
        visible &= classes != 0
    return visible


def colorize(refl: np.ndarray, classes: np.ndarray, edge_sigma: float = 0.3,
             rain_min_dbz: float = 10.0,
             show_unclassified: bool = False) -> Image.Image:
    """Render intensity-dependent color by class; no echo is transparent."""
    if refl.shape != classes.shape:
        raise ValueError("Shapes must match")
    rgba = np.zeros((*refl.shape, 4), dtype=np.uint8)
    finite = display_mask(refl, classes, rain_min_dbz, show_unclassified)
    dbz = np.nan_to_num(refl, nan=0.0)
    for klass, stops in PALETTES.items():
        selection = finite & (classes == klass)
        if not np.any(selection):
            continue
        values = dbz[selection]
        stops_dbz = np.array([p[0] for p in stops])
        rgb = [np.interp(values, stops_dbz, [p[channel] for p in stops])
               for channel in (1, 2, 3)]
        for channel, interpolated in enumerate(rgb):
            rgba[..., channel][selection] = np.rint(interpolated).astype(np.uint8)
        rgba[..., 3][selection] = 235 if klass == 0 else 255
    # Feather only the inside of the observed echo footprint. Do not spread
    # colors or create new radar echoes outside the original dBZ mask.
    if not np.isfinite(edge_sigma) or not 0 <= edge_sigma <= 2:
        raise ValueError("edge_sigma must be between 0 and 2 pixels")
    if edge_sigma > 0:
        edge_weight = gaussian_filter(finite.astype(np.float32), edge_sigma, mode="nearest")
        rgba[..., 3] = np.rint(rgba[..., 3] * edge_weight).astype(np.uint8)
    return Image.fromarray(rgba, mode="RGBA")


def demo(path: Path, edge_sigma=0.3, rain_min_dbz=10.0) -> dict:
    """Offline synthetic visual test. NEVER publish this as an observed frame."""
    h, w = 900, 1600
    x = np.linspace(0, 1, w, dtype=np.float32)[None, :]
    y = np.linspace(0, 1, h, dtype=np.float32)[:, None]
    bands = 21 + 45 * (0.7 * x + 0.3 * y) + 11 * np.cos(x * 20 + y * 7)
    classes = np.zeros((h, w), np.uint8)
    classes[:, :w // 4] = 2
    classes[:, w // 4:w // 2] = 1
    classes[:, w // 2:3 * w // 4] = 3
    classes[:, 3 * w // 4:] = 4
    img = colorize(bands, classes, edge_sigma, rain_min_dbz)
    img.save(path)
    return {"demo_only": True, "width": w, "height": h, "output": str(path)}


ARCHIVE_MINUTES = 120
ARCHIVE_SCHEMA = "spcoa-mrms-ptype-archive-v1"
FRAME_PATTERN = re.compile(r"[0-9]{8}T[0-9]{6}Z")


def frame_time(frame_id):
    if not isinstance(frame_id, str) or not FRAME_PATTERN.fullmatch(frame_id):
        raise ValueError("Invalid archive frame ID")
    return datetime.strptime(frame_id, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)


def archive_publish(s3, bucket, prefix, image, metadata, now):
    """Single writer. Publish immutable images before indexes; prune only this archive."""
    from botocore.exceptions import ClientError
    base = f"{prefix}/mrms_ptype/"
    archive = base + "archive/"
    index = base + "frames.json"
    cutoff = now - timedelta(minutes=ARCHIVE_MINUTES)
    frame_id = metadata["frame_id"]
    stamp = frame_time(frame_id)
    if not cutoff <= stamp <= now + timedelta(minutes=5):
        raise ValueError("Cannot archive an out-of-window MRMS scan")
    try:
        response = s3.get_object(Bucket=bucket, Key=index)
        with response["Body"] as body:
            previous = json.load(body)
        if previous.get("schema") != ARCHIVE_SCHEMA or not isinstance(previous.get("frames"), list):
            raise ValueError("Archive index incompatible; refusing to overwrite it")
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") not in ("NoSuchKey", "404", "NotFound"):
            raise
        previous = {"frames": []}
    frames = {}
    for entry in previous["frames"]:
        fid = entry["frame_id"]
        when = frame_time(fid)
        if entry.get("image_path") != f"mrms_ptype/archive/{fid}.png":
            raise ValueError("Invalid image path in archive index")
        if cutoff <= when <= now + timedelta(minutes=5):
            frames[fid] = entry
    duplicate = frame_id in frames
    if not duplicate:
        entry = dict(metadata, image_path=f"mrms_ptype/archive/{frame_id}.png")
        s3.upload_file(str(image), bucket, f"{archive}{frame_id}.png", ExtraArgs={
            "ContentType": "image/png", "CacheControl": "public,max-age=86400,immutable"})
        frames[frame_id] = entry
    ordered = [frames[fid] for fid in sorted(frames)]
    def put_json(key, payload):
        s3.put_object(Bucket=bucket, Key=key, Body=json.dumps(payload, indent=2).encode("utf-8"),
                      ContentType="application/json", CacheControl="no-cache,max-age=0")
    # Never roll latest backwards. For a duplicate, the existing immutable
    # image and metadata remain authoritative. Live clients use archive_path.
    if frame_id == ordered[-1]["frame_id"]:
        if not duplicate:
            s3.upload_file(str(image), bucket, base + "latest.png", ExtraArgs={
                "ContentType": "image/png", "CacheControl": "public,max-age=30"})
        latest = dict(ordered[-1], image_path="mrms_ptype/latest.png",
                      archive_path=ordered[-1]["image_path"])
        put_json(base + "latest.json", latest)
    put_json(index, {"schema": ARCHIVE_SCHEMA, "retention_minutes": ARCHIVE_MINUTES,
                     "generated_utc": now.isoformat(), "frames": ordered})
    # Use listing rather than only the old index so failed-run orphan images
    # also expire. Never delete anything outside the exact timestamp pattern.
    expired = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=archive):
        for obj in page.get("Contents", []):
            name = obj["Key"][len(archive):]
            if name.endswith(".png") and FRAME_PATTERN.fullmatch(name[:-4]):
                if frame_time(name[:-4]) < cutoff:
                    expired.append({"Key": obj["Key"]})
    for i in range(0, len(expired), 1000):
        result = s3.delete_objects(Bucket=bucket, Delete={"Objects": expired[i:i+1000], "Quiet": True})
        if result.get("Errors"):
            raise RuntimeError(f"Archive cleanup failed: {result['Errors']}")
    print(f"V215 archive: {len(ordered)} unique frames; deleted {len(expired)} expired images; duplicate={duplicate}", flush=True)
    print(f"Published s3://{bucket}/{index}", flush=True)


def upload_files(image: Path, metadata: dict, key: str):
    import boto3
    bucket = os.environ.get("SPCOA_MRMS_BUCKET", "spcoa-mesoanalysis")
    prefix = os.environ.get("SPCOA_MRMS_PREFIX", "spcoa").strip("/")
    s3 = boto3.client("s3", region_name=os.environ.get("AWS_DEFAULT_REGION", "us-east-2"))
    archive_publish(s3, bucket, prefix, image, metadata, datetime.now(UTC))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--demo", action="store_true", help="Generate synthetic preview only; NEVER uploads")
    ap.add_argument("--no-upload", action="store_true", help="Download/compose live fields without S3 upload")
    ap.add_argument("--output", type=Path, help="Save PNG to this path (always available in --demo)")
    ap.add_argument("--bounds", nargs=4, type=float, default=[-125, 24, -66, 50],
                    metavar=("WEST", "SOUTH", "EAST", "NORTH"))
    ap.add_argument("--width", type=int, default=8000)
    ap.add_argument("--max-fill-km", type=float, default=150.0,
                    help="Rain/snow extrapolation radius, approx ground km; -1 unlimited test, 0 off")
    ap.add_argument("--ice-fill-km", type=float, default=15.0,
                    help="Maximum extrapolation for ice pellets/freezing rain, approx ground km")
    ap.add_argument("--ptype-sigma", type=float, default=3.6,
                    help="Gaussian smoothing of rain/snow boundaries, in output pixels; 0 off")
    ap.add_argument("--edge-sigma", type=float, default=0.3,
                    help="Display-only inward radar edge feathering, in output pixels; 0 off")
    ap.add_argument("--rain-min-dbz", type=float, default=10.0,
                    help="Rain-only display threshold; other classes keep 5 dBZ")
    ap.add_argument("--unclassified", choices=("hide", "gray"), default="hide",
                    help="Hide unclassified echoes by default; gray restores diagnostic display")
    args = ap.parse_args()
    show_unclassified = args.unclassified == "gray"
    if not np.isfinite(args.rain_min_dbz) or not 5 <= args.rain_min_dbz <= 85:
        ap.error("--rain-min-dbz must be between 5 and 85")
    if not np.isfinite(args.edge_sigma) or not 0 <= args.edge_sigma <= 2:
        ap.error("--edge-sigma must be between 0 and 2")
    if args.demo:
        destination = args.output or Path("spcoa_mrms_ptype_demo.png")
        destination.parent.mkdir(parents=True, exist_ok=True)
        print(json.dumps(demo(destination, args.edge_sigma, args.rain_min_dbz), indent=2))
        return
    now = datetime.now(UTC)
    bbox = tuple(args.bounds)
    transform, width, height = output_grid(bbox, args.width)
    print(f"V215 domain W/S/E/N={bbox}; output {width} x {height} ({width*height/1e6:.2f} Mpx)", flush=True)
    with tempfile.TemporaryDirectory(prefix="spcoa_mrms_") as temp:
        temp = Path(temp)
        refl_time, refl_url = discover_mrms(now)
        print("MRMS QC composite reflectivity", refl_time.isoformat(), flush=True)
        refl = load_mrms_data(download_grib(refl_url, temp / "reflectivity.grib2"), transform, width, height)
        hrrr_path, hrrr_init, hrrr_time, lead_minutes = hrrr_matched_flags(refl_time, now, temp)
        print(f"HRRR init {hrrr_init.isoformat()} valid {hrrr_time.isoformat()} lead {lead_minutes} min", flush=True)
        flags = load_hrrr_flags(hrrr_path, transform, width, height)
        types, fill_stats = classify(refl, flags, transform, args.max_fill_km,
                                     args.ice_fill_km, args.ptype_sigma)
        print("\n=== V215 PTYPE GAP FILL DIAGNOSTICS ===", flush=True)
        print(json.dumps(fill_stats, indent=2), flush=True)
        print("=== END GAP FILL DIAGNOSTICS ===\n", flush=True)
        report_ptype_diagnostics(refl, flags, types, transform, refl_time, hrrr_init, hrrr_time)
        del flags  # release four full-domain float32 arrays before PNG rendering
        visible = display_mask(refl, types, args.rain_min_dbz, show_unclassified)
        unknown_hidden = int((echo_mask(refl) & (types == 0) & ~visible).sum())
        displayed_counts = {PTYPE_NAMES[k]: int((visible & (types == k)).sum()) for k in range(5)}
        rain_filtered = int((echo_mask(refl) & (types == 1) & ~visible).sum())
        print("=== V215 DISPLAY FILTER DIAGNOSTICS ===", flush=True)
        print(json.dumps({"rain_min_dbz": args.rain_min_dbz, "other_min_dbz": 5,
                          "rain_echo_pixels_filtered": rain_filtered,
                          "unclassified_display": args.unclassified,
                          "unclassified_echo_pixels_hidden": unknown_hidden,
                          "displayed_pixels_by_type": displayed_counts}, indent=2), flush=True)
        print("=== END DISPLAY FILTER DIAGNOSTICS ===", flush=True)
        image = colorize(refl, types, args.edge_sigma, args.rain_min_dbz, show_unclassified)
        if image.size != (width, height):
            raise RuntimeError("Image dimensions do not match georeferencing")
        filename = refl_time.strftime("%Y%m%dT%H%M%SZ") + ".png"
        image_path = args.output or (Path(filename) if args.no_upload else temp / filename)
        image_path.parent.mkdir(parents=True, exist_ok=True)
        image.save(image_path, compress_level=4)
        print(f"V215 PNG {image_path.stat().st_size / 1048576:.2f} MiB", flush=True)
        key = "mrms_ptype/latest.png"
        metadata = {
            "schema": "spcoa-mrms-ptype-v1", "image_path": key,
            "frame_id": refl_time.strftime("%Y%m%dT%H%M%SZ"),
            "bounds": list(bbox), "width": width, "height": height,
            "mrms_valid_utc": refl_time.isoformat().replace("+00:00", "Z"),
            "backend_version": "V215",
            "ptype_gap_fill": fill_stats,
            "edge_sigma_pixels": args.edge_sigma,
            "hrrr_init_utc": hrrr_init.isoformat().replace("+00:00", "Z"),
            "hrrr_lead_minutes": lead_minutes,
            "hrrr_offset_minutes": (hrrr_time-refl_time).total_seconds()/60,
            "hrrr_valid_utc": hrrr_time.isoformat().replace("+00:00", "Z"),
            "mrms_source": "NOAA MRMS MergedReflectivityQCComposite",
            "ptype_source": "Time-matched HRRR CRAIN/CSNOW/CICEP/CFRZR with distance-limited extrapolation and rain/snow smoothing",
            "note": "All precipitation types are HRRR guidance or spatial estimates, not surface observations; unclassified echoes hidden by default (optional gray diagnostic); hidden echoes may be real precipitation; use regular radar for full coverage; observed composite reflectivity intensity unchanged; display edge opacity feathered; weak rain filtered separately; extrapolation may misclassify echoes",
            "units": "dBZ", "reflectivity_threshold_dbz": 5,
            "rain_min_dbz": args.rain_min_dbz,
            "rain_echo_pixels_filtered": rain_filtered,
            "unclassified_display": args.unclassified,
            "unclassified_echo_pixels_hidden": unknown_hidden,
            "displayed_counts_by_type": displayed_counts,
            "counts_by_type": {PTYPE_NAMES[k]: int((echo_mask(refl) & (types == k)).sum()) for k in range(5)},
            "generated_utc": now.isoformat().replace("+00:00", "Z"),
        }
        if args.no_upload:
            print(json.dumps({"saved": str(image_path), **metadata}, indent=2))
        else:
            upload_files(image_path, metadata, key)


if __name__ == "__main__":
    main()
