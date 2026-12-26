# Architecture — Dellivery NDR Rescue

```text
[Customer / Eval Harness]
         |
   FastAPI (app/main.py)
     ├── / , /ops , /docs , /health
     ├── app/agent.py (Hybrid LLM + Rules, Confirm-Before-Write, IST Dates)
     ├── app/safety.py (PII Vault, Strict STOP, No-Promise Guardrail)
     └── app/tms_client.py (Per-Key 25 RPM Limiter, Retry, GET Reconciliation)
         |
   SQLAlchemy (SQLite / Postgres)
```
