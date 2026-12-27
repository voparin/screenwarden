#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["pynintendoparental==2.7.2"]
# ///
"""Tests nintendo-probe.py against a fake Nintendo on localhost. No real account, no real network.

Every host name resolves to the fake server, so what it received is exactly
what would have left the computer. Usage: scripts/test-nintendo-probe.py
"""
import asyncio
import contextlib
import copy
import importlib.util
import io
import logging
import os
import pty
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import aiohttp
from aiohttp import web
from aiohttp.abc import AbstractResolver
from pynintendoparental.api import Api
from pynintendoparental.const import ENDPOINTS

SCRIPT = Path(__file__).with_name("nintendo-probe.py")
spec = importlib.util.spec_from_file_location("nintendo_probe", SCRIPT)
probe = importlib.util.module_from_spec(spec)
sys.dont_write_bytecode = True
spec.loader.exec_module(probe)

NOW = datetime(2026, 12, 23, 18, 0, tzinfo=ZoneInfo("Europe/Budapest"))  # a Wednesday
SECRETS = {"session": "SESSION-SECRET", "access": "ACCESS-SECRET", "id": "ID-SECRET", "code": "CODE-SECRET",
           "pin": "9684", "email": "parent@example.invalid"}
DEVICES = "/v3/actions/user/fetchOwnedDevices"
DAILY = "/v2/actions/playSummary/fetchDailySummaries"
SETTING = "/v3/actions/parentalControlSetting/fetchParentalControlSetting"
SESSION_TOKEN = "/connect/1.0.0/api/session_token"
TOKEN = "/connect/1.0.0/api/token"


def regulation(limit=120, evening=(20, 30), morning=(6, 0)):
    hour = lambda value: value and {"hour": value[0], "minute": value[1]}
    return {"timeToPlayInOneDay": {"enabled": limit is not None, "limitTime": limit},
            "bedtime": {"enabled": evening is not None, "endingTime": hour(evening), "startingTime": hour(morning)}}


def setting(today=None, mode="DAILY", extra=None, **device):
    return {"parentalControlSetting": {
        "unlockCode": SECRETS["pin"],
        "playTimerRegulations": {
            "timerMode": mode, "restrictionMode": "FORCED_TERMINATION", "dailyRegulations": today or regulation(),
            "eachDayOfTheWeekRegulations": {day: regulation(60 + i) for i, day in enumerate(probe.DAYS)}}},
        "ownedDevice": {"device": {"extraPlayingTime": extra, **device}}}


def answers():
    return {
        SESSION_TOKEN: (200, {"session_token": SECRETS["session"]}),
        TOKEN: (200, {"access_token": SECRETS["access"], "id_token": SECRETS["id"], "expires_in": 900, "scope": []}),
        "/2.0.0/users/me": (200, {"id": "account", "email": SECRETS["email"]}),
        DEVICES: (200, {"ownedDevices": [{"deviceId": "D1", "label": "Nappali\x1b[31m", "device": {}}]}),
        DAILY: (200, {"lastUpdatedAt": 1798045200, "dailySummaries": [
            {"date": "2026-12-23", "playingTime": 75, "players": [
                {"profile": {"nickname": "Gyerek"}, "playingTime": 75, "playedGames": [
                    {"meta": {"title": "Mario Kart"}, "playingTime": 45}, {"meta": {}, "playingTime": 30}]}]},
            {"date": "2026-12-22", "playingTime": 10, "players": []}]}),
        SETTING: (200, setting()),
    }


class FakeNintendo:
    """HTTPS server that records every request it receives."""

    def __init__(self, replies, certificate):
        self.replies, self.certificate, self.seen = replies, certificate, []
        self.on_request = lambda path: None

    async def handle(self, request):
        self.seen.append((request.method, request.host, request.path))
        self.on_request(request.path)
        status, body = self.replies.get(request.path, (404, {}))
        if status == "drop":
            request.transport.close()
        if status == "text":
            return web.Response(text=body)
        if status == 307:
            return web.Response(status=307, headers={"Location": body})
        return web.json_response(body, status=status,
                                 content_type="application/problem+json" if status >= 400 else "application/json")

    @contextlib.asynccontextmanager
    async def connector(self):
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", self.handle)
        runner = web.AppRunner(app)
        await runner.setup()
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.certificate)
        await web.TCPSite(runner, "127.0.0.1", 0, ssl_context=context).start()
        port = runner.addresses[0][1]

        class ToFake(AbstractResolver):
            async def resolve(self, host, _port=0, family=socket.AF_INET):
                return [{"hostname": host, "host": "127.0.0.1", "port": port, "family": socket.AF_INET,
                         "proto": 0, "flags": 0}]

            async def close(self):
                pass

        try:
            yield aiohttp.TCPConnector(resolver=ToFake(), ssl=False)
        finally:
            await runner.cleanup()


class ProbeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        logging.disable(logging.CRITICAL)
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.certificate = Path(folder.name) / "both.pem"
        key, cert = Path(folder.name) / "key.pem", Path(folder.name) / "cert.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=fake",
                        "-keyout", key, "-out", cert], check=True, capture_output=True)
        cls.certificate.write_text(key.read_text() + cert.read_text())

    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        patch = mock.patch.dict(os.environ, HOME=home.name)
        patch.start()
        self.addCleanup(patch.stop)
        self.assertTrue(str(probe.token_path()).startswith(home.name))
        self.fake = FakeNintendo(answers(), self.certificate)
        self.links = []

    def reply(self, path, status, body):
        self.fake.replies[path] = (status, body)

    @contextlib.contextmanager
    def prompt(self):
        self.hidden = True
        try:
            yield lambda _prompt: self.links.pop(0)
        finally:
            self.hidden = False

    def good_link(self, url):
        state = parse_qs(urlsplit(url).query)["state"][0]
        self.links.append(f"{probe.REDIRECT}#session_token_code={SECRETS['code']}&state={state}&session_state=x")

    def run_probe(self, open_browser=None):
        """(exit code, all output) of a run; no secret may ever be in the output."""
        real_probe, out = probe.probe, io.StringIO()

        async def probe_the_fake():
            async with self.fake.connector() as connector:
                return await real_probe(self.prompt, open_browser or self.good_link, connector, NOW)

        with mock.patch.object(probe, "probe", probe_the_fake), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = probe.run()
        text = out.getvalue()
        for name, secret in SECRETS.items():
            self.assertNotIn(secret, text, name)
        self.assertNotIn("\x1b", text)
        self.assertNotIn("Traceback", text)
        return code, text

    def show_settings(self, answer, played=75, now=NOW):
        return "\n".join(probe.setting_lines(answer, played, now))

    # --- the whole run

    def test_login_then_saved_token(self):
        code, text = self.run_probe()
        self.assertEqual(code, 0, text)
        for expected in ("== Nappali[31m ==", "Ma játszott: 1 óra 15 perc", "Gyerek: 1 óra 15 perc",
                         "Mario Kart: 45 perc", "ismeretlen játék: 30 perc", "Napi limit: 2 óra 0 perc",
                         "Hátralévő idő: 45 perc", "este 20:30, reggel 06:00-ig",
                         "Utolsó szinkron a konzollal: hiányzik", "Játékadatok frissítve: 2026-12-23",
                         "updatePlayTimer", "updateExtraPlayingTime"):
            self.assertIn(expected, text)
        path = probe.token_path()
        self.assertEqual(path.read_text(), SECRETS["session"])
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertEqual(os.listdir(path.parent), [path.name])

        self.fake.seen.clear()
        code, text = self.run_probe(open_browser=lambda url: self.fail("asked to log in again"))
        self.assertEqual(code, 0, text)
        self.assertNotIn(SESSION_TOKEN, [path for _, _, path in self.fake.seen])
        self.assertEqual({(method, path) for method, _, path in self.fake.seen if method != "GET"}, {("POST", TOKEN)})

    def test_wrong_links(self):
        def paste(url):
            self.links += ["https://example.com/" + SECRETS["code"], f"{probe.REDIRECT}#state=x",
                           f"{probe.REDIRECT}#session_token_code={SECRETS['code']}&state=old"]
        code, text = self.run_probe(paste)
        self.assertEqual(code, 1)
        for expected in ("nem a jó link", "hiányos", "korábbi belépésből"):
            self.assertIn(expected, text)
        self.assertEqual(self.fake.seen, [])
        self.assertFalse(probe.token_path().exists())

    def test_expired_link(self):
        self.reply(SESSION_TOKEN, 400, {"error": "invalid_request", "echo": SECRETS["code"]})
        code, text = self.run_probe()
        self.assertEqual(code, 1)
        self.assertIn("hibás vagy már lejárt", text)
        self.assertFalse(probe.token_path().exists())

    def test_accepted_login_is_saved_when_a_later_step_fails(self):
        for path, status, body in ((TOKEN, 503, {}), (TOKEN, 400, {"error": "invalid_request"}),
                                   (TOKEN, "drop", {}), (TOKEN, 200, {}), ("/2.0.0/users/me", 500, {})):
            with self.subTest(path=path, status=status):
                self.fake.replies = answers()
                self.reply(path, status, body)
                code, text = self.run_probe()
                self.assertEqual(code, 1)
                self.assertIn("elmentettem", text)
                self.assertEqual(probe.token_path().read_text(), SECRETS["session"])
                self.fake.replies = answers()
                code, text = self.run_probe(open_browser=lambda url: self.fail("asked to log in again"))
                self.assertEqual(code, 0, text)
                probe.forget_token()

    def test_echo_stays_off_during_the_whole_login(self):
        hidden = {}
        self.fake.on_request = lambda path: hidden.setdefault(path, self.hidden)
        self.assertEqual(self.run_probe()[0], 0)
        self.assertTrue(hidden[SESSION_TOKEN] and hidden[TOKEN] and hidden["/2.0.0/users/me"], hidden)

    def test_only_invalid_grant_means_expired(self):
        probe.save_token(SECRETS["session"])
        for error, expected in (("invalid_request", "HTTP 400"), ("update_required", "újabb alkalmazásverziót")):
            self.reply(TOKEN, 400, {"error": error})
            code, text = self.run_probe()
            self.assertEqual(code, 1)
            self.assertIn(expected, text)
            self.assertNotIn("--forget", text)

    def test_expired_token(self):
        probe.save_token(SECRETS["session"])
        self.reply(TOKEN, 400, {"error": "invalid_grant"})
        code, text = self.run_probe()
        self.assertEqual(code, 1)
        self.assertIn("lejárt vagy visszavonták", text)
        self.assertIn("--forget", text)

    def test_no_console(self):
        for status, body in ((200, {"ownedDevices": []}), (404, {})):
            self.reply(DEVICES, status, body)
            code, text = self.run_probe()
            self.assertEqual(code, 1)
            self.assertIn("nincs konzol kapcsolva", text)

    def test_error_messages(self):
        for status, body, expected in (
                (400, {"detail": "x " + SECRETS["email"], "errorCode": "update_required"}, "újabb alkalmazásverziót"),
                (400, {"detail": SECRETS["email"], "errorCode": "other\x1b"}, "HTTP 400)"),
                (403, {}, "megtagadta"), (429, {}, "Túl sok"), (503, {}, "szervere most hibázik"),
                (200, {"new": 1}, "nem a várt formájú")):
            with self.subTest(status=status, body=body):
                self.reply(DEVICES, status, body)
                code, text = self.run_probe()
                self.assertEqual(code, 1)
                self.assertIn(expected, text)

    def test_one_failed_part_does_not_hide_the_rest(self):
        self.reply(DAILY, 500, {})
        code, text = self.run_probe()
        self.assertEqual(code, 1)
        self.assertIn("Játékidő: nem sikerült lekérni", text)
        self.assertIn("Napi limit: 2 óra", text)
        self.assertIn("a mai játékidő nem ismert", text)

    def test_unexpected_answers_are_incomplete(self):
        for path, status, body, expected in (
                (DAILY, "text", "<html>", "Játékidő: nem sikerült"),
                (DAILY, 200, {"dailySummaries": {}}, "Játékidő: nem sikerült"),
                (DAILY, 200, [], "Játékidő: nem sikerült"),
                (SETTING, "text", "<html>", "Beállítások: nem sikerült"),
                (SETTING, 200, {"ownedDevice": {}}, "Beállítások: nem sikerült")):
            with self.subTest(path=path, body=body):
                self.fake.replies = answers()
                self.reply(path, status, body)
                code, text = self.run_probe()
                self.assertEqual(code, 1)
                self.assertIn(expected, text)
                self.assertIn("nem a várt formájú", text)
                self.assertNotIn("nincs mai adat", text)

    def test_dropped_connection_or_timeout_does_not_hide_the_rest(self):
        self.reply(DAILY, "drop", {})
        code, text = self.run_probe()
        self.assertEqual(code, 1)
        self.assertIn("megszakadt a kapcsolat", text)
        self.assertIn("Napi limit: 2 óra", text)
        self.fake.replies = answers()
        with mock.patch.object(Api, "async_get_device_parental_control_setting", side_effect=TimeoutError):
            code, text = self.run_probe()
        self.assertEqual(code, 1)
        self.assertIn("Beállítások: nem sikerült", text)
        self.assertIn("Mario Kart: 45 perc", text)

    def test_no_network_and_unexpected_errors(self):
        probe.save_token(SECRETS["session"])
        refused = aiohttp.ClientConnectorDNSError(mock.Mock(host="x", port=443, ssl=True), OSError(8, "no DNS"))
        for error, expected in ((refused, "Van internet?"), (TimeoutError(), "Van internet?"),
                                (RuntimeError(SECRETS["session"]), "Váratlan hiba: RuntimeError")):
            with mock.patch.object(aiohttp.TCPConnector, "connect", side_effect=error):
                code, text = self.run_probe()
            self.assertEqual(code, 1)
            self.assertIn(expected, text)

    # --- read only

    def test_guard_refuses_every_write_before_it_is_sent(self):
        async def attempt():
            async with self.fake.connector() as connector, probe.open_session(connector) as session:
                auth = probe.Authenticator(session_token=SECRETS["session"], client_session=session)
                await auth.async_complete_login(use_session_token=True)
                before = len(self.fake.seen)
                api = Api(auth=auth, tz="Europe/Budapest", lang="en-GB")
                body = setting()["parentalControlSetting"]
                for call in (api.async_update_play_timer("D1", body["playTimerRegulations"]),
                             api.async_update_restriction_level("D1", body),
                             api.async_update_unlock_code("1234", "D1"),
                             api.async_update_extra_playing_time("D1", 15),
                             api.async_update_extra_playing_time("D1", cancel=True),
                             api.async_confirm_extra_playing_time("D1", 15, True)):
                    with self.assertRaises(probe.RequestRefused):
                        await call
                read = f"{probe.MOON}{DEVICES}"
                for method, url in (("POST", read), ("DELETE", read), ("GET", read + "?x=1"),
                                    ("GET", read.replace("https", "http")), ("GET", read + "/../updatePlayTimer"),
                                    ("GET", read.replace(".net", ".net.example.com")),
                                    ("GET", read.replace(".net", ".net:444"))):
                    with self.subTest(method=method, url=url), self.assertRaises(probe.RequestRefused):
                        await session.request(method, url)
                self.assertEqual(len(self.fake.seen), before)

                self.reply(DEVICES, 307, f"{probe.MOON}/v2/actions/device/updateExtraPlayingTime")
                with self.assertRaises(probe.RequestRefused):
                    await api.async_get_account_devices()
                self.assertEqual(len(self.fake.seen), before + 1)
        asyncio.run(attempt())

    def test_only_known_library_reads_are_allowed(self):
        """All library endpoints, so a new version of the library shows up here."""
        allowed = {name for name, end in ENDPOINTS.items()
                   if any(end["method"] == method and end["url"].split("?")[0].format(BASE_URL=probe.MOON) == address
                          for method, address, _ in probe.ALLOWED)}
        self.assertEqual(allowed, {"get_account_devices", "get_device_daily_summaries",
                                   "get_device_parental_control_setting"})

    # --- values

    def test_limits_and_remaining_time(self):
        cases = [
            (setting(mode="EACH_DAY_OF_THE_WEEK"), 0, "Napi limit: 1 óra 2 perc (naponta eltérő)"),
            (setting(regulation(None)), 75, "Napi limit: nincs beállítva"),
            (setting(regulation(None)), 75, "Hátralévő idő: 2 óra 30 perc"),
            (setting(regulation(None, None)), 75, "Hátralévő idő: nincs korlát"),
            (setting(regulation(0)), 0, "Napi limit: 0 perc"),
            (setting(), 500, "Hátralévő idő: 0 perc"),
            (setting(extra={"inOneDay": {"duration": 30}}), 75, "Hátralévő idő: 1 óra 15 perc"),
            (setting(extra={"inOneDay": {"isInfinity": True}}), 75, "Hátralévő idő: 2 óra 30 perc"),
            (setting(regulation(900), extra={"inOneDay": {"duration": 90}, "bedtime": {"endTime": {"hour": 21, "minute": 0}}}),
             75, "Hátralévő idő: 3 óra 0 perc"),
            (setting(extra={"bedtime": {"endTime": {"hour": 21, "minute": 0}}}), 75,
             "Hátralévő idő: nem számolható, mert az extra idő mértéke hiányzik"),
            (setting(regulation(None), extra={"bedtime": {"endTime": {"hour": 21, "minute": 0}}}), 75,
             "Hátralévő idő: 3 óra 0 perc"),
            (setting(), None, "legfeljebb 2 óra 0 perc"),
            ({}, 75, "Napi limit: hiányzik"),
            ({}, 75, "Extra idő mára: hiányzik"),
            ({}, 75, "Lefekvés: hiányzik"),
            ({}, 75, "nem számolható"),
            ({}, 75, "hiányzik: timerMode"),
        ]
        for answer, played, expected in cases:
            with self.subTest(expected=expected):
                self.assertIn(expected, self.show_settings(copy.deepcopy(answer), played))

    def test_until_bedtime(self):
        at = lambda hour, minute=0: NOW.replace(hour=hour, minute=minute)
        for now, evening, morning, expected in (
                (at(18), 1230, 360, 150), (at(21), 1230, 360, 0), (at(3), 1230, 360, 0), (at(6), 1230, 360, 870),
                (at(23), 30, 360, 90), (at(0, 10), 30, 360, 20), (at(1), 30, 360, 0), (at(12), 1230, None, 510)):
            with self.subTest(now=now, evening=evening):
                self.assertEqual(probe.until_bedtime(now, evening, morning), expected)

    def test_no_data_today_is_not_shown_as_zero(self):
        for answer in ({"dailySummaries": []}, {"dailySummaries": [{"date": "2026-12-20", "playingTime": 5}]}):
            self.assertIn("nincs mai adat", probe.played_lines(answer, NOW)[0])

    def test_sync_time(self):
        text = "\n".join(probe.sync_lines({}, {}, setting(
            synchronizedParentalControlSetting={"synchronizedAt": 1798045200}), NOW.tzinfo))
        self.assertIn("konzollal: 2026-12-23", text)
        self.assertIn("frissítve: hiányzik", text)

    # --- the token file

    def test_forget_deletes_only_the_token(self):
        self.assertIn("nincs mit törölni", probe.forget_token())
        probe.save_token(SECRETS["session"])
        other = probe.token_path().with_name("other")
        other.write_text("keep")
        other.with_name(".nintendo-half").write_text(SECRETS["session"])  # killed while saving
        self.assertIn("Töröltem", probe.forget_token())
        self.assertEqual(os.listdir(other.parent), ["other"])

    def test_loose_mode_is_fixed_and_links_are_refused(self):
        probe.save_token(SECRETS["session"])
        path = probe.token_path()
        path.chmod(0o644)
        self.assertEqual(probe.load_token(), SECRETS["session"])
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        path.rename(path.with_name("real"))
        path.symlink_to("real")
        with self.assertRaises(OSError):
            probe.load_token()

    # --- hidden input, on a real terminal

    def type_into_prompt(self, *parts, body="r = ask('PROMPT')"):
        """(what the child reported, everything the terminal showed). A number in `parts` is a pause.

        After the prompt the child plays the shell: it counts the input that was left for it.
        """
        code = ("import importlib.util, hashlib, os, select, signal, sys, termios, time\n"
                # A shell starts background jobs with Ctrl+C ignored, and that is inherited
                "signal.signal(signal.SIGINT, signal.default_int_handler)\n"
                f"s = importlib.util.spec_from_file_location('p', {str(SCRIPT)!r})\n"
                "p = importlib.util.module_from_spec(s); s.loader.exec_module(p)\n"
                "before, r = termios.tcgetattr(0), ''\n"
                "try:\n"
                "    with p.hidden_prompt() as ask:\n"
                f"        {body}\n"
                "except (KeyboardInterrupt, RuntimeError) as e: r = type(e).__name__\n"
                "restored = termios.tcgetattr(0) == before\n"
                "left = b''\n"
                "while select.select([0], [], [], 0.2)[0]: left += os.read(0, 4096)\n"
                "print('GOT', len(r), hashlib.sha256(r.encode()).hexdigest()[:16], 'LEFT', len(left), restored)\n")
        pid, fd = pty.fork()
        if pid == 0:
            os.execv(sys.executable, [sys.executable, "-B", "-c", code])
        timer = threading.Timer(30, os.kill, (pid, 9))
        timer.start()
        shown, asked = bytearray(), threading.Event()

        def show():  # all the time, like a real terminal: restoring the mode waits until the output is read
            with contextlib.suppress(OSError):  # Linux reports the end as an error
                while chunk := os.read(fd, 4096):
                    shown.extend(chunk)
                    if b"PROMPT" in shown:
                        asked.set()

        screen = threading.Thread(target=show)
        screen.start()
        try:
            self.assertTrue(asked.wait(20))
            time.sleep(0.05)
            for part in parts:
                if isinstance(part, float):
                    time.sleep(part)
                    continue
                for start in range(0, len(part), 200):
                    os.write(fd, part[start:start + 200])
                    time.sleep(0.01)
        finally:
            screen.join()  # ends with the child, which the timer limits
            timer.cancel()
            os.close(fd)
            os.waitpid(pid, 0)
        return shown.decode()

    def assert_hidden(self, shown, result):
        """The child got `result`; nothing was shown or left for the shell; the terminal is as before."""
        self.assertIn(f"GOT {len(result)} {sha256(result.encode()).hexdigest()[:16]} LEFT 0 True", shown)
        self.assertNotIn("abcdef", shown)
        self.assertGreater(shown.rfind("\x1b[?2004l"), shown.rfind("\x1b[?2004h"))

    def test_long_paste_is_complete_and_never_shown(self):
        link = "npf-" + "abcdefghij" * 300
        paste = b"\x1b[200~" + link.encode() + b"\x1b[201~"
        self.assert_hidden(self.type_into_prompt(paste + b"X\x7f\r"), link)

    def test_line_break_inside_a_paste(self):
        link = "npf-" + "abcdefghij" * 50
        paste = b"\x1b[200~" + link[:200].encode() + b"\r\n" + link[200:].encode() + b"\r\x1b[201~"
        self.assert_hidden(self.type_into_prompt(paste, 0.1, b"\r"), link)
        # a terminal without bracketed paste: the line ends early, the rest must vanish
        self.assert_hidden(self.type_into_prompt(b"npf-1\rabcdefghij\r", 0.1, b"abcdefghij\r"), "npf-1")

    def test_second_paste_after_enter(self):
        paste = b"\x1b[200~abcdefghij\r\x1b[201~"
        self.assert_hidden(self.type_into_prompt(b"npf-1\r", 0.1, paste, 0.1, paste), "npf-1")
        # while the login request is running, and still arriving when it ends
        self.assert_hidden(self.type_into_prompt(b"npf-1\r", 0.7, paste, 0.2, paste, 0.2, paste,
                                                 body="r = ask('PROMPT'); time.sleep(0.6)"), "npf-1")

    def test_terminal_is_restored_after_an_error_or_ctrl_c(self):
        self.assert_hidden(self.type_into_prompt(b"abcdef\x03", 0.1, b"abcdef\r"), "KeyboardInterrupt")
        self.assert_hidden(self.type_into_prompt(b"\x1b[200~abcdef\x03", 0.1, b"abcdef\r"), "KeyboardInterrupt")
        self.assert_hidden(self.type_into_prompt(b"npf\r", 0.1, b"abcdef\r",
                                                 body="ask('PROMPT'); raise RuntimeError"), "RuntimeError")
        # Ctrl+C as a signal, while a request is running
        self.assert_hidden(self.type_into_prompt(b"npf\r", 0.6, b"\x03", 0.1, b"abcdef\r",
                                                 body="ask('PROMPT'); time.sleep(20)"), "KeyboardInterrupt")

    def test_terminal_is_restored_when_killed(self):
        for name in ("SIGTERM", "SIGHUP"):
            with self.subTest(name):
                self.assert_hidden(self.type_into_prompt(
                    b"npf\r", 0.1, b"abcdef\r",
                    body=f"ask('PROMPT'); os.kill(os.getpid(), signal.{name}); time.sleep(20)"),
                    "KeyboardInterrupt")

    def test_ctrl_backslash_and_ctrl_z_do_nothing(self):
        self.assert_hidden(self.type_into_prompt(b"npf\r", 0.6, b"\x1c\x1a", 0.1, b"abcdef\r",
                                                 body="ask('PROMPT'); time.sleep(1.5); raise RuntimeError"),
                           "RuntimeError")

    def test_too_long_input_is_not_a_link(self):
        shown = self.type_into_prompt(b"abcdefghij" * 2000 + b"\r")
        self.assertRegex(shown, r"GOT \d{1,4} \w+ LEFT 0 True")


if __name__ == "__main__":
    unittest.main()
