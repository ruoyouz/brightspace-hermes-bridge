import base64
import importlib.util
import json
import re
import socket
import stat
import sys
import tempfile
import unittest
from types import ModuleType
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("brightspace_test", ROOT / "__init__.py",
                                             submodule_search_locations=[str(ROOT)])
plugin = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = plugin
spec.loader.exec_module(plugin)

from brightspace_test.bridge_files import DestinationDenied, OutputPaths, calendar_file, save_file
from brightspace_test.browser_bridge import Browser, is_duo, login_input
from brightspace_test.operations import CourseTools, Problem


class BridgeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()
        self.write_guard = Mock(return_value=None)
        safety = ModuleType("agent.file_safety")
        safety.get_write_denied_error = self.write_guard
        modules = patch.dict(sys.modules, {"agent.file_safety": safety})
        modules.start()
        self.addCleanup(modules.stop)
        self.browser = Browser({
            "settings": {"base": "https://brightspace.test", "timeout": 120, "duo_push": True,
                         "save_cookies": True, "active_only": True},
            "action": "sign_in", "args": {}, "state": temp.name, "session": "session-test",
        }, {})

    def test_manifest_matches_registered_tools(self):
        ctx = Mock()
        plugin.register(ctx)
        expected = {line.strip()[2:] for line in (ROOT / "plugin.yaml").read_text().splitlines()
                    if line.strip().startswith("- brightspace_")}
        actual = {call.kwargs["name"] for call in ctx.register_tool.call_args_list}
        self.assertEqual(expected, actual)
        self.assertEqual(len(actual), 7)
        for call in ctx.register_tool.call_args_list:
            schema = call.kwargs["schema"]["parameters"]
            self.assertEqual(schema["required"], ["action"])
            self.assertGreater(len(schema["properties"]["action"]["enum"]), 1)

    def test_duo_number_and_push_approval(self):
        self.assertTrue(is_duo("https://api-example.duosecurity.com/frame"))
        self.assertFalse(is_duo("https://duosecurity.com.other.test"))
        for payload, value in [({"code": "012"}, "012"), ({"waiting": True}, None)]:
            self.browser.flow = {"duo_seen": 0}
            self.browser.evaluate = Mock(return_value=payload)
            with self.assertRaises(Problem) as failure:
                self.browser.duo_prompt(None)
            self.assertEqual(failure.exception.result["kind"], "mfa_required")
            self.assertEqual(failure.exception.result["code"], value)
            self.assertTrue(failure.exception.result["retryAfterApproval"])

    def test_duo_activates_the_headless_tab_once(self):
        cdp = Mock()
        self.browser.helpers = {"current_tab": lambda: {"targetId": "brightspace-tab"}, "cdp": cdp}
        self.browser.evaluate = Mock(return_value={})
        self.browser.duo_prompt(None)
        self.browser.duo_prompt(None)
        cdp.assert_called_once_with("Target.activateTarget", targetId="brightspace-tab")

    def test_credentials_are_encoded_without_template_replacements(self):
        secret = 'p@ss PARAMS SECRET ALLOWED \"\n'
        encoded = login_input('input[name="username"]', 'input[type="password"]', "user", secret, "",
                              ["https://sso.test"])
        self.assertIn(json.dumps(secret), encoded)
        self.assertIn('allowed.includes(location.origin)', encoded)

    def test_approval_resumes_the_original_grouped_operation(self):
        ctx = Mock()
        challenge = {"kind": "mfa_required", "prompt": "Enter the Duo verification code 012."}
        success = {"courses": []}
        ctx.dispatch_tool.return_value = json.dumps({"responses": [
            {"status": "answered", "user_response": "Approved in Duo Mobile"}
        ]})
        with patch.object(plugin, "invoke", side_effect=[challenge, success]) as invoke:
            handler = plugin.handler_for(ctx, plugin.GROUPS["courses"][1])
            result = json.loads(handler({"action": "list"}, conversation_id="chat", parent_agent=Mock()))
        self.assertEqual(result, success)
        self.assertEqual([call.args[1] for call in invoke.call_args_list], ["get_my_courses"] * 2)
        self.assertEqual(invoke.call_args.args[3]["conversation_id"], "chat")
        self.assertTrue(invoke.call_args.args[3]["duo_approved"])
        self.assertIn("012", ctx.dispatch_tool.call_args.args[1]["questions"][0]["question"])

    def test_rubric_and_user_submissions_share_actions(self):
        ctx = Mock()
        with patch.object(plugin, "run", return_value="{}") as run:
            coursework = plugin.handler_for(ctx, plugin.GROUPS["coursework"][1])
            coursework({"action": "rubric", "courseId": 2, "folderId": 3})
            run.assert_called_with(ctx, "get_assignment_rubric", {"courseId": 2, "assignmentId": 3})
            coursework({"action": "rubric", "courseId": 2, "folderId": 3, "includeOutcome": False})
            run.assert_called_with(ctx, "get_rubrics_for_object", {"courseId": 2, "folderId": 3})
            submissions = plugin.handler_for(ctx, plugin.GROUPS["submissions"][1])
            submissions({"action": "list", "courseId": 2, "folderId": 3, "userId": 7})
            run.assert_called_with(ctx, "get_dropbox_user_submissions", {"courseId": 2, "folderId": 3, "userId": 7})

    def test_discovers_versions_with_latest_version_only_and_honors_page_cursor(self):
        self.browser.fetch = Mock(side_effect=[
            [{"ProductCode": "lp", "LatestVersion": "1.60"}],
            {"Items": [{"OrgUnit": {"Id": 1, "Name": "A"}}], "PagingInfo": {"HasMoreItems": True, "Bookmark": "a+b"}},
            {"Items": [{"OrgUnit": {"Id": 2, "Name": "B"}}]},
        ])
        result = CourseTools(self.browser, {}).get_my_courses()
        self.assertEqual([item["id"] for item in result["courses"]], [1, 2])
        self.assertIn("bookmark=a%2Bb", self.browser.fetch.call_args.args[0])

    def test_file_cap_is_opt_in(self):
        hermes = ModuleType("hermes_cli")
        config = ModuleType("hermes_cli.config")
        agent = ModuleType("agent")
        secret_scope = ModuleType("agent.secret_scope")
        values = {"BRIGHTSPACE_BASE_URL": "https://brightspace.test"}
        config.get_env_value = values.get
        secret_scope.get_secret = values.get
        with patch.dict(sys.modules, {"hermes_cli": hermes, "hermes_cli.config": config,
                                      "agent": agent, "agent.secret_scope": secret_scope}):
            self.assertIsNone(plugin.settings()["max_file"])
            for value in ("0", ""):
                values["BRIGHTSPACE_MAX_FILE_MB"] = value
                self.assertIsNone(plugin.settings()["max_file"])
            values["BRIGHTSPACE_MAX_FILE_MB"] = "25"
            self.assertEqual(plugin.settings()["max_file"], 25 * 1024**2)
            values["BRIGHTSPACE_MAX_FILE_MB"] = "-1"
            with self.assertRaises(ValueError):
                plugin.settings()

    def test_file_fetch_combines_transfer_cap_with_bulk_budget(self):
        self.browser.current_url = Mock(return_value="https://brightspace.test/d2l/home")
        self.browser.evaluate = Mock(return_value={"mime": "text/plain", "disposition": ""})
        self.browser.download_chunks = Mock(return_value=self.folder / "staged")
        for individual, budget, effective in [(None, None, None), (None, 8, 8), (16, 8, 8), (16, 32, 16)]:
            self.browser.cfg["max_file"] = individual
            self.browser.fetch("/d2l/file", mode="file", limit=budget)
            self.assertEqual(self.browser.download_chunks.call_args.args[1], effective)

    def test_chunked_download_writes_complete_files_and_deletes_partial_files(self):
        def chunk(data, done):
            return {"data": base64.b64encode(data).decode(), "done": done}

        self.browser.evaluate = Mock(side_effect=[chunk(b"abc", False), chunk(b"def", True), None])
        path = self.browser.download_chunks("uncapped", None)
        self.assertEqual(path.read_bytes(), b"abcdef")
        self.browser.evaluate = Mock(side_effect=[chunk(b"abc", False), chunk(b"d", False), None])
        with self.assertRaises(Problem) as failure:
            self.browser.download_chunks("over-limit", 3)
        self.assertEqual(failure.exception.result["kind"], "too_large")
        self.assertFalse((self.folder / "over-limit").exists())

    def test_browser_secrets_use_a_private_socket_instead_of_tool_arguments(self):
        captured = {}

        def dispatch(_name, args, **_context):
            self.assertNotIn("private-password", args["code"])
            self.assertNotIn("private-cookie", args["code"])
            endpoint = re.search(r"'endpoint': '([^']+)'", args["code"])[1]
            captured["directory"] = Path(endpoint).parent
            self.assertEqual(stat.S_IMODE(captured["directory"].stat().st_mode), 0o700)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
                channel.connect(endpoint)
                with channel.makefile("rb") as incoming:
                    payload = json.loads(incoming.readline())
                self.assertEqual(payload["settings"]["password"], "private-password")
                self.assertEqual(payload["cookies"][0]["value"], "private-cookie")
                self.assertEqual([path.name for path in captured["directory"].iterdir()], ["bridge.sock"])
                channel.sendall(b'{"result":{"courses": []}}\n')
            return "{}"

        result = plugin.browser_call(Mock(dispatch_tool=dispatch), {
            "settings": {"login_origins": ["https://brightspace.test"], "media_origins": [], "timeout": 20,
                         "password": "private-password"}, "action": "get_my_courses", "args": {},
            "cookies": [{"name": "session", "value": "private-cookie"}],
        }, "test-browser", {})
        self.assertEqual(result, {"result": {"courses": []}})
        self.assertFalse(captured["directory"].exists())

    def test_single_file_and_collision_paths_honor_hermes_denials(self):
        outputs = OutputPaths(self.folder)
        original = self.folder / "notes.txt"
        original.write_bytes(b"existing")
        self.write_guard.side_effect = lambda path: "Hermes denied that file" if path == str(original) else None
        with self.assertRaisesRegex(DestinationDenied, "Hermes denied"):
            save_file(outputs, self.folder, original.name, b"remote", existing="replace")
        self.assertEqual(original.read_bytes(), b"existing")

        collision = self.folder / "notes (1).txt"
        self.write_guard.side_effect = lambda path: "Hermes denied that file" if path == str(collision) else None
        with self.assertRaisesRegex(DestinationDenied, "Hermes denied"):
            save_file(outputs, self.folder, original.name, b"remote")
        self.assertEqual(list(self.folder.iterdir()), [original])

    def test_missing_folders_are_all_checked_before_creation(self):
        root = self.folder / "downloads"
        child = root / "module"
        self.write_guard.side_effect = lambda path: "Hermes denied that folder" if path == str(root) else None
        with self.assertRaisesRegex(DestinationDenied, "Hermes denied"):
            OutputPaths(root).make_directory(child)
        self.assertFalse(root.exists())
        self.assertIn(str(root), [call.args[0] for call in self.write_guard.call_args_list])

    def test_sync_rejects_symlinks_outside_download_root_and_denied_manifests(self):
        root = self.folder / "downloads"
        root.mkdir()
        outside = self.folder / "outside"
        outside.mkdir()
        (root / "link").symlink_to(outside, target_is_directory=True)
        self.browser.cfg["download_root"] = str(root)
        outputs = OutputPaths(root)
        with self.assertRaisesRegex(DestinationDenied, "download root"):
            outputs.destination(str(root / "link"))
        (root / "notes.txt").symlink_to(outside / "notes.txt")
        with self.assertRaises(DestinationDenied):
            save_file(outputs, root, "notes.txt", b"remote", existing="replace")
        self.assertFalse((outside / "notes.txt").exists())

        manifest = root / ".brightspace-sync.json"
        self.write_guard.side_effect = lambda path: "Hermes denied that manifest" if path == str(manifest) else None
        tools = CourseTools(self.browser, {"courseId": 1, "downloadPath": str(root)})
        tools.bulk_plan = Mock(return_value=[([], "notes.txt", {"topicId": 1}, b"remote")])
        with self.assertRaisesRegex(DestinationDenied, "Hermes denied"):
            tools.download_course_files()
        self.assertFalse(manifest.exists())

    def test_calendar_export_honors_guard_on_final_file(self):
        target = self.folder / "calendar.ics"
        self.write_guard.side_effect = lambda path: "Hermes denied that calendar" if path == str(target) else None
        with self.assertRaisesRegex(DestinationDenied, "Hermes denied"):
            calendar_file(OutputPaths(self.folder), self.folder, "calendar", [], "brightspace.test", True, None)
        self.assertFalse(target.exists())

    def test_browser_workspace_falls_back_only_for_long_socket_paths(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as preferred:
            with patch.object(tempfile, "gettempdir", return_value=preferred):
                with plugin.browser_directory() as directory:
                    self.assertEqual(Path(directory).parent, Path(preferred))
        long_directory = self.folder / ("long-" + "x" * 100)
        long_directory.mkdir()
        with patch.object(tempfile, "gettempdir", return_value=str(long_directory)):
            with plugin.browser_directory() as directory:
                self.assertEqual(Path(directory).parent, Path("/tmp"))
        self.assertEqual(list(long_directory.iterdir()), [])

    def test_calendar_is_folded(self):
        path = calendar_file(OutputPaths(self.folder), self.folder, "calendar", [{
            "type": "quiz", "courseId": 1, "id": 2, "date": datetime(2027, 1, 1, tzinfo=timezone.utc),
            "title": "語" * 55 + "\nSUMMARY:spurious line", "courseName": "Course", "url": "https://brightspace.test",
        }], "brightspace.test", True, 15)
        rows = Path(path).read_bytes().split(b"\r\n")
        self.assertTrue(all(len(line) <= 75 for line in rows))
        self.assertEqual(sum(line.startswith(b"SUMMARY:") for line in rows), 1)
        self.assertIn(b"TRIGGER:-PT15M", rows)


if __name__ == "__main__":
    unittest.main()
