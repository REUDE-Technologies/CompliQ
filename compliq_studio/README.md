# CompliQ Inspection Studio

A local app for the ML team. It runs the blade model on one turbine's inspection photos and writes the
package exactly as the ML spec describes. A reviewer approves the package, and then the app publishes it
straight into CompliQ's Cloudflare database (D1) and image storage (R2). The dashboard reads it from there
at once: there is no other connection between this app and the dashboard.

```
14 photo folders ──► Upload first: clean WebP per photo ──► R2, draft inspection ──► D1   (admins: "In progress")
                 └─► Run model on the ORIGINAL photos ──► annotated QA copy + findings (local)
                                                       └► Review & approve ──► Publish findings ──► D1 (visible to all)
```

## Start: which turbine are you inspecting?

The Studio opens on **Turbines** and asks which turbine you are inspecting:

- **Organization:** one button per organization in CompliQ, with its logo and number of turbines. Only Wind
  organizations are listed (and REUDE). The last one you used is remembered.
- **Turbine cards** show the code and name, site, make, model and blade length, the **current inspection** (the newest
  publish, as on the dashboard) with its photos and findings by CAT, and labels for an **Unfinished upload** (a draft
  in CompliQ that was never published), **Never published**, photos **not analysed**, and **On this laptop** when this
  laptop has unpublished work for it. Search by code, name or site; sort by code or by oldest inspection first; filter
  to unfinished or never-published turbines.
- **Click a card** to open the turbine: its details, blade serials and inspection history in CompliQ. An unfinished
  upload can be continued (when it was started on this laptop) or discarded (type the turbine code to confirm; this
  works for drafts started on another laptop too). **Add new images to …** opens New inspection for that turbine.
- **+ Add a new turbine:** code (checked against the organization's turbines), blade length and the three blade
  serials are required, everything else is optional. Nothing is sent until its first upload starts.
- New images always become a **new inspection** of the turbine. When it is published it becomes the current one on the
  dashboard; older inspections stay in the history and in the Turbine log.
- If CompliQ can't be reached, the last list loaded on this laptop is shown with the time it was loaded, and
  **Work offline** opens New inspection without a CompliQ turbine (run and review on this laptop only).

**My inspections** lists everything on this laptop, as the start page did before.

## Upload first, then run the model (default)

**New inspection** shows the chosen turbine at the top (with **Change turbine**). Pick the photo folder and the date,
then click **Upload photos, then run model**. It warns when the date is older than the turbine's current inspection
(it still becomes current, because the newest upload wins), when the turbine has an unfinished upload, when this
laptop already has an inspection of the turbine on that date, and when the folder's name names another turbine:

1. **Folder check.** Every blade side needs its folder with 20 photos (or "Not filmed"). Photo names decide the
   point when every name ends in a different number 01-20; otherwise the 20 photos are taken in file-name order,
   and names like `PS-09(1).png` get a warning (yellow) but don't block the upload. The photos' content is not
   compared, so the same picture in two folders is accepted.
2. **Turbine.** A new turbine and its three blade serials are added to CompliQ first.
3. **Photos.** Each photo is converted to the clean WebP (1,600 px, quality 80) and uploaded to R2 at
   `org/<org>/insp/<inspection_id>/<code>.webp`, 4 at a time. If it stops, upload again: photos already sent are
   skipped.
4. **Draft.** The inspection is written to D1 with status `uploading`, one point per position with its image, and
   no findings. The dashboard shows it to admins as **In progress** (see `docs/CLOUDFLARE_CHANGES.md`) and
   hides it from everyone else.
5. **Model.** The model runs on the original, full-resolution photos on this laptop. The WebPs that were uploaded
   are reused byte for byte, so the boxes (fractions of the frame) fit the images in R2 exactly.
6. **Review and Publish findings.** Review as before. **Publish findings** checks every image in R2 (a photo
   replaced after the upload is sent again), writes the findings to the draft and switches it to `published`.

**Upload photos only** stops after step 4; run the model later from the inspection's Package page.

### Choose which photos go through the model

After the upload, **Choose photos for the model…** (Package page, or the link at the top of Review) shows every
uploaded photo as a thumbnail, all selected by default. Click a photo to clear or select it, Shift-click for a
range, use the SS / LE / PS / TE buttons for a whole row, **Select / clear blade**, the **Root / Mid / Tip** zone
buttons, or **All / None / Invert**. The bar shows how many photos need the model and roughly how long that takes.
**Save and run the model…** runs only the selected photos.

- Photos left out keep their uploaded WebP and are published as **Not analysed**: no findings, and never shown as
  clean. They have nothing to review (grey striped squares in Review).
- A photo that was analysed and is then left out loses its findings from the package, but they are kept on this
  laptop: selecting it again takes them back without running the model.
- The selection is saved in `_qa/selection.json` (the photos left out).
- Publishing an inspection with not-analysed photos needs migration `0005_analysis_status.sql` (formerly
  `0003_analysis_status.sql`) on the CompliQ database, applied together with the matching dashboard change: see
  **`docs/CLOUDFLARE_CHANGES.md`**. Until then such an inspection stays a draft; fully analysed inspections publish
  as before.
**Discard draft…** on the Package page removes an unpublished draft's rows and images from CompliQ (the turbine
and the files on this laptop stay). **Run without uploading** is the old way: run first, publish everything at
the end; use it offline or with sample data.

`_qa/ingest.json` records what was uploaded: organization, turbine, and for each point the source photo's
signature and the WebP's SHA-256 and R2 key.

## Start

**Windows:** double-click `start.bat`. The first start installs the packages into `.venv`, which takes a few
minutes. After that it opens <http://localhost:8765> in your browser.
**Mac / Linux:** `./start.sh`.

You need Python 3.10 or newer. If you already have an environment with `ultralytics`, the app uses it as is.
On Windows, pip installs the CPU build of PyTorch. To use an NVIDIA GPU, install the CUDA build from
pytorch.org first. The app picks the GPU automatically (Settings → Device).

**Try it before the model is ready:** on the Inspections screen, click **Try with sample data**. This draws
258 synthetic photos and runs them with a *demo model* that replays the drawn defects. The photos are clearly
drawings. You can then test review and approval end to end. (Publishing sample data would put a fake turbine in
CompliQ, so delete it afterwards if you try that.)

## 1 · Photo folder

Pick one folder per turbine inspection with 14 sub-folders. Names are matched loosely, so `B1-SS`, `B1_SS`,
`Blade 1/SS` and `blade1 suction` all work.

| Folder | Photos | Position codes |
|---|---|---|
| `B1-SS`, `B1-LE`, `B1-PS`, `B1-TE`, … `B3-TE` | 20 each, P01 at the root → P20 at the tip | `B1-SS-01` … `B3-TE-20` (240) |
| `NACELLE` (also *nacelle, nasal, rotor, hub*) | any number up to `nacelle_max_photos` (40) | `NAC-01` … |
| `TOWER` (also *tower, pole*) | any number up to `tower_max_photos` (60) | `TWR-01` … |

- **Which photo is which point:** if every photo name carries its point (`01.jpg`, `P05.jpg`, `B1-SS-07.jpg`),
  the number decides, and any missing number becomes *unavailable*. Otherwise the photos are taken in file-name
  order (or capture-time order, a setting). In that case the folder needs exactly 20 photos.
- **⇄ Flip:** use this on a folder whose pass was flown tip → root.
- **Not filmed:** marks all 20 points of a side *unavailable* with your reason. The package status becomes `partial`.

## 2 · Run

Next to the model file is a switch with two modes. Each side remembers its own model file, and the switch
starts where Settings → *Default mode* says (Whole photo unless you change it).

- **Whole photo** (as before): the model sees each full-resolution, upright photo once. The older
  *small-defect* option in Settings also runs it on overlapping 1280 px tiles.
- **Tiles 640 (ML spec)**: the ML team's *Overlapping Tiling Layer* (spec of 1 Dec 2026), for the tile model
  (`C1_A_merged.pt`). Each photo is cut at full resolution into 640 × 640 tiles with 20 % overlap (stride
  512 px, the last row and column moved back to the photo edge; 32 tiles for 3840 × 2160, 144 for
  8064 × 4536). The model runs on every tile (confidence 0.25 for every class, NMS IoU 0.20 inside a tile, up
  to 1000 boxes per tile). Every box is moved back into photo pixels, then three clean-up steps run in this
  order: **cross-tile duplicates** (same class, other tile, IoU ≥ 0.50), the **Coating conflict** (a Coating &
  Gelcoat box with IoU ≥ 0.45 against a Cracks or Leading Edge Erosion box is dropped) and the **chain merge**
  (same-class boxes that overlap or are ≤ 16 px apart become one box, unless that would newly cover more than
  25 % of another class's box). Every removed or merged box is kept in `tiling/<code>.json` with its reason
  (`run.json` keeps the counts). Review shows each photo's counts and marks a box *joined from N pieces*; its
  size, and so its CAT, covers all the pieces.
  The values are in Settings → *Tiles 640* and `config/settings.yaml` → `tiles640` (names as in the spec's
  `pipeline_params.json`). The spec's DINOv2 filter is not included, because the spec does not define it.
  **Check** shows the size the model was trained at, whether NMS runs inside a tile, and the tiles per photo.

Switching the mode on an inspection that already ran checks every photo again and resets its review (boxes
drawn by hand are kept); the app asks first. CompliQ shows the model as e.g. `C1_A_merged · tiles 640`.

For every photo, the app does the following (ML spec steps 6–10):

1. Runs the model on the full-resolution, upright frame (or on its tiles, in Tiles 640).
2. Keeps the boxes at or above each class's threshold (`config/classes.yaml`; in Tiles 640 the one confidence
   of the spec). Boxes are stored as 0–1 fractions of the frame.
3. Measures the size in mm when the distance is known. The distance comes from the photo's DJI laser range
   (`LRFTargetDistance`) or from Settings. Size in mm = distance × sensor width ÷ (focal length × image width).
4. Suggests a CAT using `config/severity_rules.yaml` (class minimum, +1/+2 by length, +1 at the tip for
   erosion and lightning, capped at the class maximum).
5. Saves a **clean WebP** (longest edge 1,600 px, quality 80, under 2 MB) and an **annotated JPEG** for QA.

Then it writes and validates the package. If you run again later, photos that haven't changed reuse their
earlier results, and the inspection keeps its `inspection_id`. What the model returned for each photo is kept
in `raw_detections/` (before the class thresholds), so a change to a class threshold, a severity rule, the
class map, the camera values or the Tiles 640 clean-up is applied without running the model again; WebPs are
made again only when an export setting changes. The model runs again when the photo, the model, its settings
or the mode change, or when the lowest class threshold goes down (Whole photo asks the model for boxes down to
that value).

## 3 · Review and approve

The review screen shows a blade map: 3 blades × 4 sides × 20 points, plus nacelle and tower. Each square is
coloured by its highest suggested CAT, using the dashboard's colours. Click a square to see the photo with its
boxes.

| Key | Action |
|---|---|
| `A` | approve this photo and go to the next one to review |
| `U` | mark the photo unusable (it becomes `failed` with your reason) |
| `R` | undo the decision |
| `1`–`9`, then `X` | pick a box, then remove it (a false positive) |
| `←` `→` `N` | previous / next / next to review |
| `B` / `F` | show or hide boxes / switch to actual size |

**Approve clean photos** approves, in one step, every photo that has no findings. Once every photo has a
decision, **Approve package…** records who approved it and the package's fingerprint (the SHA-256 of
`manifest.json`). If anything changes after that, the approval is void and you approve again. Boxes you remove
are listed in `qa_note.md` for ML1's retraining.

## 4 · Publish to CompliQ

**One-time setup on each ML laptop** (Settings → *CompliQ connection*). Ask whoever runs the Cloudflare account
for these five values, paste them, and click **Save and test connection**:

| Field | Where it comes from |
|---|---|
| Account ID | Cloudflare dashboard, right-hand sidebar of the account |
| D1 database ID | `database_id` of `compliq-db` (in the dashboard project's `wrangler.jsonc`, or Storage & Databases → D1) |
| API token | My Profile → API Tokens → *Create custom token* → permission **Account · D1 · Edit** |
| R2 access key ID + secret | R2 → *Manage API tokens* → **Object Read & Write**, limited to the bucket `compliq-files` |

They are saved in `config/settings.local.yaml` on that laptop only and never shown again in the app (the boxes
say *saved*). Only someone with these keys can publish. Treat the file like a password: the D1 token can change
anything in the CompliQ database. To revoke a laptop, delete its tokens in Cloudflare.

**Publishing an inspection** (Package screen, after **Approve package…**):

1. Pick the **organization**. Organizations and accounts are created in the dashboard (Admin); the list comes
   from the database.
2. Pick the **turbine**, or **+ Add a new turbine…** and enter its details: code, name, site, state, GPS,
   manufacturer, model, blade length, rotor diameter, hub height, rated power, year, and the three blade serial
   numbers (A = B1, B = B2, C = B3). The code and blade length must match the package; if they don't, the app
   offers to switch the package to the picked turbine (this re-applies sizes and voids the approval).
3. Click **Publish**. The app sends the 240 WebP images to R2 (`org/<org>/insp/<inspection>/<code>.webp`,
   4 at a time, with a SHA-256 check), then writes the inspection, points and detections to D1, works out each
   finding's trend against the turbine's previous inspection (*new*, *worsening*, *stable*), and marks it
   published. The approver's name and time go with it.

Every step is safe to repeat: if publishing is interrupted, click Publish again and only the missing images
are sent. A package already published is not sent twice.

**Fixing a mistake:** on the Package screen, **Delete from CompliQ…** (type the turbine code to confirm) removes
that inspection, its findings and its images. The turbine stays. Fix the package, approve it again and publish.

**Editing a turbine's details:** on the turbine screen, open a turbine and press **Edit details**. Name, site,
state, make, model, sizes, power, year, GPS and the three blade serials can be changed (not the turbine code). The
form shows what changes (old → new) before it saves to CompliQ's database, records the change and your name in the
activity log, and refuses to save if someone changed the same field after you opened the form. The dashboard copies
the details from the database every time it loads, so it shows them after a reload; Administrators and Fleet
Operators can make the same edit on the dashboard (Fleet map → turbine → Edit details). A turbine that is only in the
dashboard's fleet list is added to the database when it is first edited here.

**Discarding an unfinished upload** (turbine screen or Package screen) deletes the photos first, 16 at a time,
with *Deleting photos N of 240* on the card, and removes the draft only when every photo is gone. If it stops
half way (laptop closed, network lost), the draft is still listed: discard it again to finish. A second click
on a card that was out of date says it was already discarded and removes any photos left behind.

**Photos left behind** by an older Studio (a discard that stopped half way) can be listed and removed with
`python -m compliq_studio leftovers` (see Command line). It only lists folders whose inspection is not in
CompliQ, and won't remove one that changed in the last hour (it may be an upload still running).

Package format **1.0** (blades only) is the default and is what the dashboard shows today. The database is
ready for nacelle and tower photos (format 1.1) when you start sending them.

## Output

```
output/
  WTG-001_2026-11-04/          the package (what gets published)
    manifest.json  points.json  images/B1-SS-01.webp …
  WTG-001_2026-11-04_qa/       stays on your machine
    annotated/  webp/  raw_detections/  tiling/  run.json  review.json  validation.json  upload.json  qa_note.md  run_log.txt
```

**Package format** (Settings, or per inspection on the Package screen):

- **1.0** (default) is exactly the current ML spec: blades only.
- **1.1** adds `NAC-xx` / `TWR-xx` records under `points.json → components` and a `components` summary in the
  manifest. The database already accepts them (migration `0002`); the dashboard shows them as extra strips under
  the blade map. Switching formats rebuilds the package without running the model again.

## Model and config

- Put the model in `models/model.pt`, with `models/model.json` = `{"model_name": "...", "model_version": "..."}`.
  The Tiles 640 model goes in `models/C1_A_merged.pt` (or pick it with Browse); a `C1_A_merged.json` next to it
  can carry its name and version.
- **Merged models** such as `C1_A_merged.pt` (one class head from each of several trained models) need the ML
  team's `routed_head.py` to load. The Studio has a stand-in (`compliq_studio/routed_head.py`) that reads the routing
  stored in the model file (`class_owner`, `head_source`): each head runs on its own backbone and keeps only the
  classes it owns. If the ML team's real `routed_head.py` is put next to the model file, that one is used instead.
- **NVIDIA graphics card:** `pip` installs the CPU build of PyTorch on Windows. On a laptop with an NVIDIA card,
  `start.bat` now swaps it for the graphics-card (CUDA) build once, before the Studio starts (about 3 GB); if that
  fails (no internet) the Studio starts on the processor and doesn't retry until you run **`use_gpu.bat`**. The
  Model card and Settings show *Runs on the graphics card* or *Runs on the processor* and why. By hand: double-click **`use_gpu.bat`** (Studio closed). It reads the NVIDIA driver, installs
  the matching CUDA build of the same PyTorch version into `.venv` (about 3 GB) and checks that it works. With
  Device on *Auto* both modes then use the card. `use_gpu.bat check` shows what is installed;
  `use_gpu.bat cpu` goes back.
- `config/classes.yaml` holds the six class codes, dashboard labels, CAT ranges, per-class thresholds, and
  `model_name_map` for models whose class names differ from the codes.
- `config/severity_rules.yaml` holds the draft CAT thresholds. The blade engineer has to approve them.
- `config/settings.yaml` holds the defaults. The Settings screen saves your changes to `settings.local.yaml`.

## Command line

```
python -m compliq_studio sample
python -m compliq_studio scan     "D:\Inspections\WTG-001_2026-11-04"
python -m compliq_studio run      "D:\Inspections\WTG-001_2026-11-04" --turbine WTG-001 --date 2026-11-04T10:30:00+05:30 --blade-length 48.5
python -m compliq_studio validate output\WTG-001_2026-11-04
python -m compliq_studio upload   output\WTG-001_2026-11-04 --org "Acme Wind"
python -m compliq_studio delete   output\WTG-001_2026-11-04 --by "Your Name"
python -m compliq_studio run      "D:\Inspections\WTG-001_2026-11-04" --turbine WTG-001 --date 2026-11-04 --mode tiles640 --model models\C1_A_merged.pt
python -m compliq_studio leftovers --org "Acme Wind"
python -m compliq_studio leftovers --org "Acme Wind" --inspection 01M7WB1FN4K1JQZPPV1E15SSEW --delete --by "Your Name"
```

`upload` publishes with the keys in Settings. It refuses a package that has not been approved in the app, and the
turbine must already be in CompliQ (add new turbines from the app). `delete` asks you to type the turbine code.

## Tests

`pip install -r requirements-dev.txt`, then `pytest`. The tests cover the spec's rules and examples, the
scanner, every validation rule, review and approval, publishing (resume, republish, delete, trends, wrong keys,
missing migration) against `tools/fake_cloudflare.py`, which serves the D1 and R2 APIs from a SQLite file with
the real CompliQ migrations, the app's API, and the real Ultralytics path with a small untrained model. The
Tiles 640 tests check the spec's tile positions and counts, each clean-up step, a defect crossing tile borders
coming back as one box, and switching modes.

## Updating the app on a teammate's laptop

Replace the `compliq_studio/` folder (or `git pull`), and also `requirements.txt`, `start.bat` and `start.sh`.
Keep `config/settings.local.yaml`, `models/` and `output/`. `start.bat` checks the packages at every start and
installs what is missing (this version adds `boto3` for R2), so the `.venv` is not rebuilt.

## Notes on the package

- **`mm_per_px`** in `points.json` is for the delivered WebP's pixels, so it matches `image_width` and the box
  fractions. Sizes are measured on the full-resolution frame, as the spec says.
- **`frame_timestamp_ms`** is `null`, because the inputs are photos, not video frames.
