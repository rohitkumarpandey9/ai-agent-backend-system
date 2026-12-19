# Alcovia Assistant Tools

HTTP tool layer for the Alcovia SDE Intern take-home. Python 3.10+ and FastAPI.

## Run

```bash
python -m venv .venv
# Windows: .venv\\Scripts\\activate | macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
uvicorn main:app --reload
```

Open `http://127.0.0.1:8000/docs` for interactive API testing. The service exposes `GET /tools`, `POST /tools/{tool_name}`, `POST /reset`, and `GET /health`. Run tests with `pytest -q`.

## Data observations and decisions

- `meta.json` is the only clock; the dataset's `2026-12-21T10:00:00+05:30` is used instead of the machine clock.
- The data includes a progress row with `student_id` casing inconsistency and several `DD/MM/YYYY` dates. Progress matching is case-insensitive and those dates are normalized for inclusive date filtering.
- One session is marked `scheduled` despite having a past start time; upcoming/past classification uses both its status and the fixed dataset time. Past sessions cannot be moved.
- Session responses intentionally expose only family-safe fields. `internal_note`, mentor IDs, parent phone numbers and emails are never returned by these tools.
- The FAQ file contains duplicate rescheduling/refund questions with conflicting answers. Search ranks the newer matching entry first; rescheduling follows the latest published FAQ (12 hours' notice, at most 3 per student per month).
- Internal-only FAQs are restricted to coaches. Student access is enforced centrally for teen, parent and assigned coach identities. A parent must be linked to the student in both parent and student records; a coach must match both assignment records.
- Actions append JSON lines to `actions_log.jsonl`; session changes are reflected in later reads. `/reset` restores in-memory source data and clears the log.
- Rescheduling also rejects mentor overlaps and the winter break (30 December–3 January). These are conservative operational safeguards; no notifications are sent.

All supplied records are synthetic. The API is intentionally deterministic and does not call an LLM.
