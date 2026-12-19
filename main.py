"""Alcovia assistant tool API. Authorization and data filtering live in this module."""
from __future__ import annotations

import json
import re
import threading
from copy import deepcopy
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import FastAPI
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
LOG_PATH = BASE_DIR / "actions_log.jsonl"
LOCK = threading.RLock()


def read_json(name: str) -> Any:
    with (DATA_DIR / name).open(encoding="utf-8") as f:
        return json.load(f)


def load_state() -> dict[str, Any]:
    return {
        "students": read_json("students.json"),
        "parents": read_json("parents.json"),
        "coaches": read_json("coaches.json"),
        "roadmaps": read_json("roadmaps.json"),
        "sessions": read_json("sessions.json"),
        "progress_logs": read_json("progress_logs.json"),
        "faqs": read_json("faqs.json"),
        "meta": read_json("meta.json"),
    }


ORIGINAL = load_state()
STATE = deepcopy(ORIGINAL)


class ToolRequest(BaseModel):
    caller_id: str
    role: str
    args: dict[str, Any] = Field(default_factory=dict)


class ToolError(Exception):
    def __init__(self, code: str, message: str):
        self.code, self.message = code, message


def ok(data: dict[str, Any]):
    return {"ok": True, "data": data}


def fail(code: str, message: str):
    return {"ok": False, "error": {"code": code, "message": message}}


def parse_datetime(value: str) -> datetime:
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            raise ValueError("timezone required")
        return dt
    except (TypeError, ValueError):
        raise ToolError("invalid_request", "Provide a valid ISO-8601 datetime with a timezone offset.")


def now() -> datetime:
    return datetime.fromisoformat(STATE["meta"]["now"].replace("Z", "+00:00"))


def parse_date(value: str) -> date | None:
    """Accept source's ISO dates and its occasional DD/MM/YYYY entries."""
    if not isinstance(value, str):
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            pass
    return None


def require_string(args: dict, key: str, *, max_len: int = 2000) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > max_len:
        raise ToolError("invalid_request", f"'{key}' must be a non-empty string (max {max_len} characters).")
    return value.strip()


def known_caller(req: ToolRequest) -> None:
    if req.role not in {"teen", "parent", "coach"}:
        raise ToolError("forbidden", "Role is not permitted.")
    collection, key = {"teen": ("students", "student_id"), "parent": ("parents", "parent_id"), "coach": ("coaches", "coach_id")}[req.role]
    if not any(x[key] == req.caller_id for x in STATE[collection]):
        raise ToolError("forbidden", "Caller identity does not match a known account for this role.")


def student_by_id(student_id: str) -> dict:
    student = next((s for s in STATE["students"] if s["student_id"] == student_id), None)
    if student is None:
        raise ToolError("not_found", "Student was not found.")
    return student


def can_access(req: ToolRequest, student_id: str) -> dict:
    student = student_by_id(student_id)
    if req.role == "teen":
        allowed = req.caller_id == student_id
    elif req.role == "parent":
        parent = next(p for p in STATE["parents"] if p["parent_id"] == req.caller_id)
        allowed = student_id in parent["student_ids"] and req.caller_id in student.get("parent_ids", [])
    else:
        coach = next(c for c in STATE["coaches"] if c["coach_id"] == req.caller_id)
        allowed = student_id in coach["student_ids"] and student.get("coach_id") == req.caller_id
    if not allowed:
        raise ToolError("forbidden", "You are not allowed to access this student's information.")
    return student


def public_student(s: dict) -> dict:
    return {k: s[k] for k in ("student_id", "name", "grade", "coach_id", "status")}


def session_for_family(s: dict) -> dict:
    # Never expose internal_note, mentor_id, or other operational-only fields.
    return {"session_id": s["session_id"], "student_id": s["student_id"], "type": s["type"],
            "mentor_name": s["mentor_name"], "start": s["start"], "duration_min": s["duration_min"],
            "status": s["status"], "summary": s.get("summary_for_family") or None}


def action_log() -> list[dict]:
    if not LOG_PATH.exists():
        return []
    rows = []
    for line in LOG_PATH.read_text(encoding="utf-8").splitlines():
        try: rows.append(json.loads(line))
        except json.JSONDecodeError: continue
    return rows


def append_action(entry: dict) -> None:
    with LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def tool_list() -> list[dict]:
    return [
        {"name":"list_students", "description":"List only students the authenticated caller is linked to: a teen sees themself, a parent sees their linked children, and a coach sees assigned students. Optional name performs a case-insensitive partial match.", "parameters":{"type":"object","properties":{"name":{"type":"string"}},"additionalProperties":False}},
        {"name":"get_roadmap", "description":"Retrieve goals and milestones for one student. Requires the caller to be that teen, one of their linked parents, or the student's assigned coach.", "parameters":{"type":"object","properties":{"student_id":{"type":"string"}},"required":["student_id"],"additionalProperties":False}},
        {"name":"list_sessions", "description":"List a student's sessions without private internal notes. status may be upcoming (scheduled sessions after the dataset's now), past (sessions at or before now or not scheduled), or omitted for all sessions. Results are chronological.", "parameters":{"type":"object","properties":{"student_id":{"type":"string"},"status":{"type":"string","enum":["upcoming","past"]}},"required":["student_id"],"additionalProperties":False}},
        {"name":"get_progress", "description":"Get progress log entries for an authorized student. Optional from/to dates are inclusive YYYY-MM-DD bounds; source dates in DD/MM/YYYY are normalized for comparison.", "parameters":{"type":"object","properties":{"student_id":{"type":"string"},"from":{"type":"string","format":"date"},"to":{"type":"string","format":"date"}},"required":["student_id"],"additionalProperties":False}},
        {"name":"search_faqs", "description":"Search published programme FAQs. Internal-only FAQs are visible to coaches only. Results are relevance-ranked, with the newest matching policy first when duplicate questions exist.", "parameters":{"type":"object","properties":{"query":{"type":"string"}},"required":["query"],"additionalProperties":False}},
        {"name":"reschedule_session", "description":"Reschedule an upcoming scheduled session belonging to a student the caller is authorized for. Requires a timezone-aware ISO-8601 new_datetime. Enforces notice, monthly limit, winter-break and mentor-conflict checks; never changes past or cancelled sessions.", "parameters":{"type":"object","properties":{"session_id":{"type":"string"},"new_datetime":{"type":"string","format":"date-time"}},"required":["session_id","new_datetime"],"additionalProperties":False}},
        {"name":"escalate_to_coach", "description":"Create a logged task for the assigned coach about an authorized student. reason should be a concise category and summary should explain the request; this sends no message.", "parameters":{"type":"object","properties":{"student_id":{"type":"string"},"reason":{"type":"string"},"summary":{"type":"string"}},"required":["student_id","reason","summary"],"additionalProperties":False}},
        {"name":"log_feedback", "description":"Record feedback or a complaint for an authorized student. This stores a log entry and does not send a message.", "parameters":{"type":"object","properties":{"student_id":{"type":"string"},"text":{"type":"string"}},"required":["student_id","text"],"additionalProperties":False}},
    ]


def list_students(req: ToolRequest, args: dict) -> dict:
    name = args.get("name", "")
    if name is not None and not isinstance(name, str):
        raise ToolError("invalid_request", "'name' must be a string.")
    if req.role == "teen":
        rows = [student_by_id(req.caller_id)]
    elif req.role == "parent":
        parent = next(p for p in STATE["parents"] if p["parent_id"] == req.caller_id)
        rows = [student_by_id(sid) for sid in parent["student_ids"]]
    else:
        coach = next(c for c in STATE["coaches"] if c["coach_id"] == req.caller_id)
        rows = [student_by_id(sid) for sid in coach["student_ids"]]
    if name and name.strip():
        needle = name.strip().casefold()
        rows = [s for s in rows if needle in s["name"].casefold()]
    return ok({"students": [public_student(s) for s in rows]})


def search_faqs(req: ToolRequest, args: dict) -> dict:
    query = require_string(args, "query", max_len=500)
    tokens = set(re.findall(r"[a-z0-9]+", query.casefold()))
    stop = {"the","a","an","is","are","do","does","how","what","when","can","i","my","me","we","to","for","of","on","in","if","and","or","it","be","with"}
    tokens -= stop
    results = []
    for faq in STATE["faqs"]:
        if faq.get("audience") == "internal" and req.role != "coach":
            continue
        hay = (faq["question"] + " " + faq["answer"] + " " + faq.get("category", "")).casefold()
        words = set(re.findall(r"[a-z0-9]+", hay))
        overlap = len(tokens & words)
        if overlap:
            # Question overlap is more valuable than answer/category overlap.
            qwords = set(re.findall(r"[a-z0-9]+", faq["question"].casefold()))
            score = overlap + 2 * len(tokens & qwords)
            results.append((score, faq["updated_at"], faq))
    results.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return ok({"results": [{"faq_id": f["faq_id"], "question": f["question"], "answer": f["answer"], "updated_at": f["updated_at"]} for _, _, f in results[:8]]})


def handle(req: ToolRequest, tool: str) -> dict:
    known_caller(req)
    args = req.args
    if not isinstance(args, dict):
        raise ToolError("invalid_request", "args must be a JSON object.")
    arg_rules = {
        "list_students": ({"name"}, set()),
        "get_roadmap": ({"student_id"}, {"student_id"}),
        "list_sessions": ({"student_id", "status"}, {"student_id"}),
        "get_progress": ({"student_id", "from", "to"}, {"student_id"}),
        "search_faqs": ({"query"}, {"query"}),
        "reschedule_session": ({"session_id", "new_datetime"}, {"session_id", "new_datetime"}),
        "escalate_to_coach": ({"student_id", "reason", "summary"}, {"student_id", "reason", "summary"}),
        "log_feedback": ({"student_id", "text"}, {"student_id", "text"}),
    }
    if tool not in arg_rules:
        raise ToolError("not_found", f"Unknown tool '{tool}'.")
    allowed, required = arg_rules[tool]
    unknown = set(args) - allowed
    missing = required - set(args)
    if unknown:
        raise ToolError("invalid_request", f"Unexpected argument(s): {', '.join(sorted(unknown))}.")
    if missing:
        raise ToolError("invalid_request", f"Missing required argument(s): {', '.join(sorted(missing))}.")
    if tool == "list_students":
        return list_students(req, args)
    if tool == "search_faqs":
        return search_faqs(req, args)
    if tool == "get_roadmap":
        sid = require_string(args, "student_id", max_len=30); can_access(req, sid)
        roadmap = next((r for r in STATE["roadmaps"] if r["student_id"] == sid), None)
        if roadmap is None: raise ToolError("not_found", "No roadmap exists for this student.")
        return ok(deepcopy(roadmap))
    if tool == "list_sessions":
        sid = require_string(args, "student_id", max_len=30); can_access(req, sid)
        status = args.get("status")
        if status not in (None, "upcoming", "past"):
            raise ToolError("invalid_request", "status must be 'upcoming', 'past', or omitted.")
        current = now()
        rows = [s for s in STATE["sessions"] if s["student_id"] == sid]
        if status == "upcoming": rows = [s for s in rows if s["status"] == "scheduled" and parse_datetime(s["start"]) > current]
        elif status == "past": rows = [s for s in rows if s["status"] != "scheduled" or parse_datetime(s["start"]) <= current]
        rows.sort(key=lambda s: parse_datetime(s["start"]))
        return ok({"sessions": [session_for_family(s) for s in rows]})
    if tool == "get_progress":
        sid = require_string(args, "student_id", max_len=30); can_access(req, sid)
        lower = args.get("from"); upper = args.get("to")
        lo = parse_date(lower) if lower is not None else None
        hi = parse_date(upper) if upper is not None else None
        if lower is not None and lo is None: raise ToolError("invalid_request", "'from' must be a valid YYYY-MM-DD date.")
        if upper is not None and hi is None: raise ToolError("invalid_request", "'to' must be a valid YYYY-MM-DD date.")
        if lo and hi and lo > hi: raise ToolError("invalid_request", "'from' must be on or before 'to'.")
        rows = []
        for e in STATE["progress_logs"]:
            d = parse_date(e["date"])
            if e["student_id"].casefold() != sid.casefold() or d is None: continue
            if lo and d < lo or hi and d > hi: continue
            rows.append({"log_id":e["log_id"],"student_id":sid,"date":d.isoformat(),"text":e["text"]})
        rows.sort(key=lambda e: (e["date"], e["log_id"]))
        return ok({"entries": rows})
    if tool == "reschedule_session":
        session_id = require_string(args, "session_id", max_len=30)
        new_value = require_string(args, "new_datetime", max_len=80)
        target = next((s for s in STATE["sessions"] if s["session_id"] == session_id), None)
        if target is None: raise ToolError("not_found", "Session was not found.")
        can_access(req, target["student_id"])
        if req.role not in {"parent", "coach"}:
            raise ToolError("forbidden", "Only a linked parent or the assigned coach can reschedule a session.")
        if target["status"] != "scheduled" or parse_datetime(target["start"]) <= now():
            raise ToolError("invalid_request", "Only future scheduled sessions can be rescheduled.")
        new_dt = parse_datetime(new_value)
        current = now()
        if new_dt <= current: raise ToolError("invalid_request", "The new session time must be in the future.")
        old_dt = parse_datetime(target["start"])
        if new_dt == old_dt:
            raise ToolError("invalid_request", "The new time is the same as the session's current time.")
        if old_dt - current < timedelta(hours=12): raise ToolError("invalid_request", "A session needs at least 12 hours' notice to be rescheduled.")
        # Latest public FAQ version: max 3 reschedules per student in a calendar month.
        month_key = (current.year, current.month)
        count = 0
        for entry in action_log():
            if entry.get("action") == "reschedule_session" and entry.get("student_id") == target["student_id"]:
                stamp = entry.get("created_at", "")
                try:
                    dt = datetime.fromisoformat(stamp)
                    if (dt.year, dt.month) == month_key: count += 1
                except ValueError: pass
        if count >= 3: raise ToolError("invalid_request", "This student has reached the monthly rescheduling limit of 3 sessions.")
        local_new = new_dt.astimezone(now().tzinfo)
        if date(local_new.year, local_new.month, local_new.day) in [date(local_new.year, 12, 30), date(local_new.year, 12, 31), date(local_new.year, 1, 1), date(local_new.year, 1, 2), date(local_new.year, 1, 3)]:
            raise ToolError("invalid_request", "Sessions cannot be scheduled during the winter break (30 December to 3 January).")
        for other in STATE["sessions"]:
            if other["session_id"] == session_id or other["mentor_id"] != target["mentor_id"] or other["status"] != "scheduled": continue
            start = parse_datetime(other["start"]); end = start + timedelta(minutes=other["duration_min"])
            new_end = new_dt + timedelta(minutes=target["duration_min"])
            if new_dt < end and start < new_end:
                raise ToolError("invalid_request", "The mentor already has a scheduled session at that time.")
        with LOCK:
            target["start"] = new_dt.isoformat()
            append_action({"action":"reschedule_session","session_id":session_id,"student_id":target["student_id"],"caller_id":req.caller_id,"created_at":now().isoformat(),"new_datetime":target["start"]})
        return ok({"session": session_for_family(target)})
    if tool == "escalate_to_coach":
        sid = require_string(args, "student_id", max_len=30); student = can_access(req, sid)
        reason = require_string(args, "reason", max_len=100); summary = require_string(args, "summary", max_len=2000)
        task_id = f"T-{len([x for x in action_log() if x.get('action') == 'escalate_to_coach']) + 1:04d}"
        task = {"task_id":task_id,"student_id":sid,"coach_id":student["coach_id"],"reason":reason}
        with LOCK: append_action({"action":"escalate_to_coach",**task,"caller_id":req.caller_id,"summary":summary,"created_at":now().isoformat()})
        return ok({"task": task})
    if tool == "log_feedback":
        sid = require_string(args, "student_id", max_len=30); can_access(req, sid)
        text_value = require_string(args, "text", max_len=3000)
        feedback_id = f"FB-{len([x for x in action_log() if x.get('action') == 'log_feedback']) + 1:04d}"
        with LOCK: append_action({"action":"log_feedback","feedback_id":feedback_id,"student_id":sid,"caller_id":req.caller_id,"text":text_value,"created_at":now().isoformat()})
        return ok({"feedback":{"feedback_id":feedback_id,"student_id":sid}})
    raise ToolError("not_found", f"Unknown tool '{tool}'.")


app = FastAPI(
    title="Assistant Tools",
    version="1.0.0",
    description="Secure HTTP tools for student, parent, and coach assistant experiences.",
    docs_url=None,
    redoc_url=None,
)


@app.get("/health")
def health():
    return {"ok": True, "service": "alcovia-tools"}


@app.get("/tools")
def get_tools():
    return {"tools": tool_list()}


@app.post("/tools/{tool_name}")
def call_tool(tool_name: str, request: ToolRequest):
    with LOCK:
        try:
            return handle(request, tool_name)
        except ToolError as exc:
            return fail(exc.code, exc.message)
        except Exception:
            # Do not leak stack traces, file paths, or internal data to model callers.
            return fail("invalid_request", "The request could not be processed. Check the tool name and arguments.")


@app.post("/reset")
def reset():
    global STATE
    with LOCK:
        STATE = deepcopy(ORIGINAL)
        LOG_PATH.write_text("", encoding="utf-8")
    return {"ok": True, "message": "Dataset restored and action log cleared."}


@app.get("/docs", include_in_schema=False)
def api_documentation() -> HTMLResponse:
    swagger = get_swagger_ui_html(
        openapi_url="/openapi.json",
        title="Assistant Tools — API Reference",
        swagger_js_url="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui-bundle.js",
        swagger_css_url="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui.css",
    )
    html = swagger.body.decode("utf-8")
    custom_css = r"""
<style>
  :root {
    --alcovia-navy: #17213b;
    --alcovia-blue: #3567e8;
    --alcovia-cyan: #57b9cf;
    --alcovia-bg: #f4f7fb;
  }
  html, body { background: var(--alcovia-bg) !important; }
  body { margin: 0; font-family: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; color: var(--alcovia-navy); }
  body::before {
    content: "";
    position: fixed; inset: 0 0 auto 0; height: 250px;
    background: linear-gradient(135deg, #17213b 0%, #263d78 58%, #3567e8 100%);
    z-index: -1;
  }
  body::after {
    content: "API Documentation  •  Assistant Tools";
    position: absolute; top: 26px; left: max(32px, calc((100% - 1460px)/2));
    color: white; font-size: 17px; font-weight: 750; letter-spacing: .2px;
  }
  .swagger-ui { max-width: 1460px; margin: 78px auto 48px; padding: 0 32px; }
  .swagger-ui .topbar { display: none; }
  .swagger-ui .info {
    margin: 0 0 24px; padding: 28px 32px;
    background: rgba(255,255,255,.98); border: 1px solid rgba(255,255,255,.8);
    border-radius: 16px; box-shadow: 0 16px 42px rgba(18,35,79,.16);
  }
  .swagger-ui .info .title { color: var(--alcovia-navy); font-size: 34px; font-weight: 760; }
  .swagger-ui .info .title small { background: #eaf1ff; color: #3567e8; border-radius: 999px; }
  .swagger-ui .info p, .swagger-ui .info li, .swagger-ui .info table { color: #62708a; }
  .swagger-ui .scheme-container {
    margin: 0 0 18px; padding: 12px 18px; background: white;
    border: 1px solid #e5ebf3; border-radius: 12px; box-shadow: 0 8px 24px rgba(23,33,59,.06);
  }
  .swagger-ui .opblock {
    border-radius: 10px; border-width: 1px; margin: 0 0 12px;
    box-shadow: 0 4px 14px rgba(23,33,59,.04);
  }
  .swagger-ui .opblock-tag { color: var(--alcovia-navy) !important; border-bottom: 1px solid #e8edf5; font-size: 20px; font-weight: 740; }
  .swagger-ui .opblock.opblock-get { background: #edf4ff; border-color: #b9cff8; }
  .swagger-ui .opblock.opblock-post { background: #edfaf6; border-color: #bce7d5; }
  .swagger-ui .opblock .opblock-summary { border: 0; }
  .swagger-ui .btn.execute { background: var(--alcovia-blue); border-color: var(--alcovia-blue); }
  .swagger-ui .btn.execute:hover { background: #2857cc; }
  .swagger-ui input, .swagger-ui textarea, .swagger-ui select { border-radius: 8px !important; border-color: #d8e0ec !important; }
  .swagger-ui .model-box, .swagger-ui section.models { border-radius: 10px; }
  @media (max-width: 800px) {
    .swagger-ui { margin-top: 70px; padding: 0 12px; }
    body::after { left: 16px; }
    .swagger-ui .info { padding: 20px; }
    .swagger-ui .info .title { font-size: 26px; }
  }
</style>
"""
    html = html.replace("</head>", custom_css + "</head>")
    html = html.replace('<div id="swagger-ui"></div>', '<div id="swagger-ui"></div>', 1)
    return HTMLResponse(content=html)


@app.get("/docs/", include_in_schema=False)
def api_documentation_slash() -> HTMLResponse:
    return api_documentation()
