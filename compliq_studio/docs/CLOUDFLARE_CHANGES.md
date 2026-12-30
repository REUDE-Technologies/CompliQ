# Cloudflare changes for the Inspection Studio

**For:** whoever runs the CompliQ dashboard (the `compliq-cloudflare` project: D1 database `compliq-db`, R2 bucket
`compliq-files`, and the Worker).
**Why:** the Inspection Studio now (1) uploads the photos **before** the model runs, and (2) lets the ML team choose
**which photos go through the model**. The dashboard needs to show both correctly.

There are two parts:

| Part | What | Needed for |
|---|---|---|
| **A. Database** | migration `0005_analysis_status.sql`: one new column | publishing inspections where some photos were not run through the model |
| **B. Worker / dashboard** | show `uploading` inspections as **In progress** to admins; show `not_analysed` points as **Not analysed** | admins seeing uploads early; never showing an unchecked photo as clean |

Nothing in R2 changes: images stay at `org/{org_id}/insp/{inspection_id}/{code}.webp`.

> **Order matters: never apply A on its own.** Apply A only in the same deploy as B (the Worker and dashboard
> change that returns `analysis_status` and never counts a `not_analysed` photo as clean), then tell the ML team.
> Existing rows are not at risk (every one becomes `analysed`), but as soon as the column exists the studio
> publishes inspections with not-analysed photos. Without B those photos look clean on the dashboard (health
> 100 %, "no findings" in reports). Until B is ready, leave A unapplied: the studio then simply refuses to publish
> partly analysed inspections, and fully analysed ones publish as before.
>
> **Numbering.** In `compliq-cloudflare/migrations/` this migration is **`0005_analysis_status.sql`**
> (`0003_clients.sql` and `0004_perf_indexes.sql` already exist). Older copies of this document and of the Studio
> called it `0003_analysis_status.sql`; it is the same file. The Studio checks for the column, not the file name,
> so either name works for it.

---

## Part A: the database migration

### 1. Add the migration file

Copy `docs/migrations/0005_analysis_status.sql` (in the Inspection Studio folder) into the migrations folder of
`compliq-cloudflare` (the folder named by `migrations_dir` in `wrangler.jsonc`, usually `migrations/`), in the
same change as Part B, so both go out in one deploy.

- Keep the name `0005_analysis_status.sql`. If `0005` is taken by the time you do this, use the next free number;
  a Studio document's number is not a reserved number. Only the order matters, not the number.
- The file only adds a column, so it can't damage existing data:

```sql
ALTER TABLE inspection_points ADD COLUMN analysis_status TEXT NOT NULL DEFAULT 'analysed'
  CHECK (analysis_status IN ('analysed', 'not_analysed', 'failed', 'unavailable'));
UPDATE inspection_points SET analysis_status = 'unavailable' WHERE status = 'unavailable';
UPDATE inspection_points SET analysis_status = 'failed' WHERE status = 'failed';
```

### 2. Try it locally first

```bash
cd compliq-cloudflare
npx wrangler d1 migrations list compliq-db --local        # shows 0005_analysis_status as not applied
npx wrangler d1 migrations apply compliq-db --local
npx wrangler d1 execute compliq-db --local --command "SELECT analysis_status, COUNT(*) FROM inspection_points GROUP BY 1"
```

### 3. Apply it to the real database

Only when Part B is deployed (or is being deployed in the same release). Save a restore point first:
`npx wrangler d1 time-travel info compliq-db`.

```bash
npx wrangler d1 migrations list compliq-db --remote
npx wrangler d1 migrations apply compliq-db --remote      # or: npm run db:migrate:remote
```

### 4. Check it

```bash
npx wrangler d1 execute compliq-db --remote --command "SELECT analysis_status, COUNT(*) FROM inspection_points GROUP BY 1"
```

You should see `analysed`, plus `unavailable` / `failed` if there are such points. Any `uploading` drafts the
studio made before the migration have their photos counted as `analysed` here; that is harmless, because their
points are rewritten when they are published.

Then, in the Inspection Studio: **Settings → CompliQ connection → Save and test connection**. The warning about
migration 0005 (shown as 0003 by older Studio versions) should be gone.

### Undo (only if needed)

The column is additive. If nothing with `not_analysed` has been published yet:

```bash
npx wrangler d1 execute compliq-db --remote --command "ALTER TABLE inspection_points DROP COLUMN analysis_status"
```

and remove the row for the migration from `d1_migrations`, so it can be applied again later.

---

## Part B: Worker and dashboard changes

The Worker code (probably `src/inspections.ts`) wasn't available to the studio team, so this describes **what** to
change. Adapt the queries to how the Worker is written.

### What the studio now writes

| Moment | `inspections.status` | `model_name` | points: `analysis_status` | `detections` |
|---|---|---|---|---|
| Photos uploaded (draft) | `uploading` | `pending` | `not_analysed` for every photo, `unavailable` for missing ones | none |
| Findings published | `published` | the model's name | `analysed` for photos the model ran on, `not_analysed` for the ones left out | only for `analysed` points |

- Every `inspected` point has `image_key` set, whether it was analysed or not. The photo can always be shown.
- A `not_analysed` point has `detection_count = 0` and `max_severity = NULL`. **This doesn't mean clean.**
- Activity events: `inspection_uploaded` (draft created), `inspection_published`, `inspection_deleted` (also used
  when a draft is discarded).
- A discard or a delete first sets `inspections.status = 'failed'` (hidden, and no longer publishable), then removes
  the photos, then the rows. Treat `failed` like a deleted inspection: never show it, not even to admins.

### B1. "In progress" for admins

1. **Viewers and other non-admin roles: no change.** Keep returning only `status = 'published'`.
2. **Admins:** also return `status = 'uploading'`, labelled **In progress**. For example:

```sql
SELECT i.id, i.inspection_date, i.status, i.image_count, i.created_at, t.code AS turbine
FROM inspections i JOIN turbines t ON t.id = i.turbine_id
WHERE i.org_id = ?1
  AND (i.status = 'published' OR (?2 = 'admin' AND i.status = 'uploading'))
ORDER BY i.inspection_date DESC;
```

3. On an In-progress inspection, show the turbine, date, photo count and upload time. The blade map can show
   the photos, all marked Not analysed (B2). Don't show it as a finished inspection.
4. **Leave drafts out** of fleet statistics, trends, reports, exports and a turbine's "latest inspection".
5. **Don't expire or delete `uploading` rows on a timer.** A draft can wait days for the model run and review.
   The studio discards drafts itself.

### B2. "Not analysed" points

1. Include `analysis_status` wherever the Worker returns inspection points (blade map, point detail, exports).
2. **Blade map:** a point with `analysis_status = 'not_analysed'` gets its own look, e.g. grey with diagonal
   stripes and the label **Not analysed**. It must not use the "clean" colour.
3. **Point detail:** show the photo (from `image_key`) with the text "The model was not run on this photo".
   No findings list, and no "no defects found".
4. **Counts and summaries:** report not-analysed photos separately, e.g. *"220 photos analysed, 20 not
   analysed, 23 findings"*:

```sql
SELECT
  SUM(analysis_status = 'analysed')     AS analysed,
  SUM(analysis_status = 'not_analysed') AS not_analysed,
  SUM(status = 'unavailable')           AS no_photo,
  SUM(detection_count)                  AS findings
FROM inspection_points WHERE inspection_id = ?1;
```

5. **Health scores, "clean blade" percentages and similar:** count only `analysed` points as checked. A blade
   side that is all `not_analysed` is *unknown*, not healthy.
6. **Trends:** no change needed. Trends compare detections between published inspections, and not-analysed
   points have none.

### B3. Quick test after deploying

1. In the studio, upload a small inspection (**Upload photos only**). As an admin it should appear as
   **In progress**; as a viewer it should not appear at all.
2. On it, **Choose photos for the model**: clear one blade side, run the model, approve, **Publish findings**.
3. On the dashboard, that side shows **Not analysed** (with photos). The other sides show findings as usual.
   Check that the summary counts the not-analysed photos separately.
4. Optional: **Discard draft** on another test upload. It should disappear from the admin list.

---

## Checklist

- [ ] `0005_analysis_status.sql` copied into `compliq-cloudflare/migrations/`, in the same change as Part B
- [ ] Part B deployed in the same release; only then applied locally, then `--remote`; the check query shows
      `analysis_status`
- [ ] Worker returns `analysis_status` for points
- [ ] Blade map and point view show **Not analysed** (never clean)
- [ ] Summaries and health scores count not-analysed photos separately
- [ ] Admins see `uploading` inspections as **In progress**; viewers don't
- [ ] Drafts are left out of stats, trends, reports and "latest inspection"
- [ ] Nothing deletes `uploading` rows on a timer
- [ ] Studio: Settings → Save and test connection shows no 0005 (or, in older Studios, 0003) warning
- [ ] Told the ML team it's live

Until the migration is on, the studio still works: fully analysed inspections publish as before, and an inspection
with not-analysed photos is held as a draft with a message pointing here.
