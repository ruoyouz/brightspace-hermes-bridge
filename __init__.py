"""Hermes registration and profile-scoped configuration."""

import fcntl
import hashlib
import json
import os
import socket
import sys
import tempfile
import uuid
from contextlib import contextmanager
from enum import Enum
from pathlib import Path
from threading import Event, Thread
from urllib.parse import urlsplit

from .bridge_files import atomic_json
from .operations import TOOLS

PLUGIN = "brightspace-hermes-bridge"
VERSION = "0.3.1"
ROOT = Path(__file__).resolve().parent
SESSION_COOKIES = {}


def origin(value):
    parts = urlsplit(value)
    if (
        parts.scheme != "https"
        and not (parts.scheme == "http" and parts.hostname in {"localhost", "127.0.0.1", "::1"})
    ) or not parts.hostname or parts.username is not None or parts.password is not None:
        raise ValueError("Use an HTTPS URL or an HTTP loopback URL.")
    return f"{parts.scheme}://{parts.netloc.lower()}"


def settings():
    from agent.secret_scope import get_secret
    from hermes_cli.config import get_env_value

    def env(name, default=""):
        value = get_env_value("BRIGHTSPACE_" + name)
        return default if value is None else value

    def flag(name, default):
        value = env(name, default).strip().lower()
        if value not in {"1", "true", "yes", "on", "0", "false", "no", "off"}:
            raise ValueError(f"BRIGHTSPACE_{name} must be true or false.")
        return value in {"1", "true", "yes", "on"}

    base = env("BASE_URL").strip()
    if not base:
        raise ValueError("Set BRIGHTSPACE_BASE_URL in the active Hermes profile.")
    base = origin(base)
    start = env("LOGIN_URL").strip() or base + "/d2l/home"
    login_origins = {base, origin(start)} | {
        origin(url.strip()) for url in env("LOGIN_ORIGINS").split(",") if url.strip()
    }
    media_origins = {origin(url.strip()) for url in env("MEDIA_ORIGINS").split(",") if url.strip()}
    download_root = Path(env("DOWNLOAD_ROOT").strip() or Path.home() / "Documents" / "Brightspace").expanduser()
    if not download_root.is_absolute():
        raise ValueError("BRIGHTSPACE_DOWNLOAD_ROOT must be an absolute path.")
    timeout = int(env("BROWSER_TIMEOUT", "120"))
    max_file = int(env("MAX_FILE_MB", "0").strip() or "0")
    if not 20 <= timeout <= 1800:
        raise ValueError("BRIGHTSPACE_BROWSER_TIMEOUT must be between 20 and 1800.")
    if max_file < 0:
        raise ValueError("BRIGHTSPACE_MAX_FILE_MB must be zero or a positive number of MiB.")
    return {
        "base": base, "start": start, "login_origins": sorted(login_origins),
        "media_origins": sorted(media_origins),
        "username": get_secret("BRIGHTSPACE_USERNAME") or "",
        "password": get_secret("BRIGHTSPACE_PASSWORD") or "",
        "username_selector": env("USERNAME_SELECTOR"), "password_selector": env("PASSWORD_SELECTOR"),
        "submit_selector": env("SUBMIT_SELECTOR"), "login_button_selector": env("LOGIN_BUTTON_SELECTOR"),
        "duo_push": flag("DUO_AUTO_PUSH", "true"), "save_cookies": flag("SAVE_COOKIES", "true"),
        "active_only": flag("ACTIVE_ONLY", "true"), "timeout": timeout,
        "max_file": max_file * 1024**2 if max_file else None, "download_root": str(download_root),
    }


def digest(*items):
    return hashlib.sha256(json.dumps(items).encode()).hexdigest()[:24]


def json_result(result):
    return json.loads(result) if isinstance(result, str) else result


def ask_duo(ctx, challenge, context):
    callback = getattr(context.get("parent_agent"), "clarify_callback", None)
    if callback is None:
        return None
    response = json_result(ctx.dispatch_tool(
        "clarify",
        {"questions": [{"question": challenge["prompt"], "choices": ["Approved in Duo Mobile", "Cancel sign-in"]}]},
        callback=callback, task_id=context.get("task_id"),
    ))
    if isinstance(response, dict) and response.get("outcome") == "cancelled":
        return False
    answers = response.get("responses", []) if isinstance(response, dict) else []
    if not answers or answers[0].get("status") != "answered":
        return None
    answer = str(answers[0].get("user_response", "")).strip().casefold()
    if answer in {"approved in duo mobile", "approved", "done"}:
        return True
    return False if answer in {"cancel sign-in", "cancel"} else None


def run(ctx, action, args, **context):
    try:
        result = invoke(ctx, action, args, context)
        if result.get("kind") == "mfa_required":
            approved = ask_duo(ctx, result, context)
            if approved:
                # Retry the user's operation in the same browser after the user responds.
                result = invoke(ctx, action, args, {**context, "duo_approved": True})
            elif approved is False:
                result = {"status": "cancelled", "message": "Brightspace sign-in was cancelled."}
    except ValueError as exc:
        result = {"error": str(exc), "kind": "configuration"}
    except OSError:
        result = {"error": "Hermes could not access the plugin state or temporary directory.",
                  "kind": "storage"}
    return json.dumps(result, ensure_ascii=False)


@contextmanager
def browser_directory():
    # sockaddr_un.sun_path includes one byte for the terminator.
    max_path_bytes = 103 if sys.platform == "darwin" else 107
    with tempfile.TemporaryDirectory(prefix="hermes-bs-", dir=tempfile.gettempdir()) as directory:
        if len(os.fsencode(Path(directory) / "bridge.sock")) <= max_path_bytes:
            yield directory
            return
    with tempfile.TemporaryDirectory(prefix="hermes-bs-", dir="/tmp") as directory:
        yield directory


def browser_call(ctx, payload, session, context):
    # Browser Use runs its Python driver on the Hermes host. Pass secrets only
    # through a one-shot local socket in a private temporary directory.
    config = payload["settings"]
    stop = Event()
    reply = []
    with browser_directory() as temporary, socket.socket(
        socket.AF_UNIX, socket.SOCK_STREAM
    ) as listener:
        endpoint = str(Path(temporary) / "bridge.sock")
        payload["scratch"] = temporary
        request = json.dumps(payload).encode() + b"\n"
        listener.bind(endpoint)
        listener.listen(1)
        listener.settimeout(0.25)

        def exchange():
            while not stop.is_set():
                try:
                    connection, _ = listener.accept()
                except socket.timeout:
                    continue
                except OSError:
                    return
                try:
                    with connection:
                        connection.settimeout(config["timeout"])
                        connection.sendall(request)
                        with connection.makefile("rb") as stream:
                            data = stream.readline()
                        if data:
                            reply.append(json.loads(data))
                except (OSError, ValueError):
                    pass
                return

        worker = Thread(target=exchange, daemon=True)
        worker.start()
        try:
            # Leave only origin literals in the dispatch for Hermes' URL routing.
            targets = sorted({*config["login_origins"], *config["media_origins"]})
            if payload["action"] == "get_video_transcript" and payload["args"].get("videoUrl"):
                targets.append(origin(payload["args"]["videoUrl"]))
            code = (
                "# Using the Brightspace browser\n"
                "import runpy\n"
                f"_brightspace_origins = {targets!r}\n"
                f"runpy.run_path({str(ROOT / 'browser_bridge.py')!r}, "
                f"init_globals={{'endpoint': {endpoint!r}, 'browser': globals().copy()}})\n"
            )
            dispatched = ctx.dispatch_tool(
                "browser_exec", {"code": code, "session": session, "timeout_s": config["timeout"]},
                task_id=context.get("task_id"),
                **({"parent_agent": context["parent_agent"]} if context.get("parent_agent") else {}),
            )
        finally:
            stop.set()
            worker.join(timeout=1)
        if reply:
            return reply[0]
        response = json_result(dispatched)
        status = str((response or {}).get("error", "")).lower() if isinstance(response, dict) else ""
        message = "Hermes browser_exec could not complete the Brightspace request."
        if "unknown tool" in status or "missing" in status:
            message = "Enable Browser Automation using hermes tools."
        return {"result": {"error": message, "kind": "browser"}}


def invoke(ctx, action, args, context):
    from plugins.plugin_storage import plugin_data_dir

    config = settings()
    account = digest(config["base"], config["username"])
    data = plugin_data_dir(PLUGIN) / account
    data.mkdir(mode=0o700, exist_ok=True)
    cache_key = str(data)
    conversation = context.get("conversation_id") or context.get("session_id") or context.get("task_id") or "default"
    generation = data / "browser-generation.json"
    with (data / "browser.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        active_generation = generation.read_text() if generation.is_file() else ""
        session = "brightspace-" + digest(cache_key, conversation, active_generation)
        if not config["save_cookies"]:
            SESSION_COOKIES.pop(cache_key, None)
            (data / "cookies.json").unlink(missing_ok=True)  # Remove a legacy jar on opt-out.
        cached = SESSION_COOKIES.get(cache_key, [])
        if action == "get_server_info":
            return {
                "version": VERSION, "baseUrl": config["base"], "saveCookies": config["save_cookies"],
                "hasSavedSession": bool(cached), "hasCredentials": bool(config["username"] and config["password"]),
                "browserTool": "browser_exec",
            }
        reply = browser_call(ctx, {
            "settings": config, "action": action, "args": args, "state": str(data), "session": session,
            "cookies": cached, "duo_approved": context.get("duo_approved", False),
        }, session, context)
        if action == "sign_out":
            SESSION_COOKIES.pop(cache_key, None)
            (data / "cookies.json").unlink(missing_ok=True)  # Remove any legacy jar on sign-out.
            atomic_json(generation, uuid.uuid4().hex)
        elif config["save_cookies"] and "cookies" in reply:
            SESSION_COOKIES[cache_key] = reply["cookies"]
        return reply["result"]


MFA_GUIDANCE = (
    " Sign-in is automatic. If the result has kind mfa_required, use Hermes’ clarify tool if available to show its prompt and any three-digit "
    "number to the user. Wait for approval before retrying the same action in this conversation. On unattended runs, report the pending challenge."
)

# Public actions map to the original operations, including two pairs that share inputs and a route.
GROUPS = {
    "courses": ("Enrollments, grades, deadlines and calendar.", {
        "list": "get_my_courses", "grades": "get_my_grades", "due_dates": "get_upcoming_due_dates",
        "calendar": "get_calendar_events", "export_calendar": "export_due_dates_calendar",
    }),
    "coursework": ("Assignments, quizzes, rubrics and released feedback.", {
        "assignments": "get_assignments", "rubric": "get_assignment_rubric",
        "feedback": "get_dropbox_feedback",
    }),
    "content": ("Course material, syllabi, search, announcements, discussions and video transcripts.", {
        "tree": "get_course_content", "search": "search_course", "syllabus": "get_syllabus",
        "announcements": "get_announcements", "discussions": "get_discussions",
        "transcript": "get_video_transcript",
    }),
    "files": ("Read course files and attachments, download or sync files, and track saved files.", {
        "get": "download_file", "assignment_attachments": "get_assignment_files",
        "announcement_attachments": "get_announcement_files", "sync": "download_course_files",
        "unsaved": "get_whats_new", "mark_saved": "mark_course_files_saved",
    }),
    "people": ("Course staff, classmates, email addresses and groups.", {
        "roster": "get_roster", "emails": "get_classlist_emails", "my_groups": "get_my_groups",
        "available_groups": "get_available_groups",
    }),
    "submissions": ("Assignment folders and staff access to submissions, feedback and submitted files.", {
        "folders": "get_dropbox_folders", "list": "get_dropbox_submissions",
        "feedback": "get_dropbox_feedback", "download": "download_dropbox_submission_file",
    }),
    "session": ("Check bridge configuration, explicitly sign in, or sign out when requested.", {
        "status": "get_server_info", "sign_in": "sign_in", "sign_out": "sign_out",
    }),
}

ACTION_FIELDS = {
    "get_assignment_rubric": ("courseId folderId", "includeOutcome"),
    "get_dropbox_submissions": ("courseId folderId", "activeOnly ignoreFeedback limit userId"),
    "sign_in": ("", ""),
}

class Kind(Enum):
    ID = "id"
    TEXT = "text"
    FLAG = "flag"
    NUMBER = "number"


FIELDS = {
    "courseId": ("Course org unit ID", Kind.ID),
    "includeOutcome": ("Include your released outcome with the rubric. Defaults to true.", Kind.FLAG),
    "folderId": ("Assignment folder ID", Kind.ID),
    "forumId": ("Discussion forum ID", Kind.ID),
    "topicId": ("Content or discussion topic ID", Kind.ID),
    "moduleId": ("Content module ID", Kind.ID),
    "newsId": ("Announcement ID", Kind.ID),
    "fileId": ("Attachment or submission file ID", Kind.ID),
    "userId": ("User or group ID", Kind.ID),
    "entityId": ("User or group ID", Kind.ID),
    "submissionId": ("Individual submission ID", Kind.ID),
    "daysAhead": ("Number of days from today", Kind.NUMBER, 1, 365),
    "reminderMinutesBefore": ("Display reminder in minutes before each deadline", Kind.NUMBER, 0, 40320),
    "downloadPath": ("Existing absolute directory under the user's Brightspace download root on the Hermes host", Kind.TEXT),
    "syncFolder": ("An existing local folder under the user's Brightspace download root", Kind.TEXT),
    "coursePath": ("Course file path or same-tenant course file link", Kind.TEXT),
    "activeOnly": ("Filter to active courses or submissions without published graded feedback", Kind.FLAG),
    "from": ("Start date and time in ISO 8601", Kind.TEXT),
    "to": ("End date and time in ISO 8601", Kind.TEXT),
    "modifiedSince": ("Filter to items changed since this ISO 8601 datetime", Kind.TEXT),
    "includeGenerated": ("Include events automatically generated from course activity", Kind.FLAG),
    "extractText": ("Extract the selected file as text", Kind.FLAG),
    "maxChars": ("Maximum returned text characters", Kind.NUMBER, 1, 100000),
    "count": ("Maximum announcements to return", Kind.NUMBER, 1, 50),
    "offset": ("Resume at this announcement or character offset", Kind.NUMBER, 0, 10000000),
    "typeFilter": ("Filter course content by type", ["all", "file", "link", "html", "video"]),
    "moduleTitle": ("Match module titles containing this phrase", Kind.TEXT),
    "maxDepth": ("Maximum depth from the root module", Kind.NUMBER, 1, 10),
    "query": ("Keyword search query", Kind.TEXT),
    "limit": ("Maximum rows to return", Kind.NUMBER, 1, 1000),
    "videoUrl": ("Direct video page URL", Kind.TEXT),
    "source": ("Specify the file source for a folderId", ["submission", "assignmentAttachment"]),
    "customFilename": ("Name including extension for one saved file", Kind.TEXT),
    "existing": ("How to handle existing files", ["skip", "replace", "keep_both"]),
    "dryRun": ("List planned files without saving them", Kind.FLAG),
    "maxFiles": ("Maximum number of files saved in one run", Kind.NUMBER, 1, 5000),
    "maxMinutes": ("Maximum requested duration in minutes", Kind.NUMBER, 1, 120),
    "maxTotalMB": ("Maximum total saved MiB", Kind.NUMBER, 1, 1048576),
    "includeSubmissions": ("Include own submitted files and released feedback", Kind.FLAG),
    "includeAssignmentFiles": ("Include handouts attached to assignments", Kind.FLAG),
    "includeAnnouncementFiles": ("Include announcement attachments", Kind.FLAG),
    "everything": ("Include all optional file sources", Kind.FLAG),
    "topics": ("Topics to mark as saved, optionally with existing absolute file paths", [{
        "type": "object", "properties": {"topicId": {"type": "integer", "minimum": 1},
                                         "path": {"type": "string"}}, "required": ["topicId"],
        "additionalProperties": False,
    }]),
    "allUnsaved": ("Mark all currently unsaved topics when explicitly requested", Kind.FLAG),
    "unmarkTopicIds": ("Topic IDs to forget from the saved list", [{"type": "integer", "minimum": 1}]),
    "includeStudents": ("Include students as well as course staff", Kind.FLAG),
    "searchTerm": ("Match part of the person's name", Kind.TEXT),
    "includeOlder": ("Include older and undated courses when listing across all courses", Kind.FLAG),
    "ignoreFeedback": ("Omit feedback in staff submission listings", Kind.FLAG),
    "entityType": ("Whether feedback refers to a person or a group", ["user", "group"]),
    "scope": ("Clear the local session or also ask Brightspace to end its server session",
              ["this_computer", "everywhere"]),
}


def property_schema(name):
    description, kind, *bounds = FIELDS[name]
    schema = {"description": description}
    if isinstance(kind, list):
        if isinstance(kind[0], dict):
            return {**schema, "type": "array", "items": kind[0], "maxItems": 1000}
        return {**schema, "type": "string", "enum": kind}
    if kind is Kind.ID:
        return {**schema, "type": "integer", "minimum": 1}
    if kind is Kind.NUMBER:
        minimum, maximum = bounds
        return {**schema, "type": "integer", "minimum": minimum, "maximum": maximum}
    return {**schema, "type": "boolean" if kind is Kind.FLAG else "string"}


def fields_for(operation):
    required, optional = ACTION_FIELDS.get(operation, TOOLS[operation][1:])
    return required.split(), optional.split()


def handler_for(ctx, actions):
    def handle(args, **context):
        args = {**args}
        action = args.pop("action", "")
        operation = actions.get(action)
        if not operation:
            return json.dumps({"error": "Choose an action for this Brightspace tool.", "kind": "invalid_input"})
        required, optional = fields_for(operation)
        missing = set(required) - args.keys()
        invalid = args.keys() - set(required) - set(optional)
        if missing or invalid:
            return json.dumps({"error": "Check the arguments for the selected action.", "kind": "invalid_input",
                               "missing": sorted(missing), "unexpected": sorted(invalid)})
        if operation == "get_assignment_rubric":
            if args.pop("includeOutcome", True):
                args["assignmentId"] = args.pop("folderId")
            else:
                operation = "get_rubrics_for_object"
        if operation == "get_dropbox_submissions" and "userId" in args:
            operation = "get_dropbox_user_submissions"
            args.pop("activeOnly", None)
            args.pop("limit", None)
        return run(ctx, operation, args, **context)
    return handle


def register(ctx):
    for group, (description, actions) in GROUPS.items():
        name = "brightspace_" + group
        fields = {}
        action_help = []
        for action, operation in actions.items():
            required, optional = fields_for(operation)
            fields.update({field: property_schema(field) for field in (*required, *optional)})
            action_description = TOOLS[operation][0]
            if operation == "get_dropbox_submissions":
                action_description += " Pass userId to read an individual user or group."
            if operation == "sign_in":
                action_description += " Use only if the user explicitly requests sign-in."
            if required:
                action_description += " Required fields are " + ", ".join(required) + "."
            action_help.append(f"{action} — {action_description}")
        description += " " + MFA_GUIDANCE.strip()
        ctx.register_tool(
            name=name, toolset="brightspace", description=description,
            schema={"name": name, "description": description, "parameters": {
                "type": "object", "required": ["action"], "additionalProperties": False,
                "properties": {"action": {"type": "string", "enum": list(actions),
                                          "description": " ".join(action_help)}, **fields},
            }},
            handler=handler_for(ctx, actions),
        )
