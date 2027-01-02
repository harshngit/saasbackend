# DEV server setup: same Cloudflare account as production

Dev worker: **`crm-saas-backend-dev`**, URL **https://crm-saas-backend-dev.bsmart.workers.dev**.
It shares the Cloudflare account with `crm-saas-backend` (production), `bsmart-backend` and
`bsmart-backend-dev`. **Never deploy to or change those three.**

Rules:
- Touch dev only through `scripts\deploy_dev.ps1`. It always passes `-c wrangler.dev.jsonc`.
- **Never run a plain `npx wrangler ...` from the repo root.** That uses `wrangler.jsonc`, which is production.
- All work happens from branch `dev`.
- Never reuse a production value: not the DATABASE_URL, R2 keys, JWT_SECRET, FIELD_ENCRYPTION_KEY or Razorpay keys.
- No MSG91 OTP SMS and no Firebase push on dev. Customer WhatsApp (receipts, bills, invoices) is ON since 2026-12-30: it needs the secrets `MSG91_AUTH_KEY` and `MSG91_WHATSAPP_NUMBER` (set with `-Secret`), and it messages the real phone numbers stored in the dev database.
- Secret values are typed only at hidden prompts. They never go in files, chat or WhatsApp.

**Why `-AllowDirty`:** this checkout has one local, uncommitted edit, a comment-only change in
`app/models/vehicle_stock.py`. It is deliberately not committed. `-Deploy` refuses a working
tree with uncommitted changes unless `-AllowDirty` is passed. With it, the build is tagged
`dev-<commit>-dirty`, and the image includes that comment edit, which changes no behaviour.
Once that file is committed or reverted, plain `-Deploy` is enough.

**DEV_DB_USERNAME: how the dev database is recognised.** PlanetScale URLs look like
`postgresql://pscale_api_<id>:<password>@<host>:5432/postgres?sslmode=...`, so the URL never
names the dev database. Instead, every dev script parses the URL and requires its
**username to be exactly** the dev role's username, which you set in the shell:
```powershell
$env:DEV_DB_USERNAME = "<role username from PlanetScale Settings > Roles>"
```
- It is not a secret, but it is **kept out of the repo**: type it in each new shell. Never put it in a file you commit.
- It is checked by `deploy_dev.ps1 -Secret DATABASE_URL`, `scripts\migrate_dev.py` and `scripts\seed_dev_minimal.py`. If it is unset or empty they refuse and print the line above.
- The URL must start with `postgresql://` or `postgres://`; its username must match exactly (case-sensitive, no partial match; text in the password does not count); and it must not contain `crm_backend` anywhere.
- Nothing from the URL is printed. On success they print only: "DATABASE_URL accepted: username matches DEV_DB_USERNAME."
- If you create a new role (for example after a password reset that changes the username), update DEV_DB_USERNAME too.

## Steps

**1. Create the dev resources (Sushil, in the dashboards)**
   - **PlanetScale:** a NEW Postgres database `crm-saas-dev` (not a branch of production), with its own new role and password. Note the role's **username** from the dev database's **Settings > Roles** (it looks like `pscale_api_...`); it is DEV_DB_USERNAME below.
   - **R2** (in the shared account): a NEW bucket `crm-saas-dev-files`, and a NEW R2 API token with Object Read & Write on **that bucket only**. Do not use an account-wide token: it would also reach the production bucket.
   - **Razorpay:** TEST keys (`rzp_test_...`) and a TEST-mode webhook to `https://crm-saas-backend-dev.bsmart.workers.dev/billing/razorpay/webhook` (events `order.paid`, `payment.captured`, `payment.failed`) with its own webhook secret.

**2. Prepare the machine:** a checkout of branch `dev`, then `npm install` (wrangler and `@cloudflare/containers`). **Docker Desktop must be running:** wrangler builds the container image locally.

**3. Log in to wrangler** (`npx wrangler login`) with an account that has access to the shared Cloudflare account.

**4. Dry run:** `.\scripts\deploy_dev.ps1 -Check`. It runs every guard, shows the account and the worker name, asks you to type DEV, then runs `wrangler deploy --dry-run`. Nothing is uploaded.

**5. First deploy, which creates the dev worker:**
   ```powershell
   .\scripts\deploy_dev.ps1 -Deploy -AllowDirty -HealthTimeoutSec 30
   ```
   - The worker must exist before secrets can be stored on it. When wrangler asks to create it, answer yes **only if the name shown is `crm-saas-backend-dev`** (see "Wrangler prompts" below).
   - **Expect the /health wait to fail.** No secrets are set yet, so the app has no DATABASE_URL. At most it starts on an empty, temporary SQLite file inside the container, with no data; the local `crm_saas.db` is not in the image (`.dockerignore`). The script then ends with "FAILED: /health did not report ...". That is expected here.
   - Go straight on to step 6: until then, dev runs with no secrets.

**6. Set the dev secrets**, one at a time. You type DEV each time. With `-Secret`, the value is typed at a hidden prompt. With `-GenerateSecret`, the script makes the value itself.
   ```powershell
   $env:DEV_DB_USERNAME = "<role username from PlanetScale Settings > Roles>"
   .\scripts\deploy_dev.ps1 -Secret DATABASE_URL                  # the DEV database; its username must equal DEV_DB_USERNAME
   .\scripts\deploy_dev.ps1 -GenerateSecret JWT_SECRET            # NEW random value, generated and uploaded
   .\scripts\deploy_dev.ps1 -GenerateSecret FIELD_ENCRYPTION_KEY  # NEW Fernet key, generated and uploaded
   .\scripts\deploy_dev.ps1 -Secret R2_ACCOUNT_ID
   .\scripts\deploy_dev.ps1 -Secret R2_ACCESS_KEY_ID      # the bucket-only token
   .\scripts\deploy_dev.ps1 -Secret R2_SECRET_ACCESS_KEY
   .\scripts\deploy_dev.ps1 -Secret R2_BUCKET_NAME        # crm-saas-dev-files
   .\scripts\deploy_dev.ps1 -Secret RAZORPAY_KEY_ID       # rzp_test_... only
   .\scripts\deploy_dev.ps1 -Secret RAZORPAY_KEY_SECRET
   .\scripts\deploy_dev.ps1 -Secret RAZORPAY_WEBHOOK_SECRET
   .\scripts\deploy_dev.ps1 -ListSecrets                  # names only
   .\scripts\deploy_dev.ps1 -DeleteSecret RAZORPAY_WEBHOOK_SECRET  # only if needed: removes it (only this name is allowed); type DEV, then the name
   ```
   - **`-GenerateSecret`** (JWT_SECRET and FIELD_ENCRYPTION_KEY only) makes the value with a cryptographically secure random generator and sends it straight to wrangler on stdin. It prints only "Generated and uploaded NAME (N chars)". The value is never shown, never on the command line and never on the clipboard. Do not generate these with an online tool or a script that prints them, and do not copy and paste them: anything that passes through the clipboard can be read by other programs and stays in clipboard history.
     - JWT_SECRET: 48 random bytes, url-safe base64 without padding (64 chars). Replacing it is harmless: it only logs everyone out.
     - FIELD_ENCRYPTION_KEY: a Fernet key, as the app requires (`app/core/encryption.py` passes it to `Fernet(...)`): 32 random bytes, url-safe base64 with padding (44 chars). The script first checks with `wrangler secret list` whether it already exists, and refuses if it does. Replacing it makes every value encrypted with the old key (firms' payment-gateway secrets) unreadable. Only if you accept that, run it again with `-ReplaceExisting`.
     - Nobody ever sees these values. That is fine: dev never needs them outside the worker, and each is simply generated again if needed.
   - Secrets are sent to wrangler as exact bytes. The script does not use PowerShell's `value | npx ...`, which adds a line break that wrangler would store as part of the secret.
   - Optional: FRONTEND_URL, FRONTEND_RESET_URL and GOOGLE_* for dev.
   - Do not set these as secrets: PUBLIC_BASE_URL, CORS_ORIGINS, EXPOSE_RESET_TOKEN, ENABLE_DOCS, WHATSAPP_ENABLED and PUSH_NOTIFICATIONS_ENABLED. They are plain vars in `wrangler.dev.jsonc`.

**7. Second deploy, now with the secrets:**
   ```powershell
   .\scripts\deploy_dev.ps1 -Deploy -AllowDirty
   ```
   - On start, the container runs `alembic upgrade head` (Dockerfile), so this deploy builds the schema on the dev database.
   - The script waits until `/health` reports build `dev-<commit>-dirty` with database ok.

**8. Check the schema** from your shell. The guard requires the URL's username to equal DEV_DB_USERNAME exactly and refuses any URL containing `crm_backend`. Nothing from the URL is printed.
   ```powershell
   $env:DEV_DB_USERNAME = "<role username from PlanetScale Settings > Roles>"
   $env:DATABASE_URL = "<dev DB URL>"     # typed here only
   python scripts\migrate_dev.py          # type DEV when asked
   ```
   - After step 7 this should report the head `d5e6f7a8b9c0` both before and after.
   - If the container's migration failed, this is where the schema gets built.

**9. Seed** the plans and the dev Super Admin (into an empty database only):
   ```powershell
   $env:SUPER_ADMIN_EMAIL = "<dev super admin email>"
   $env:SUPER_ADMIN_PASSWORD = "<dev super admin password>"
   python scripts\seed_dev_minimal.py     # type DEV when asked
   ```
   Then close the shell, or `Remove-Item Env:DATABASE_URL, Env:SUPER_ADMIN_PASSWORD, Env:DEV_DB_USERNAME`.

**10. Health check:** `.\scripts\deploy_dev.ps1 -Health` (GET /health and /docs on dev).
   - Production must be unchanged: `https://crm-saas-backend.bsmart.workers.dev/health` still shows its usual build.

**11. Smoke test on dev:**
   - Log in as the dev Super Admin. Only dev data exists (no firms at first), which proves dev uses the dev database.
   - Register a test firm and create a customer, a product and an order.
   - Upload a file and check it lands in the `crm-saas-dev-files` bucket.
   - Forgot-password returns the reset token in the response, because EXPOSE_RESET_TOKEN is on and dev sends no email.
   - A paid plan opens a Razorpay **test** checkout. The Free plan answers 400 "This plan needs no payment" once the F patch is in.
   - Confirm no SMS or push is sent. WhatsApp goes only to the customers of the orders you test.

## Wrangler prompts: how to answer

| Prompt | Answer |
|---|---|
| "The worker does not exist / create it?" (or similar, on the first `-Deploy`) | **yes ONLY if the name shown is `crm-saas-backend-dev`.** Any other name: answer no and stop. |
| "Import configuration from remote / differs from remote?" | **n** |

## Rollback

Dev is separate from production. If needed, delete the `crm-saas-backend-dev` worker in the
dashboard: check the name twice first. Then delete the dev database and the dev bucket.
Production is not involved.
