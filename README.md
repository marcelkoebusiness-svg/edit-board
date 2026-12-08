# Edit board

Marcel's editing board: tickets with direct video uploads, editor reviews, revisions, and approved videos handed to the Poster.

Runs on Railway (Node + Postgres) with videos stored in Cloudflare R2.

## Railway variables
| Name | What |
|---|---|
| `DATABASE_URL` | Reference the Postgres service: `${{Postgres.DATABASE_URL}}` |
| `OWNER_EMAIL` | Marcel's login email |
| `OWNER_PASSWORD` | Marcel's login password |
| `R2_ACCOUNT_ID` | Cloudflare account ID |
| `R2_ACCESS_KEY_ID` | R2 API token: Access Key ID |
| `R2_SECRET_ACCESS_KEY` | R2 API token: Secret Access Key |
| `R2_BUCKET` | `edit-board-videos` |
| `POSTER_TOKEN` | Any long random text; the same text goes into the Poster on the Mac |

# Poster (folder `poster/`)

The posting app, online. Railway service with **Root Directory** `/poster`, a **Volume** mounted at `/data`, and these variables:

| Name | What |
|---|---|
| `POSTER_PASSWORD` | the password to log in to the Poster |
| `ZERNIO_API_KEY` | (optional) your Zernio key; or it comes from the Mac backup |
| `POSTER_TOKEN` | the same text as on the Edit board service |
| `EDITBOARD_URL` | `https://edit-board-production.up.railway.app` |
