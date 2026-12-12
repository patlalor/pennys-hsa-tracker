# HSA Tracker

A multi-user, server-rendered HSA expense and receipt tracker built with FastAPI, Jinja2, HTMX, Alpine.js, SQLAlchemy, and Chart.js.

## Features

- Email/password accounts with Argon2 password hashing and signed, HTTP-only sessions.
- Account profiles with full name, nickname, and authenticated password changes.
- Family-member profiles and per-expense beneficiary assignment.
- Per-user expense records with separate dates of service and payment.
- Optional HSA establishment date, with a review flag for earlier service dates.
- Reimbursement amount and date tracking, with unreimbursed balance summaries.
- Search and filters by service year and category.
- Clearable expense filters and selection-based bulk delete/updates for beneficiary, service date, paid date, and category.
- Private PDF, PNG, and JPEG uploads (10 MB maximum) categorized as itemized receipts, EOBs, or proof of payment.
- Dashboard summary and yearly expense/reimbursement chart.
- CSRF tokens on state-changing forms and owner checks for expenses and receipt downloads.

## Run locally

Use Python 3.11 or later:

```sh
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python -c 'import secrets; print(secrets.token_urlsafe(48))'
# Put the generated value in .env as SESSION_SECRET, then run:
uvicorn app.main:app --reload --env-file .env
```

By default, the app uses SQLite at `data/hsa.db` and stores files under `storage/receipts`. The app creates private local storage directories and receipt files with owner-only permissions. Configure `DATABASE_URL` to use PostgreSQL, for example:

```text
postgresql+psycopg://user:password@localhost:5432/hsa
```

Install `psycopg[binary]` when using PostgreSQL. Set `COOKIE_SECURE=1` when serving over HTTPS. Keep `SESSION_SECRET`, the database, and receipt storage private; back up the database and receipt directory together.

## Run with Docker Compose

Docker Compose runs the app as a non-root user and keeps the SQLite database and uploaded receipts in separate persistent volumes.

The commands below use the `docker-compose` executable. If your Docker installation provides Compose as a plugin, use `docker compose` instead.

1. Copy `.env.example` to `.env`.
2. Generate a unique session secret with `python -c 'import secrets; print(secrets.token_urlsafe(48))'` and put it in `.env` as `SESSION_SECRET`.
3. Start the app:

   ```sh
   docker-compose up --build -d
   ```

4. Open <http://localhost:8000>. Set `HSA_PORT` in `.env` to use a different local port.

View status and logs with `docker-compose ps` and `docker-compose logs -f`. Stop the app with `docker-compose down`; this preserves both volumes. **Do not use `docker-compose down -v` unless you intend to delete the database and all uploaded receipts.**

The published port is bound to localhost by default. For a public deployment, place the app behind an HTTPS reverse proxy, configure that proxy and firewall, and set `COOKIE_SECURE=1` in `.env`. Do not expose the app directly over plain HTTP. Back up both Docker volumes (`pennys-hsa-tracker_hsa-data` and `pennys-hsa-tracker_hsa-receipts`) together and periodically test restoring them.

## Run on Kubernetes

This example runs one app pod with SQLite and receipt files on the same persistent volume. It is suitable for a small, single-instance deployment; do not increase the replica count with SQLite and local receipt storage. For multiple replicas or high availability, use PostgreSQL and shared object storage instead.

The cluster needs a default `StorageClass` that can provision a 10 GiB `ReadWriteOnce` volume. If it does not have one, add the appropriate `storageClassName` to the claim below. The GHCR image is public, so no image pull secret is required.

1. Create a namespace and a Kubernetes Secret with a unique session key:

   ```sh
   kubectl create namespace hsa-tracker
   kubectl -n hsa-tracker create secret generic hsa-tracker-secrets \
     --from-literal=SESSION_SECRET="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')"
   ```

   Protect Secrets with appropriate cluster RBAC and encryption at rest, or use your cluster's external secret manager.

2. Save the following manifest as `hsa-tracker.yaml` and apply it:

   ```yaml
   apiVersion: v1
   kind: PersistentVolumeClaim
   metadata:
     name: hsa-tracker-data
   spec:
     accessModes:
       - ReadWriteOnce
     resources:
       requests:
         storage: 10Gi
   ---
   apiVersion: apps/v1
   kind: Deployment
   metadata:
     name: hsa-tracker
   spec:
     replicas: 1
     strategy:
       type: Recreate
     selector:
       matchLabels:
         app: hsa-tracker
     template:
       metadata:
         labels:
           app: hsa-tracker
       spec:
         securityContext:
           runAsNonRoot: true
           runAsUser: 10001
           runAsGroup: 10001
           fsGroup: 10001
           fsGroupChangePolicy: OnRootMismatch
         containers:
           - name: app
             image: ghcr.io/patlalor/pennys-hsa-tracker:v1.0.0
             imagePullPolicy: IfNotPresent
             ports:
               - name: http
                 containerPort: 8000
             env:
               - name: SESSION_SECRET
                 valueFrom:
                   secretKeyRef:
                     name: hsa-tracker-secrets
                     key: SESSION_SECRET
               - name: DATABASE_URL
                 value: sqlite:////data/hsa.db
               - name: RECEIPTS_DIR
                 value: /data/receipts
               - name: COOKIE_SECURE
                 value: "1"
             resources:
               requests:
                 cpu: 100m
                 memory: 256Mi
               limits:
                 cpu: "1"
                 memory: 512Mi
             securityContext:
               allowPrivilegeEscalation: false
               capabilities:
                 drop:
                   - ALL
             startupProbe:
               httpGet:
                 path: /login
                 port: http
               periodSeconds: 10
               failureThreshold: 30
             readinessProbe:
               httpGet:
                 path: /login
                 port: http
               periodSeconds: 10
             livenessProbe:
               httpGet:
                 path: /login
                 port: http
               periodSeconds: 20
             volumeMounts:
               - name: app-data
                 mountPath: /data
         volumes:
           - name: app-data
             persistentVolumeClaim:
               claimName: hsa-tracker-data
   ---
   apiVersion: v1
   kind: Service
   metadata:
     name: hsa-tracker
   spec:
     type: ClusterIP
     selector:
       app: hsa-tracker
     ports:
       - name: http
         port: 80
         targetPort: http
   ```

   ```sh
   kubectl -n hsa-tracker apply -f hsa-tracker.yaml
   kubectl -n hsa-tracker rollout status deployment/hsa-tracker
   ```

3. Configure an HTTPS Ingress with a TLS certificate to route traffic to the `hsa-tracker` Service on port `80`. The manifest sets `COOKIE_SECURE=1` for HTTPS. If testing only through an HTTP `kubectl port-forward`, temporarily set it to `0`; restore it to `1` for HTTPS deployments.

To check the app without an Ingress, run `kubectl -n hsa-tracker port-forward service/hsa-tracker 8000:80`, then open <http://localhost:8000>. View logs with `kubectl -n hsa-tracker logs deployment/hsa-tracker`.

The `Recreate` strategy prevents overlapping pods from writing to the same SQLite database during upgrades. Back up the entire PVC (database and receipts) together and test restoring it; stop the app before filesystem-level backups unless your storage system provides application-consistent snapshots. `fsGroup` grants group access but does not let the app change permissions on a root-owned volume mount. The mounted `/data` directory must be writable by UID/GID `10001` so the app can create the database and receipts; check that your storage driver honors `fsGroup`, or configure the volume permissions accordingly.

To upgrade, change the image to a published version tag in the manifest and re-apply it. The PVC is retained when the Deployment is deleted, but deleting the claim or its backing storage can permanently remove the database and receipts.

## Publish a versioned release

The GitHub Actions workflow at `.github/workflows/docker-publish.yml` builds and publishes multi-platform images on pushes to `main` and pull requests. Pushing a semantic version tag such as `v1.0.0` also publishes `ghcr.io/patlalor/pennys-hsa-tracker:v1.0.0` and creates a GitHub Release with generated notes.

After merging the desired changes to `main`, create and push a version tag:

```sh
git tag v1.0.0
git push origin v1.0.0
```

The workflow requires the repository's Actions `GITHUB_TOKEN` to have package write permission. If the GHCR package was created separately and remains unlinked, connect `pennys-hsa-tracker` to this repository in the package settings so the workflow token can publish to it.

## Tests

```sh
python -m pytest
```

## Important limitations

The app creates database tables on startup and adds the profile/family columns to existing databases without dropping records; use managed schema migrations for future production changes. Receipt files are stored on local disk and are not encrypted by the app, so use encrypted storage and tested backups for long-term tax records. The tracker does not determine whether expenses are HSA-qualified or provide tax advice. Verify eligibility and retain original supporting documents.
