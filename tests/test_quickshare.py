import io
import json
import os
import signal
import socket
import sys
import tempfile
import threading
import time
import unittest
from argparse import Namespace
from contextlib import redirect_stderr, redirect_stdout
from http.cookiejar import CookieJar
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, call, patch
from urllib import request, parse
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, HTTPRedirectHandler, build_opener

import quickshare
from quickshare import QuickShareServer, ShareState


class QuickShareServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir_context = tempfile.TemporaryDirectory(prefix="quickshare-tests-")
        self.temp_dir = Path(self.temp_dir_context.name)
        self.args = Namespace(
            bind="127.0.0.1",
            port=0,
            random_token=False,
            minutes=0,
            max_upload_mib=25,
            inbox=str(self.temp_dir / "inbox"),
            save_inbox=False,
            pin=None,
            scheme="http",
            mdns_host="quickshare.local",
            trusted_devices_file=self.temp_dir / "trusted_devices.json",
        )
        self.state = ShareState(self.args, "127.0.0.1", self.temp_dir)
        self.state.mdns_host = "127.0.0.1"
        self.server = QuickShareServer(("127.0.0.1", 0), self.state)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.temp_dir_context.cleanup()

    def test_windows_profile_path_and_remote_key_mapping(self) -> None:
        with patch("quickshare.sys.platform", "win32"), patch.dict(
            "quickshare.os.environ", {"APPDATA": str(self.temp_dir / "Roaming")}
        ):
            self.assertEqual(
                quickshare.default_trusted_devices_path(),
                self.temp_dir / "Roaming" / "QuickShare" / "trusted_devices.json",
            )

        self.assertEqual(quickshare.windows_remote_key_code("media-toggle"), 0xB3)
        self.assertEqual(quickshare.windows_remote_key_code("volume-down"), 0xAE)
        self.assertEqual(quickshare.windows_remote_key_code("volume-up"), 0xAF)
        self.assertEqual(quickshare.windows_remote_key_code("slide-previous"), 0x25)
        self.assertEqual(quickshare.windows_remote_key_code("slide-next"), 0x27)
        self.assertIsNone(quickshare.windows_remote_key_code("unknown"))
        self.assertEqual(quickshare.safe_name("CON.txt"), "_CON.txt")
        self.assertEqual(quickshare.safe_name("LPT1"), "_LPT1")

    def test_mdns_publishes_stable_alias_and_unregisters_it(self) -> None:
        zeroconf_module = ModuleType("zeroconf")
        zeroconf_module.ServiceInfo = Mock()
        zeroconf_module.Zeroconf = Mock()
        zeroconf_module.Error = type("ZeroconfError", (Exception,), {})
        with patch("quickshare.shutil.which", return_value=None), patch(
            "quickshare.get_system_mdns_hostname", return_value="laptop.local"
        ), patch.dict("sys.modules", {"zeroconf": zeroconf_module}):
            publisher = quickshare.MdnsPublisher("192.168.1.10")
            self.assertEqual(publisher.start(8765), "laptop.local")
            self.assertEqual(publisher.active_hostname, "laptop.local")
            zeroconf_module.ServiceInfo.assert_called_once_with(
                "_http._tcp.local.",
                "QuickShare._http._tcp.local.",
                addresses=[socket.inet_aton("192.168.1.10")],
                port=8765,
                server="laptop.local.",
            )
            publisher.stop()

        zeroconf = zeroconf_module.Zeroconf.return_value
        zeroconf.unregister_service.assert_called_once_with(
            zeroconf_module.ServiceInfo.return_value
        )
        zeroconf.close.assert_called_once_with()

    def test_windows_remote_key_sends_press_and_release(self) -> None:
        with patch("quickshare.ctypes.WinDLL", create=True) as win_dll:
            self.assertTrue(quickshare.send_windows_remote_key("slide-next"))

        user32 = win_dll.return_value
        self.assertEqual(
            user32.keybd_event.call_args_list,
            [
                call(0x27, 0, 0, 0),
                call(0x27, 0, 0x0002, 0),
            ],
        )

    def test_windows_clipboard_reads_unicode_text_and_releases_handles(self) -> None:
        user32 = Mock()
        kernel32 = Mock()
        user32.OpenClipboard.return_value = 1
        user32.GetClipboardData.return_value = 12
        kernel32.GlobalLock.return_value = 34
        with patch(
            "quickshare.ctypes.WinDLL", create=True, side_effect=[user32, kernel32]
        ), patch("quickshare.ctypes.wstring_at", return_value="clipboard text"):
            self.assertEqual(quickshare.windows_clipboard_text(), "clipboard text")

        kernel32.GlobalUnlock.assert_called_once_with(12)
        user32.CloseClipboard.assert_called_once_with()

    def test_windows_clipboard_uses_native_reader(self) -> None:
        with patch("quickshare.os.name", "nt"), patch(
            "quickshare.windows_clipboard_text", return_value="clipboard text"
        ) as read_clipboard:
            self.assertEqual(quickshare.clipboard_text(), "clipboard text")
        read_clipboard.assert_called_once_with()

    def test_windows_screenshot_uses_pillow(self) -> None:
        from PIL import ImageGrab

        destination = self.temp_dir / "screenshot.png"
        with patch("quickshare.os.name", "nt"), patch.object(
            ImageGrab, "grab"
        ) as capture:
            quickshare.capture_laptop_screenshot(destination, None)

        capture.assert_called_once_with(all_screens=True)
        capture.return_value.save.assert_called_once_with(destination, format="PNG")

    def request(self, path: str, *, method: str = "GET", data: bytes | None = None, headers: dict | None = None, cookie: str | None = None):
        if method == "POST":
            # Like the QuickShare page, which sends this on every POST.
            headers = {"X-Requested-With": "XMLHttpRequest", **(headers or {})}
        req = request.Request(self.base_url + path, data=data, headers=headers or {}, method=method)
        if cookie:
            req.add_unredirected_header("Cookie", cookie)
        try:
            return request.urlopen(req, timeout=10)
        except HTTPError as err:
            return err

    def test_pages_load(self) -> None:
        laptop_response = self.request("/laptop")
        self.assertEqual(laptop_response.status, 200)
        laptop_page = laptop_response.read()
        self.assertIn(b"Laptop Hub", laptop_page)
        self.assertIn(b"data:image/png;base64,iVBORw0KGgo", laptop_page)

        phone_response = self.request("/phone")
        self.assertEqual(phone_response.status, 200)
        self.assertIn(b"Waiting for laptop approval", phone_response.read())
        self.assertEqual(self.state.screen, "workspace")

    def test_phone_requests_redirect_to_stable_hostname(self) -> None:
        self.state.mdns_host = "laptop.local"

        class NoRedirectHandler(HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, new_url):
                return None

        req = request.Request(
            self.base_url + "/phone?source=qr",
            headers={"Host": f"192.168.1.25:{self.server.server_port}"},
        )
        with self.assertRaises(HTTPError) as response:
            build_opener(NoRedirectHandler()).open(req, timeout=10)
        self.assertEqual(response.exception.code, 303)
        self.assertEqual(
            response.exception.headers["Location"],
            f"http://laptop.local:{self.server.server_port}/phone?source=qr",
        )

    def test_remembered_phone_cookie_survives_session_restart(self) -> None:
        cookies = CookieJar()
        phone = build_opener(HTTPCookieProcessor(cookies))
        approval_response = phone.open(self.base_url + "/phone", timeout=10)
        self.assertIn(b"Waiting for laptop approval", approval_response.read())
        cookie = approval_response.headers["Set-Cookie"]
        device_token = cookie.split(";", 1)[0].split("=", 1)[1]
        self.request(f"/laptop/remember-device/{device_token}", method="POST")

        restarted_state = ShareState(self.args, "127.0.0.1", self.temp_dir)
        restarted_state.mdns_host = "127.0.0.1"
        restarted_server = QuickShareServer(("127.0.0.1", 0), restarted_state)
        thread = threading.Thread(target=restarted_server.serve_forever, daemon=True)
        thread.start()
        try:
            restarted_url = (
                f"http://127.0.0.1:{restarted_server.server_address[1]}/phone"
            )
            with phone.open(restarted_url, timeout=10) as response:
                page = response.read()
            self.assertIn(b"Mobile Hub", page)
            self.assertNotIn(b"Waiting for laptop approval", page)
        finally:
            restarted_server.shutdown()
            restarted_server.server_close()
            thread.join(timeout=5)

    def test_phone_approval_flow_and_scratchpad(self) -> None:
        approval_response = self.request(
            "/phone/request-approval",
            method="POST",
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(approval_response.status, 200)
        cookie = approval_response.headers.get("Set-Cookie")
        self.assertIsNotNone(cookie)
        self.assertIn("quickshare_device=", cookie)

        denied_state = self.request("/phone/api/state", cookie=cookie)
        self.assertEqual(denied_state.status, 403)

        pending_payload = json.loads(self.request("/laptop/api/state").read())
        self.assertGreater(len(pending_payload["pending_devices"]), 0)
        token = pending_payload["pending_devices"][0]["id"]

        approve_response = self.request(f"/laptop/approve-device/{token}", method="POST")
        self.assertEqual(approve_response.status, 200)
        approve_payload = json.loads(approve_response.read())
        self.assertTrue(approve_payload["approved"])

        status_response = self.request("/phone/approval-status", cookie=cookie)
        self.assertEqual(status_response.status, 200)
        self.assertTrue(json.loads(status_response.read())["approved"])

        scratchpad_payload = json.dumps({"content": "draft note"}).encode("utf-8")
        scratchpad_response = self.request(
            "/phone/scratchpad",
            method="POST",
            data=scratchpad_payload,
            headers={"Content-Type": "application/json"},
            cookie=cookie,
        )
        self.assertEqual(scratchpad_response.status, 200)
        self.assertEqual(json.loads(scratchpad_response.read())["ok"], True)

        phone_state = json.loads(self.request("/phone/api/state", cookie=cookie).read())
        self.assertEqual(phone_state["scratchpad"], "draft note")

    def test_remembered_device_persists_and_can_be_forgotten(self) -> None:
        approval_response = self.request(
            "/phone/request-approval",
            method="POST",
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        cookie = approval_response.headers.get("Set-Cookie")
        device_token = cookie.split(";", 1)[0].split("=", 1)[1]
        self.assertIn("Path=/", cookie)
        self.assertIn("Max-Age=315360000", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Lax", cookie)
        remember_response = self.request(
            f"/laptop/remember-device/{device_token}",
            method="POST",
        )
        self.assertEqual(remember_response.status, 200)
        self.assertTrue(json.loads(remember_response.read())["approved"])

        fingerprint = self.state._device_fingerprint(device_token)
        self.assertTrue(self.args.trusted_devices_file.exists())
        if os.name == "posix":
            self.assertEqual(self.args.trusted_devices_file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(len(self.state.trusted_phone_devices()), 1)

        restarted_state = ShareState(self.args, "127.0.0.1", self.temp_dir)
        returned_token, is_new = restarted_state.request_phone_approval(
            device_token, "192.168.1.25", "Android test browser"
        )
        self.assertEqual(returned_token, device_token)
        self.assertFalse(is_new)
        self.assertTrue(restarted_state.phone_approval_status(device_token)["approved"])

        forget_response = self.request(
            f"/laptop/forget-device/{fingerprint}",
            method="POST",
        )
        self.assertEqual(forget_response.status, 200)
        self.assertTrue(json.loads(forget_response.read())["ok"])
        self.assertFalse(self.state.phone_approval_status(device_token)["approved"])
        self.assertTrue(self.state.phone_approval_status(device_token)["denied"])

        after_forget_state = ShareState(self.args, "127.0.0.1", self.temp_dir)
        after_forget_state.request_phone_approval(
            device_token, "192.168.1.25", "Android test browser"
        )
        self.assertFalse(after_forget_state.phone_approval_status(device_token)["approved"])

    def remember_new_phone(self) -> str:
        approval = self.request(
            "/phone/request-approval",
            method="POST",
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        token = approval.headers["Set-Cookie"].split(";", 1)[0].split("=", 1)[1]
        remembered = self.request(f"/laptop/remember-device/{token}", method="POST")
        self.assertEqual(remembered.status, 200)
        return token

    def start_restarted_session(self) -> tuple[ShareState, str]:
        state = ShareState(self.args, "127.0.0.1", self.temp_dir)
        state.mdns_host = "127.0.0.1"
        server = QuickShareServer(("127.0.0.1", 0), state)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop() -> None:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        self.addCleanup(stop)
        return state, f"http://127.0.0.1:{server.server_address[1]}"

    def test_remembered_phone_is_recognized_despite_unparseable_cookies(self) -> None:
        token = self.remember_new_phone()
        _, base_url = self.start_restarted_session()
        # Another web app on the laptop's hostname left cookies that
        # http.cookies.SimpleCookie cannot parse; they used to hide the device
        # cookie, so the phone received a new token and had to be approved again.
        phone = request.Request(
            base_url + "/phone",
            headers={"Cookie": f'recent_search=quick share; prefs={{"a":1}}; quickshare_device={token}'},
        )
        with request.urlopen(phone, timeout=10) as response:
            page = response.read()
            refreshed_cookie = response.headers["Set-Cookie"]
        self.assertIn(b"Mobile Hub", page)
        self.assertTrue(refreshed_cookie.startswith(f"quickshare_device={token};"))
        self.assertIn("SameSite=Lax", refreshed_cookie)

    def test_open_phone_tab_keeps_working_after_laptop_restart(self) -> None:
        token = self.remember_new_phone()
        restarted_state, base_url = self.start_restarted_session()
        # The tab polls the API without loading the landing page again.
        poll = request.Request(
            base_url + "/phone/api/state",
            headers={"Cookie": f"quickshare_device={token}", "Accept": "application/json"},
        )
        with request.urlopen(poll, timeout=10) as response:
            self.assertTrue(json.loads(response.read())["ok"])
        self.assertTrue(restarted_state.phone_approval_status(token)["approved"])

        unknown = "B" * 32
        stranger = request.Request(
            base_url + "/phone/api/state", headers={"Cookie": f"quickshare_device={unknown}"}
        )
        with self.assertRaises(HTTPError) as refused:
            request.urlopen(stranger, timeout=10)
        refused.exception.close()
        self.assertEqual(refused.exception.code, 403)
        self.assertFalse(restarted_state.phone_approval_status(unknown)["known"])

    def test_phones_remembered_by_two_sessions_are_both_kept(self) -> None:
        other_session = ShareState(self.args, "127.0.0.1", self.temp_dir)
        first_token = self.remember_new_phone()
        # The other session loaded the file before the first phone was saved.
        second_token, _ = other_session.request_phone_approval(
            None, "192.168.1.30", "Android test browser"
        )
        self.assertTrue(other_session.set_phone_approval(second_token, True, remember=True))

        saved = ShareState(self.args, "127.0.0.1", self.temp_dir).trusted_devices
        self.assertIn(ShareState._device_fingerprint(first_token), saved)
        self.assertIn(ShareState._device_fingerprint(second_token), saved)

    def test_pin_cookie_is_found_despite_unparseable_cookies(self) -> None:
        self.state.pin = "1234"
        unlock = self.request(
            "/phone/unlock",
            method="POST",
            data=b"pin=1234",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            },
        )
        self.assertEqual(unlock.status, 200)
        pin_cookie = unlock.headers["Set-Cookie"]
        self.assertIn("SameSite=Lax", pin_cookie)
        pin_pair = pin_cookie.split(";", 1)[0]

        unlocked = self.request("/phone/approval-status", cookie=f"recent_search=quick share; {pin_pair}")
        self.assertEqual(unlocked.status, 200)
        locked = self.request("/phone/approval-status", cookie="recent_search=quick share")
        self.assertEqual(locked.status, 401)

    def test_approval_status_tells_a_laptop_restart_from_blocked_cookies(self) -> None:
        # The approval page reloads (to ask again) only when the laptop forgot a
        # browser that still sends its cookie; without a cookie it explains instead.
        with self.request("/phone/approval-status", cookie=f"quickshare_device={'C' * 32}") as response:
            status = json.loads(response.read())
        self.assertEqual((status["known"], status["has_cookie"]), (False, True))
        with self.request("/phone/approval-status") as response:
            status = json.loads(response.read())
        self.assertEqual((status["known"], status["has_cookie"]), (False, False))

    def test_laptop_actions_refuse_cross_site_form_posts(self) -> None:
        # A web page open in the laptop's browser can submit a plain form to
        # localhost, but it cannot add X-Requested-With without a CORS preflight.
        form_post = request.Request(
            self.base_url + "/laptop/stop",
            data=b"",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with self.assertRaises(HTTPError) as refused:
            request.urlopen(form_post, timeout=10)
        refused.exception.close()
        self.assertEqual(refused.exception.code, 403)
        with self.request("/laptop/api/state") as still_running:
            self.assertEqual(still_running.status, 200)

    def test_save_to_inbox_uses_configured_inbox(self) -> None:
        item = self.state.add_text_item("phone", "hello from the phone", "note.txt")
        saved = self.state.save_to_inbox(item.id)
        self.assertEqual(saved.parent, Path(self.args.inbox))
        self.assertEqual(saved.read_text(encoding="utf-8"), "hello from the phone")

    def publish_running_session(self, lock_dir: Path) -> quickshare.InstanceLock:
        """Make the fixture server look like a QuickShare session holding the lock."""
        running = quickshare.InstanceLock(lock_dir)
        self.assertTrue(running.acquire())
        self.addCleanup(running.release)
        self.state.control_token = "launch-secret"
        running.publish(
            {
                "pid": os.getpid(),
                "laptop_url": f"{self.base_url}/laptop",
                "control_url": f"{self.base_url}/laptop/activate",
                "control_token": "launch-secret",
            }
        )
        return running

    def test_instance_lock_admits_one_session_and_shares_its_details(self) -> None:
        lock_dir = self.temp_dir / "appdata"
        first = quickshare.InstanceLock(lock_dir)
        second = quickshare.InstanceLock(lock_dir)
        self.assertTrue(first.acquire())
        self.addCleanup(first.release)
        self.assertFalse(second.acquire())
        self.assertIsNone(second.read_info())

        details = {
            "pid": 1,
            "laptop_url": "http://localhost:8765/laptop",
            "control_url": "http://127.0.0.1:8765/laptop/activate",
            "control_token": "secret",
        }
        first.publish(details)
        self.assertEqual(second.read_info(), details)
        if os.name == "posix":
            self.assertEqual(first.info_path.stat().st_mode & 0o777, 0o600)

        first.release()
        self.assertFalse(first.info_path.exists())
        self.assertTrue(second.acquire())
        second.release()

    def test_second_launch_hands_off_to_running_session(self) -> None:
        lock_dir = self.temp_dir / "appdata"
        self.publish_running_session(lock_dir)
        shared_file = self.temp_dir / "notes.txt"
        shared_file.write_text("hello", encoding="utf-8")

        launch = quickshare.InstanceLock(lock_dir)
        self.assertFalse(launch.acquire())
        output = io.StringIO()
        with patch("quickshare.webbrowser.open", return_value=True) as open_browser, redirect_stdout(output):
            first = quickshare.hand_off_to_running_instance(
                launch, Namespace(paths=[str(shared_file)], no_browser=False)
            )
            # A double-pressed shortcut must not open a second laptop tab.
            second = quickshare.hand_off_to_running_instance(
                launch, Namespace(paths=[], no_browser=False)
            )
        self.assertEqual((first, second), (0, 0))
        self.assertFalse(launch.held)
        open_browser.assert_called_once_with(f"http://localhost:{self.server.server_port}/laptop")
        self.assertEqual([item.name for item in self.state.items], ["notes.txt"])
        self.assertIn("QuickShare is already running", output.getvalue())
        self.assertIn("Added 1 item to the running session.", output.getvalue())
        self.assertIn("Opened its laptop page in your browser.", output.getvalue())
        self.assertIn("opened moments ago", output.getvalue())

    def test_launch_requests_need_the_session_secret(self) -> None:
        def activate(token: str) -> int:
            response = self.request(
                "/laptop/activate",
                method="POST",
                data=json.dumps({"token": token, "paths": []}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Accept": "application/json"},
            )
            response.close()
            return response.status

        with patch("quickshare.webbrowser.open") as open_browser:
            self.assertEqual(activate(""), 403)  # no session secret published yet
            self.state.control_token = "launch-secret"
            self.assertEqual(activate("wrong"), 403)
        open_browser.assert_not_called()

    def test_second_launch_reports_a_missing_file(self) -> None:
        lock_dir = self.temp_dir / "appdata"
        self.publish_running_session(lock_dir)
        launch = quickshare.InstanceLock(lock_dir)
        self.assertFalse(launch.acquire())
        errors = io.StringIO()
        with patch("quickshare.webbrowser.open") as open_browser, redirect_stderr(errors):
            status = quickshare.hand_off_to_running_instance(
                launch, Namespace(paths=[str(self.temp_dir / "missing.txt")], no_browser=False)
            )
        self.assertEqual(status, 1)
        self.assertIn("Path does not exist", errors.getvalue())
        open_browser.assert_not_called()

    def test_launch_starts_normally_once_previous_session_exits(self) -> None:
        lock_dir = self.temp_dir / "appdata"
        previous = quickshare.InstanceLock(lock_dir)
        self.assertTrue(previous.acquire())  # still shutting down: no details published
        threading.Timer(0.5, previous.release).start()
        launch = quickshare.InstanceLock(lock_dir)
        self.assertFalse(launch.acquire())
        self.assertIsNone(
            quickshare.hand_off_to_running_instance(
                launch, Namespace(paths=[], no_browser=True), wait_seconds=10
            )
        )
        self.assertTrue(launch.held)
        launch.release()

    def test_main_hands_off_instead_of_starting_a_second_server(self) -> None:
        lock_dir = self.temp_dir / "appdata"
        self.publish_running_session(lock_dir)
        output = io.StringIO()
        with patch.object(sys, "argv", ["quickshare.py", "--no-browser"]), patch(
            "quickshare.default_app_data_dir", return_value=lock_dir
        ), patch("quickshare.run_session") as run_session, redirect_stdout(output):
            self.assertEqual(quickshare.main(), 0)
        run_session.assert_not_called()
        self.assertIn("QuickShare is already running", output.getvalue())

    def test_main_starts_a_session_when_none_is_running(self) -> None:
        lock_dir = self.temp_dir / "appdata"
        with patch.object(sys, "argv", ["quickshare.py", "--show-running"]), patch(
            "quickshare.default_app_data_dir", return_value=lock_dir
        ), patch("quickshare.run_session") as run_session:
            self.assertEqual(quickshare.main(), quickshare.EXIT_NOT_RUNNING)
        run_session.assert_not_called()

        with patch.object(sys, "argv", ["quickshare.py", "--no-browser"]), patch(
            "quickshare.default_app_data_dir", return_value=lock_dir
        ), patch("quickshare.run_session", return_value=0) as run_session:
            self.assertEqual(quickshare.main(), 0)
        _, _, instance = run_session.call_args.args
        self.assertFalse(instance.held)  # released when the session ended
        probe = quickshare.InstanceLock(lock_dir)
        self.assertTrue(probe.acquire())
        probe.release()

    @unittest.skipUnless(hasattr(signal, "SIGHUP"), "SIGHUP exists only on POSIX")
    def test_closing_the_terminal_stops_the_session_like_ctrl_c(self) -> None:
        previous = {number: signal.getsignal(number) for number in (signal.SIGHUP, signal.SIGTERM)}

        def restore() -> None:
            for number, handler in previous.items():
                signal.signal(number, handler)

        self.addCleanup(restore)
        quickshare.install_stop_signal_handlers()
        with self.assertRaises(KeyboardInterrupt):
            os.kill(os.getpid(), signal.SIGHUP)
            time.sleep(5)  # interrupted by the handler
        # Repeated hang-ups are ignored while the session cleans up.
        self.assertIs(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)

    def test_busy_port_falls_back_to_a_free_port_with_a_warning(self) -> None:
        with socket.socket() as blocker:
            blocker.bind(("127.0.0.1", 0))
            blocker.listen()
            busy_port = blocker.getsockname()[1]
            errors = io.StringIO()
            with redirect_stderr(errors):
                server = quickshare.create_server("127.0.0.1", busy_port, self.state)
            server.server_close()
        self.assertNotEqual(server.server_port, busy_port)
        self.assertIn(f"port {busy_port} is used by another program", errors.getvalue())

    def test_allow_once_does_not_persist(self) -> None:
        token, _ = self.state.request_phone_approval(None, "127.0.0.1", "Android test browser")
        self.assertTrue(self.state.set_phone_approval(token, True))
        self.assertEqual(self.state.trusted_phone_devices(), [])

        restarted_state = ShareState(self.args, "127.0.0.1", self.temp_dir)
        restarted_state.request_phone_approval(token, "127.0.0.1", "Android test browser")
        self.assertFalse(restarted_state.phone_approval_status(token)["approved"])

    def test_text_upload_and_burn_after_read(self) -> None:
        # complete the approval flow once for this test
        approval_response = self.request(
            "/phone/request-approval",
            method="POST",
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        cookie = approval_response.headers.get("Set-Cookie")
        pending_payload = json.loads(self.request("/laptop/api/state").read())
        token = pending_payload["pending_devices"][0]["id"]
        self.request(f"/laptop/approve-device/{token}", method="POST")

        payload = parse.urlencode({"message": "secret text", "burn_after_read": "1"}).encode("utf-8")
        response = self.request(
            "/phone/text",
            method="POST",
            data=payload,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "X-Requested-With": "XMLHttpRequest",
                "Accept": "application/json",
            },
            cookie=cookie,
        )
        self.assertEqual(response.status, 200)
        added = json.loads(response.read())["added"]
        self.assertEqual(len(added), 1)
        item_id = added[0]["id"]

        phone_state = json.loads(self.request("/phone/api/state", cookie=cookie).read())
        self.assertTrue(phone_state["items"][0]["burn_after_read"])
        self.assertTrue(self.state.consume_burn_item(item_id, "laptop"))
        self.assertIsNone(self.state.get_item(item_id))

    def test_zip_folder_browsing_and_download(self) -> None:
        source = self.temp_dir / "source"
        source.mkdir()
        (source / "hello.txt").write_text("hello from zip", encoding="utf-8")

        created = self.state.add_local_path(source)
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].kind, "zip")

        browser = json.loads(self.request(f"/laptop/zip?id={created[0].id}").read())
        self.assertEqual(browser["ok"], True)
        self.assertGreater(len(browser["entries"]), 0)

        entry_index = browser["entries"][0]["index"]
        entry_bytes = self.request(f"/laptop/zip/file?id={created[0].id}&entry={entry_index}").read()
        self.assertIn(b"hello from zip", entry_bytes)


if __name__ == "__main__":
    unittest.main()
