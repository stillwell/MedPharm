# MedPharm — Database Package

Single source of truth for MedPharm's persistent state. Every server component (Cloud API, Web Portal, Qt Desktop) accesses data exclusively through `DatabaseManager`.

---

## Module layout

| File | Responsibility |
|------|----------------|
| `models.py` | 23 SQLAlchemy ORM models, 18 Python enums |
| `db_manager.py` | `DatabaseManager` — CRUD, business logic, interaction checks, claims workflow |
| `seed_data.py` | Base seed: 55 medications, 24 interactions, 5 staff, 5 patients, sample Rx/invoices |
| `seed_expanded.py` | Expansion pack: 30+ symptoms, 25+ conditions, 20+ additional medications |
| `seed_demo.py` | Demo layer: provider NPIs, today's appointment board, insurance claims |
| `load_fda_data.py` / `load_dailymed_spl.py` | Optional bulk catalogue: FDA NDC Directory, NIH DSLD, DailyMed label text |
| `install_seeds.py` | One install path for all of the above, plus a verify step |

---

## Core tables

| Table | Role |
|-------|------|
| `users` | Staff accounts (roles: doctor, psychiatrist, pharmacist, admin) |
| `patients` | Patient demographics + portal credentials |
| `medications` | Catalog — NDC, class, schedule, price |
| `medication_interactions` | Known drug-drug interactions with severity |
| `prescriptions` / `prescription_items` | Rx headers + line items |
| `appointments` | Scheduled visits with status lifecycle |
| `medical_records` | Notes, labs, imaging, procedures |
| `invoices` / `invoice_items` / `payments` | Billing & revenue |
| `insurance_providers` / `patient_insurance` / `insurance_claims` | Claims workflow |
| `allergies` / `vitals` / `diagnoses` | Clinical observations |
| `symptoms` / `conditions` | Reference dataset |
| `audit_logs` | Compliance / access trail |

23 models total. See `models.py` for full relationships.

---

## Initialise a fresh database

One command installs every data set into the database the apps use
(`MEDPHARM_DATABASE_URL`, else `MEDPHARM_DB_PATH`, else the default SQLite
file from `paths.py`) and then verifies it:

```bash
python -m database.install_seeds                 # base + reference + demo, then verify
python -m database.install_seeds --no-demo       # without the demo layer
python -m database.install_seeds --fda ndc       # + FDA NDC Directory (download)
python -m database.install_seeds --fda all --max-rows 5000
python -m database.install_seeds --dailymed-dir ~/spl-xml   # + DailyMed label text
python -m database.install_seeds --verify-only   # just check an existing database
```

### Every public source, in full

```bash
python -m database.install_seeds --full --show-sizes   # what it will download; downloads nothing
python -m database.install_seeds --full                # FDA NDC + Orange Book + every NIH DSLD label + every DailyMed label
```

`--full` is `--fda all --dailymed-all`: the whole FDA NDC Directory, the
FDA Orange Book (approved products with therapeutic-equivalence codes,
patents and exclusivity), every NIH DSLD supplement label (paged through the DSLD API, which has no single
file), and DailyMed's full release (every label set it publishes: human
prescription, human OTC, homeopathic, animal and the remainder). The list
of DailyMed files is read from DailyMed's "Download All Drug Labels" page
at run time, since the number of parts grows over time. Expect tens of
gigabytes of downloads and several hours; `--show-sizes` prints the exact
sizes the servers report.

- **Stopped or broken?** Run the same command again. Downloads resume
  where they stopped (`*.part` files in the cache), DSLD paging resumes
  from `data/fda-cache/dsld-progress.json`, and DailyMed files already
  ingested are passed over (`data/dailymed-cache/full-release/*.done`).
- **Disk:** `--dailymed-delete-zips` deletes each DailyMed ZIP once it has
  been read; it still won't be read twice.
- **Fewer DailyMed sets:** `--dailymed-sets human_rx,human_otc`.
- **Newer data:** `--refresh` downloads the current files again and
  re-reads them.
- A DailyMed label only fills in a drug the FDA catalogue already holds,
  so the FDA load runs first; a label that matched nothing is tried again
  on the next run.
- The command exits 1 and names the source when any download or row
  fails, including a DSLD load that ends before the API's own label count.

Every step only fills what is missing, so running it again changes nothing.
The launchers (`run_qt.py`, `run_web.py`, `run_cloud.py`, the Docker
entrypoint) and `install.sh` all call the same `install_all()`:

```python
from database.db_manager import DatabaseManager
from database.install_seeds import install_all, verify

db = DatabaseManager('data/medpharm.db')
install_all(db)              # init_db + base seed + reference data + demo layer
print(verify(db).render())
```

Order and rules that keep the data sets from clashing:

| Step | Module | Fills | Never touches |
|------|--------|-------|---------------|
| 1 | `seed_data.py` | staff, patients, 55 drugs, interaction rules, billing | anything, once staff accounts exist |
| 2 | `seed_expanded.py` | symptoms, conditions, 20 extra drugs | drugs the base seed already lists (same brand + strength) |
| 3 | `seed_demo.py` | NPIs, today's appointments, claims | rows it already made |
| 4 | `load_fda_data.py` | FDA NDC / NIH DSLD rows, keyed on 5-4-2 NDC; Orange Book tables (`orange_book_products`, `_patents`, `_exclusivity`), replaced whole on each load and linked to drugs by `medications.application_number` | hand-curated (`data_source = 'seed'`) rows |
| 5 | `load_dailymed_spl.py` | label text on bulk-loaded rows | hand-curated rows |

The verify step fails on missing tables, no admin account, an empty
catalogue, unnamed drugs, self- or dangling interaction rules, an empty
symptoms/conditions catalogue, or prescriptions/claims/appointments that
point at missing rows. It warns about a curated drug listed twice, FDA
rows whose NDC isn't in 5-4-2 form, both `medpharm_erp.db` and
`data/medpharm.db` existing side by side, Orange Book patents or
exclusivity naming a product the Orange Book doesn't list, and an Orange
Book that no drug links to (run `--fda ndc` again to fill in application
numbers on an older database).

---

## Backends

`DatabaseManager(db_path=None, database_url=None)` resolves its SQLAlchemy URL by precedence: an explicit `database_url` argument, then the `MEDPHARM_DATABASE_URL` environment variable, then `sqlite:///<db_path>`. Set `MEDPHARM_DATABASE_URL` and every component (Qt desktop, Web Portal, REST API, Docker, k8s) shares one database; leave it unset and each falls back to its own private SQLite file at `db_path`.

| Backend | URL example |
|---------|------------|
| SQLite (default, URL unset) | `sqlite:///medpharm_erp.db` |
| PostgreSQL (shared default) | `postgresql+psycopg://medpharm:PASS@host:5432/medpharm` |
| MySQL | `mysql+pymysql://user:pass@host/medpharm` |

For multi-writer deployments point `MEDPHARM_DATABASE_URL` at a shared PostgreSQL (no code change). The `psycopg[binary]>=3.1` driver ships in every requirements file. Schema is portable; only the initial `init_db()` differs.

---

## Insurance claims state machine

```
SUBMITTED ─► IN_REVIEW ─► APPROVED ─► PAID
                       └► DENIED
```

`DatabaseManager.process_claim(claim_id, action, approved_amount, notes)` enforces the transitions and auto-creates a `Payment` row when a claim reaches `APPROVED` → `PAID`.

---

## Drug interaction algorithm

On `create_prescription(...)`:

1. Collect medication IDs in the new Rx.
2. For each pair `(a, b)` (unordered), query `medication_interactions`.
3. Return a list of `InteractionWarning` objects with severity (`MINOR`, `MODERATE`, `MAJOR`, `CONTRAINDICATED`).
4. The Qt desktop app blocks save on `CONTRAINDICATED` and warns on `MAJOR`.

---

## Migrations

Schema evolves additively — `CREATE TABLE IF NOT EXISTS` in `init_db()` creates new tables on upgrade. Destructive changes (column drops / renames) require a manual SQL migration script. For major revisions, introduce Alembic (`alembic init db/migrations`) and version `models.py` with `alembic revision --autogenerate`.
