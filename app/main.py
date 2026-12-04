from typing import Literal

from fastapi import FastAPI

app = FastAPI(title="Vision Sport")


@app.get("/health")
def health() -> dict[str, Literal["ok"]]:
    return {"status": "ok"}
