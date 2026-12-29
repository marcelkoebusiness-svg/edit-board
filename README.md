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

# Auto edit (page `/auto`, folder `autoedit/`)

Edits Marcel's raw Airlearn clips without an editor. The board watches Google Drive (read-only), the editing server makes the videos, Marcel checks them on `/auto`. Editors never see these videos.

- `auto.js`: Drive, batches, jobs and the page's data. `public/auto.html`: the page.
- `autoedit/`: the editing server. A second Railway service with **Root Directory** `/autoedit`. It sleeps when there is nothing to edit (Serverless is on in `railway.json`); the board wakes it.
- The Poster shares the full scripts at `/api/scripts-full` (with the shared `POSTER_TOKEN`).

| Service | Name | What |
|---|---|---|
| Edit board | `AUTOEDIT_URL` | `http://editing-server.railway.internal:8080` |
| Edit board | `AUTOEDIT_TOKEN` | any long random text |
| Edit board | `POSTER_URL` | the Poster's address, for the scripts |
| Edit board | `TEST_MODE` | `1` on the test version: nothing can reach the Poster |
| editing-server | `BOARD_URL` | `http://edit-board.railway.internal:3000` or the board's public address |
| editing-server | `AUTOEDIT_TOKEN` | the same text as on the board |
| editing-server | `PORT` | `8080` |

Google Drive is connected on the page itself, with the JSON key of a Google service account. That account only sees the folder that is shared with it.
