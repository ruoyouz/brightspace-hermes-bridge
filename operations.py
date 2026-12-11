"""Brightspace operations shared by the registered tools."""

import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlencode, urljoin, urlsplit

if __package__:
    from .bridge_files import DestinationDenied, OutputPaths, atomic_json, calendar_file, content_size, extract, file_name, markup, safe_name, save_file, text_of
else:
    from bridge_files import DestinationDenied, OutputPaths, atomic_json, calendar_file, content_size, extract, file_name, markup, safe_name, save_file, text_of


TOOLS = {
    "get_my_courses": ("List enrolled courses and their access dates.", "", "activeOnly"),
    "get_my_grades": ("Read released grades for one course or all courses.", "", "courseId"),
    "get_upcoming_due_dates": ("Find upcoming assignment, quiz, discussion and calendar deadlines.", "", "courseId daysAhead"),
    "export_due_dates_calendar": ("Save unfinished course deadlines to an iCalendar file.", "", "courseId daysAhead reminderMinutesBefore downloadPath"),
    "get_calendar_events": ("Read course calendar events in a date range.", "", "courseId from to includeGenerated"),
    "get_assignments": ("List assignments, quizzes, own submissions, released feedback and attempt status.", "", "courseId"),
    "get_assignment_rubric": ("Read an assignment rubric and any released personal rubric outcome.", "courseId assignmentId", ""),
    "get_assignment_files": ("List assignment attachments or extract text from a specific attachment.", "courseId", "folderId fileId extractText maxChars"),
    "get_rubrics_for_object": ("Read assignment rubric criteria and levels.", "courseId folderId", ""),
    "get_announcements": ("Read recent announcements and their attachments.", "", "courseId count offset modifiedSince"),
    "get_announcement_files": ("List announcement attachments or read one as text.", "courseId", "newsId fileId extractText maxChars"),
    "get_discussions": ("Read discussion forums, topics, and posts.", "courseId", "forumId topicId"),
    "get_course_content": ("Read the course module tree and topics.", "courseId", "typeFilter moduleTitle maxDepth modifiedSince"),
    "search_course": ("Search course content, announcements, and discussions.", "courseId query", "limit"),
    "get_syllabus": ("Read the course overview and syllabus, or save its attachment.", "courseId", "downloadPath"),
    "get_video_transcript": ("Read available caption or transcript text for a course video.", "", "courseId topicId videoUrl offset maxChars"),
    "download_file": ("Read or save a content file, attachment, or your own submitted file.", "courseId", "topicId folderId fileId newsId coursePath source downloadPath customFilename maxChars"),
    "download_course_files": ("Save course files in module folders. Use the destination the user chose.", "courseId downloadPath",
                              "existing moduleId dryRun maxFiles maxMinutes maxTotalMB includeSubmissions includeAssignmentFiles includeAnnouncementFiles everything"),
    "get_whats_new": ("List content file topics without a saved copy.", "courseId", "moduleId syncFolder"),
    "mark_course_files_saved": ("Update the local saved-file ledger when the user asks.", "courseId", "topics allUnsaved unmarkTopicIds"),
    "get_roster": ("List course instructors and TAs, with students on request.", "courseId", "includeStudents searchTerm limit"),
    "get_classlist_emails": ("List email addresses published in the course classlist.", "courseId", ""),
    "get_my_groups": ("List your groups and available member information.", "courseId", ""),
    "get_available_groups": ("List open self-enrollment groups and remaining places.", "", "courseId includeOlder"),
    "get_dropbox_folders": ("List assignment folders and their metadata.", "courseId", ""),
    "get_dropbox_submissions": ("List the submissions and feedback status visible to course staff.", "courseId folderId", "activeOnly ignoreFeedback limit"),
    "get_dropbox_user_submissions": ("Read submissions for one student or group as course staff.", "courseId folderId userId", "ignoreFeedback"),
    "get_dropbox_feedback": ("Read your released assignment feedback or, for course staff, feedback for one user or group.", "courseId folderId", "entityType entityId"),
    "download_dropbox_submission_file": ("Save a student's submitted file when staff permissions allow it.", "courseId folderId submissionId fileId downloadPath", "customFilename"),
    "sign_in": ("Start or resume Brightspace sign-in.", "", "visible"),
    "sign_out": ("Sign out of Brightspace only when the user asks.", "", "scope"),
    "get_server_info": ("Show bridge version and cookie settings without opening the browser.", "", ""),
}


class Problem(Exception):
    def __init__(self, message, kind="invalid_input", **fields):
        super().__init__(message)
        self.result = {"error": message, "kind": kind, **fields}


def array(data, *extra):
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("Items", "Objects", *extra):
            if isinstance(data.get(key), list):
                return data[key]
    raise Problem("Brightspace did not return the expected collection.", "unreadable")


def time_of(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
    except (AttributeError, TypeError, ValueError):
        return None


def moment():
    return datetime.now(timezone.utc)


def field_id(row):
    fields = ("Id", "ID", "FolderId", "TopicId", "ModuleId", "QuizId", "FileId", "GroupId", "SubmissionId", "CalendarEventId", "EventId")
    return next((row[key] for key in fields if row.get(key) is not None), None)


def label(row):
    return row.get("Title") or row.get("Name") or row.get("FileName") or "Untitled"


def same(left, right):
    return left is not None and right is not None and str(left) == str(right)


def submission_rows(data):
    rows = array(data, "Submissions", "Entities")
    for entity in rows:
        if isinstance(entity.get("Submissions"), list):
            for row in entity["Submissions"]:
                yield {**row, "Entity": entity.get("Entity"), "Feedback": entity.get("Feedback") or row.get("Feedback")}
        elif entity.get("SubmissionDate") or entity.get("SubmittedDate") or entity.get("Files"):
            yield entity


def published_feedback(row):
    feedback = row.get("Feedback")
    if isinstance(feedback, dict) and feedback.get("IsGraded") is not False:
        return {key: value for key, value in feedback.items() if "private" not in key.lower()}
    return None


class CourseTools:
    def __init__(self, browser, args):
        self.b = browser
        self.args = args
        self.outputs = OutputPaths(browser.cfg.get("download_root"))
        self.cid = args.get("courseId")
        self.errors = []
        self.cache = {}

    def read(self, path, cid=None, product="le", **kwargs):
        course = cid if cid is not None else self.cid
        return self.b.api(product, f"/{course}{path}" if course is not None else path, **kwargs)

    def collect(self, path, cid=None, product="le", global_route=False, extra=()):
        out, visited = [], set()
        while path and path not in visited:
            visited.add(path)
            payload = self.b.api(product, path) if global_route else self.read(path, cid, product)
            out.extend(array(payload, *extra))
            if isinstance(payload, list):
                break
            paging = payload.get("PagingInfo") or {}
            next_link = payload.get("Next") or paging.get("Next")
            if next_link:
                parsed = urlsplit(next_link)
                old_path = path.split("?")[0]
                if (parsed.netloc and f"{parsed.scheme}://{parsed.netloc}" != self.b.base) or (
                    parsed.path and parsed.path != old_path and not parsed.path.endswith(old_path)
                ):
                    raise Problem("Brightspace returned an unexpected pagination URL.", "unreadable")
                path = old_path + ("?" + parsed.query if parsed.query else "")
            elif paging.get("HasMoreItems") and paging.get("Bookmark") is not None:
                original, _, query = path.partition("?")
                params = {**parse_qs(query), "bookmark": str(paging["Bookmark"])}
                path = original + "?" + urlencode(params, doseq=True)
            elif paging.get("HasMoreItems"):
                raise Problem("Brightspace did not supply a cursor for the remaining results.", "incomplete")
            else:
                break
            if path in visited:
                raise Problem("Brightspace repeated a page cursor.", "incomplete")
        return out

    def attempt(self, source, call, default=None, absent=(), course=None):
        try:
            return call()
        except Problem as exc:
            if exc.result.get("status") not in absent:
                if exc.result["kind"] in {"session_expired", "timeout"}:
                    raise
                self.errors.append({**exc.result, "source": source, "courseId": course or self.cid})
            return default

    def result(self, **fields):
        if self.errors:
            return {**fields, "complete": False, "unavailable": self.errors}
        return {**fields, "complete": True}

    def courses(self):
        if "courses" not in self.cache:
            active = self.args.get("activeOnly", self.b.cfg["active_only"])
            rows = self.collect("/enrollments/myenrollments/?orgUnitTypeId=3", product="lp", global_route=True)
            courses = []
            for row in rows:
                unit, access = row.get("OrgUnit") or {}, row.get("Access") or {}
                if not unit.get("Id") or (active and access.get("IsActive") is False):
                    continue
                courses.append({
                    "id": unit["Id"], "name": label(unit), "code": unit.get("Code"),
                    "role": row.get("Role") or row.get("RoleName"), "isActive": access.get("IsActive"),
                    "canAccess": access.get("CanAccess"), "startDate": access.get("StartDate"),
                    "endDate": access.get("EndDate"), "lastAccessed": row.get("LastAccessed"),
                })
            self.cache["courses"] = courses
        return self.cache["courses"]

    def selected(self):
        return [{"id": self.cid, "name": f"Course {self.cid}"}] if self.cid else self.courses()

    def get_my_courses(self):
        return self.result(courses=self.courses())

    def get_my_grades(self):
        courses = []
        for course in self.selected():
            key = course["id"]
            grades = self.attempt("grades", lambda: self.collect("/grades/values/myGradeValues/", key), course=key)
            courses.append({**course, "grades": grades,
                            "gradeUrl": f"{self.b.base}/d2l/lms/grades/my_grades/main.d2l?ou={key}"})
        return self.result(courses=courses)

    def folders(self, cid=None):
        return self.collect("/dropbox/folders/", cid, extra=("Folders",))

    def quizzes(self, cid):
        return [row for row in self.collect("/quizzes/", cid) if row.get("IsActive") is not False]

    def news(self, cid=None):
        return self.collect("/news/", cid)

    def forums(self, cid):
        return self.collect("/discussions/forums/", cid)

    def topics(self, cid, forum):
        return self.collect(f"/discussions/forums/{forum}/topics/", cid)

    def own_submissions(self, cid, folder):
        data = self.read(f"/dropbox/folders/{folder}/submissions/mysubmissions/", cid)
        rows = array(data, "Submissions", "Entities")
        if any("Submissions" not in row and not any(row.get(key) for key in ("SubmissionDate", "SubmittedDate", "Files"))
               for row in rows):
            raise Problem("Brightspace did not expose the submission list.", "unreadable")
        return sorted(submission_rows(rows), key=lambda row: row.get("SubmissionDate") or row.get("SubmittedDate") or "",
                      reverse=True)

    def attempts(self, cid, quiz):
        return self.collect(f"/quizzes/{quiz}/attempts/", cid)

    def get_assignments(self):
        courses = []
        for course in self.selected():
            cid = course["id"]
            folders = self.attempt("assignments", lambda: self.folders(cid), [], (404,), cid)
            quizzes = self.attempt("quizzes", lambda: self.quizzes(cid), [], (404,), cid)
            rows = []
            for folder in folders:
                number = field_id(folder)
                submissions = self.attempt("submission history", lambda: self.own_submissions(cid, number), course=cid)
                feedback = next((published_feedback(row) for row in submissions or [] if published_feedback(row)), None)
                if submissions and feedback is None:
                    raw = self.attempt("assignment feedback", lambda: self.read(
                        f"/dropbox/folders/{number}/feedback/myFeedback/", cid), absent=(403, 404), course=cid)
                    feedback = published_feedback({"Feedback": raw})
                rows.append({"type": "assignment", "id": number, "title": label(folder), "folder": folder,
                             "submissions": submissions, "feedback": feedback,
                             "submissionStatus": "unknown" if submissions is None else
                             ("submitted" if submissions else "not_submitted")})
            for quiz in quizzes:
                number = field_id(quiz)
                attempts = self.attempt("quiz attempts", lambda: self.attempts(cid, number), course=cid)
                rows.append({"type": "quiz", "id": number, "title": label(quiz), "quiz": quiz, "attempts": attempts,
                             "attemptStatus": "unknown" if attempts is None else "known"})
            grades = self.attempt("grade items", lambda: self.collect("/grades/", cid), [], (403, 404), cid)
            linked = {str(item.get("GradeItemId")) for item in [*folders, *quizzes]}
            rows.extend({"type": "gradeOnly", "id": field_id(grade), "title": label(grade), "grade": grade}
                        for grade in grades if grade.get("GradeType") in {"Numeric", "PassFail", "SelectBox", "Text"}
                        and str(field_id(grade)) not in linked and not grade.get("IsHidden"))
            courses.append({**course, "assignments": rows})
        return self.result(courses=courses)

    def events(self, cid, start, end):
        params = urlencode({
            "startDateTime": start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "endDateTime": end.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        })
        rows = self.collect("/calendar/events/myEvents/?" + params, cid)
        events = []
        for event in rows:
            when = time_of(event.get("StartDateTime") or event.get("StartDate") or event.get("Start"))
            if not when or when < start or when > end:
                continue
            entity = event.get("AssociatedEntity") or {}
            entity_id = entity.get("EntityId") or event.get("AssociatedEntityId")
            entity_type = entity.get("EntityType") or event.get("AssociatedEntityType")
            events.append({"id": field_id(event), "title": label(event), "start": when.isoformat(),
                           "url": self.b.base + f"/d2l/le/calendar/{cid}/event/{field_id(event)}/view",
                           "end": event.get("EndDateTime") or event.get("EndDate"), "location": event.get("Location"),
                           "description": text_of(event.get("Description")), "generatedFrom": entity_type,
                           "associatedId": entity_id})
        return events

    def get_calendar_events(self):
        start, end = time_of(self.args.get("from")), time_of(self.args.get("to"))
        if ("from" in self.args and start is None) or ("to" in self.args and end is None):
            raise Problem("Use ISO 8601 dates for the calendar window.")
        start = start or moment()
        end = end or start + timedelta(days=7)
        if end < start:
            raise Problem("The end of the window must be after its start.")
        events = []
        for course in self.selected():
            rows = self.attempt("calendar", lambda: self.events(course["id"], start, end), [], course=course["id"])
            events.extend({**row, "courseId": course["id"], "courseName": course["name"]} for row in rows
                          if self.args.get("includeGenerated") or not row["generatedFrom"])
        return self.result(events=sorted(events, key=lambda row: row["start"]))

    def deadlines(self, export=False):
        start = moment()
        days = min(self.args.get("daysAhead", 30 if export else 7), 365 if export else 90)
        end = start + timedelta(days=days)
        items = []
        skipped = []
        for course in self.selected():
            cid = course["id"]
            folders = self.attempt("assignments", lambda: self.folders(cid), [], (404,), cid)
            quizzes = self.attempt("quizzes", lambda: self.quizzes(cid), [], (404,), cid)
            forums = self.attempt("discussions", lambda: self.forums(cid), [], (404,), cid)
            discussions = [item for forum in forums for item in self.attempt(
                "discussion topics", lambda: self.topics(cid, forum.get("ForumId")), [], (404,), cid)]
            events = [] if export else self.attempt("calendar", lambda: self.events(cid, start, end), [], course=cid)
            associated = {
                "dropbox": {str(field_id(row)) for row in folders},
                "quiz": {str(field_id(row)) for row in quizzes},
                "discussion": {str(field_id(row)) for row in discussions},
            }
            for kind, rows in (("assignment", folders), ("quiz", quizzes), ("discussion", discussions), ("event", events)):
                for row in rows:
                    avail = row.get("Availability") or {}
                    due = row.get("DueDate") or ((row.get("EndDate") or avail.get("EndDate"))
                                                if kind in {"assignment", "quiz"} else row.get("start"))
                    when, key = time_of(due), field_id(row) or row.get("id")
                    if due and when is None:
                        self.errors.append({"courseId": cid, "source": kind, "kind": "unreadable_due_date"})
                    if not when or not start <= when <= end or key is None:
                        continue
                    if kind == "event" and any(name in str(row.get("generatedFrom")).casefold()
                                                and str(row.get("associatedId")) in keys
                                                for name, keys in associated.items()):
                        continue
                    url = {
                        "assignment": f"/d2l/lms/dropbox/user/folder_submit_files.d2l?ou={cid}&db={key}",
                        "quiz": f"/d2l/lms/quizzing/user/quiz_summary.d2l?ou={cid}&qi={key}",
                        "discussion": f"/d2l/le/{cid}/discussions/topics/{key}/View",
                    }.get(kind)
                    item = {"type": kind, "courseId": cid, "courseName": course["name"], "id": key,
                            "title": label(row) if kind != "event" else row["title"], "date": when,
                            "dueDate": when.isoformat(), "url": self.b.base + url if url else row.get("url")}
                    if export:
                        done = False
                        if kind == "assignment":
                            rows_read = self.attempt("submission history", lambda: self.own_submissions(cid, key), course=cid)
                            done = bool(rows_read) if rows_read is not None else "unknown"
                        elif kind == "quiz":
                            attempts = self.attempt("quiz attempts", lambda: self.attempts(cid, key), course=cid)
                            done = (any(row.get("CompletionDate") or row.get("CompletedDate") or row.get("IsCompleted")
                                        or row.get("TimeCompleted") for row in attempts)
                                    if attempts is not None else "unknown")
                        elif kind == "discussion":
                            done = "notChecked"
                        item["done"] = done
                        if done is True:
                            skipped.append({k: v for k, v in item.items() if k != "date"})
                            continue
                    items.append(item)
        unique = {}
        for item in sorted(items, key=lambda row: row["date"]):
            unique.setdefault((item["courseId"], item["type"], item["id"]), item)
        return list(unique.values()), skipped

    def get_upcoming_due_dates(self):
        items, _ = self.deadlines()
        return self.result(items=[{key: value for key, value in row.items() if key != "date"} for row in items])

    def export_due_dates_calendar(self):
        folder = self.outputs.destination(self.args.get("downloadPath"))
        items, skipped = self.deadlines(export=True)
        complete = not self.errors
        filename = "brightspace-due-dates" + (f"-course-{self.cid}" if self.cid else "") + ("" if complete else "-partial")
        path = calendar_file(self.outputs, folder, filename, items, urlsplit(self.b.base).hostname, complete,
                             self.args.get("reminderMinutesBefore")) if items else None
        return self.result(exported=path is not None, path=path, eventCount=len(items), skippedAlreadyDone=skipped,
                           items=[{key: value for key, value in row.items() if key != "date"} for row in items])

    def get_dropbox_folders(self):
        folders = self.attempt("assignments", self.folders, [], (404,))
        return self.result(courseId=self.cid, folders=folders)

    def rubrics(self, folder, personal=False):
        data = self.read(f"/dropbox/folders/{folder}")
        rubrics = (data.get("Assessment") or {}).get("Rubrics") or data.get("Rubrics")
        if not rubrics:
            rubrics = self.attempt("rubrics", lambda: self.collect(f"/rubrics?objectType=Dropbox&objectId={folder}"),
                                   [], (404,), self.cid)
        feedback = self.attempt("rubric outcome", lambda: self.read(
            f"/dropbox/folders/{folder}/feedback/myFeedback/"), absent=(403, 404)) if personal else None
        return self.result(courseId=self.cid, folderId=folder, rubrics=rubrics,
                           outcome=published_feedback({"Feedback": feedback}))

    def get_assignment_rubric(self):
        return self.rubrics(self.args["assignmentId"], personal=True)

    def get_rubrics_for_object(self):
        return self.rubrics(self.args["folderId"])

    def get_announcements(self):
        rows = []
        since = time_of(self.args.get("modifiedSince"))
        for course in self.selected():
            source = self.attempt("announcements", lambda: self.news(course["id"]), [], course=course["id"])
            for row in source:
                written = time_of(row.get("LastModifiedDate") or row.get("LastModified") or row.get("StartDate"))
                if since and (not written or written < since):
                    continue
                rows.append({**row, "id": field_id(row), "courseId": course["id"], "courseName": course["name"],
                             "title": label(row), "body": text_of(row.get("Body")), "lastModified": written.isoformat() if written else None})
        rows.sort(key=lambda row: row["lastModified"] or "", reverse=True)
        offset = self.args.get("offset", 0)
        end = offset + self.args.get("count", 10)
        return self.result(announcements=rows[offset:end], pagination={"nextOffset": end if end < len(rows) else None,
                                                                     "truncated": end < len(rows)})

    def discussion_tree(self, posts=False):
        forum_id, topic_id = self.args.get("forumId"), self.args.get("topicId")
        if topic_id and not forum_id:
            raise Problem("A discussion topic requires its forum ID.")
        forums = [self.read(f"/discussions/forums/{forum_id}")] if forum_id else self.forums(self.cid)
        output = []
        for forum in forums:
            key = forum.get("ForumId") or field_id(forum)
            topics = [self.read(f"/discussions/forums/{key}/topics/{topic_id}")] if topic_id else self.attempt(
                "discussion topics", lambda: self.topics(self.cid, key))
            if topics is not None:
                topics = [{**row, "description": text_of(row.get("Description"))} for row in topics]
                if posts:
                    for row in topics:
                        number = row.get("TopicId") or field_id(row)
                        history = self.attempt("discussion posts", lambda: self.collect(
                            f"/discussions/forums/{key}/topics/{number}/posts/"))
                        row["posts"] = sorted(history, key=lambda post: post.get("DatePosted") or "", reverse=True)[:50] if history is not None else None
            output.append({**forum, "description": text_of(forum.get("Description")), "topics": topics})
        return output

    def get_discussions(self):
        return self.result(courseId=self.cid, forums=self.discussion_tree(posts=bool(self.args.get("forumId"))))

    def get_roster(self):
        rows = self.collect("/classlist/paged/")
        term = self.args.get("searchTerm", "").casefold()
        roles = re.compile(r"\b(instructor|professor|lecturer|coordinator|grader|ta|teaching assistant)\b", re.I)
        matches = [row for row in rows if
                   (self.args.get("includeStudents") or roles.search(row.get("ClasslistRoleDisplayName") or row.get("RoleName") or ""))
                   and term in (row.get("DisplayName") or " ".join(
                       (row.get("FirstName") or "", row.get("LastName") or ""))).casefold()]
        limit = self.args.get("limit", 100)
        return self.result(courseId=self.cid, roster=matches[:limit], total=len(matches), truncated=len(matches) > limit)

    def get_classlist_emails(self):
        rows = self.collect("/classlist/paged/")
        return self.result(courseId=self.cid, emails=[
            {"name": row.get("DisplayName"), "email": row.get("Email"), "role": row.get("ClasslistRoleDisplayName")}
            for row in rows if row.get("Email")
        ])

    def group_categories(self, cid):
        return self.collect("/groupcategories/", cid, "lp")

    def groups(self, cid, category):
        return self.collect(f"/groupcategories/{category}/groups/", cid, "lp")

    def get_my_groups(self):
        me = self.b.whoami().get("Identifier")
        roster = None
        output = []
        categories = self.attempt("group categories", lambda: self.group_categories(self.cid), [])
        for category in categories:
            key = category.get("GroupCategoryId") or field_id(category)
            for group in self.attempt("groups", lambda: self.groups(self.cid, key), []):
                members = group.get("Enrollments")
                if members is None:
                    self.errors.append({"kind": "membership_unavailable", "categoryId": key, "groupId": field_id(group)})
                    continue
                if not any(same(me, member) for member in members):
                    continue
                if roster is None:
                    roster = self.attempt("classlist", lambda: self.collect("/classlist/paged/"), [])
                names = {str(row.get("Identifier")): row.get("DisplayName") for row in roster}
                output.append({**group, "category": label(category), "members": [
                    {"id": member, "name": names.get(str(member))} for member in members
                ]})
        return self.result(courseId=self.cid, groups=output)

    def get_available_groups(self):
        me = self.b.whoami().get("Identifier")
        current = moment()
        results = []
        for course in self.selected():
            started = time_of(course.get("startDate"))
            if not (self.cid or self.args.get("includeOlder")) and (not started or started < current - timedelta(days=365)):
                continue
            cid = course["id"]
            categories = self.attempt("group categories", lambda: self.group_categories(cid), [], course=cid)
            choices = []
            for category in categories:
                mode = category.get("EnrollmentStyle")
                start, end = (time_of(category.get(key)) for key in ("SelfEnrollmentStartDate", "SelfEnrollmentExpiryDate"))
                if (mode not in {3, 4, 5, "NumberOfGroupsSelfEnrollment", "GroupsOfNumSelfEnrollment",
                                 "NumberOfGroupsOfNumSelfEnrollment"} or (start and start > current) or (end and end < current)):
                    continue
                key = category.get("GroupCategoryId") or field_id(category)
                groups = self.attempt("groups", lambda: self.groups(cid, key), [], course=cid)
                if any(same(me, member) for group in groups for member in group.get("Enrollments") or []):
                    continue
                cap = category.get("MaxUsersPerGroup") or category.get("MaxUsersPerGroupLimit")
                for group in groups:
                    members = group.get("Enrollments")
                    available = cap - len(members) if cap and members is not None else None
                    if members is None:
                        self.errors.append({"kind": "membership_unavailable", "courseId": cid, "categoryId": key})
                    if available is None or available > 0:
                        choices.append({**group, "category": label(category), "remainingPlaces": available,
                                        "signUpCloses": end.isoformat() if end else None})
            if choices:
                results.append({**course, "groups": choices})
        return self.result(courses=results)

    def staff_entities(self):
        return self.collect(f"/dropbox/folders/{self.args['folderId']}/submissions/", extra=("Entities", "Submissions"))

    def entity_feedback(self, kind, key):
        return self.read(f"/dropbox/folders/{self.args['folderId']}/feedback/{kind}/{key}")

    def folder_entity_type(self):
        folder = self.read(f"/dropbox/folders/{self.args['folderId']}")
        return "group" if folder.get("GroupTypeId") or folder.get("DropboxType") in ("Group", 2) else "user"

    def get_dropbox_submissions(self):
        rows = self.staff_entities()
        output = []
        active = self.args.get("activeOnly")
        ignore = self.args.get("ignoreFeedback")
        limit = self.args.get("limit", 100)
        kind = self.folder_entity_type() if active else None
        for row in rows:
            if active:
                entity = row.get("Entity") or {}
                key = field_id(entity) or entity.get("Identifier") or row.get("UserId") or row.get("GroupId")
                feedback = row.get("Feedback") or (self.attempt(
                    "feedback", lambda: self.entity_feedback(kind, key), absent=(404,)
                ) if key else None)
                if feedback and feedback.get("IsGraded") is True and feedback.get("Score") is not None:
                    continue
            output.append({key: value for key, value in row.items() if not (ignore and key == "Feedback")})
        return self.result(submissions=output[:limit], total=len(output), truncated=len(output) > limit)

    def get_dropbox_user_submissions(self):
        folder, user = self.args["folderId"], self.args["userId"]
        kind = self.folder_entity_type()
        key = "groups" if kind == "group" else "users"
        submissions = self.read(f"/dropbox/folders/{folder}/submissions/{key}/{user}")
        result = {"submissions": submissions}
        if not self.args.get("ignoreFeedback"):
            result["feedback"] = self.attempt("feedback", lambda: self.entity_feedback(kind, user), absent=(404,))
        return self.result(**result)

    def get_dropbox_feedback(self):
        kind = self.args.get("entityType")
        key = self.args.get("entityId")
        if bool(kind) != bool(key):
            raise Problem("Provide both the entity type and ID, or omit both to read your own feedback.")
        if key is None:
            kind, key = "user", self.b.whoami().get("Identifier")
            if key is None:
                raise Problem("Brightspace did not identify the signed-in user.", "unreadable")
        feedback = self.attempt("feedback", lambda: self.entity_feedback(kind, key), absent=(404,))
        return self.result(feedback=published_feedback({"Feedback": feedback}) if "entityId" not in self.args else feedback)

    def content_tree(self):
        if "tree" not in self.cache:
            source = self.attempt("course table of contents", lambda: self.read("/content/toc"),
                                  absent=(400, 403, 404))
            if source is not None:
                self.cache["tree"] = self.modules(array(source, "Modules"))
            else:
                self.cache["tree"] = self.modules(self.collect("/content/root/"), load=True)
        return self.cache["tree"]

    def modules(self, source, path=(), load=False, depth=0):
        if depth >= 30:
            self.errors.append({"source": "content", "kind": "depth_limit", "courseId": self.cid})
            return []
        result = []
        for row in source:
            key = field_id(row)
            folder = (*path, label(row))
            topic_rows, module_rows = row.get("Topics") or [], row.get("Modules") or []
            if load:
                children = self.attempt("module children", lambda: self.collect(f"/content/modules/{key}/structure/"))
                if children is None:
                    result.append({"id": key, "title": label(row), "path": list(folder), "children": None})
                    continue
                topic_rows = [item for item in children if item.get("Type") != 0 and "ModuleId" not in item]
                module_rows = [item for item in children if item.get("Type") == 0 or "ModuleId" in item]
            description = markup(row.get("Description"))
            result.append({
                "id": key, "type": "module", "title": label(row), "path": list(folder),
                "description": description.text, "courseFiles": [link for link in description.links if
                    "/content/enforced/" in link or "type=coursefile" in link.lower()],
                "lastModified": row.get("LastModifiedDate") or row.get("LastModified"),
                "children": [*(self.topic(topic, folder) for topic in topic_rows),
                             *self.modules(module_rows, folder, load, depth + 1)],
            })
        return result

    def topic(self, source, path):
        key = field_id(source)
        url = source.get("Url") or ""
        extension = Path(urlsplit(url).path).suffix.lower()
        kind = "link"
        if extension in {".htm", ".html"}:
            kind = "html"
        elif source.get("TypeIdentifier") == "ContentService" or re.search(
                r"youtube|youtu\.be|kaltura|panopto|yuja|echo360|vimeo", url, re.I):
            kind = "video"
        elif "/content/enforced/" in url or (extension and source.get("Type") in (None, 1, "File")):
            kind = "file"
        return {
            "id": key, "title": label(source), "type": kind, "url": urljoin(self.b.base, url) if url else None,
            "fileName": Path(urlsplit(url).path).name or label(source), "path": list(path),
            "description": text_of(source.get("Description")), "available": source.get("IsAvailable"),
            "hidden": source.get("IsHidden") is True, "startDate": source.get("StartDate"),
            "endDate": source.get("EndDate"), "lastModified": source.get("LastModifiedDate") or source.get("LastModified"),
        }

    def filtered_content(self, rows, depth=1):
        start = time_of(self.args.get("modifiedSince"))
        kind = self.args.get("typeFilter", "all")
        maximum = self.args.get("maxDepth", 30)
        out = []
        for row in rows:
            if row.get("type") == "module" or "children" in row:
                children = row["children"]
                filtered = (self.filtered_content(children, depth + 1) if depth < maximum else [
                    item for item in self.filtered_content([x for x in children if "children" not in x], depth + 1)
                ]) if children is not None else None
                changed = time_of(row.get("lastModified"))
                if filtered or filtered is None or (kind == "all" and (not start or (changed and changed >= start))):
                    out.append({**row, "children": filtered})
            else:
                changed = time_of(row.get("lastModified"))
                if (kind == "all" or row["type"] == kind) and (not start or (changed and changed >= start)):
                    out.append(row)
        return out

    def matching_modules(self, rows, term, depth=1):
        for row in rows:
            if "children" not in row:
                continue
            if term in row["title"].casefold():
                yield row
            elif depth < self.args.get("maxDepth", 30):
                yield from self.matching_modules(row["children"] or [], term, depth + 1)

    def get_course_content(self):
        tree = self.filtered_content(self.content_tree())
        if self.args.get("moduleTitle"):
            tree = list(self.matching_modules(tree, self.args["moduleTitle"].casefold()))
        return self.result(courseId=self.cid, contentTree=tree)

    def walk(self, rows):
        for item in rows:
            yield item
            if item.get("children"):
                yield from self.walk(item["children"])

    def search_course(self):
        terms = set(re.findall(r"\w+", self.args["query"].casefold()))
        if not terms:
            raise Problem("Enter a keyword to search the course.")
        hits = []
        content = self.attempt("course content", self.content_tree, [])
        candidates = list(self.walk(content))
        candidates.extend({"type": "announcement", "id": field_id(item), "title": label(item),
                           "description": text_of(item.get("Body"))}
                          for item in self.attempt("announcements", self.news, []))
        for forum in self.attempt("discussions", self.discussion_tree, []):
            candidates.extend({"type": kind, "id": field_id(item), "title": label(item),
                               "description": text_of(item.get("description"))}
                              for kind, rows in (("forum", [forum]), ("discussion", forum["topics"] or [])) for item in rows)
        for item in candidates:
            title = sum(term in item["title"].casefold() for term in terms)
            all_matches = sum(term in (item["title"] + " " + item.get("description", "") + " " +
                                      item.get("fileName", "")).casefold() for term in terms)
            if all_matches:
                hits.append({"id": item.get("id"), "type": item.get("type"), "title": item["title"],
                             "path": item.get("path"), "score": all_matches * (len(terms) + 1) + title,
                             "snippet": item.get("description", "")[:400]})
        return self.result(results=sorted(hits, key=lambda item: item["score"], reverse=True)[:self.args.get("limit", 10)])

    def attachments(self, kind, source=None):
        field = "newsId" if kind == "announcement" else "folderId"
        key = self.args.get(field)
        file = self.args.get("fileId")
        if file and not key:
            raise Problem(f"Selecting a file also requires {field}.")
        rows = source if source is not None else (self.news() if kind == "announcement" else self.folders())
        files = []
        for row in rows:
            parent = field_id(row)
            if key and not same(parent, key):
                continue
            for attachment in row.get("Attachments") or []:
                number = field_id(attachment)
                if number is None or (file and not same(number, file)):
                    continue
                download = {"courseId": self.cid, field: parent, "fileId": number}
                if kind == "assignment":
                    download["source"] = "assignmentAttachment"
                files.append({"parent": label(row), field: parent, "fileId": number, "name": label(attachment),
                              "downloadArgs": download})
        return files

    def get_assignment_files(self):
        return self.attachment_result("assignment")

    def get_announcement_files(self):
        return self.attachment_result("announcement")

    def attachment_result(self, kind):
        files = self.attachments(kind)
        if self.args.get("fileId") and not files:
            raise Problem("Brightspace did not list that attachment.", "not_found")
        if self.args.get("fileId") and self.args.get("extractText", True):
            for entry in files:
                data = self.file_data(entry["downloadArgs"])
                try:
                    entry.update(extract(*data, self.args.get("maxChars", 12000)))
                finally:
                    data[0].unlink(missing_ok=True)
        return self.result(courseId=self.cid, files=files)

    def file_data(self, args, limit=None):
        topic, course_path, folder, news, file = (args.get(key) for key in (
            "topicId", "coursePath", "folderId", "newsId", "fileId"))
        sources = sum(value is not None for value in (topic, course_path, folder, news))
        if sources != 1 or bool(folder or news) != bool(file) or ("source" in args and not folder):
            raise Problem("Select one file source using a topic, a course file path, or a folder or announcement with a file ID.")
        fallback = f"brightspace-{file or topic or 'file'}"
        if topic:
            record = self.read(f"/content/topics/{topic}")
            url = record.get("Url") or ""
            fallback = Path(urlsplit(url).path).name or label(record)
            raw = self.read(f"/content/topics/{topic}/file", mode="file", limit=limit)
        elif course_path:
            parsed = urlsplit(urljoin(self.b.base + "/", course_path))
            query = parse_qs(parsed.query)
            if f"{parsed.scheme}://{parsed.netloc}" != self.b.base or parsed.username:
                raise Problem("Select a course file on the configured Brightspace tenant.")
            if parsed.path.startswith(f"/content/enforced/{self.cid}-") or parsed.path.startswith(f"/content/enforced/{self.cid}/"):
                path = parsed.path
                raw = self.b.fetch(path, mode="file", limit=limit)
                fallback = Path(path).name
            else:
                value = (query.get("fileId") or query.get("fileName") or query.get("file") or [course_path])[0]
                if (query.get("ou") and str(self.cid) not in query["ou"]) or ".." in unquote(value).split("/") or (
                    ":" in value or value.startswith(("/", "\\")) or "\\" in value
                ):
                    raise Problem("Use a path inside the course file area.")
                url = "/d2l/common/dialogs/quickLink/quickLink.d2l?" + urlencode({
                    "ou": self.cid, "type": "coursefile", "fileId": value,
                })
                raw = self.b.fetch(url, mode="file", limit=limit)
                fallback = Path(value).name
        elif news:
            raw = self.read(f"/news/{news}/attachments/{file}", mode="file", limit=limit)
        elif args.get("source") == "assignmentAttachment":
            raw = self.read(f"/dropbox/folders/{folder}/attachments/{file}", mode="file", limit=limit)
        else:
            submission = args.get("submissionId")
            if not submission:
                rows = self.own_submissions(self.cid, folder)
                match = next(((row, entry) for row in rows for entry in row.get("Files") or [] if
                              same(field_id(entry), file)), None)
                if not match:
                    raise Problem("The file was not found in your submissions.", "not_found")
                submission = field_id(match[0])
                fallback = label(match[1])
            raw = self.read(f"/dropbox/folders/{folder}/submissions/{submission}/files/{file}", mode="file", limit=limit)
        blob, mime, header = raw
        name = file_name(header, fallback)
        if "text/html" in mime.lower() and Path(name).suffix.lower() not in {".htm", ".html"}:
            blob.unlink(missing_ok=True)
            raise Problem("Brightspace returned a web page in place of the selected file.", "unreadable")
        return blob, name, mime

    def file_result(self, data):
        blob, name, mime = data
        try:
            name = safe_name(self.args.get("customFilename") or name)
            size = content_size(blob)
            folder = self.args.get("downloadPath")
            if folder:
                target, written = save_file(self.outputs, self.outputs.destination(folder), name, blob)
                return {"path": str(target), "fileName": target.name, "size": size, "mimeType": mime, "saved": written}
            return {"fileName": name, "size": size, "mimeType": mime,
                    **extract(blob, name, mime, self.args.get("maxChars", 12000))}
        finally:
            blob.unlink(missing_ok=True)

    def download_file(self):
        if self.args.get("downloadPath"):
            self.outputs.destination(self.args["downloadPath"])
        data = self.file_data(self.args)
        result = self.file_result(data)
        if self.args.get("topicId") and result.get("path"):
            self.record_topics({str(self.args["topicId"]): {"path": result["path"]}})
        return result

    def download_dropbox_submission_file(self):
        return self.download_file()

    def syllabus_sources(self):
        content = self.attempt("course content", self.content_tree, [])
        candidates = []
        for item in self.walk(content):
            url = item.get("url")
            if url and re.search(r"syllabus", item["title"] + " " + url, re.I):
                parsed = urlsplit(url)
                candidates.append({"title": item["title"], "url": parsed._replace(
                    query="" if parsed.netloc != urlsplit(self.b.base).netloc else parsed.query, fragment="").geturl()})
        return candidates


    def simple_syllabus(self, sources):
        trusted = []
        for source in sources:
            url = urlsplit(source["url"])
            host = url.hostname or ""
            if url.scheme == "https" and not url.username and (
                    host == "simplesyllabus.com" or host.endswith(".simplesyllabus.com")):
                trusted.append(f"https://{host}")
        if not trusted:
            return None
        course = self.attempt("course identity", lambda: self.b.api("lp", f"/courses/{self.cid}"), {})
        code = course.get("Code") or ""
        name = course.get("Name") or ""
        parsed = re.search(r"([A-Z]{2,})[ ._-]+(\d{3,}[A-Z]?)[ ._-]+([A-Z0-9]+)", code, re.I)
        parsed = parsed or re.search(r"([A-Z]{2,})\s+(\d{3,}[A-Z]?)[ -]+([A-Z0-9]+)", name, re.I)
        if not parsed:
            return {"status": "unmatched", "note": "The course does not publish a recognizable subject, number, and section."}
        provider = trusted[0]
        term = re.search(r"(?:Fall|Winter|Spring|Summer)\s+\d{4}", name, re.I)
        program = r"""async ({search, courseId, courseCode, term}) => {
            const read = async (path) => {
                const response = await fetch(path, {redirect:'error', credentials:'omit', signal:AbortSignal.timeout(10000)});
                if (!response.ok) throw Error('unavailable');
                return response.json();
            };
            const searchReply = await read('/api2/doc-library-search?' + new URLSearchParams({search,page:0,size:50}));
            const split = value => value.toUpperCase().replace(/\s+\([^)]*\)/g, '').split(/\s+/);
            const wanted = split(search);
            const matches = searchReply.items.filter(row => {
                if (row.entity_type !== 'section' || !row.title || !row.code) return false;
                const fields = split(row.title.trim());
                return fields[0] === wanted[0] && fields[1] === wanted[1] &&
                    fields[2]?.replace(/^0+(?=.)/, '') === wanted[2]?.replace(/^0+(?=.)/, '') &&
                    (!term || !row.term_name || row.term_name.toLowerCase().includes(term.toLowerCase()));
            });
            const of = row => ({title:row.title, term:row.term_name, url:location.origin + '/en-US/doc/' + encodeURIComponent(row.code)});
            if (!matches.length) return {status:'not-found'};
            if (matches.length > 6) return {status:'ambiguous', candidates:matches.slice(0, 20).map(of)};
            const docs = await Promise.all(matches.map(async row => {
                const answer = await read('/api2/doc-full-page-get?' + new URLSearchParams({code:row.code}));
                const doc = answer.items?.[0]?.doc_data;
                if (!doc || doc.code !== row.code) return null;
                const identifiers = Object.entries(doc.properties || {}).filter(([key]) => /^ca_\d+$/.test(key))
                    .map(([,value]) => String(value).trim().toLowerCase());
                const exact = identifiers.includes(String(courseId)) ||
                    (courseCode && identifiers.includes(courseCode.toLowerCase()));
                const otherCourse = !exact && identifiers.some(value => /\d{4,}\.[a-z]+\.\d+\./i.test(value));
                return otherCourse ? null : {doc, row, exact};
            }));
            const exact = docs.filter(item => item?.exact);
            const valid = docs.filter(Boolean);
            const chosen = exact.length === 1 ? exact[0] : valid.length === 1 ? valid[0] : null;
            if (!chosen) return {status:'ambiguous', candidates:matches.map(of)};
            const html = (chosen.doc.components || []).filter(item => item.is_public !== false && typeof item.html === 'string')
                .sort((a, b) => (Number(a.sort_order) || 0) - (Number(b.sort_order) || 0))
                .map(item => item.html).join('\n').slice(0, 200000);
            return {status:html ? 'found' : 'no-content', source:of(chosen.row),
                matchConfidence:chosen.exact ? 'exact' : 'likely', html};
        }"""
        try:
            result = self.b.public_data(provider, program, {
                "search": " ".join(parsed.groups()), "courseId": self.cid, "courseCode": code,
                "term": term.group() if term else "",
            })
        except Problem:
            return {"status": "unavailable", "note": "The public syllabus library did not return a readable response."}
        if "html" in result:
            result["markdown"] = text_of(result.pop("html"))
        return result

    def get_syllabus(self):
        if self.args.get("downloadPath"):
            self.outputs.destination(self.args["downloadPath"])
        overview = self.attempt("course overview", lambda: self.read("/overview"), {}, (404,))
        raw = self.attempt("syllabus attachment", lambda: self.read("/overview/attachment", mode="file"),
                           absent=(404,))
        sources = self.syllabus_sources()
        result = {"description": text_of(overview.get("Description")), "hasAttachment": raw is not None,
                  "externalSyllabusSources": sources}
        if raw is not None:
            blob, mime, header = raw
            data = blob, file_name(header, "syllabus.pdf"), mime
            result["attachment"] = self.file_result(data)
        if sources:
            result["simpleSyllabus"] = self.simple_syllabus(sources)
            if not result["simpleSyllabus"] or result["simpleSyllabus"].get("status") != "found":
                result["note"] = "Open the listed syllabus source to check what is published in the external tool."
        return self.result(courseId=self.cid, **result)

    @property
    def ledger(self):
        return self.b.data / f"saved-{self.cid}.json"

    def saved_records(self):
        import json

        if self.ledger.exists():
            try:
                records = json.loads(self.ledger.read_text())
                if isinstance(records, dict):
                    return records
            except (OSError, ValueError):
                pass
            raise Problem("The course saved-file ledger could not be read.", "storage")
        return {}

    def record_topics(self, add, remove=()):
        records = self.saved_records()
        for key in remove:
            records.pop(str(key), None)
        records.update(add)
        atomic_json(self.ledger, records)

    def file_topics(self):
        rows = self.content_tree()
        if self.args.get("moduleId"):
            parent = next((row for row in self.walk(rows) if "children" in row and same(
                row.get("id"), self.args["moduleId"])), None)
            if parent is None:
                raise Problem("The module was not found in the visible course content.", "not_found")
            rows = parent["children"] or []
        return [row for row in self.walk(rows) if row.get("type") in {"file", "html"} and
                row.get("id") and not row.get("hidden")]

    def get_whats_new(self):
        import json

        records = self.saved_records()
        if self.args.get("syncFolder"):
            folder = self.outputs.destination(self.args["syncFolder"])
            manifest_file = folder / ".brightspace-sync.json"
            self.outputs.file(manifest_file)
            if not manifest_file.is_file():
                raise Problem("The folder does not contain a readable Brightspace sync manifest.", "not_found")
            try:
                manifest = json.loads(manifest_file.read_text())
            except (ValueError, OSError):
                raise Problem("The Brightspace sync manifest could not be read.", "storage") from None
            if not same(manifest.get("courseId"), self.cid) or manifest.get("baseUrl") not in (None, self.b.base):
                raise Problem("The sync manifest belongs to a different course or tenant.")
            for key, row in manifest.get("files", {}).items():
                if isinstance(row, dict) and row.get("path"):
                    path = (folder / row["path"]).resolve()
                    if path.is_relative_to(folder):
                        records.setdefault(str(key), {"path": str(path)})
        unsaved, missing = [], []
        topics = self.file_topics()
        saved = 0
        for row in topics:
            key = str(row["id"])
            record = records.get(key)
            info = {**row, "topicId": row["id"], "downloadArgs": {"courseId": self.cid, "topicId": row["id"]}}
            if record is None:
                unsaved.append(info)
            elif record.get("path") and not Path(record["path"]).is_file():
                missing.append({**info, "savedTo": record["path"]})
            else:
                saved += 1
        return self.result(courseId=self.cid, savedCount=saved, fileTopicCount=len(topics), unsaved=unsaved,
                           savedFileMissing=missing)

    def mark_course_files_saved(self):
        updates = {}
        if self.args.get("allUnsaved"):
            state = self.get_whats_new()
            if not state["complete"]:
                raise Problem("The file inventory could not be read in full.", "incomplete")
            updates.update({str(row["topicId"]): {"marked": True} for row in state["unsaved"]})
        topics = self.args.get("topics", [])
        if topics:
            available = {str(row["id"]) for row in self.file_topics()}
            for row in topics:
                key, path = str(row["topicId"]), row.get("path")
                if key not in available:
                    raise Problem(f"Topic {key} is not a visible course file.")
                if path and (not Path(path).is_absolute() or not Path(path).is_file()):
                    raise Problem("A marked file must be an existing absolute path on the Hermes host.")
                updates[key] = {"path": path, "marked": True}
        removals = self.args.get("unmarkTopicIds", [])
        if not updates and not removals and not self.args.get("allUnsaved"):
            raise Problem("Choose topics to mark or unmark.")
        if set(updates).intersection(map(str, removals)):
            raise Problem("A topic cannot be marked and unmarked in the same request.")
        self.record_topics(updates, removals)
        return self.result(courseId=self.cid, marked=list(updates), unmarked=removals)

    def bulk_plan(self):
        jobs = [
            (row["path"], row["fileName"], {"courseId": self.cid, "topicId": row["id"]}, None)
            for row in self.file_topics()
        ]
        everything = self.args.get("everything")
        assignments = everything or self.args.get("includeAssignmentFiles")
        submissions = everything or self.args.get("includeSubmissions")
        if assignments or submissions:
            folders = self.attempt("assignment folders", self.folders, [], (404,))
            if assignments:
                jobs.extend((("Assignments", file["parent"], "Assignment files"), file["name"], file["downloadArgs"], None)
                            for file in self.attachments("assignment", folders))
            if submissions:
                for folder in folders:
                    key = field_id(folder)
                    if folder.get("IsHidden") or not key:
                        continue
                    rows = self.attempt("own submissions", lambda: self.own_submissions(self.cid, key), [])
                    for row in rows:
                        submission = field_id(row)
                        for entry in row.get("Files") or []:
                            jobs.append((("Assignments", label(folder), "Submitted files", str(submission)),
                                         label(entry), {"courseId": self.cid, "folderId": key,
                                                        "submissionId": submission, "fileId": field_id(entry)}, None))
                    feedback = next((published_feedback(row) for row in rows if published_feedback(row)), None)
                    if feedback:
                        comments = text_of(feedback.get("Feedback") or feedback.get("Comments"))
                        score = feedback.get("Score")
                        content = (f"Score: {score}\n\n" if score is not None else "") + comments
                        if content:
                            jobs.append((("Assignments", label(folder)), "feedback.md", {}, content.encode()))
                        for attachment in feedback.get("Attachments") or []:
                            number = field_id(attachment)
                            if number:
                                jobs.append((("Assignments", label(folder), "Feedback attachments"), label(attachment),
                                             {"feedbackPath": f"/dropbox/folders/{key}/feedback/attachments/{number}"}, None))
        if everything or self.args.get("includeAnnouncementFiles"):
            posts = self.attempt("announcements", self.news, [], (404,))
            jobs.extend((("Announcements", file["parent"]), file["name"], file["downloadArgs"], None)
                        for file in self.attachments("announcement", posts))
        return jobs

    def download_course_files(self):
        import json

        folder = self.outputs.destination(self.args["downloadPath"])
        jobs = self.bulk_plan()
        if self.args.get("dryRun"):
            return self.result(planned=len(jobs), files=[str(Path(*map(safe_name, path), safe_name(name)))
                                                        for path, name, _, _ in jobs[:300]], dryRun=True)
        existing = self.args.get("existing", "skip")
        max_files = self.args.get("maxFiles", 300)
        byte_limit = self.args.get("maxTotalMB", 5120) * 1024**2
        end = min(self.b.deadline, time.monotonic() + self.args.get("maxMinutes", 8) * 60)
        manifest = folder / ".brightspace-sync.json"
        self.outputs.file(manifest)
        records = {}
        if manifest.is_file():
            saved = json.loads(manifest.read_text())
            if not same(saved.get("courseId"), self.cid) or saved.get("baseUrl") != self.b.base:
                raise Problem("Choose a sync folder dedicated to this course and tenant.")
            records = saved.get("files", {})
        saved_count, skips, size, processed = 0, 0, 0, 0
        for components, name, args, generated in jobs:
            if saved_count >= max_files or size >= byte_limit or time.monotonic() >= end:
                break
            processed += 1
            topic = args.get("topicId")
            target_folder = folder.joinpath(*(safe_name(part) for part in components))
            if not target_folder.resolve().is_relative_to(folder):
                self.errors.append({"kind": "invalid_destination", "file": name})
                continue
            indicated = target_folder / safe_name(name)
            try:
                self.outputs.file(indicated)
                target_folder = self.outputs.make_directory(target_folder)
            except DestinationDenied as exc:
                self.errors.append({"kind": "invalid_destination", "file": name, "error": str(exc)})
                continue
            if existing == "skip" and indicated.is_file():
                target, written = indicated, False
            else:
                blob = None
                try:
                    if generated is not None:
                        blob = generated
                    elif args.get("feedbackPath"):
                        blob, _, _ = self.read(args["feedbackPath"], mode="file", limit=byte_limit - size)
                    else:
                        blob, name, _ = self.file_data(args, limit=byte_limit - size)
                    length = content_size(blob)
                    if length > byte_limit - size:
                        self.errors.append({"kind": "download_limit", "file": name})
                        continue
                    target, written = save_file(self.outputs, target_folder, name, blob, existing)
                    if written:
                        size += length
                except (ValueError, OSError, Problem) as exc:
                    if isinstance(exc, Problem):
                        if exc.result["kind"] in {"timeout", "session_expired"}:
                            self.errors.append(exc.result)
                            break
                        self.errors.append({**exc.result, "file": name})
                    elif isinstance(exc, DestinationDenied):
                        self.errors.append({"kind": "invalid_destination", "file": name, "error": str(exc)})
                    else:
                        self.errors.append({"kind": "file_write_failed", "file": name})
                    continue
                finally:
                    if isinstance(blob, Path):
                        blob.unlink(missing_ok=True)
            saved_count += int(written)
            skips += int(not written)
            if topic:
                records[str(topic)] = {"path": str(target.relative_to(folder))}
                atomic_json(manifest, {"baseUrl": self.b.base, "courseId": self.cid, "files": records},
                            validate=self.outputs.file)
                self.record_topics({str(topic): {"path": str(target)}})
        if processed < len(jobs):
            self.errors.append({"kind": "download_limit", "remaining": len(jobs) - processed})
        return self.result(path=str(folder), downloaded=saved_count, alreadyPresent=skips, bytesSaved=size,
                           planned=len(jobs), attempted=processed)


    def kaltura_caption(self, url):
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        if parsed.scheme != "https" or not (host == "kaltura.com" or host.endswith(".kaltura.com")):
            return None
        parameters = {key.lower(): val[0] for key, val in parse_qs(parsed.query).items()}
        entry = parameters.get("entry_id") or parameters.get("entryid")
        partner = parameters.get("partnerid") or parameters.get("partner_id")
        entry_match = re.search(r"/(?:entry_id/)?([01]_[a-z0-9]+)(?=/|$)", parsed.path, re.I)
        partner_match = re.search(r"/(?:p|partner_id)/(\d+)(?=/|$)", parsed.path) or re.match(r"(\d+)-\d+\.kaf\.", host)
        entry = entry or (entry_match[1] if entry_match else "")
        partner = partner or (partner_match[1] if partner_match else "")
        if not re.fullmatch(r"[01]_[a-zA-Z0-9]+", entry) or not partner.isdecimal():
            return None
        program = r"""async ({entry, partner}) => {
            const api = async (route, parameters) => fetch('/api_v3/service/' + route + '?' +
                new URLSearchParams(parameters), {credentials:'omit', redirect:'error', signal:AbortSignal.timeout(10000)});
            const start = await api('session/action/startWidgetSession', {widgetId:'_' + partner, format:1});
            const {ks} = await start.json();
            if (!ks) return {reason:'access_blocked'};
            const list = await api('caption_captionasset/action/list', {ks, format:1, 'filter:entryIdEqual':entry});
            const {objects} = await list.json();
            if (!Array.isArray(objects)) return {reason:'access_blocked'};
            if (!objects.length) return {reason:'no_captions'};
            const track = objects.find(row => row.isDefault) || objects[0];
            const caption = await api('caption_captionasset/action/serve', {ks, captionAssetId:track.id});
            if (!caption.ok) return {reason:'access_blocked'};
            const text = (await caption.text()).trim();
            return /-->/m.test(text) ? {text:text.slice(0, 2000000)} : {reason:'unavailable'};
        }"""
        try:
            return self.b.public_data("https://cdnapisec.kaltura.com", program, {"entry": entry, "partner": partner})
        except Problem:
            return {"reason": "unavailable"}

    def get_video_transcript(self):
        from html import unescape

        url = self.args.get("videoUrl")
        if not url:
            if not self.cid or not self.args.get("topicId"):
                raise Problem("Provide a video URL or the course and topic IDs.")
            topic_id = self.args["topicId"]
            topic = self.read(f"/content/topics/{topic_id}")
            url = topic.get("Url") or f"/d2l/le/content/{self.cid}/viewContent/{topic_id}/View"
        url = urljoin(self.b.base + "/", url)
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        origin = f"{parsed.scheme}://{parsed.netloc}"
        known = ("youtube.com", "youtu.be", "youtube-nocookie.com", "kaltura.com", "vimeo.com", "panopto.com",
                 "yuja.com", "echo360.org", "echo360.com")
        if parsed.scheme not in {"https", "http"} or parsed.username or (origin != self.b.base and
                origin not in self.b.cfg["media_origins"] and not (parsed.scheme == "https" and
                any(host == name or host.endswith("." + name) for name in known))):
            raise Problem("Use a course video or add the trusted player origin to BRIGHTSPACE_MEDIA_ORIGINS.")
        data = self.kaltura_caption(url)
        if data is None:
            self.b.navigate(url)
            data = self.b.evaluate(r"""(async () => {
                const pause = ms => new Promise(done => setTimeout(done, ms));
                const selectors = 'ytd-transcript-segment-renderer, transcript-segment-view-model';
                const button = () => [...document.querySelectorAll('button')].find(node =>
                    /^(show|open) transcript$/i.test((node.getAttribute('aria-label') || node.innerText || '').trim()));
                for (let attempt = 0; attempt < 7; attempt++) {
                    const rows = [...document.querySelectorAll(selectors)];
                    if (rows.length) return {text: rows.map(row => row.innerText.trim()).join('\n')};
                    if (button()) { button().click(); await pause(1300); continue; }
                    const track = document.querySelector('track[kind="captions"], track[kind="subtitles"], track');
                    if (track?.src) {
                        const response = await fetch(track.src, { signal:AbortSignal.timeout(8000) }).catch(() => null);
                        if (response?.ok) return {text:(await response.text()).slice(0, 2000000)};
                    }
                    const frame = document.querySelector('iframe[src*="kaltura"],iframe[src*="youtube"],iframe[src*="youtu.be"]');
                    const launch = document.querySelector('input[name="target_link_uri"],d2l-lti-launch[lti-launch-url]');
                    const next = frame?.src || launch?.value || launch?.getAttribute('lti-launch-url');
                    if (next) return {next};
                    if (window.ytInitialPlayerResponse?.playabilityStatus?.status === 'LOGIN_REQUIRED')
                        return {reason:'sign_in_required'};
                    await pause(650);
                }
                return {reason:'unavailable'};
            })()""") or {}
        if not data.get("text") and data.get("next"):
            next_url = urljoin(self.b.current_url(), data["next"])
            next_host = urlsplit(next_url).hostname or ""
            if getattr(self, "_video_hops", 0) < 3 and (
                any(next_host == name or next_host.endswith("." + name) for name in known)
                or f"{urlsplit(next_url).scheme}://{urlsplit(next_url).netloc}" == self.b.base
            ):
                self._video_hops = getattr(self, "_video_hops", 0) + 1
                self.args = {**self.args, "videoUrl": next_url}
                return self.get_video_transcript()
        text = unescape((data.get("text") or "").strip())
        public_query = urlencode({key: value for key, value in parse_qs(parsed.query).items()
                                 if key in {"v", "entry_id", "entryId", "t"}}, doseq=True)
        result = {"videoUrl": parsed._replace(query=public_query, fragment="").geturl(),
                  "hasTranscript": bool(text)}
        if not text:
            return {**result, "reason": data.get("reason", "unavailable"),
                    "note": "The player did not provide a readable transcript in this browser session."}
        offset = self.args.get("offset", 0)
        end = offset + self.args.get("maxChars", 12000)
        return {**result, "transcript": text[offset:end], "nextOffset": end if end < len(text) else None,
                "truncated": end < len(text)}


def execute(browser, action, args):
    try:
        return getattr(CourseTools(browser, args), action)()
    except DestinationDenied as exc:
        raise Problem(str(exc), "invalid_destination") from None
    except ValueError as exc:
        raise Problem(str(exc)) from None
