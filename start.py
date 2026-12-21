"""Loopback evaluation server with disposable credentials, for local practice."""

import os, secrets
import uvicorn

if __name__ == "__main__":
    os.environ.setdefault("JWT_SECRET", secrets.token_hex(32))
    os.environ.setdefault("WEBHOOK_SECRET", "whsec_aiopen_r2_test")
    os.environ.setdefault("ENABLE_EVAL", "true")
    uvicorn.run("api:app", host="127.0.0.1", port=8000)
