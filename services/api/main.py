from fastapi import FastAPI

app = FastAPI(title="sessions-lens Session API")


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}
