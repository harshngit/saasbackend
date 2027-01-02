// DEV Worker entry (wrangler.dev.jsonc, worker "crm-saas-backend-dev"). Same request
// handling as production (index.js), but its own Durable Object / container class name,
// so the dev container can never be the production one.
import worker, { CrmSaasBackend } from "./index.js";

export class CrmSaasBackendDev extends CrmSaasBackend {
  // Same as production: the keep-warm cron (wrangler.dev.jsonc, every 20 min, 03:00-14:59
  // UTC) calls /health through the shared scheduled() handler, so 30m keeps dev awake in
  // that window. Outside it, the first call after 30 idle minutes is a cold start.
  // Env values are trimmed by the inherited CrmSaasBackend constructor (trimEnvValue).
  sleepAfter = "30m";
}

export default worker;
