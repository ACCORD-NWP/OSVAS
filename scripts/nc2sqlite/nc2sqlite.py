import argparse
import os
import json
import sqlite3
import netCDF4
import numpy as np
import pandas as pd
from datetime import datetime, timedelta, timezone
from pathlib import Path
import csv
import sys
import traceback
import hashlib
from scipy.spatial import cKDTree

# ---------------------------------------------------------------------------
# Interpolation-method selection
# ---------------------------------------------------------------------------
# Canonical names are the same as in grib2sqlite ("bilin", "nearest").
_METHOD_ALIASES = {
    "bilin": "bilin", "bilinear": "bilin",
    "nearest": "nearest", "np": "nearest",
}
DEFAULT_METHOD = "bilin"


def normalize_method(value, where="interpolation method"):
    """Map a user-supplied method string to 'bilin' or 'nearest'."""
    key = str(value).strip().lower()
    if key not in _METHOD_ALIASES:
        raise ValueError(
            f"unknown {where} '{value}' (valid: {', '.join(sorted(_METHOD_ALIASES))})"
        )
    return _METHOD_ALIASES[key]


def resolve_default_method(param_dict, args=None):
    """Default method for variables without their own 'method':
    param file '_interpolation'  >  --int on the command line  >  'bilin'."""
    if "_interpolation" in param_dict:
        return normalize_method(param_dict["_interpolation"], "'_interpolation' in param file")
    cli = getattr(args, "interp", None) if args is not None else None
    if cli is not None:
        return normalize_method(cli, "--int value")
    return DEFAULT_METHOD


def validate_param_methods(param_dict, args=None):
    """Fail fast on typos: per-variable errors are otherwise swallowed by the
    per-variable try/except and the variable would just be skipped."""
    resolve_default_method(param_dict, args)
    for key, spec in param_dict.items():
        if key.startswith("_"):
            continue
        if isinstance(spec, dict):
            if "method" in spec:
                normalize_method(spec["method"], f"'method' for '{key}'")
            if spec.get("type") != "derived" and "name" not in spec:
                raise ValueError(
                    f"param entry '{key}' is an object but is neither a derived "
                    f"variable (\"type\": \"derived\") nor a passthrough with a \"name\""
                )


def parse_args():
    parser = argparse.ArgumentParser(description="Convert point NetCDF SURFEX output to SQLite.")
    parser.add_argument("-p", "--param_dict", required=True, help="Path to param_dict.json")
    parser.add_argument("-sl", "--station_list", required=True,
                        help="Path to a valid station list CSV (columns SID, lat, lon, elev). "
                             "Always required: it is the source of station coordinates in "
                             "both gridded and single-station modes.")
    parser.add_argument("-st", "--station", required=False, type=int, default=None,
                        help="Optional. Station ID (must exist in the -sl station list), used "
                             "only for input files that are NOT gridded fields with "
                             "lat/lon coordinates (e.g. point-extracted NetCDF), to say "
                             "which station the data belongs to. For gridded fields, "
                             "omit it: the script interpolates to every station in the "
                             "-sl list that falls inside the grid. If given together "
                             "with a gridded file, it is ignored.")
    parser.add_argument("-o", "--output", required=True, help="Output base directory")
    parser.add_argument("-m", "--experiment_name", required=True, help="Experiment name")
    parser.add_argument("--common_fctable", action="store_true", default=False, help="Use common fctable directory (sqlites/model_data/common_fctables/) instead of station-specific")
    parser.add_argument("--filename_wildcards", help="Optional filename pattern applied within each input path, e.g. 'an*'.")
    parser.add_argument("ncdir", nargs='+',
                        help="Directory containing NetCDF files, one or more explicit "
                             "file paths, and/or glob patterns. Accepts multiple values "
                             "so a shell-expanded wildcard (e.g. 'raw_*') that matches "
                             "several files works directly.")
    parser.add_argument("--int", dest="interp", choices=sorted(_METHOD_ALIASES), default=None,
                        help="Default interpolation method for 2D fields: 'bilinear' (alias "
                             "'bilin', the default) or 'nearest' (alias 'np'). Overridden by "
                             "\"_interpolation\" in the param file, which in turn is overridden "
                             "by a per-variable \"method\" entry.")
    parser.add_argument("--flux_time_shift", type=int, default=1800,
                        help="Seconds added to the flux time axis ('time_f', mid-point of the averaging "
                             "interval) so fluxes are valid at the end of their interval, on the same "
                             "timestamps as the state variables on 'time'. Default 1800; 0 disables it.")
    parser.add_argument("--single_cycle", action="store_true", default=False,
                        help="Treat each file as ONE forecast cycle anchored at midnight of its first "
                             "timestep (lead times can exceed 24 h). Default: one cycle per day "
                             "(fcst_dttm = valid time truncated to the day, lead 0-23 h), as in NWP cycling.")
    parser.add_argument("--keep_hours", type=float, default=0,
                        help="Keep only the first N hours of each file, counted from its first timestep "
                             "(valid time < t0 + N h). Use for forecast-run files that are longer than the "
                             "cycle you want and overlap each other (e.g. daily 79 h ARPEGE runs: "
                             "--keep_hours 24), otherwise the same (cycle, lead) is written once per "
                             "overlapping file. Default 0 = keep everything.")
    return parser.parse_args()

def load_station_info(station_list_path):
    station_info = {}
    with open(station_list_path, newline='') as csvfile:
        reader = csv.DictReader(csvfile)
        for row in reader:
            sid = int(row['SID'])
            lat = float(row['lat'])
            lon = float(row['lon'])
            z = float(row['elev'])
            station_info[int(row['SID'])] = {
                'SID': sid,
                'lat': lat,
                'lon': lon,
                'z': z
            }
        print(f"Number of stations to interpolate: {len(station_info)}")
    return station_info


def create_fc_table(conn, param_name, experiment_name):
    cursor = conn.cursor()
    cursor.execute(f"""
        CREATE TABLE IF NOT EXISTS FC (
            fcst_dttm INT,
            lead_time INT,
            z DOUBLE,
            SID DOUBLE,
            lat DOUBLE,
            lon DOUBLE,
            valid_dttm INT,
            parameter TEXT,
            units TEXT,
            "{experiment_name}_det" DOUBLE
        )
    """)
    conn.commit()


# ---------------------------------------------------------------------------
# Derived-variable support
# ---------------------------------------------------------------------------
#
# Whitelist of functions/operators made available inside postprocess
# expressions. Kept deliberately small and explicit (no __builtins__) so that
# expressions in param_dict.json cannot execute arbitrary code.
SAFE_FUNCTIONS = {
    "sqrt": np.sqrt,
    "abs": np.abs,
    "log": np.log,
    "log10": np.log10,
    "exp": np.exp,
    "sin": np.sin,
    "cos": np.cos,
    "tan": np.tan,
    "power": np.power,
    "minimum": np.minimum,
    "maximum": np.maximum,
    "where": np.where,
    "pi": np.pi,
}


# ---------------------------------------------------------------------------
# Grid-geometry cache and interpolation weights
# ---------------------------------------------------------------------------
#
# Same idea as grib2sqlite: interpolation weights (flat grid indices + weights
# per station) are trained ONCE per grid/station set and then applied to every
# variable and timestep as a simple weighted sum. The grid geometry is
# normally identical across every file in a run, so the KD-tree and the
# weights are cached, guarded by a fingerprint of the actual lat/lon values so
# a domain/resolution change can never silently reuse stale weights.
_GRID_CACHE = {
    "fingerprint": None,
    "kdtree": None,    # scipy.spatial.cKDTree over the grid points (unit-sphere xyz)
    "bbox": None,      # (min_lat, max_lat, min_lon, max_lon)
    "weights": {},     # (method, station-set hash) -> (sel, flat_idx, w)
}
_WARNED = set()


def _warn_once(msg):
    if msg not in _WARNED:
        _WARNED.add(msg)
        print(msg)


def _grid_fingerprint(lat_grid, lon_grid):
    """Cheap-but-safe fingerprint of a grid's geometry: shape + a hash of the
    actual coordinate values."""
    h = hashlib.sha1()
    h.update(str(lat_grid.shape).encode())
    h.update(np.ascontiguousarray(lat_grid, dtype=np.float64).tobytes())
    h.update(np.ascontiguousarray(lon_grid, dtype=np.float64).tobytes())
    return h.hexdigest()


def _to_xyz(lat, lon):
    """lat/lon (deg) -> points on the unit sphere. Nearest-neighbour search in
    this space is isotropic (no cos(lat) distortion, no dateline problem)."""
    la = np.radians(np.asarray(lat, dtype=np.float64))
    lo = np.radians(np.asarray(lon, dtype=np.float64))
    return np.column_stack((np.cos(la) * np.cos(lo), np.cos(la) * np.sin(lo), np.sin(la)))


def get_grid_geometry(lat_grid, lon_grid, ncfile=None):
    """Return (kdtree, bbox) for this lat/lon grid, rebuilding and re-caching
    (and dropping the cached weights) only when the grid's fingerprint differs
    from what's cached (first call, or a genuine domain/resolution change)."""
    fp = _grid_fingerprint(lat_grid, lon_grid)

    if _GRID_CACHE["fingerprint"] != fp:
        label = f" (triggered by {ncfile})" if ncfile is not None else ""
        if _GRID_CACHE["fingerprint"] is None:
            print(f"Building grid KD-tree for interpolation{label}")
        else:
            print(f"⚠️ Grid geometry changed{label} — rebuilding KD-tree and interpolation "
                  f"weights (this should only happen if the domain/resolution actually changed)")

        _GRID_CACHE["fingerprint"] = fp
        _GRID_CACHE["kdtree"] = cKDTree(_to_xyz(lat_grid.ravel(), lon_grid.ravel()))
        _GRID_CACHE["bbox"] = (
            float(np.nanmin(lat_grid)), float(np.nanmax(lat_grid)),
            float(np.nanmin(lon_grid)), float(np.nanmax(lon_grid)),
        )
        _GRID_CACHE["weights"] = {}

    return _GRID_CACHE["kdtree"], _GRID_CACHE["bbox"]


_EARTH_RADIUS_KM = 6371.0


def _bilinear_cell(lat_grid, lon_grid, slat, slon, j_near, i_near, tol=1e-6):
    """Find the grid cell around (slat, slon) and its bilinear weights.

    Works for any 2D (curvilinear) lat/lon grid, so no projection or dx == dy
    assumption is needed. The four cells touching the nearest grid node are
    tried; in each, the inverse bilinear mapping (s, t) in [0,1]^2 is solved
    with Newton iterations in a local tangent-plane (km) frame around the
    station. Returns (flat_indices[4], weights[4]) or None if the point is
    not inside any of those cells (i.e. outside the grid).

    Corner order: (j,i), (j,i+1), (j+1,i), (j+1,i+1), with the grid stored as
    [y][x] (row-major, flat index = j*nx + i).
    """
    ny, nx = lat_grid.shape
    coslat = np.cos(np.radians(slat))

    def local(j, i):
        dlon = (lon_grid[j, i] - slon + 180.0) % 360.0 - 180.0
        return np.array([np.radians(dlon) * coslat * _EARTH_RADIUS_KM,
                         np.radians(lat_grid[j, i] - slat) * _EARTH_RADIUS_KM])

    best = None
    for jc in (j_near - 1, j_near):
        for ic in (i_near - 1, i_near):
            if jc < 0 or ic < 0 or jc > ny - 2 or ic > nx - 2:
                continue
            p00, p10, p01, p11 = local(jc, ic), local(jc, ic + 1), local(jc + 1, ic), local(jc + 1, ic + 1)
            if not np.all(np.isfinite([p00, p10, p01, p11])):
                continue
            b, c, d = p10 - p00, p01 - p00, p00 - p10 - p01 + p11
            s = t = 0.5
            for _ in range(30):
                f = p00 + s * b + t * c + s * t * d   # station sits at the origin
                jac = np.column_stack((b + t * d, c + s * d))
                det = jac[0, 0] * jac[1, 1] - jac[0, 1] * jac[1, 0]
                if abs(det) < 1e-12:
                    break
                ds = (jac[1, 1] * f[0] - jac[0, 1] * f[1]) / det
                dt = (-jac[1, 0] * f[0] + jac[0, 0] * f[1]) / det
                s, t = s - ds, t - dt
                if abs(ds) < 1e-12 and abs(dt) < 1e-12:
                    break
            viol = max(0.0, -s, s - 1.0, -t, t - 1.0)
            if best is None or viol < best[0]:
                best = (viol, jc, ic, s, t)
            if viol <= tol:
                break

    if best is None or best[0] > tol:
        return None
    _, jc, ic, s, t = best
    s, t = min(max(s, 0.0), 1.0), min(max(t, 0.0), 1.0)
    flat = np.array([jc * nx + ic, jc * nx + ic + 1, (jc + 1) * nx + ic, (jc + 1) * nx + ic + 1])
    w = np.array([(1 - s) * (1 - t), s * (1 - t), (1 - s) * t, s * t])
    return flat, w


def get_interp_weights(lat_grid, lon_grid, station_points, method):
    """Train (or fetch cached) interpolation weights for a station set.

    station_points: list of (sid, lat, lon, z).
    Returns (sel, flat_idx, w):
      sel      indices into station_points of the stations that could be
               interpolated (for bilinear: those inside the grid),
      flat_idx (n_sel, k) flat grid indices (k=4 bilinear, k=1 nearest),
      w        (n_sel, k) weights, rows sum to 1.
    """
    q = np.array([[sp[1], sp[2]] for sp in station_points], dtype=np.float64)
    key = (method, hashlib.sha1(q.tobytes()).hexdigest())
    cached = _GRID_CACHE["weights"].get(key)
    if cached is not None:
        return cached

    _, nn = _GRID_CACHE["kdtree"].query(_to_xyz(q[:, 0], q[:, 1]))

    use_method = method
    if method == "bilin" and lat_grid.ndim != 2:
        _warn_once("⚠️ Bilinear interpolation needs a 2D (y, x) lat/lon grid; this file has a "
                   "flattened point cloud, so falling back to nearest neighbour for it.")
        use_method = "nearest"

    if use_method == "nearest":
        sel = np.arange(len(q))
        flat_idx = nn[:, None].astype(np.int64)
        w = np.ones((len(q), 1))
    else:
        j_near, i_near = np.unravel_index(nn, lat_grid.shape)
        sel, flats, ws = [], [], []
        for n in range(len(q)):
            res = _bilinear_cell(lat_grid, lon_grid, q[n, 0], q[n, 1], j_near[n], i_near[n])
            if res is None:
                sid = station_points[n][0]
                print(f"⚠️ Station {sid} (lat={q[n, 0]:.4f}, lon={q[n, 1]:.4f}) is not inside the "
                      f"model grid — skipped for bilinear interpolation")
                continue
            sel.append(n)
            flats.append(res[0])
            ws.append(res[1])
        sel = np.array(sel, dtype=int)
        flat_idx = np.array(flats, dtype=np.int64).reshape(len(sel), 4)
        w = np.array(ws, dtype=np.float64).reshape(len(sel), 4)

    _GRID_CACHE["weights"][key] = (sel, flat_idx, w)
    return sel, flat_idx, w


def interp_with_weights(values, flat_idx, w):
    """values: (time, ...grid) -> (time, n_sel) weighted sums.
    Zero-weight corners are ignored, so a NaN neighbour (e.g. masked cell)
    only matters if it actually contributes."""
    flat = np.asarray(values, dtype=np.float64).reshape(values.shape[0], -1)
    picked = flat[:, flat_idx]                       # (time, n_sel, k)
    contrib = np.where(w[None, :, :] > 0, picked * w[None, :, :], 0.0)
    return contrib.sum(axis=2)


def _is_precip_like_name(*names):
    """True if any of the given variable/output names look like a
    precipitation-related field: matches 'pcp', 'precip', 'rain', or
    'snow' anywhere in the name, case-insensitive (e.g. 'Rainf', 'Snowf',
    'TotalPcp', 'precipitation_amount_acc')."""
    keywords = ("pcp", "precip", "rain", "snow")
    for name in names:
        if name and any(k in name.lower() for k in keywords):
            return True
    return False


def _is_precip_flux_units(units_str):
    """True if a units string represents a precipitation-style mass flux
    (kg/m2/s, i.e. a RATE), as opposed to an already-accumulated depth
    (kg/m2). Tolerates common NetCDF notational variants: spaces, dots,
    carets/asterisks for exponents, and slash- vs exponent-style forms
    ('kg/m2/s', 'kg m-2 s-1', 'kg.m-2.s-1', 'kg/m^2/s', 'kg m^-2 s^-1', ...).
    """
    if not units_str:
        return False
    s = units_str.lower().strip()
    s = s.replace(" ", "").replace(".", "").replace("^", "").replace("*", "")
    normalized_flux_forms = {
        "kg/m2/s", "kg/m^2/s", "kgm-2s-1", "kg/(m2s)", "kg/(m2*s)",
        "kgm-2*s-1", "kgm2-1s-1",
    }
    return s in normalized_flux_forms


def maybe_convert_precip_flux(values, units, dt_seconds_file, *name_candidates):
    """If a variable's name suggests precipitation (name contains 'pcp',
    'precip', 'rain', or 'snow', case-insensitive) AND its units indicate a mass
    FLUX (kg/m2/s or an equivalent notation), convert it to an accumulated
    DEPTH (kg/m2, numerically identical to mm of liquid water) by
    multiplying by the timestep interval: kg/m2/s * s = kg/m2.

    dt_seconds_file is the interval derived from the file's own consecutive
    timesteps (see compute_dt_seconds); if the file only has a single
    timestep (dt can't be derived), falls back to the common default of
    3600s (1 hour), with a printed warning so the assumption is visible
    rather than silent.

    Variables that don't match both the name and units criteria are
    returned unchanged.
    """
    if not _is_precip_like_name(*name_candidates):
        return values, units
    if not _is_precip_flux_units(units):
        return values, units

    label = "/".join(n for n in name_candidates if n)
    dt = dt_seconds_file
    if dt is None:
        dt = 3600.0
        print(f"⚠️ {label}: flux units ('{units}') detected but this file has only a "
              f"single timestep, so the accumulation interval can't be derived from "
              f"consecutive times. Assuming the common default of 3600s (1 hour) — "
              f"verify this matches the file's real accumulation period.")

    print(f"Converting {label} from flux ('{units}') to accumulated depth (kg/m2) "
          f"using dt={dt:.0f}s")
    return values * dt, "kg/m2"


def compute_dt_seconds(times):
    """Derive the (assumed uniform) interval between consecutive timesteps,
    in seconds, directly from the file's own time coordinate — the same
    file-derived approach used for the standalone plotting scripts, rather
    than hardcoding a value. Returns None if the file only has a single
    timestep (nothing to derive an interval from)."""
    if len(times) < 2:
        return None
    diffs = [(times[i + 1] - times[i]).total_seconds() for i in range(len(times) - 1)]
    if not all(abs(d - diffs[0]) < 1e-6 for d in diffs):
        print(f"⚠️ Non-uniform timestep spacing detected ({diffs[:5]}... seconds) — "
              f"using the first interval ({diffs[0]:.0f}s) for any flux→accumulation "
              f"conversion; verify this file's time axis if precip variables look off.")
    return diffs[0]


# Time axes a variable can live on. 'time_f' is the flux axis of column (SCM-style)
# output, e.g. ARPEGE Cabauw files, where fluxes are means over the interval.
TIME_DIMS = ("time", "time_f")
# Fill values that are not always declared as _FillValue (e.g. q_soil = -999)
FILL_VALUES = (-9999.0, -999.0)


def _is_time_indexed(ds, name):
    return any(d in TIME_DIMS for d in ds.variables[name].dimensions)


def _detect_latlon_vars(ds):
    """Find the lat/lon coordinate variables in a dataset, tolerating the
    naming/shape conventions seen across different model outputs:
      - 2D grid style: 'latitude'/'longitude' with shape (y, x)   [an_*.nc]
      - flattened SURFEX FORCING style: 'LAT'/'LON' with shape (Number_of_points,)
    Coordinates that are indexed by time, or that hold a single point, are NOT
    treated as a grid (point/column files are handled with -st).
    Returns (lat_name, lon_name) or (None, None) if neither pattern matches.
    Works for either 1D (flattened point cloud) or 2D (meshgrid) coordinates —
    interpolation doesn't care which, since points get raveled either way."""
    for lat_name, lon_name in (
        ("latitude", "longitude"),
        ("LAT", "LON"),
        ("lat", "lon"),
        ("Latitude", "Longitude"),
    ):
        if lat_name in ds.variables and lon_name in ds.variables:
            # lat(time)/lon(time) describe a point/column file (one position per
            # time step), not a grid to interpolate from.
            if _is_time_indexed(ds, lat_name) or _is_time_indexed(ds, lon_name):
                continue
            # A single-element lat/lon (e.g. a one-point SURFEX run, dims (1,) or
            # (1,1)) is a point-extracted file, not a grid: there is nothing to
            # interpolate, so it must go through the single-station (-st) path.
            if ds.variables[lat_name].size <= 1 or ds.variables[lon_name].size <= 1:
                continue
            return lat_name, lon_name
    return None, None


def extract_variable_series(ds, var_name, preserve_grid=False):
    """Read the full time series of a raw NetCDF variable.

    If `preserve_grid` is False, collapse all non-time dimensions to index 0 and
    return a 1D time array. If `preserve_grid` is True and the variable has
    spatial dimensions (e.g. time,y,x), return the full array (time, ...).

    The time axis can be 'time' (state variables) or 'time_f' (fluxes); the one
    used is returned so the caller can pick the matching time vector.

    Some SURFEX-style 2D fields are stored as a grid with a singleton global
    `time` variable, while the variable itself has no time dimension. In that case
    it is treated as a single time slot on 'time'.
    Fill values (_FillValue, >=1e20, -9999, -999) are replaced by NaN.
    Returns (values, units, time_dim).
    """
    var = ds.variables[var_name]
    var_dims = var.dimensions

    def _read(slicing):
        raw = var[slicing]
        return np.ma.filled(np.ma.asarray(raw, dtype=np.float32), np.nan)

    time_dim = next((d for d in TIME_DIMS if d in var_dims), None)

    if time_dim is not None:
        time_dim_index = var_dims.index(time_dim)
        if preserve_grid and len(var_dims) > 1:
            values = _read(tuple(slice(None) for _ in var_dims))
        else:
            slicing = [slice(None) if i == time_dim_index else 0 for i in range(len(var_dims))]
            values = _read(tuple(slicing))
    elif "time" in ds.variables and ds.variables["time"].size == 1:
        time_dim = "time"
        values = _read(slice(None))
        if preserve_grid:
            values = values[np.newaxis, ...]
        else:
            values = values.reshape(-1)
    else:
        raise ValueError(f"variable '{var_name}' has no usable time dimension (looked for {TIME_DIMS})")

    values[np.abs(values) >= 1e20] = np.nan  # normalise _FillValue to NaN
    for fv in FILL_VALUES:
        values[values == fv] = np.nan

    units = getattr(var, "units", "-")
    return values, units, time_dim


def resolve_component(name, ds, values_cache, units_cache, dim_cache, preserve_grid=False):
    """Resolve one of the 'inputs' of a derived variable. It can be either:
      - the generic output name of a variable already processed earlier in
        param_dict.json (looked up in values_cache), or
      - the name of a variable as it appears in the NetCDF file.
    Returns (values, units, time_dim).
    """
    if name in values_cache:
        return values_cache[name], units_cache.get(name, "-"), dim_cache.get(name, "time")
    if name in ds.variables:
        return extract_variable_series(ds, name, preserve_grid=preserve_grid)
    raise KeyError(
        f"input '{name}' is neither a variable already processed in this "
        f"file nor a variable present in the NetCDF file"
    )


def evaluate_derived(spec, ds, values_cache, units_cache, dim_cache, preserve_grid=False):
    """Compute a derived variable defined as:
        {
          "type": "derived",
          "inputs": [...],          # names of component variables (raw NetCDF
                                     # names, or generic names of variables
                                     # processed earlier in param_dict.json)
          "constants": {...},       # optional numeric constants usable in
                                     # the expression
          "expression": "...",      # algebraic expression combining inputs,
                                     # constants and SAFE_FUNCTIONS
          "units": "..."            # units to store for the result (free text)
        }
    All inputs must be on the same time axis ('time' or 'time_f').
    Returns (result, units, time_dim).
    """
    inputs = spec["inputs"]
    expression = spec["expression"]
    constants = spec.get("constants", {})
    units = spec.get("units", "-")

    namespace = dict(SAFE_FUNCTIONS)
    namespace.update(constants)

    dims = set()
    for name in inputs:
        values, _, dim = resolve_component(name, ds, values_cache, units_cache, dim_cache,
                                           preserve_grid=preserve_grid)
        namespace[name] = values
        dims.add(dim)
    if len(dims) != 1:
        raise ValueError(f"inputs {inputs} are on different time axes {sorted(dims)}")

    result = eval(expression, {"__builtins__": {}}, namespace)
    result = np.asarray(result, dtype=np.float32)
    return result, units, dims.pop()


def write_station_rows(station_rows, output_name, units, experiment_name, output_base, common_fctable,
                       single_cycle=False, valid_before=None):
    """Write multiple station/value series into the required monthly FCTABLEs.

    Each item in `station_rows` is a tuple:
        (SID, z, lat, lon, values, times)
    The values/times arrays are for a single station across the available time
    steps. One SQLite connection is kept open per output month, so rows for
    many stations are inserted without reopening the same file.

    Forecast cycles (fcst_dttm) mimic NWP cycling, one cycle per day:
      - default: each row's cycle is its valid time truncated to 00 UTC of that
        day and lead_time is the hour of the day (0-23), so every cycle is at
        most +24 h long, even when a file spans several days. The monthly file
        is chosen from the cycle date.
      - single_cycle=True (--single_cycle): the cycle is anchored ONCE per call,
        at midnight of the earliest timestep, and later timesteps are lead times
        (> 24 h) of that same cycle. Meant for files that are one long forecast
        run (e.g. 48 h SURFEX FORCING files).
    valid_before (tz-aware datetime or None): rows with valid time >= valid_before
    are dropped (see --keep_hours).
    """
    if not station_rows:
        return

    fixed_fcst_dt = None
    if single_cycle:
        all_times = [t for *_, times in station_rows for t in times]
        if not all_times:
            return
        anchor_dt = min(all_times)
        if anchor_dt.tzinfo is None:
            anchor_dt = anchor_dt.replace(tzinfo=timezone.utc)
        fixed_fcst_dt = datetime(anchor_dt.year, anchor_dt.month, anchor_dt.day, tzinfo=timezone.utc)

    conns = {}   # (year, month) -> (connection, cursor, out_path)
    try:
        for SID, z, lat, lon, values, times in station_rows:
            for i, val in enumerate(values):
                if val is None or (isinstance(val, (float, np.floating)) and np.isnan(val)):  # float32 is not a python float
                    continue

                valid_dt = times[i]
                if valid_dt.tzinfo is None:
                    valid_dt = valid_dt.replace(tzinfo=timezone.utc)
                if valid_before is not None and valid_dt >= valid_before:
                    continue
                valid_time = int(valid_dt.timestamp())

                if fixed_fcst_dt is not None:
                    fcst_dt = fixed_fcst_dt
                else:
                    # Cycle = valid time truncated to the day (UTC-aware)
                    fcst_dt = datetime(valid_dt.year, valid_dt.month, valid_dt.day, tzinfo=timezone.utc)
                fcst_time = int(fcst_dt.timestamp())
                lead_time = (valid_dt - fcst_dt).total_seconds() / 3600.0

                month_key = (fcst_dt.year, fcst_dt.month)
                if month_key not in conns:
                    year, month = month_key
                    if common_fctable:
                        osvas_root = Path(output_base).parent.parent.parent
                        out_dir = osvas_root / "sqlites" / "FCTABLES" / "common_fctables" / experiment_name / f"{year:04d}" / f"{month:02d}"
                    else:
                        out_dir = Path(output_base) / experiment_name / f"{year:04d}" / f"{month:02d}"
                    out_dir.mkdir(parents=True, exist_ok=True)
                    out_path = out_dir / f"FCTABLE_{output_name}_{year:04d}{month:02d}_00.sqlite"

                    conn = sqlite3.connect(out_path)
                    create_fc_table(conn, output_name, experiment_name)
                    conns[month_key] = (conn, conn.cursor(), out_path)

                conns[month_key][1].execute("""
                    INSERT INTO FC VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    fcst_time,
                    lead_time,
                    z,
                    SID,
                    lat,
                    lon,
                    valid_time,
                    output_name,
                    units,
                    float(val)
                ))
    finally:
        for conn, _, out_path in conns.values():
            conn.commit()
            conn.close()
            print(f"Wrote FCTABLE in {out_path}")


def write_variable_to_sqlite(values, times, output_name, units, SID, z, lat, lon,
                              experiment_name, output_base, common_fctable, single_cycle=False,
                              valid_before=None):
    """Write a (values, times) time series to monthly FCTABLE sqlite files,
    following the same directory/naming/splitting logic as the original
    script."""
    write_station_rows([(SID, z, lat, lon, values, times)], output_name, units, experiment_name,
                       output_base, common_fctable, single_cycle=single_cycle,
                       valid_before=valid_before)


def process_netcdf_file(ncfile, param_dict, SID, z, lat, lon, experiment_name, output_base, common_fctable=False, station_info=None, args=None):
    with netCDF4.Dataset(ncfile) as ds:
        if "time" not in ds.variables:
            print(f"⚠️ Skipping {ncfile}: no 'time' variable found")
            return

        # One list of UTC datetimes per available time axis ('time', 'time_f').
        # 'time_f' is the mid-point of the flux averaging interval; it is moved
        # to the interval end (+flux_time_shift s) so fluxes land on the same
        # timestamps as the state variables.
        flux_time_shift = getattr(args, "flux_time_shift", 1800) if args is not None else 1800
        single_cycle = bool(getattr(args, "single_cycle", False)) if args is not None else False
        keep_hours = float(getattr(args, "keep_hours", 0) or 0) if args is not None else 0.0
        times_by_dim = {}
        for tname in TIME_DIMS:
            if tname not in ds.variables:
                continue
            tvar = ds.variables[tname]
            tt = netCDF4.num2date(tvar[:], tvar.units, only_use_cftime_datetimes=False)
            tt = [t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t for t in tt]
            if tname == "time_f" and flux_time_shift:
                tt = [t + timedelta(seconds=flux_time_shift) for t in tt]
            times_by_dim[tname] = tt

        # Derived once per file and per time axis, from the file's own time
        # coordinates — used to convert any precipitation-named flux variable
        # (kg/m2/s) into an accumulated depth (kg/m2) before writing. None if
        # that axis only has a single timestep.
        dt_by_dim = {k: compute_dt_seconds(v) for k, v in times_by_dim.items()}

        # --keep_hours: only the first N hours of the file (from its first 'time' step)
        valid_before = None
        if keep_hours > 0 and times_by_dim.get("time"):
            valid_before = times_by_dim["time"][0] + timedelta(hours=keep_hours)

        # Cache of already-processed variables for this file, keyed by their
        # generic output name, so that derived variables defined further down
        # in param_dict.json can reuse them as inputs.
        values_cache = {}
        units_cache = {}
        dim_cache = {}

        # Only variables actually referenced as an "input" by some derived
        # spec anywhere in param_dict.json need to stay in values_cache for
        # the rest of the file — everything else is a plain passthrough that
        # gets interpolated/written once and is never looked up again. With
        # no pruning, values_cache retains EVERY processed variable's full
        # array simultaneously (for a 25-timestep, 6.25M-point SURFEX FORCING
        # file, ~0.6 GB each even at float32 — several GB total with a
        # typical multi-variable param_dict), which is the dominant driver of
        # memory usage for these files. Skipping the cache entirely for
        # variables nothing downstream needs avoids that buildup.
        needed_as_input = set()
        for spec in param_dict.values():
            if isinstance(spec, dict) and spec.get("type") == "derived":
                needed_as_input.update(spec.get("inputs", []))

        # Detect whether this dataset contains lat/lon coordinates suitable for
        # grid interpolation — either a 2D (y, x) meshgrid or a flattened 1D
        # point cloud (e.g. SURFEX FORCING's Number_of_points layout). Either
        # shape works identically for Delaunay/KD-tree interpolation once
        # raveled to a flat list of (lat, lon) points.
        latlon_var_names = _detect_latlon_vars(ds)
        grid_mode_global = latlon_var_names[0] is not None

        # Build (or reuse) the interpolation geometry once per file, not once
        # per station/timestep/variable. get_grid_geometry() checks the grid
        # fingerprint and only rebuilds if the domain actually changed.
        geom_kdtree = geom_bbox = None
        lat_grid = lon_grid = None
        station_points_in_bbox = []
        if grid_mode_global and station_info is not None and args is not None:
            lat_name, lon_name = latlon_var_names
            lat_grid = np.array(np.ma.filled(ds.variables[lat_name][:], np.nan), dtype=np.float64)
            lon_grid = np.array(np.ma.filled(ds.variables[lon_name][:], np.nan), dtype=np.float64)
            geom_kdtree, geom_bbox = get_grid_geometry(lat_grid, lon_grid, ncfile=ncfile)
            bbox_min_lat, bbox_max_lat, bbox_min_lon, bbox_max_lon = geom_bbox

            # Stations inside the grid's bounding box, resolved once per file
            # (a cheap pre-filter; bilinear additionally drops stations that
            # are not inside any grid cell).
            station_points_in_bbox = [
                (sid, sinfo['lat'], sinfo['lon'], sinfo['z'])
                for sid, sinfo in station_info.items()
                if bbox_min_lat <= sinfo['lat'] <= bbox_max_lat
                and bbox_min_lon <= sinfo['lon'] <= bbox_max_lon
            ]

        # Default interpolation method for variables without their own
        # "method": param file "_interpolation" > --int > "bilin".
        default_method = resolve_default_method(param_dict, args)

        for key, spec in param_dict.items():
            if key.startswith("_"):   # "_comment", "_interpolation", ...
                continue

            try:
                # Decide whether to preserve grid for this variable
                preserve_grid = grid_mode_global

                # Interpolation method for this variable: its own "method"
                # entry if it has one, else the global default.
                var_method = default_method
                if isinstance(spec, dict) and "method" in spec:
                    var_method = normalize_method(spec["method"], f"'method' for '{key}'")

                if isinstance(spec, dict) and spec.get("type") == "derived":
                    # Derived / postprocessed variable: the JSON key IS the
                    # generic output name.
                    output_name = key
                    var_name = None
                    print(f"processing derived variable {output_name} = {spec.get('expression')}")
                    values, units, time_dim = evaluate_derived(spec, ds, values_cache, units_cache, dim_cache, preserve_grid=preserve_grid)
                else:
                    # Original behaviour: direct passthrough mapping
                    # {netcdf_name: output_name}
                    var_name = key
                    output_name = spec["name"] if isinstance(spec, dict) else spec
                    if var_name not in ds.variables:
                        continue
                    print(f"processing {var_name} as {output_name}")
                    values, units, time_dim = extract_variable_series(ds, var_name, preserve_grid=preserve_grid)

                # Precipitation-named flux variables (kg/m2/s) get converted
                # to an accumulated depth (kg/m2) here, before anything else
                # sees them — so values_cache, interpolation, and the FCTABLE
                # write all consistently use the converted depth.
                if time_dim not in times_by_dim:
                    raise KeyError(f"time axis '{time_dim}' not found as a variable in the file")
                times = times_by_dim[time_dim]

                values, units = maybe_convert_precip_flux(
                    values, units, dt_by_dim.get(time_dim), var_name, output_name
                )

                if output_name in needed_as_input:
                    values_cache[output_name] = values
                    units_cache[output_name] = units
                    dim_cache[output_name] = time_dim

                # Nothing valid to write (every value is NaN / fill value, e.g. SURFEX
                # XUNDEF=1e20 for diagnostics that were not computed in the run):
                # say so instead of silently producing no FCTABLE.
                if isinstance(values, np.ndarray) and not np.isfinite(values).any():
                    src = f" (from '{var_name}')" if var_name else " (derived)"
                    print(f"⚠️ {output_name}{src} has no valid values in {ncfile} "
                          f"(all missing/fill) — nothing written")
                    continue

                # Accumulation-type variables (precipitation, etc.) have no
                # meaningful value at the very first timestep of a forecast
                # cycle — there's no prior timestep for it to accumulate
                # since, so a 0 there is an artifact of the initial state,
                # not a real observation. Drop that leading timestep (and its
                # matching time) before writing, for any variable whose
                # output name contains "Pcp". This only affects what gets
                # written to the FCTABLE — values_cache above still holds the
                # full untrimmed series, so any derived variable further down
                # in param_dict.json that uses this one as an input still
                # gets the complete, correctly time-aligned array.
                write_values, write_times = values, times
                if "Pcp" in output_name and isinstance(values, np.ndarray) and values.ndim >= 1 and values.shape[0] > 1:
                    write_values = values[1:]
                    write_times = times[1:]

                # If values are gridded — either (time, y, x) from a 2D mesh,
                # or (time, Number_of_points) from a flattened point cloud
                # like SURFEX FORCING files — and lat/lon coordinates exist,
                # interpolate to all stations in the station list that fall
                # inside the grid bounds. Otherwise fall back to original
                # single-station behaviour.
                if isinstance(write_values, np.ndarray) and write_values.ndim >= 2 and grid_mode_global and station_info is not None and args is not None:
                    try:
                        if not station_points_in_bbox:
                            station_rows = []
                        else:
                            # Weights are trained once per grid/station set/method
                            # (cached), then every timestep is interpolated at once.
                            sel, flat_idx, w = get_interp_weights(
                                lat_grid, lon_grid, station_points_in_bbox, var_method
                            )
                            if len(sel) == 0:
                                station_rows = []
                            else:
                                series = interp_with_weights(write_values, flat_idx, w)
                                print(f"  interpolated {output_name} to {len(sel)} station(s) "
                                      f"using {var_method}")
                                station_rows = [
                                    (station_points_in_bbox[n][0], station_points_in_bbox[n][3],
                                     station_points_in_bbox[n][1], station_points_in_bbox[n][2],
                                     series[:, k], write_times)
                                    for k, n in enumerate(sel)
                                ]

                        if station_rows:
                            write_station_rows(
                                station_rows, output_name, units,
                                experiment_name, output_base, common_fctable,
                                single_cycle=single_cycle, valid_before=valid_before
                            )
                    except Exception as e:
                        print(f"⚠️ Grid interpolation failed for {output_name} in {ncfile}: {e}")
                        traceback.print_exc()
                else:
                    if SID is None:
                        raise ValueError(
                            f"variable '{output_name}' in {ncfile} is not a 2D gridded "
                            f"field (or lat/longitude grids weren't found), and no -st "
                            f"was given to fall back on a single station. Pass -st "
                            f"<station_id> if this file contains point/station data."
                        )
                    write_variable_to_sqlite(
                        write_values, write_times, output_name, units,
                        SID, z, lat, lon, experiment_name, output_base, common_fctable,
                        single_cycle=single_cycle, valid_before=valid_before
                    )

            except Exception as e:
                print(f"⚠️ Skipping variable {key} in {ncfile}: {e}")
                continue


def main():
    args = parse_args()
    station_info = load_station_info(args.station_list)

    if args.station is not None:
        # Legacy single-station mode: -st picks one station, used as the
        # fallback target when a file turns out not to be a 2D gridded field.
        station_id = int(args.station)
        if station_id not in station_info:
            print(f"Error: Station {station_id} not found in station list.")
            sys.exit(1)
        station = station_info[station_id]
        SID, z, lat, lon = station['SID'], station['z'], station['lat'], station['lon']
    else:
        # -st omitted: assume gridded 2D input, interpolate to every station
        # in the list that falls inside the grid. process_netcdf_file() will
        # raise a clear error per-file if a file turns out not to be gridded
        # and no -st was given to fall back on.
        SID = z = lat = lon = None

    # Load param_dict from JSON file
    with open(args.param_dict) as f:
        param_dict = json.load(f)  # {netcdf_name: output_name} or {output_name: {derived spec}}

    try:
        validate_param_methods(param_dict, args)
    except ValueError as e:
        print(f"Error in param file {args.param_dict}: {e}")
        sys.exit(1)

    # Resolve nc input argument(s): each entry can be a directory, a glob
    # pattern, or an explicit file path. nc_input is now a list (args.ncdir
    # has nargs='+') so that a shell-expanded wildcard matching several files
    # (e.g. 'raw_*') is accepted directly instead of erroring out as
    # "unrecognized arguments".
    nc_files = []
    from glob import glob
    import fnmatch

    def _walk_paths(base):
        """Yield every file and folder under `base`. Unlike Path.rglob, this
        follows symlinked folders (rglob silently skips them, so a run tree
        whose date folders are symlinks looked empty) and reports folders it
        can't read instead of silently skipping them. Guards against symlink
        cycles."""
        seen_dirs = set()

        def _onerror(err):
            print(f"\u26a0\ufe0f Can't read directory {err.filename}: {err.strerror}")

        for root, dirs, files in os.walk(str(base), followlinks=True, onerror=_onerror):
            real_root = os.path.realpath(root)
            if real_root in seen_dirs:
                dirs[:] = []  # already visited (symlink cycle / alias): don't descend again
                continue
            seen_dirs.add(real_root)
            for d in dirs:
                yield Path(root) / d
            for f in files:
                yield Path(root) / f

    def _add_nc_path(p):
        p = Path(p)
        if p.is_dir():
            for q in _walk_paths(p):
                if q.is_file() and q.name.lower().endswith('.nc'):
                    nc_files.append(q)
        elif p.is_file() and str(p).lower().endswith('.nc'):
            nc_files.append(p)

    # Resolve nc input argument(s): each entry can be a directory (searched
    # recursively for *.nc), a glob pattern, or an explicit file path.
    # args.ncdir has nargs='+' so a shell-expanded wildcard that matches
    # several files is accepted directly.
    nc_inputs = args.ncdir
    if args.filename_wildcards:
        nc_inputs = [os.path.join(nc_input, args.filename_wildcards) for nc_input in nc_inputs]

    for nc_input in nc_inputs:
        n_before = len(nc_files)
        has_wildcard = any(ch in nc_input for ch in ["*", "?", "["])

        if has_wildcard:
            # First try: expand the glob as given (works when the shell didn't
            # expand it). If that yields matches, process them.
            matches = glob(nc_input, recursive=True)
            if matches:
                for m in matches:
                    _add_nc_path(m)
            else:
                # Fallback: pattern like /some/path/.../an* — find the base
                # directory before the first wildcard and search it recursively
                # for names matching the basename pattern.
                first_wild = min((nc_input.find(c) for c in ['*', '?', '['] if nc_input.find(c) != -1), default=-1)
                if first_wild != -1:
                    prefix = nc_input[:first_wild]
                    base_dir = os.path.dirname(prefix)
                    if base_dir == '':
                        base_dir = '.'
                    base = Path(base_dir)
                    pattern = os.path.basename(nc_input)
                    if base.exists():
                        for p in _walk_paths(base):
                            if fnmatch.fnmatch(p.name, pattern):
                                _add_nc_path(p)
        else:
            p = Path(nc_input)
            if p.is_dir():
                _add_nc_path(p)
            elif p.is_file():
                nc_files.append(p)
            else:
                # Maybe an unexpanded wildcard-like token; try globbing from cwd
                for m in glob(nc_input, recursive=True):
                    _add_nc_path(m)

        if len(nc_files) == n_before:
            if not has_wildcard and not os.path.exists(nc_input):
                print(f"\u26a0\ufe0f Input path does not exist (or isn't visible from this "
                      f"process/node): {nc_input}")
            else:
                print(f"\u26a0\ufe0f No .nc files found for input: {nc_input} "
                      f"(check the path/pattern, and any 'Can't read directory' warnings above)")

    # Sort, then drop paths that resolve to a file already in the list — e.g.
    # raw_air_temperature_2m.nc -> raw.nc symlinks would otherwise make the
    # same data get processed (and written to the FCTABLEs) several times.
    nc_files = sorted(dict.fromkeys(nc_files))
    unique_files, seen_real = [], set()
    for f in nc_files:
        real = os.path.realpath(f)
        if real in seen_real:
            continue
        seen_real.add(real)
        unique_files.append(f)
    n_dups = len(nc_files) - len(unique_files)
    nc_files = unique_files
    if n_dups:
        print(f"Skipped {n_dups} path(s) that are symlinks/duplicates of a file already "
              f"in the list (e.g. raw_*.nc -> raw.nc)")

    print(f"Found {len(nc_files)} NetCDF files to process")

    for ncfile in nc_files:
        start_time = datetime.now(timezone.utc)
        print(f"Processing {ncfile}")
        try:
            process_netcdf_file(ncfile, param_dict, SID, z, lat, lon, args.experiment_name, args.output, args.common_fctable, station_info=station_info, args=args)
        except Exception as e:
            print(f"⚠️ Failed to process {ncfile}: {e}")
            traceback.print_exc()
        finally:
            elapsed = (datetime.now(timezone.utc) - start_time).total_seconds()
            print(f"Completed {ncfile} in {elapsed:.2f} seconds")

if __name__ == "__main__":
    main()
