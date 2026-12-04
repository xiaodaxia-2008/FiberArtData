# Python Script
- **Never** install packages to the global Python environment via `pip install`.
- Use **uv script mode** ([PEP 723](https://peps.python.org/pep-0723/)) with
  inline dependency declarations.
- Place one-off scripts in `temp/`.
- Place reusable scripts in `Scripts/`

```python
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
# ... script body ...
```

Run with:
```bash
uv run temp/my_script.py
```

> **Note**: `uv` automatically creates an isolated environment, downloads de-
> pendencies, and caches them. No global installation, no venv management.

---

# Scripts Overview

## `Scripts/upload_to_r2.py`
Uploads zip archives and `catalog.json` to Cloudflare R2 storage.

**What it does:**
1. Reads `catalog.json` to discover all models
2. Zips each model folder into `temp/zips/`
3. Uploads only changed files to R2 (skip logic compares each model's
   **content hash** — recorded in `catalog.json` by `--generate-catalog` — with
   the cloud catalog, falling back to the remote object's `local-md5` metadata)
4. Uploads `catalog.json` last

`generate_catalog.py` has been **merged into `upload_to_r2.py`**. Use
`--generate-catalog` to rebuild `catalog.json` (now including a `hash` field per
model) before uploading:

```bash
# Rebuild catalog.json (with content hashes) then upload
uv run Scripts/upload_to_r2.py --generate-catalog

# Upload only, using the existing catalog.json
uv run Scripts/upload_to_r2.py
```

The catalog `hash` is computed with the same `model_source_hash()` used at
upload time, so the local/cloud catalog comparison and per-model skip logic
stay in sync with the actual source files — the catalog now changes (and no
longer "skips" wrongly) whenever a model's files change.

The catalog's `file` field holds the model's main file relative path (e.g.
`Robots/UR10/UR10.urdf` or `CADModels/Spindle.stp`). The legacy `urdf` field is
kept as a duplicate for backward compatibility; the script reads `file` first
and falls back to `urdf`, so downstream consumers can migrate to `file` before
`urdf` is dropped.

**Requirements:** `.env` file with R2 credentials:
```
CloudFlareAPI_FiberArt_S3_API=<endpoint>
CloudFlareAPI_FiberArt_S3_ID=<access_key>
CloudFlareAPI_FiberArt_S3_SECRET=<secret_key>
R2_BUCKET_NAME=fiber-art
```

```bash
uv run --with boto3 --with python-dotenv --with tqdm Scripts/upload_to_r2.py
```

## `Scripts/generate_collision_mesh.py`
Generates collision meshes from visual meshes using CoACD (convex
decomposition).

```bash
# Scan all Robots/ and auto-generate missing collision meshes
uv run Scripts/generate_collision_mesh.py --scan

# Single file: decompose a mesh into convex hulls
uv run Scripts/generate_collision_mesh.py -i input.stl -o output.stl
```

## `Scripts/convert_ros_zips.py`
Converts ROS xacro-based robot packages from `ros-robots/` into standalone URDF
files under `Robots/`. Handles UR (Universal Robots), KUKA, ABB, FANUC,
MOTOMAN, and STAUBLI formats.

## `Scripts/sync_installers.py`
Uploads and prunes versioned FiberArt installers under the `Installers/` prefix on Cloudflare R2.

**What it does:**
1. Validates both local `FiberArt-<version>-Windows-AMD64-{sentinel,zenlicense}.exe` installers in `Installers/` and computes their size, MD5, and SHA-256
2. Checks R2 `HEAD` metadata (`local-sha256`, or streams legacy `local-md5` objects to verify SHA-256), reusing identical objects and aborting on size/hash conflicts
3. Copies validated inputs to a temporary snapshot, uploads missing installers with `local-md5`, `local-sha256`, and `ContentType: application/x-msdownload`, then verifies the actual S3 object and the public `https://storage.fiber-art.myshawn.com/Installers/` content against the same SHA-256
4. With `--prune`, verifies the live `latest_version.json`, GitHub Release and either the active legacy `version.json` or an explicitly retired endpoint returning HTTP 404; after the old cache window expires, deletes strictly older managed installer keys directly under `Installers/` and preserves other keys and prefixes.

```bash
# Upload and verify installers for a specific version:
uv run Scripts/sync_installers.py --version 0.25.5
# Preview without modifying R2:
uv run Scripts/sync_installers.py --version 0.25.5 --dry-run
# Preview post-release cleanup, supplying both verified deployed JSON files and
# the verified switch time and old cache lifetime, including stale-serving windows.
# After version.json is retired, --switched-at must be no earlier than retirement;
# --prev-max-age must cover both endpoints' previous cache lifetimes:
uv run Scripts/sync_installers.py --version 0.25.5 --prune --dry-run --expected-latest-json <latest.json> --legacy-retired --switched-at <ISO8601-with-timezone> --prev-max-age <seconds>
# If the legacy endpoint remains active, replace --legacy-retired with
# --expected-legacy-json <version.json>.
# After reviewing the preview, repeat without --dry-run. A CDN purge does not
# invalidate client caches, so the old cache lifetime must still elapse.
```

---

# Adding a New Robot Model

## Workflow

### Step 1: Prepare the URDF
Create a new folder under `Robots/<RobotName>/` containing:
- `<RobotName>.urdf` — the URDF definition
- `visual/` — visual mesh files (STL/DAE)
- `collision/` — collision mesh files (STL), optional

The root `<robot>` element MUST include these attributes:
```xml
<robot name="Brand_ModelName" payload="12" reach="1.5" brand="Brand" type="Robot">
```

- `name` — use `Brand_ModelName` convention (e.g. `FANUC_LRMATE200ID7L`)
- `brand` — brand name (ABB, FANUC, KUKA, MOTOMAN, STAUBLI, UR, Custom, etc.)
- `type` — usually `Robot`. Also valid: `Track`, `Positioner`, `Tool`
- `payload` — max payload in **kg**
- `reach` — max reach in **meters**

Model specs can be found at:
- [RoboDK Robot Library](https://robodk.com/library) — search by model name
- Manufacturer datasheets / official websites

### Step 2: Generate collision meshes (if needed)
```bash
uv run Scripts/generate_collision_mesh.py --scan
```

### Step 3: Regenerate catalog and zip files
```bash
uv run Scripts/upload_to_r2.py --generate-catalog
```

### Step 4: Verify
```bash
uv run --with stdlib-list python -c "
import json
d = json.load(open('catalog.json'))
missing_p = [m['name'] for m in d['models'] if m['type']=='Robot' and 'payload' not in m]
missing_r = [m['name'] for m in d['models'] if m['type']=='Robot' and 'reach' not in m]
print(f'Robots missing payload: {len(missing_p)}')
print(f'Robots missing reach:   {len(missing_r)}')
"
```

### Step 5: Upload to R2
```bash
uv run --with boto3 --with python-dotenv --with tqdm Scripts/upload_to_r2.py
```

## Directory Structure
```
FiberArtData/
├── Robots/                  # Robot URDF files (one folder per model)
│   └── Brand_ModelName/
│       ├── Brand_ModelName.urdf
│       ├── visual/          # Visual meshes
│       └── collision/       # Collision meshes
├── Tracks/                  # Track definitions (.track)
├── Positioners/             # Positioner definitions (.positioner)
├── Tools/                   # Tool definitions (.tool, .jointed_tool)
├── Scripts/                 # Reusable automation scripts
├── temp/                    # One-off scripts
├── ros-robots/              # Source ROS xacro packages (input for convert_ros_zips.py)
├── Robots_Zip/              # Generated zip archives (by generate_catalog.py)
├── Robots_Zips/             # Generated zip archives (by upload_to_r2.py)
```
