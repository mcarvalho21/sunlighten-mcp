# Deploy notes (nothing has been deployed)

Status: **not deployed.** Hosting, domain, KMS and the invite list are Marco's decisions. All prices
below are **estimates** from the providers' public pricing pages, checked Dec 5, 2026, in USD. Check
them again before buying.

## Shape of the app

- One small always-on container (Python, ~100-150 MB RAM). It must stay running so MQTT sessions and
  the idle reaper work, and so the first request isn't a cold start in the middle of an OAuth flow.
- **State:** SQLite on a persistent volume (`SH_DATA_DIR`). Rate limits and live sessions are in memory.
  So phase 1 is **single instance**. Running several replicas would need Postgres plus a shared rate
  limiter (Redis). That's a phase 2 change.
- **Secrets:** `SH_LOCAL_MASTER_KEYS` (if `SH_KMS=local`) or cloud KMS credentials. Never in git.
- **TLS:** the platform's HTTPS. `SH_BASE_URL` must be the public https URL. Set `SH_TRUST_PROXY=1`.

## Options compared (estimates)

| | Fly.io | Railway | Google Cloud Run |
|---|---|---|---|
| Fits phase 1 as-is? | **Yes.** One Machine plus a volume | **Yes.** One service plus a volume | **Needs work.** No persistent disk for SQLite; needs Cloud SQL or Firestore |
| Compute | shared-cpu-1x 256 MB ≈ **$2.19/mo**; 512 MB ≈ $3.69/mo | ≈ $10/GB-RAM-mo + $20/vCPU-mo of actual use; a mostly idle 150 MB service ≈ $2-4/mo of usage | min-instances=1, 1 vCPU / 512 MiB on request billing ≈ **$9.86/mo** idle; instance billing ≈ $50/mo (needed if the reaper must run between requests) |
| Plan fee | none (pay as you go) | **Hobby $5/mo** (includes $5 of usage) | none |
| Storage | volume 1 GB ≈ $0.15/mo | volume ≈ $0.15/GB-mo | Cloud SQL smallest ≈ $10+/mo (rough estimate, not checked today) |
| Egress | $0.02/GB (NA/EU) | $0.05/GB | small; free tier covers the beta |
| Built-in KMS | none (use the local key as a Fly secret, or call AWS/GCP KMS) | none (same) | **Cloud KMS** native: ≈ $0.06/key-version/mo + $0.03 per 10k ops |
| Free subdomain | `*.fly.dev` | `*.up.railway.app` | `*.run.app` |
| **Rough total, beta** | **≈ $2.50-5/mo** | **≈ $5/mo** (the plan fee covers the usage) | **≈ $20-60/mo** after the storage rework |

Optional extras: a custom domain (≈ $10-20/yr for a .com, estimate), a dedicated IPv4 on Fly
($2/mo, not needed), and AWS KMS (≈ $1/key/mo + $0.03 per 10k requests, estimate). KMS calls are rare
here: one unwrap per user session load and one wrap per link, so request costs round to $0.

here.now (Marco's usual site host) serves static sites. This app is a server, so it can't run there.

**Recommendation:** Fly.io (or Railway) with a single instance, a 1 GB volume, `SH_KMS=local` with
the master key stored as a platform secret, and the free platform subdomain for the private beta.
Move to Cloud Run + Cloud KMS + Cloud SQL only if the beta grows past one instance.

## Fly.io sketch (do not run until Marco approves)

```bash
fly launch --no-deploy --name <app> --region iad      # creates fly.toml; Dockerfile is detected
fly volumes create data --size 1 --region iad
# fly.toml: [mounts] source="data" destination="/data";  [http_service] internal_port=8080, auto_stop_machines="off", min_machines_running=1
fly secrets set SH_LOCAL_MASTER_KEYS="$(sunlighten-admin gen-master-key | cut -d= -f2-)" \
  SH_BASE_URL=https://<app>.fly.dev SH_TRUST_PROXY=1 \
  SUNLIGHTEN_AUTH_URL=https://auth.sunlighten.com SUNLIGHTEN_API_URL=https://api.sunlighten.com \
  SUNLIGHTEN_GQL_URL=https://prod-graphql.api.sunlighten.com/v1/graphql \
  SUNLIGHTEN_MQTT_URL=wss://prod-mqtt.api.sunlighten.com:8083/mqtt
fly deploy
fly ssh console -C "sunlighten-admin invite add marco@..."
```

## Go-live checklist

1. Marco picks the host, domain and KMS, and approves pointing at the real Sunlighten URLs.
2. Generate the master key straight into the secret store, so it never lands in chat or git. Back it
   up: losing it means everyone has to re-link.
3. Invite Marco only. Link his account and run `list_saunas` and `account_status`. Then try **one**
   supervised confirm-gated start at low settings while someone is at the sauna, and stop it.
4. Check `sunlighten-admin audit` for the full trail. Make sure the logs contain no tokens.
5. Only then invite others, one at a time.
6. Back up the volume (Fly snapshots are on by default; Railway volume backups).
