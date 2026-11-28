#!/usr/bin/env python3
"""V206: Observed MRMS reflectivity, colored by MRMS + HRRR precipitation type.

The result is an original PolarWx-style (NOT PolarWx-identical) 4-category
intensity map with a transparent geographic background, uploaded to the same
public S3 tree used by SPCOA.  Actual precipitation is MRMS-observed; p-type
is an analysis-guidance blend, not an observed sleet/freezing-rain detection.

No NOAA or HRRR feed is accessed in --demo mode. The small live PNG is overwritten on successful runs. The metadata pointer is
published last. Valid-time checks
reject stale MRMS/model inputs so old images cannot be mislabeled live.

Dependencies: numpy, rasterio[GDAL GRIB driver], Pillow, requests, boto3,
              herbie-data (only for real HRRR runs).

  python spcoa_mrms_ptype_backend_v206.py --demo --output /tmp/demo.png
  python spcoa_mrms_ptype_backend_v206.py --no-upload --output /tmp/latest.png
  python spcoa_mrms_ptype_backend_v206.py

S3 files written:
  s3://spcoa-mesoanalysis/spcoa/mrms_ptype/latest.png
  s3://spcoa-mesoanalysis/spcoa/mrms_ptype/latest.json
The manifest is uploaded LAST. The viewer appends the validated timestamp as a
query parameter to prevent browser caching without keeping an unbounded archive.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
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
from rasterio.crs import CRS
from rasterio.enums import Resampling
from rasterio.transform import from_bounds, Affine
from rasterio.vrt import WarpedVRT
from rasterio.warp import transform_bounds
import rasterio
import requests

UTC = timezone.utc
BASE = "https://mrms.ncep.noaa.gov/2D/"
MRMS_NAMES = {
    "refl": "ReflectivityAtLowestAltitude",
    "ptype": "PrecipFlag",
}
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


def discover_paired_mrms(now: datetime, max_age_min: int = 30) -> tuple:
    reflectivity = list_mrms(MRMS_NAMES["refl"])
    classifications = list_mrms(MRMS_NAMES["ptype"])
    for refl_time, refl_url in reflectivity:
        age = (now - refl_time).total_seconds() / 60
        if age < -5 or age > max_age_min:
            continue
        nearest = min(classifications, key=lambda v: abs((v[0] - refl_time).total_seconds()))
        if abs((nearest[0] - refl_time).total_seconds()) <= 240:
            return (refl_time, refl_url, nearest[0], nearest[1])
    raise RuntimeError(f"No paired MRMS reflectivity/PrecipFlag within {max_age_min} min; not publishing stale data")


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


def hrrr_f00_flags(now: datetime, folder: Path) -> tuple[Path, datetime]:
    from herbie import Herbie  # deferred; demo mode never downloads model fields
    errors = []
    # The most recent HRRR F00 may not yet be public. Require a recent complete run.
    hour = now.replace(minute=0, second=0, microsecond=0)
    search = r":(?:CSNOW|CICEP|CFRZR|CRAIN):surface:"
    for lag in range(0, 5):
        dt = hour - timedelta(hours=lag)
        try:
            # Herbie compares its input with timezone-naive UTC timestamps.
            # Strip tzinfo only after converting to UTC; keep dt aware for metadata.
            herbie_dt = dt.astimezone(UTC).replace(tzinfo=None)
            h = Herbie(herbie_dt, model="hrrr", product="sfc", fxx=0,
                       priority=["aws", "google"], save_dir=folder, verbose=False)
            result = h.download(searchString=search, overwrite=False)
            if result is None or not Path(result).is_file():
                raise RuntimeError("Herbie returned no categorical surface GRIB")
            with rasterio.open(result) as check:
                elements = {str(check.tags(i).get("GRIB_ELEMENT", "")).upper()
                            for i in range(1, check.count + 1)}
                if not all(key in elements for key in HRRR_TYPES):
                    raise ValueError(f"Missing HRRR ptype messages; found {sorted(elements)}")
            return Path(result), dt
        except Exception as error:
            errors.append(f"{dt.isoformat()}: {str(error)[:200]}")
    raise RuntimeError("No recent HRRR F00 categorical precipitation type available: " + "; ".join(errors))


def output_grid(bounds: tuple[float, float, float, float], width: int):
    west, south, east, north = bounds
    if not (-179 < west < east < 179 and -80 < south < north < 80):
        raise ValueError("Invalid W/S/E/N bounding box")
    xmin, ymin, xmax, ymax = transform_bounds("EPSG:4326", "EPSG:3857", *bounds)
    height = max(128, round(width * (ymax - ymin) / (xmax - xmin)))
    if height * width > 7_500_000:
        raise ValueError("Output too large; keep width x height below 7.5 Mpx")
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


def classify(refl: np.ndarray, flag: np.ndarray, hrrr: dict[str, np.ndarray]) -> np.ndarray:
    """Type map: 0 unknown, 1 rain, 2 snow, 3 ice pellets, 4 freezing rain.

    MRMS PrecipFlag supplies the observed rain/snow classification. HRRR F00
    supplies sleet/freezing-rain *guidance*, which MRMS doesn't diagnose.
    A deterministic priority chooses one color where model flags overlap.
    """
    if refl.shape != flag.shape or any(v.shape != refl.shape for v in hrrr.values()):
        raise ValueError("MRMS and HRRR arrays not on same target grid")
    out = np.zeros(refl.shape, dtype=np.uint8)
    valid_echo = np.isfinite(refl) & (refl >= 5) & (refl <= 85)
    valid_mrms_flag = np.isin(flag, [1, 3, 6, 7, 10, 91, 96])
    out[valid_echo & valid_mrms_flag] = 1
    out[valid_echo & (flag == 3)] = 2
    # Model ptype categories are only used *where observed MRMS echoes exist*.
    # Snow can also be introduced by the model when MRMS flagged rain, although
    # observed MRMS snow classification is preferred for the ordinary split.
    out[valid_echo & (hrrr["CSNOW"] >= 0.5) & (out == 1)] = 2
    out[valid_echo & (hrrr["CICEP"] >= 0.5)] = 3
    out[valid_echo & (hrrr["CFRZR"] >= 0.5)] = 4
    return out


def colorize(refl: np.ndarray, classes: np.ndarray) -> Image.Image:
    """Render intensity-dependent color by class; no echo is transparent."""
    if refl.shape != classes.shape:
        raise ValueError("Shapes must match")
    rgba = np.zeros((*refl.shape, 4), dtype=np.uint8)
    finite = np.isfinite(refl) & (refl >= 5) & (refl <= 85)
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
    return Image.fromarray(rgba, mode="RGBA")


def demo(path: Path) -> dict:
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
    img = colorize(bands, classes)
    img.save(path)
    return {"demo_only": True, "width": w, "height": h, "output": str(path)}


def upload_files(image: Path, metadata: dict, key: str):
    import boto3
    bucket = os.environ.get("SPCOA_MRMS_BUCKET", "spcoa-mesoanalysis")
    prefix = os.environ.get("SPCOA_MRMS_PREFIX", "spcoa").strip("/")
    s3 = boto3.client("s3", region_name=os.environ.get("AWS_DEFAULT_REGION", "us-east-2"))
    image_key = f"{prefix}/{key}"
    manifest_key = f"{prefix}/mrms_ptype/latest.json"
    s3.upload_file(str(image), bucket, image_key, ExtraArgs={
        "ContentType": "image/png", "CacheControl": "public,max-age=30"})
    # Publish the metadata *after* the image succeeds. A timestamped query
    # parameter busts browser/CDN caches for each new observed scan.
    s3.put_object(Bucket=bucket, Key=manifest_key,
        Body=json.dumps(metadata, indent=2).encode("utf-8"),
        ContentType="application/json", CacheControl="public,max-age=35")
    print(f"Published s3://{bucket}/{image_key} and s3://{bucket}/{manifest_key}", flush=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--demo", action="store_true", help="Generate synthetic preview only; NEVER uploads")
    ap.add_argument("--no-upload", action="store_true", help="Download/compose live fields without S3 upload")
    ap.add_argument("--output", type=Path, help="Save PNG to this path (always available in --demo)")
    ap.add_argument("--bounds", nargs=4, type=float, default=[-111, 36.5, -92, 49],
                    metavar=("WEST", "SOUTH", "EAST", "NORTH"))
    ap.add_argument("--width", type=int, default=1800)
    args = ap.parse_args()
    if args.demo:
        destination = args.output or Path("spcoa_mrms_ptype_demo.png")
        destination.parent.mkdir(parents=True, exist_ok=True)
        print(json.dumps(demo(destination), indent=2))
        return
    now = datetime.now(UTC)
    bbox = tuple(args.bounds)
    transform, width, height = output_grid(bbox, args.width)
    with tempfile.TemporaryDirectory(prefix="spcoa_mrms_") as temp:
        temp = Path(temp)
        refl_time, refl_url, ptype_time, ptype_url = discover_paired_mrms(now)
        print("MRMS reflectivity", refl_time.isoformat(), flush=True)
        print("MRMS classification", ptype_time.isoformat(), flush=True)
        refl = load_mrms_data(download_grib(refl_url, temp / "reflectivity.grib2"), transform, width, height)
        pflag = load_mrms_data(download_grib(ptype_url, temp / "precipflag.grib2"), transform, width, height)
        hrrr_path, hrrr_time = hrrr_f00_flags(now, temp)
        print("HRRR F00", hrrr_time.isoformat(), flush=True)
        flags = load_hrrr_flags(hrrr_path, transform, width, height)
        types = classify(refl, pflag, flags)
        image = colorize(refl, types)
        if image.size != (width, height):
            raise RuntimeError("Image dimensions do not match georeferencing")
        filename = refl_time.strftime("%Y%m%dT%H%M%SZ") + ".png"
        image_path = args.output or temp / filename
        image_path.parent.mkdir(parents=True, exist_ok=True)
        image.save(image_path, optimize=True)
        key = "mrms_ptype/latest.png"
        metadata = {
            "schema": "spcoa-mrms-ptype-v1", "image_path": key,
            "frame_id": refl_time.strftime("%Y%m%dT%H%M%SZ"),
            "bounds": list(bbox), "width": width, "height": height,
            "mrms_valid_utc": refl_time.isoformat().replace("+00:00", "Z"),
            "mrms_flag_valid_utc": ptype_time.isoformat().replace("+00:00", "Z"),
            "hrrr_valid_utc": hrrr_time.isoformat().replace("+00:00", "Z"),
            "mrms_source": "NOAA MRMS ReflectivityAtLowestAltitude (0.5 km), PrecipFlag",
            "ptype_source": "MRMS rain/snow + HRRR F00 CRAIN/CSNOW/CICEP/CFRZR guidance",
            "note": "Experimental ptype analysis; ice pellets/freezing rain model-guided, not radar-observed",
            "units": "dBZ", "reflectivity_threshold_dbz": 5,
            "counts_by_type": {PTYPE_NAMES[k]: int((types == k).sum()) for k in range(5)},
            "generated_utc": now.isoformat().replace("+00:00", "Z"),
        }
        if args.no_upload:
            print(json.dumps({"saved": str(image_path), **metadata}, indent=2))
        else:
            upload_files(image_path, metadata, key)


if __name__ == "__main__":
    main()
