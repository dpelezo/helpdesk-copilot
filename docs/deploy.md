# Deploying the demo

The public demo has three parts. Temporal and the review worker are not deployed: they only run the review workflow for new knowledge, which the demo doesn't use.

| Part | Where | Cost |
|---|---|---|
| Console (`console/`) | Vercel, Hobby plan | Free |
| API (`Dockerfile`) and Postgres | Railway | Usage-based, a few dollars a month for one small service |
| Knowledge graph | Neo4j AuraDB Free | Free |
| Model calls | Telnyx | Capped by `ASSIST_DAILY_USD` (the demo uses $1 a day) |

The console works on its own in Replay mode, so you can deploy it first and add the live API later.

## Guards

- **Daily dollar cap.** `ASSIST_DAILY_USD` is required: the API refuses to start the copilot without it, so a deploy never runs uncapped by accident. Spend is priced per input and output token (`ASSIST_PRICE_INPUT_PER_M`, `ASSIST_PRICE_OUTPUT_PER_M`). The defaults, $2.00 and $4.40 per million, sit at the top of Telnyx's published GLM-5.2 rates, so the cap stops early rather than late; set your own rates from your Telnyx invoice. Spend is kept per UTC day in Postgres, so a restart or redeploy doesn't reset it. Once the day's cap is spent, the API answers 429 and the console switches the visitor to Replay.
- **Per-visitor rate limit.** Every request reaches the API from the console's server, so the console names the visitor in `X-Client-IP` (taken from Vercel's `x-real-ip`). The API trusts that header only with `TRUST_CLIENT_IP_HEADER=1`, and only callers with an API key can send it. The limit itself is in memory, which suits one API instance.
- **The API key never reaches the browser.** Only the console's server-side route handlers read `COPILOT_API_KEY`.

Not counted in the cap: embedding calls (each visitor's message is embedded once with `thenlper/gte-large`, a fraction of a cent a day) and, after each deploy, embedding the catalog when the copilot starts.

## 1. Neo4j AuraDB Free

1. Sign in at [console.neo4j.io](https://console.neo4j.io) and choose **New instance → AuraDB Free**.
2. When it's created, **download the credentials file**. It holds `NEO4J_URI` (`neo4j+s://<id>.databases.neo4j.io`), `NEO4J_USERNAME` and `NEO4J_PASSWORD`. On newer instances the username is the instance ID, not `neo4j`. The password is shown only once.
3. Wait until the instance shows **Running**.

AuraDB Free pauses an instance after a few days without activity. If the live demo stops answering after a quiet spell, resume the instance in the Aura console.

## 2. Railway: the API and Postgres

1. Sign in at [railway.com](https://railway.com) with GitHub and choose **New Project → Deploy from GitHub repo → dpelezo/helpdesk-copilot**. Railway reads `railway.toml`: it builds the `Dockerfile` and health-checks `/health`.
2. In the same project, choose **New → Database → PostgreSQL**.
3. Open the API service, go to **Variables**, and add:

   | Variable | Value |
   |---|---|
   | `TELNYX_API_KEY` | Your Telnyx key |
   | `LLM_MODEL` | `zai-org/GLM-5.2`, the model every eval ran on |
   | `LLM_EMBED_MODEL` | `thenlper/gte-large`, which must match the eval's embeddings |
   | `API_KEYS` | A new random key (see the command below). The console uses it |
   | `NEO4J_URI` | The `neo4j+s://…` URI from step 1 |
   | `NEO4J_USER` | The file's `NEO4J_USERNAME`, often the instance ID (the API also reads `NEO4J_USERNAME` itself) |
   | `NEO4J_PASSWORD` | The password from step 1 |
   | `CHECKPOINT_DB_URL` | `${{Postgres.DATABASE_URL}}`, a Railway reference to the database |
   | `ASSIST_DAILY_USD` | `1` |
   | `ASSIST_PER_MINUTE` | `6` |
   | `ASSIST_WARM` | `1`, so the first visitor doesn't wait for start-up |
   | `TRUST_CLIENT_IP_HEADER` | `1` |
   | `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` | Optional, for traces |

   Make the API key on your Mac, and paste it straight into Railway and Vercel. Don't save it in a file in the repo:

   ```bash
   openssl rand -hex 32
   ```

   Leave these out even if Railway suggests them from `.env.example`:
   - `TEMPORAL_HOST`: nothing in the demo calls Temporal;
   - `TRACE_CONTENT`: on a public demo, it would send visitors' messages and model replies to Langfuse;
   - `LLM_BASE_URL`: it defaults to Telnyx;
   - `POSTGRES_USER` and `POSTGRES_PASSWORD`: they're for the local compose database. `CHECKPOINT_DB_URL` covers Railway's.

   Without `LLM_MODEL`, `/health` still answers, but every live ticket fails. Step 5's last check catches that.
4. Under **Settings → Networking**, choose **Generate Domain**. You get `https://<name>.up.railway.app`.
5. When the deploy is green, check it from your Mac:

   ```bash
   API=https://<name>.up.railway.app
   KEY=<the API key>
   curl -s $API/health                                                # {"status":"ok"}
   curl -s -H "Authorization: Bearer $KEY" $API/api/v1/assist/scenarios | head -c 300
   curl -sN -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
        -d '{"scenario":"HO-022","text":"My password stopped working and now I am locked out."}' \
        $API/api/v1/assist                                             # one data: line per step
   ```

   In the Railway logs, `copilot ready` means the warm-up finished. Only the last command spends money, about a cent.

## 3. Vercel: the console

1. Sign in at [vercel.com](https://vercel.com) with GitHub and choose **Add New → Project → dpelezo/helpdesk-copilot**.
2. Set **Root Directory** to `console`. Vercel detects Next.js; keep the default build settings.
3. Under **Environment Variables**, add:

   | Variable | Value |
   |---|---|
   | `COPILOT_API_URL` | `https://<name>.up.railway.app` |
   | `COPILOT_API_KEY` | The same key as in `API_KEYS` |
   | `NEXT_PUBLIC_TELNYX_ASSISTANT_ID` | Optional: the voice assistant's id (#71), which adds a call button. Set it after the assistant exists |

   To deploy in Replay mode only, skip this step and add the variables later. Each change to them needs a redeploy (**Deployments → ⋯ → Redeploy**).
4. Choose **Deploy**. Open the URL, pick an employee, and check that the header says **live** rather than **replay**.

## Every push after that

Railway and Vercel both redeploy when `main` changes. The console and the API deploy separately, so a change to the assist events should land in a single PR that updates both.

## Turning it off

- **Pause spending:** set `ASSIST_DAILY_USD` to something small, such as `0.01`, on Railway. The console falls back to Replay.
- **Stop the API:** in the Railway service, open **Settings** and remove the service, or delete the project. The console keeps working in Replay.
