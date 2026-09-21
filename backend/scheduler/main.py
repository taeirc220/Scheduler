from fastapi import FastAPI

app = FastAPI(title="Driving Lesson Scheduler")


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok"}
