# InnovaX live demonstration runbook

All demo prices are **synthetic** and labelled as such everywhere they are stored and shown.
Nothing in this runbook creates or implies live agricultural data.

## Deterministic demo configuration

Use these settings so the demo does not depend on any external service except Supabase Auth:

```env
GOVINENA_REASONING_MODE=mock      # deterministic, offline reasoning; no OpenAI calls
MAP_PROVIDER=manual               # distances and quotes entered on screen; no Mapbox calls
GOVINENA_NOTIFICATION_CHANNELS=[]
```

## Seed the dataset (repeatable)

1. Sign in once in the app as the admin account and as the demo farmer account, so both have
   `users` rows.
2. Load the catalog, then the synthetic prices and the demo farmer data:

```bash
uv run python -m app.db.seed_catalog
uv run python -m app.demo.seed \
  --admin-user-id <ADMIN_UUID> \
  --farmer-user-id <DEMO_FARMER_UUID> \
  --confirm-synthetic
```

| What | Detail |
| --- | --- |
| Prices | 14 days × every active catalog crop × up to 4 catalog markets of wholesale LKR/kg. Values are generated deterministically (a fixed level ±12%, hashed from crop, market and date) and imported through the normal verified-CSV pipeline, so they are validated and audited |
| Labels | Source name `GoviNena SYNTHETIC demo data - not a real market price`, document reference `SYNTHETIC-DEMO-v1 …`, and an import note starting `SYNTHETIC DEMONSTRATION DATA` |
| Farmer | A profile is created if missing (Dambulla, Matale). If the farmer has no active batch, a 250 kg tomato batch is added, with a note marking it synthetic |
| Repeatable | Running it again on the same Sri Lanka day replays the same import with no duplicates, and the farmer data is left unchanged. Running it the next day adds that day's window |
| Safety | `--confirm-synthetic` is required. Production refuses to run it unless `--allow-production` is also given |

Run it on the morning of the demo, so the latest observations fall inside the 72-hour
freshness window.

## Demo script

1. Show the landing page, then sign in as the demo farmer. The dashboard shows produce, price
   trends and counts.
2. Open **Produce** and the tomato batch, then choose **Generate Recommendation**.
3. Pick Dambulla and one other market, and enter the distance, duration and a transport quote.
   Run it and walk through the visible tool steps, the ranked markets and the explanation.
4. **Accept** the recommendation, then **Start monitoring**.
5. Switch the language to සිංහල or தமிழ். The explanation and the labels change; the LKR values
   do not.
6. Open **History** and **Notifications**.

## Fallback demo if external services fail

| Failure | Fallback |
| --- | --- |
| OpenAI unavailable | Already avoided: mock reasoning mode is deterministic and offline |
| Mapbox unavailable | Already avoided: manual mode. Enter distance, duration and a quote on screen |
| No fresh prices / import problem | Run `app.demo.seed` again, which is idempotent. If the database is unreachable, use the local fallback below |
| Hosted backend or database down | **Local fallback:** run the backend on the presenter laptop against local PostgreSQL (`docker run -e POSTGRES_PASSWORD=… -p 5432:5432 postgres:16`), then run `scripts/start.sh` and the seed. Run the frontend with `npm run build && npm start` and `API_BASE_URL=http://localhost:8000` |
| Supabase Auth unreachable | Sign-in cannot work without it, by design (no local token bypass). Present the pre-recorded walkthrough and the API test output (`uv run pytest -q`) instead |

Record the walkthrough video beforehand from the seeded local setup, so there is always a
deterministic backup.
