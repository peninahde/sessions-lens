# sessions-lens

A backend that helps a therapist review session recordings. It finds where the client talks about a topic with a feeling and backs each finding with their own words. It does not diagnose. I built it for an exercise in my Advanced Systems Development Using AI course.

[Watch the demo](https://drive.google.com/file/d/1R9xlT72DRGUNZzPh5yhrkBka5X-mQwFH/view)

## What it does

- Transcribes an excerpt from a video, or accepts a ready transcript
- Lists topics and feelings, with quotes and links to the moment they were said
- Suggests questions for the next session
- Searches across a user's past sessions

## How it works

A FastAPI service takes requests and passes the slow work through RabbitMQ to three workers: FFmpeg cuts the audio, Deepgram transcribes it, and a model on OpenRouter analyzes it once the user confirms who is the client. The model only returns turn IDs. The code checks them and builds every quote from the stored transcript. Files live in S3 storage (SeaweedFS), job state in SQLite, and OpenTelemetry traces can be sent to New Relic. See [docs/architecture.md](docs/architecture.md).

## Run it

You need Docker, plus API keys for Deepgram and OpenRouter.

```bash
cp .env.example .env   # add DEEPGRAM_API_KEY and OPENROUTER_API_KEY
docker compose up --build
```

The API runs at `http://127.0.0.1:8000`. [docs/usage.md](docs/usage.md) shows how to submit a session and run the tests.

## What I learned

How to design a system around slow jobs. A FastAPI service takes requests and hands the heavy work to separate workers through RabbitMQ, so one stage can fail or go offline without losing the job. It also taught me to treat model output as something to verify, and to trace a job across services.
