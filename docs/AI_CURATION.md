# AI-assisted curation

Describe the library you want ("90s grunge and alt-rock, nothing heavier than Soundgarden, 60 tracks") and a language
model suggests songs. **The model only ever supplies names.** Each name is looked up on YouTube, scored, shown to you
with its warnings, and added to a library only after you approve it. The feature is optional: with no key or model
configured nothing else changes and the control room does not offer it.

## How it works

1. **Plan.** The provider turns your request into a short plan (eras, genres, themes to avoid).
2. **Suggest, in batches.** It returns artist, title, year and genre for up to 20 tracks at a time, told what is already
   proposed and what the target library already holds. Anything else it says, such as a link or a video id, is thrown
   away when the answer is read, so **a video id can only come from a YouTube search result**.
3. **Match.** Every name is searched on YouTube. Results are scored on how well title and artist match, whether it looks
   like the official video, and penalised for live, cover, remix, lyric, acoustic, reaction or audio-only ("Topic")
   uploads and for odd lengths. The best playable match is checked with YouTube's metadata (available, not
   age-restricted, not live) before it is proposed. An unplayable best match falls through to the next.
4. **Warnings, not guesses.** A weak or alternative-version match is shown with a warning and never auto-approved. A
   song with no usable video is kept as *rejected* with the reason. A track you already have is marked *duplicate*, not
   proposed again.
5. **Review.** You approve, reject, edit the names, or ask to **find another** video and switch to one YouTube
   listed. **Approve all verified** approves only clean matches (a good score, no warnings).
6. **Import.** Approved tracks go through the normal ingest into a library you choose, and the normal availability check
   then runs on them. Nothing is added before this step. Tracks the catalogue already has are linked, not added twice.

A job runs in the background in batches until it has the number of tracks you asked for, the provider stops producing
new ones (two batches in a row with nothing new), or a safety limit on batches is reached. Progress is saved after every
candidate. Only one job runs at a time, so YouTube and the provider are not hammered.

## Setting it up

| Variable | Meaning |
|---|---|
| `OPENAI_API_KEY` (or `OPENAI_API_KEY_FILE`) | the provider's API key |
| `OPENAI_MODEL` | the model to use. There is no default: name one your account can use. It can also be chosen in the control room, which then overrides this |
| `OPENAI_BASE_URL` | default `https://api.openai.com/v1`; point it at any OpenAI-compatible server (a local one, a proxy) |
| `OPENAI_TIMEOUT` | seconds per request, default 60 |

The provider is called over plain HTTPS from the server; no extra Python package is needed. The key is only ever sent in
the Authorization header. It is not logged, not stored in the database, and not returned by any API call.

## Cost and limits

Each batch is one request of a few hundred tokens each way plus one more for the plan per job. Token counts are added up
per job (`usage` in the job). A job asks for at most 500 tracks. Requests are retried with backoff on rate limits (429),
server errors and timeouts, honouring `Retry-After`; a rejected key or model is not retried.

## Cancel, resume, restart

- **Cancel** stops the job at the next track. What it found is kept.
- **Resume** continues a cancelled, failed or interrupted job where it stopped; it does not propose anything twice. Give a
  larger `target` to ask for more from a finished job.
- A job that was running when the server restarted is marked **interrupted** and does *not* restart by itself, so a
  restart can never spend money unasked. Resume it when you want it to go on.
- A provider outage or a YouTube rate limit stops the job as **failed** with what was found kept, and it can be resumed.

## API

All need a signed-in session. Without a key or model every call still answers, and `status` says why it is off; only
starting or resuming a job is refused (503).

```
GET    /api/ai/status                              {available, reason, model, has_key, base_url}
PUT    /api/ai/settings                            {"model": "..."}
GET    /api/ai/jobs
POST   /api/ai/jobs                                {prompt, target?, library?, controls?}
GET    /api/ai/jobs/{id}                           progress, plan, usage, counts per candidate status
DELETE /api/ai/jobs/{id}                           (not while it is running)
POST   /api/ai/jobs/{id}/cancel
POST   /api/ai/jobs/{id}/resume                    {target?}
GET    /api/ai/jobs/{id}/candidates[?status=&batch=&limit=&offset=]
POST   /api/ai/jobs/{id}/candidates/status         {ids: [...], status: approved|rejected|proposed}
POST   /api/ai/jobs/{id}/approve-verified
POST   /api/ai/jobs/{id}/import                    {library?, ids?}
PATCH  /api/ai/candidates/{id}                     {status?, artist?, title?, year?, genre?}
POST   /api/ai/candidates/{id}/alternatives        search again; returns scored videos to choose from
POST   /api/ai/candidates/{id}/replace             {video_id}   one of the listed alternatives
```

`controls`: `eras` and `genres` (lists, up to 10), `exclude_artists` (up to 50), `max_per_artist` (1 to 20, default 3),
`year_from`, `year_to`. A candidate's `status` is `proposed`, `approved`, `rejected`, `imported` or `duplicate`.

## Accuracy

A model will sometimes name a song that does not exist, or the wrong year. That is why it supplies names only and
YouTube decides whether a video exists: a made-up song simply finds no match and is listed as rejected. A real song can
still match the wrong upload (a re-recording, a fan edit); the score and warnings are there to catch that, and you approve
everything.
