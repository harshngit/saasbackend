// DEV Worker entry (wrangler.dev.jsonc, worker "crm-saas-backend-dev"). Same request
// handling as production (index.js), but its own Durable Object / container class name,
// so the dev container can never be the production one.
import worker, { CrmSaasBackend } from "./index.js";

export class CrmSaasBackendDev extends CrmSaasBackend {
  // Dev sleeps sooner than production (30m): it has no keep-warm cron and little traffic,
  // and a sleeping container costs nothing. The first call after idle is a cold start.
  sleepAfter = "10m";
}

export default worker;
