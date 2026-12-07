import os
import random
import re
import subprocess
import time
import zipfile
import gzip
import zlib
import tempfile
import base64
import shutil
import socket
import sys
from io import BytesIO

import pytest
from contextlib import contextmanager
from threading import Thread
from urllib.request import urlopen, Request
from werkzeug.datastructures import Headers
from werkzeug.exceptions import RequestedRangeNotSatisfiable
from werkzeug.serving import make_server

from onionshare_cli.common import Common
from onionshare_cli.web import Web
from onionshare_cli.web.share_mode import parse_range_header
from onionshare_cli.settings import Settings
from onionshare_cli.mode_settings import ModeSettings
import onionshare_cli.web.receive_mode

# Stub requests.post, for receive mode webhook tests
webhook_url = None
webhook_data = None


def requests_post_stub(url, data, timeout, proxies):
    global webhook_url, webhook_data
    webhook_url = url
    webhook_data = data


onionshare_cli.web.receive_mode.requests.post = requests_post_stub


DEFAULT_ZW_FILENAME_REGEX = re.compile(r"^onionshare_[a-z2-7]{6}.zip$")
RANDOM_STR_REGEX = re.compile(r"^[a-z2-7]+$")


def web_obj(temp_dir, common_obj, mode, num_files=0):
    """Creates a Web object, in either share mode or receive mode, ready for testing"""
    common_obj.settings = Settings(common_obj)
    mode_settings = ModeSettings(common_obj)
    web = Web(common_obj, False, mode_settings, mode)
    web.running = True

    web.cleanup_tempdirs == []
    web.app.testing = True

    # Share mode
    if mode == "share":
        # Add files
        files = []
        for _ in range(num_files):
            with tempfile.NamedTemporaryFile(
                delete=False, dir=temp_dir.name
            ) as tmp_file:
                tmp_file.write(b"*" * 1024)
                files.append(tmp_file.name)
        web.share_mode.set_file_info(files)
    # Receive mode
    else:
        pass

    return web


@contextmanager
def record_file_streams():
    """
    Record the streams that receive mode hands to Werkzeug for uploaded file
    parts, so tests can check where the bytes of each part went
    """
    request_class = onionshare_cli.web.receive_mode.ReceiveModeRequest
    original = request_class._get_file_stream
    streams = []

    def _get_file_stream(self, *args, **kwargs):
        stream = original(self, *args, **kwargs)
        streams.append(stream)
        return stream

    request_class._get_file_stream = _get_file_stream
    try:
        yield streams
    finally:
        request_class._get_file_stream = original


class TestWeb:
    def test_share_mode(self, temp_dir, common_obj):
        web = web_obj(temp_dir, common_obj, "share", 3)
        assert web.mode == "share"
        with web.app.test_client() as c:
            # Load /
            res = c.get("/")
            res.get_data()
            assert res.status_code == 200

            # Download
            res = c.get("/download")
            res.get_data()
            assert res.status_code == 200
            assert (
                res.mimetype == "application/zip"
                or res.mimetype == "application/x-zip-compressed"
            )

    def test_share_mode_files_with_same_name(self, temp_dir, common_obj):
        web = web_obj(temp_dir, common_obj, "share")
        files = []
        for folder in ["a", "b"]:
            os.mkdir(os.path.join(temp_dir.name, folder))
            path = os.path.join(temp_dir.name, folder, "report.txt")
            with open(path, "w") as f:
                f.write(f"from {folder}")
            files.append(path)
        web.share_mode.set_file_info(files)

        with web.app.test_client() as c:
            res = c.get("/download")
            with zipfile.ZipFile(BytesIO(res.get_data())) as z:
                contents = {name: z.read(name) for name in z.namelist()}
        assert contents == {"report.txt": b"from a", "report-2.txt": b"from b"}

    def test_share_mode_folders_with_same_name(self, temp_dir, common_obj):
        web = web_obj(temp_dir, common_obj, "share")
        base = tempfile.mkdtemp(dir=temp_dir.name)
        folders = []
        for parent in ["a", "b"]:
            folder = os.path.join(base, parent, "photos")
            os.makedirs(os.path.join(folder, "nested"))
            for name in ["pic.txt", os.path.join("nested", "pic.txt")]:
                with open(os.path.join(folder, name), "w") as f:
                    f.write(f"from {parent}")
            folders.append(folder)
        # A trailing slash must not change the names
        web.share_mode.set_file_info([folders[0], folders[1] + os.sep])

        assert sorted(web.share_mode.root_files) == ["photos", "photos-2"]
        with web.app.test_client() as c:
            res = c.get("/download")
            with zipfile.ZipFile(BytesIO(res.get_data())) as z:
                contents = {name: z.read(name) for name in z.namelist()}
        assert contents == {
            "photos/pic.txt": b"from a",
            "photos/nested/pic.txt": b"from a",
            "photos-2/pic.txt": b"from b",
            "photos-2/nested/pic.txt": b"from b",
        }

    def test_share_mode_same_path_twice(self, temp_dir, common_obj):
        web = web_obj(temp_dir, common_obj, "share")
        base = tempfile.mkdtemp(dir=temp_dir.name)
        paths = []
        for name in ["report.txt", "notes.txt"]:
            paths.append(os.path.join(base, name))
            with open(paths[-1], "w") as f:
                f.write(name)
        web.share_mode.set_file_info([paths[0], paths[1], paths[0]])

        # The repeated path is shared once, under its own name
        assert sorted(web.share_mode.root_files) == ["notes.txt", "report.txt"]
        with web.app.test_client() as c:
            res = c.get("/download")
            with zipfile.ZipFile(BytesIO(res.get_data())) as z:
                assert sorted(z.namelist()) == ["notes.txt", "report.txt"]

    def test_share_mode_skipped_symlink_does_not_take_name(self, temp_dir, common_obj):
        web = web_obj(temp_dir, common_obj, "share")
        base = tempfile.mkdtemp(dir=temp_dir.name)
        paths = []
        for folder in ["a", "b", "c"]:
            os.mkdir(os.path.join(base, folder))
            paths.append(os.path.join(base, folder, "report.txt"))
        target = os.path.join(base, "target.txt")
        with open(target, "w") as f:
            f.write("target")
        os.symlink(target, paths[0])
        for path in paths[1:]:
            with open(path, "w") as f:
                f.write(path)
        web.share_mode.set_file_info(paths)

        # The symlink is not shared, so the first real file keeps the plain name
        assert web.share_mode.root_files == {
            "report.txt": paths[1],
            "report-2.txt": paths[2],
        }
        with zipfile.ZipFile(web.share_mode.download_filename) as z:
            assert sorted(z.namelist()) == ["report-2.txt", "report.txt"]

    def test_website_mode_files_with_same_name(self, temp_dir, common_obj):
        web = web_obj(temp_dir, common_obj, "website")
        base = tempfile.mkdtemp(dir=temp_dir.name)
        paths = []
        for folder in ["a", "b"]:
            os.mkdir(os.path.join(base, folder))
            paths.append(os.path.join(base, folder, "report.txt"))
            with open(paths[-1], "w") as f:
                f.write(f"from {folder}")
        web.website_mode.set_file_info(paths)

        with web.app.test_client() as c:
            listing = c.get("/").get_data(as_text=True)
            assert 'href="/report.txt"' in listing
            assert 'href="/report-2.txt"' in listing
            assert c.get("/report.txt").get_data() == b"from a"
            assert c.get("/report-2.txt").get_data() == b"from b"

    def test_share_mode_autostop_sharing_on(self, temp_dir, common_obj, temp_file_1024):
        web = web_obj(temp_dir, common_obj, "share", 3)
        web.settings.set("share", "autostop_sharing", True)

        assert web.share_mode.transfer_complete is False

        with web.app.test_client() as c:
            # Download the first time
            res = c.get("/download")
            res.get_data()
            assert res.status_code == 200
            assert (
                res.mimetype == "application/zip"
                or res.mimetype == "application/x-zip-compressed"
            )

            # The share is over: it must be stopped, and serves nothing more meanwhile
            assert web.share_mode.transfer_complete is True
            for path in ["/download", "/"]:
                res = c.get(path)
                assert res.status_code == 200
                assert res.mimetype == "text/html"
                assert b"download in progress" in res.get_data()

    def test_share_mode_autostop_sharing_on_canceled(
        self, temp_dir, common_obj, temp_file_1024
    ):
        web = web_obj(temp_dir, common_obj, "share", 3)
        web.settings.set("share", "autostop_sharing", True)

        # The server is being stopped, so the download gets canceled
        web.stop_q.put(True)
        with web.app.test_client() as c:
            res = c.get("/download")
            res.get_data()

        # A canceled download doesn't count as the files having been sent
        assert web.share_mode.transfer_complete is False

        # Starting the share again resets the state
        web.share_mode.transfer_complete = True
        web.share_mode.set_file_info([temp_file_1024])
        assert web.share_mode.transfer_complete is False

    def test_share_mode_autostop_sharing_off(
        self, temp_dir, common_obj, temp_file_1024
    ):
        web = web_obj(temp_dir, common_obj, "share", 3)
        web.settings.set("share", "autostop_sharing", False)

        assert web.running is True

        with web.app.test_client() as c:
            # Download twice
            for _ in range(2):
                res = c.get("/download")
                res.get_data()
                assert res.status_code == 200
                assert (
                    res.mimetype == "application/zip"
                    or res.mimetype == "application/x-zip-compressed"
                )
            assert web.share_mode.transfer_complete is False
            assert web.running is True

    def test_share_mode_autostop_sharing_waits_for_slow_recipient(
        self, temp_dir, common_obj
    ):
        """
        The transfer only counts as complete (which is when the CLI and the GUI stop
        the server) once the recipient actually has all of it, not when the last
        chunk has merely been handed to Waitress.
        """
        web = web_obj(temp_dir, common_obj, "share")
        web.settings.set("share", "autostop_sharing", True)
        contents = os.urandom(12 * 1024 * 1024)
        filename = os.path.join(temp_dir.name, "big.bin")
        with open(filename, "wb") as f:
            f.write(contents)
        web.share_mode.set_file_info([filename])

        def final_progress_seen():
            events = []
            while not web.q.empty():
                events.append(web.q.get())
            return any(
                e["type"] == web.REQUEST_PROGRESS
                and e["data"]["bytes"] == len(contents)
                for e in events
            )

        with live_waitress_server(web) as port:
            # A recipient that is slow to read, as over Tor
            sock = socket.socket()
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            sock.connect(("127.0.0.1", port))
            sock.sendall(
                b"GET /download HTTP/1.1\r\nHost: localhost\r\n"
                b"Connection: close\r\n\r\n"
            )
            received = b""
            while b"\r\n\r\n" not in received:
                received += sock.recv(4096)
            headers, body = received.split(b"\r\n\r\n", 1)
            assert headers.startswith(b"HTTP/1.1 200")

            # The whole file has been read from disk, but much of it hasn't been sent
            time.sleep(1.5)
            assert web.unsent_response_bytes() > 0
            assert web.share_mode.transfer_complete is False
            assert not final_progress_seen()

            # Nobody else can download meanwhile
            with urlopen(f"http://127.0.0.1:{port}/download") as res:
                assert b"download in progress" in res.read()

            # Now the recipient reads the rest, and gets all of it
            while True:
                data = sock.recv(1024 * 1024)
                if not data:
                    break
                body += data
            sock.close()
            assert body == contents

            for _ in range(50):
                if web.share_mode.transfer_complete:
                    break
                time.sleep(0.1)
            assert web.share_mode.transfer_complete is True
            assert final_progress_seen()

    def test_wait_for_responses_to_be_sent(self, temp_dir, common_obj):
        web = web_obj(temp_dir, common_obj, "share")

        # No server running: nothing to wait for
        assert web.unsent_response_bytes() == 0
        web.wait_for_responses_to_be_sent()

        class Channel:
            total_outbufs_len = 1000

        class Trigger:
            pass

        channel = Channel()
        web.waitress = type("FakeWaitress", (), {})()
        web.waitress._map = {1: channel, 2: Trigger()}
        assert web.unsent_response_bytes() == 1000

        # A recipient that stops reading doesn't keep the share up forever
        start = time.monotonic()
        web.wait_for_responses_to_be_sent(stall_timeout=0.5)
        assert 0.5 <= time.monotonic() - start < 5

        # Data still flowing counts as progress
        def drain():
            while channel.total_outbufs_len > 0:
                time.sleep(0.05)
                channel.total_outbufs_len -= 100

        drainer = Thread(target=drain)
        drainer.start()
        web.wait_for_responses_to_be_sent(stall_timeout=0.5)
        drainer.join()
        assert web.unsent_response_bytes() == 0

        # Stopping the server cuts the wait short
        channel.total_outbufs_len = 1000
        web.stop_q.put(True)
        start = time.monotonic()
        web.wait_for_responses_to_be_sent(stall_timeout=30)
        assert time.monotonic() - start < 1
        web.waitress = None

    def test_receive_mode(self, temp_dir, common_obj):
        web = web_obj(temp_dir, common_obj, "receive")
        assert web.mode == "receive"

        with web.app.test_client() as c:
            # Load / with valid auth
            res = c.get(
                "/",
            )
            res.get_data()
            assert res.status_code == 200

    def test_receive_mode_page_has_upload_ui(self, temp_dir, common_obj):
        """
        The receive index page must include the #uploads container and the
        receive.js script reference. The JS upload-progress UX (including the
        indeterminate progress bar and the Tor-traversal warning added in
        issue #1876) is appended into #uploads at runtime; if either element
        is missing the warning will silently never appear.
        """
        web = web_obj(temp_dir, common_obj, "receive")
        with web.app.test_client() as c:
            res = c.get("/")
            html = res.get_data(as_text=True)
            assert res.status_code == 200
            # Container where JS appends upload-progress divs
            assert 'id="uploads"' in html
            # Script that drives the upload progress UX
            assert "receive.js" in html

    def test_receive_mode_page_shows_max_upload_size(self, temp_dir, common_obj):
        """A configured maximum upload size is shown to senders"""
        web = web_obj(temp_dir, common_obj, "receive")
        web.settings.set("receive", "max_upload_size", 1024 * 1024)

        with web.app.test_client() as c:
            html = c.get("/").get_data(as_text=True)
            assert "Maximum upload size: 1.0 MiB" in html

        # With the lifespan option, the wording makes the total clear
        web.settings.set("receive", "max_upload_size_total", True)
        with web.app.test_client() as c:
            html = c.get("/").get_data(as_text=True)
            assert "Maximum upload size for this service: 1.0 MiB" in html

    def test_receive_mode_webhook(self, temp_dir, common_obj):
        global webhook_url, webhook_data
        webhook_url = None
        webhook_data = None

        web = web_obj(temp_dir, common_obj, "receive")
        assert web.mode == "receive"
        web.settings.set("receive", "webhook_url", "http://127.0.0.1:1337/example")
        web.proxies = None
        assert (
            web.settings.get("receive", "webhook_url")
            == "http://127.0.0.1:1337/example"
        )

        with web.app.test_client() as c:
            res = c.get("/")
            res.get_data()
            assert res.status_code == 200

            res = c.post(
                "/upload-ajax",
                buffered=True,
                content_type="multipart/form-data",
                data={"file[]": (BytesIO(b"THIS IS A TEST FILE"), "new_york.jpg")},
            )
            res.get_data()
            assert res.status_code == 200

            assert webhook_url == "http://127.0.0.1:1337/example"
            assert webhook_data == "1 file submitted to OnionShare"

    def test_receive_mode_message_no_files(self, temp_dir, common_obj):
        web = web_obj(temp_dir, common_obj, "receive")

        data_dir = os.path.join(temp_dir.name, "OnionShare")
        os.makedirs(data_dir, exist_ok=True)

        web.settings.set("receive", "data_dir", data_dir)

        with web.app.test_client() as c:
            res = c.post(
                "/upload-ajax",
                buffered=True,
                content_type="multipart/form-data",
                data={"text": "you know just sending an anonymous message"},
            )
            content = res.get_data()
            assert res.status_code == 200
            assert b"Message submitted" in content

        # ~/OnionShare should have a folder for the date
        filenames = os.listdir(data_dir)
        assert len(filenames) == 1
        data_dir_date = os.path.join(data_dir, filenames[0])

        # The date folder should have a single message txt file, no folders
        filenames = os.listdir(data_dir_date)
        assert len(filenames) == 1
        assert filenames[0].endswith("-message.txt")

        shutil.rmtree(data_dir)

    def test_receive_mode_message_and_files(self, temp_dir, common_obj):
        web = web_obj(temp_dir, common_obj, "receive")

        data_dir = os.path.join(temp_dir.name, "OnionShare")
        os.makedirs(data_dir, exist_ok=True)

        web.settings.set("receive", "data_dir", data_dir)

        with web.app.test_client() as c:
            res = c.post(
                "/upload-ajax",
                buffered=True,
                content_type="multipart/form-data",
                data={
                    "file[]": (BytesIO(b"THIS IS A TEST FILE"), "new_york.jpg"),
                    "text": "you know just sending an anonymous message",
                },
            )
            content = res.get_data()
            assert res.status_code == 200
            assert b"Message submitted, uploaded new_york.jpg" in content

        # Date folder should have a time folder with new_york.jpg, and a text message file
        data_dir_date = os.path.join(data_dir, os.listdir(data_dir)[0])
        filenames = os.listdir(data_dir_date)
        assert len(filenames) == 2
        time_str = filenames[0][0:12]
        assert time_str in filenames
        assert f"{time_str}-message.txt" in filenames
        data_dir_time = os.path.join(data_dir_date, time_str)
        assert os.path.isdir(data_dir_time)
        assert os.path.exists(os.path.join(data_dir_time, "new_york.jpg"))

        shutil.rmtree(data_dir)

    def test_receive_mode_files_no_message(self, temp_dir, common_obj):
        web = web_obj(temp_dir, common_obj, "receive")

        data_dir = os.path.join(temp_dir.name, "OnionShare")
        os.makedirs(data_dir, exist_ok=True)

        web.settings.set("receive", "data_dir", data_dir)

        with web.app.test_client() as c:
            res = c.post(
                "/upload-ajax",
                buffered=True,
                content_type="multipart/form-data",
                data={"file[]": (BytesIO(b"THIS IS A TEST FILE"), "new_york.jpg")},
            )
            content = res.get_data()
            assert res.status_code == 200
            assert b"Uploaded new_york.jpg" in content

        # Date folder should have just a time folder with new_york.jpg
        data_dir_date = os.path.join(data_dir, os.listdir(data_dir)[0])
        print(data_dir_date)
        filenames = os.listdir(data_dir_date)
        assert len(filenames) == 1
        time_str = filenames[0][0:12]
        assert time_str in filenames
        assert f"{time_str}-message.txt" not in filenames
        data_dir_time = os.path.join(data_dir_date, time_str)
        assert os.path.isdir(data_dir_time)
        assert os.path.exists(os.path.join(data_dir_time, "new_york.jpg"))

        shutil.rmtree(data_dir)

    def test_receive_mode_keeps_files_with_non_ascii_names(self, temp_dir, common_obj):
        web = web_obj(temp_dir, common_obj, "receive")

        data_dir = os.path.join(temp_dir.name, "OnionShare")
        os.makedirs(data_dir, exist_ok=True)

        web.settings.set("receive", "data_dir", data_dir)

        with web.app.test_client() as c:
            res = c.post(
                "/upload-ajax",
                buffered=True,
                content_type="multipart/form-data",
                data={
                    "file[]": [
                        (BytesIO(b"PHOTO 1"), "\u7167\u7247.jpg"),
                        (BytesIO(b"PHOTO 2"), "\u6587\u4ef6.jpg"),
                    ]
                },
            )
            assert res.status_code == 200

        # Both files are kept, each with its own content
        data_dir_date = os.path.join(data_dir, os.listdir(data_dir)[0])
        data_dir_time = os.path.join(data_dir_date, os.listdir(data_dir_date)[0])
        contents = []
        for filename in os.listdir(data_dir_time):
            with open(os.path.join(data_dir_time, filename), "rb") as f:
                contents.append(f.read())
        assert sorted(contents) == [b"PHOTO 1", b"PHOTO 2"]

        shutil.rmtree(data_dir)

    def test_receive_mode_keeps_files_with_long_non_ascii_names(
        self, temp_dir, common_obj
    ):
        web = web_obj(temp_dir, common_obj, "receive")

        data_dir = os.path.join(temp_dir.name, "OnionShare")
        os.makedirs(data_dir, exist_ok=True)

        web.settings.set("receive", "data_dir", data_dir)

        # 70 Chinese characters is a valid name on the uploader's disk (214
        # bytes), but more than 255 bytes once transliterated
        long_name = "照" * 70 + ".jpg"

        with web.app.test_client() as c:
            res = c.post(
                "/upload-ajax",
                buffered=True,
                content_type="multipart/form-data",
                data={
                    "file[]": [
                        (BytesIO(b"PHOTO"), long_name),
                        (BytesIO(b"NOTES"), "notes.txt"),
                    ]
                },
            )
            assert res.status_code == 200
            assert b"error_flashes" not in res.data

        # Both files are kept, and the long one keeps its extension
        data_dir_date = os.path.join(data_dir, os.listdir(data_dir)[0])
        data_dir_time = os.path.join(data_dir_date, os.listdir(data_dir_date)[0])
        filenames = os.listdir(data_dir_time)
        assert len(filenames) == 2
        assert "notes.txt" in filenames
        long_saved = [f for f in filenames if f != "notes.txt"][0]
        assert long_saved.startswith("Zhao_Zhao_")
        assert long_saved.endswith(".jpg")
        assert len(long_saved.encode()) <= 255 - len("-999.part")
        with open(os.path.join(data_dir_time, long_saved), "rb") as f:
            assert f.read() == b"PHOTO"

        shutil.rmtree(data_dir)

    def test_receive_mode_no_message_no_files(self, temp_dir, common_obj):
        web = web_obj(temp_dir, common_obj, "receive")

        data_dir = os.path.join(temp_dir.name, "OnionShare")
        os.makedirs(data_dir, exist_ok=True)

        web.settings.set("receive", "data_dir", data_dir)

        with web.app.test_client() as c:
            res = c.post(
                "/upload-ajax",
                buffered=True,
                content_type="multipart/form-data",
                data={},
            )
            content = res.get_data()
            assert res.status_code == 200
            assert b"Nothing submitted" in content

        # There should be no receive date directory
        data_dir_date = os.listdir(data_dir)
        assert len(data_dir_date) == 0

        shutil.rmtree(data_dir)

    def test_receive_mode_upload_after_autostop_timer_expired(self, temp_dir, common_obj):
        """
        Uploads that arrive after the autostop timer has expired should be
        rejected cleanly (not with a 500 error), for both the plain /upload
        route used by non-JS form submissions, and /upload-ajax
        """
        web = web_obj(temp_dir, common_obj, "receive")

        data_dir = os.path.join(temp_dir.name, "OnionShare")
        os.makedirs(data_dir, exist_ok=True)
        web.settings.set("receive", "data_dir", data_dir)

        # Simulate the autostop timer running out
        web.receive_mode.can_upload = False

        with web.app.test_client() as c:
            # Plain (non-JS) form submission to /upload
            res = c.post(
                "/upload",
                buffered=True,
                content_type="multipart/form-data",
                data={"file[]": (BytesIO(b"THIS IS A TEST FILE"), "new_york.jpg")},
            )
            res.get_data()
            assert res.status_code == 302

            # Follow the redirect to pick up the flash message
            res = c.get("/")
            content = res.get_data()
            assert res.status_code == 200
            assert b"Uploads are no longer being accepted" in content

            # Ajax submission to /upload-ajax
            res = c.post(
                "/upload-ajax",
                buffered=True,
                content_type="multipart/form-data",
                data={"file[]": (BytesIO(b"THIS IS A TEST FILE"), "new_york.jpg")},
            )
            res.get_data()
            assert res.status_code == 403

        # Nothing should have been saved to the data dir
        assert os.listdir(data_dir) == []

        shutil.rmtree(data_dir)

    def test_receive_mode_upload_admitted_before_autostop_timer_expired(
        self, temp_dir, common_obj
    ):
        """
        An upload that was admitted (started) before the autostop timer
        expired should be allowed to finish normally with its success
        message and webhook, even if the timer ran out while it was in
        progress
        """
        global webhook_url, webhook_data
        webhook_url = None
        webhook_data = None

        web = web_obj(temp_dir, common_obj, "receive")

        data_dir = os.path.join(temp_dir.name, "OnionShare")
        os.makedirs(data_dir, exist_ok=True)
        web.settings.set("receive", "data_dir", data_dir)
        web.settings.set("receive", "webhook_url", "http://127.0.0.1:1337/example")
        web.proxies = None

        with web.app.test_client() as c:
            res = c.post(
                "/upload-ajax",
                buffered=True,
                content_type="multipart/form-data",
                data={"file[]": (BytesIO(b"THIS IS A TEST FILE"), "new_york.jpg")},
            )
            content = res.get_data()
            assert res.status_code == 200
            assert b"Uploaded new_york.jpg" in content

            # Simulate the autostop timer running out while the upload
            # was in progress
            web.receive_mode.can_upload = False

            res = c.post(
                "/upload-ajax",
                buffered=True,
                content_type="multipart/form-data",
                data={"file[]": (BytesIO(b"THIS IS A TEST FILE"), "new_york.jpg")},
            )
            res.get_data()
            assert res.status_code == 403

        # The admitted upload should have been saved
        data_dir_date = os.path.join(data_dir, os.listdir(data_dir)[0])
        filenames = os.listdir(data_dir_date)
        assert len(filenames) == 1
        data_dir_time = os.path.join(data_dir_date, filenames[0][0:12])
        assert os.path.exists(os.path.join(data_dir_time, "new_york.jpg"))

        # And the webhook should have fired
        assert webhook_url == "http://127.0.0.1:1337/example"
        assert webhook_data == "1 file submitted to OnionShare"

        shutil.rmtree(data_dir)

    def test_receive_mode_discarded_upload_stream_keeps_nothing(self):
        """
        The stream used for rejected file parts must not hold on to the bytes
        written to it, or a rejected upload of any size ends up in memory
        """
        stream = onionshare_cli.web.receive_mode.DiscardedUploadStream()
        assert stream.write(b"*" * 65536) == 65536
        stream.writelines([b"*" * 1024, b"*" * 1024])
        assert stream.getvalue() == b""
        assert stream.getbuffer().nbytes == 0
        stream.seek(0)
        assert stream.read() == b""

    def test_receive_mode_disable_files_discards_file(self, temp_dir, common_obj):
        """
        With file uploads disabled, a submitted file is refused, written
        nowhere, and its bytes are not kept in memory
        """
        web = web_obj(temp_dir, common_obj, "receive")
        data_dir = os.path.join(temp_dir.name, "OnionShare-disable-files")
        os.makedirs(data_dir, exist_ok=True)
        web.settings.set("receive", "data_dir", data_dir)
        web.settings.set("receive", "disable_files", True)

        with record_file_streams() as streams:
            with web.app.test_client() as c:
                res = c.post(
                    "/upload-ajax",
                    buffered=True,
                    content_type="multipart/form-data",
                    data={"file[]": (BytesIO(b"*" * 100000), "new_york.jpg")},
                )
                content = res.get_data()
                assert res.status_code == 200
                assert b"File uploads are not allowed" in content

        assert len(streams) == 1
        assert isinstance(
            streams[0], onionshare_cli.web.receive_mode.DiscardedUploadStream
        )

        assert os.listdir(data_dir) == []
        shutil.rmtree(data_dir)

    def test_receive_mode_disable_files_rejects_big_body(self, temp_dir, common_obj):
        """
        With file uploads disabled, a request body bigger than the largest
        possible text message is refused before it is parsed, even though no
        maximum upload size is set
        """
        web = web_obj(temp_dir, common_obj, "receive")
        data_dir = os.path.join(temp_dir.name, "OnionShare-disable-files-big")
        os.makedirs(data_dir, exist_ok=True)
        web.settings.set("receive", "data_dir", data_dir)
        web.settings.set("receive", "disable_files", True)
        assert web.settings.get("receive", "max_upload_size") == 0

        with web.app.test_client() as c:
            # As a file
            res = c.post(
                "/upload-ajax",
                buffered=True,
                content_type="multipart/form-data",
                data={"file[]": (BytesIO(b"*" * (3 * 1024 * 1024)), "big.bin")},
            )
            res.get_data()
            assert res.status_code == 413

            # As lots of form fields, each under the per-field limit
            fields = {f"field{i}": "*" * (1024 * 1024) for i in range(4)}
            for path in ["/upload-ajax", "/upload"]:
                res = c.post(
                    path,
                    buffered=True,
                    content_type="multipart/form-data",
                    data=fields,
                )
                res.get_data()
                assert res.status_code == 413

        assert os.listdir(data_dir) == []
        shutil.rmtree(data_dir)

    def test_receive_mode_disable_files_allows_longest_message(
        self, temp_dir, common_obj
    ):
        """
        The request size ceiling for a text-only service must not get in the
        way of the longest message allowed, even with 4-byte characters
        """
        web = web_obj(temp_dir, common_obj, "receive")
        data_dir = os.path.join(temp_dir.name, "OnionShare-disable-files-msg")
        os.makedirs(data_dir, exist_ok=True)
        web.settings.set("receive", "data_dir", data_dir)
        web.settings.set("receive", "disable_files", True)

        message = "\U0001f9c5" * 524288
        with web.app.test_client() as c:
            res = c.post(
                "/upload-ajax",
                buffered=True,
                content_type="multipart/form-data",
                data={"text": message},
            )
            content = res.get_data()
            assert res.status_code == 200
            assert b"Message submitted" in content

        saved = []
        for root, _, filenames in os.walk(data_dir):
            saved += [os.path.join(root, f) for f in filenames]
        assert len(saved) == 1
        assert saved[0].endswith("-message.txt")
        with open(saved[0], encoding="utf-8") as f:
            assert f.read() == message

        shutil.rmtree(data_dir)

    def test_receive_mode_message_saved_as_utf8(
        self, temp_dir, common_obj, monkeypatch
    ):
        """
        A text message is saved as UTF-8, even when the platform's default
        encoding cannot represent it (e.g. cp1252 or cp949 on Windows)
        """
        real_open = open

        def open_with_legacy_default(file, mode="r", *args, **kwargs):
            if "b" not in mode and not args:
                kwargs.setdefault("encoding", "cp1252")
            return real_open(file, mode, *args, **kwargs)

        monkeypatch.setattr(
            onionshare_cli.web.receive_mode,
            "open",
            open_with_legacy_default,
            raising=False,
        )

        web = web_obj(temp_dir, common_obj, "receive")
        data_dir = os.path.join(temp_dir.name, "OnionShare-utf8-msg")
        os.makedirs(data_dir, exist_ok=True)
        web.settings.set("receive", "data_dir", data_dir)

        message = "Łukasz ✨ 안녕하세요"
        with web.app.test_client() as c:
            res = c.post(
                "/upload-ajax",
                buffered=True,
                content_type="multipart/form-data",
                data={"text": message},
            )
            assert res.status_code == 200
            assert b"Message submitted" in res.get_data()

        saved = []
        for root, _, filenames in os.walk(data_dir):
            saved += [os.path.join(root, f) for f in filenames]
        assert len(saved) == 1
        assert saved[0].endswith("-message.txt")
        with real_open(saved[0], encoding="utf-8") as f:
            assert f.read() == message

        shutil.rmtree(data_dir)

    def test_receive_mode_empty_filename_discards_file(self, temp_dir, common_obj):
        """
        A file part with an empty filename is ignored, and its bytes are not
        kept in memory either
        """
        web = web_obj(temp_dir, common_obj, "receive")
        data_dir = os.path.join(temp_dir.name, "OnionShare-empty-filename")
        os.makedirs(data_dir, exist_ok=True)
        web.settings.set("receive", "data_dir", data_dir)

        boundary = "OnionShareTestBoundary"
        body = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file[]"; filename=""\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode()
        body += b"*" * 100000
        body += f"\r\n--{boundary}--\r\n".encode()

        with record_file_streams() as streams:
            with web.app.test_client() as c:
                res = c.post(
                    "/upload-ajax",
                    content_type=f"multipart/form-data; boundary={boundary}",
                    data=body,
                )
                content = res.get_data()
                assert res.status_code == 200
                assert b"Nothing submitted" in content

        assert len(streams) == 1
        assert isinstance(
            streams[0], onionshare_cli.web.receive_mode.DiscardedUploadStream
        )

        assert os.listdir(data_dir) == []
        shutil.rmtree(data_dir)

    def test_receive_mode_max_upload_size_rejects_too_big(self, temp_dir, common_obj):
        """
        An upload larger than the configured maximum upload size is rejected,
        and nothing is written to disk.
        """
        web = web_obj(temp_dir, common_obj, "receive")

        data_dir = os.path.join(temp_dir.name, "OnionShare")
        os.makedirs(data_dir, exist_ok=True)

        web.settings.set("receive", "data_dir", data_dir)
        web.settings.set("receive", "max_upload_size", 1024)

        with web.app.test_client() as c:
            res = c.post(
                "/upload-ajax",
                buffered=True,
                content_type="multipart/form-data",
                data={"file[]": (BytesIO(b"*" * 2048), "too_big.bin")},
            )
            content = res.get_data()
            assert res.status_code == 413
            assert b"too large" in content

        # The data dir should be empty, with no partial files left behind
        assert os.listdir(data_dir) == []

        shutil.rmtree(data_dir)

    def test_receive_mode_max_upload_size_allows_small(self, temp_dir, common_obj):
        """An upload within the configured maximum upload size is accepted"""
        web = web_obj(temp_dir, common_obj, "receive")

        data_dir = os.path.join(temp_dir.name, "OnionShare")
        os.makedirs(data_dir, exist_ok=True)

        web.settings.set("receive", "data_dir", data_dir)
        web.settings.set("receive", "max_upload_size", 1024)

        with web.app.test_client() as c:
            res = c.post(
                "/upload-ajax",
                buffered=True,
                content_type="multipart/form-data",
                data={"file[]": (BytesIO(b"*" * 512), "small.bin")},
            )
            content = res.get_data()
            assert res.status_code == 200
            assert b"Uploaded small.bin" in content

        data_dir_date = os.path.join(data_dir, os.listdir(data_dir)[0])
        time_str = os.listdir(data_dir_date)[0][0:12]
        assert os.path.exists(os.path.join(data_dir_date, time_str, "small.bin"))

        shutil.rmtree(data_dir)

    def test_receive_mode_max_upload_size_total(self, temp_dir, common_obj):
        """
        With the maximum applied to the service's entire lifespan, the service
        refuses all further uploads once the total maximum is reached.
        """
        web = web_obj(temp_dir, common_obj, "receive")

        data_dir = os.path.join(temp_dir.name, "OnionShare")
        os.makedirs(data_dir, exist_ok=True)

        web.settings.set("receive", "data_dir", data_dir)
        web.settings.set("receive", "max_upload_size", 1024)
        web.settings.set("receive", "max_upload_size_total", True)

        with web.app.test_client() as c:
            # First upload fits
            res = c.post(
                "/upload-ajax",
                buffered=True,
                content_type="multipart/form-data",
                data={"file[]": (BytesIO(b"*" * 512), "first.bin")},
            )
            res.get_data()
            assert res.status_code == 200

            # Second upload uses up the remaining budget
            res = c.post(
                "/upload-ajax",
                buffered=True,
                content_type="multipart/form-data",
                data={"file[]": (BytesIO(b"*" * 512), "second.bin")},
            )
            res.get_data()
            assert res.status_code == 200

        assert web.receive_mode.total_upload_size == 1024
        assert web.receive_mode.can_upload is False

        # Any further upload is refused
        with web.app.test_client() as c:
            res = c.post(
                "/upload-ajax",
                buffered=True,
                content_type="multipart/form-data",
                data={"file[]": (BytesIO(b"*"), "third.bin")},
            )
            res.get_data()
            assert res.status_code == 403

        all_files = []
        for _root, _dirs, files in os.walk(data_dir):
            all_files.extend(files)
        assert "third.bin" not in all_files

        shutil.rmtree(data_dir)

    def test_public_mode_on(self, temp_dir, common_obj):
        web = web_obj(temp_dir, common_obj, "receive")
        web.settings.set("general", "public", True)

        with web.app.test_client() as c:
            # Loading / should work without auth
            res = c.get("/")
            res.get_data()
            assert res.status_code == 200

    def test_cleanup(self, common_obj, temp_dir_1024):
        web = web_obj(temp_dir_1024, common_obj, "share", 3)

        temp_dir = tempfile.TemporaryDirectory()

        web.cleanup_tempdirs = [temp_dir]
        web.cleanup()

        assert os.path.exists(temp_dir.name) is False

        assert web.cleanup_tempdirs == []


class TestZipWriterDefault:
    @pytest.mark.parametrize(
        "test_input",
        (
            f"onionshare_{''.join(random.choice('abcdefghijklmnopqrstuvwxyz234567') for _ in range(6))}.zip"
            for _ in range(50)
        ),
    )
    def test_default_zw_filename_regex(self, test_input):
        assert bool(DEFAULT_ZW_FILENAME_REGEX.match(test_input))

    def test_zw_filename(self, default_zw):
        zw_filename = os.path.basename(default_zw.zip_filename)
        assert bool(DEFAULT_ZW_FILENAME_REGEX.match(zw_filename))

    def test_zipfile_filename_matches_zipwriter_filename(self, default_zw):
        assert default_zw.z.filename == default_zw.zip_filename

    def test_zipfile_allow_zip64(self, default_zw):
        assert default_zw.z._allowZip64 is True

    def test_zipfile_mode(self, default_zw):
        assert default_zw.z.mode == "w"

    def test_callback(self, default_zw):
        assert default_zw.processed_size_callback(None) is None

    def test_add_file(self, default_zw, temp_file_1024_delete):
        default_zw.add_file(temp_file_1024_delete.name)
        zipfile_info = default_zw.z.getinfo(
            os.path.basename(temp_file_1024_delete.name)
        )

        assert zipfile_info.compress_type == zipfile.ZIP_DEFLATED
        assert zipfile_info.file_size == 1024

    def test_add_directory(self, temp_dir_1024_delete, default_zw):
        previous_size = default_zw._size  # size before adding directory
        default_zw.add_dir(temp_dir_1024_delete)
        assert default_zw._size == previous_size + 1024

    @pytest.mark.parametrize("trailing", ["", os.sep])
    def test_add_directory_arcname(self, temp_dir, default_zw, trailing):
        folder = os.path.join(tempfile.mkdtemp(dir=temp_dir.name), f"photos{len(trailing)}")
        os.makedirs(os.path.join(folder, "nested"))
        for name in ["pic.txt", os.path.join("nested", "pic.txt")]:
            with open(os.path.join(folder, name), "w") as f:
                f.write("pic")

        before = set(default_zw.z.namelist())
        default_zw.add_dir(folder + trailing)
        default_zw.add_dir(folder + trailing, f"renamed{len(trailing)}")
        assert set(default_zw.z.namelist()) - before == {
            f"photos{len(trailing)}/pic.txt",
            f"photos{len(trailing)}/nested/pic.txt",
            f"renamed{len(trailing)}/pic.txt",
            f"renamed{len(trailing)}/nested/pic.txt",
        }


class TestZipWriterCustom:
    @pytest.mark.parametrize(
        "test_input",
        (
            Common.random_string(
                random.randint(2, 50), random.choice((None, random.randint(2, 50)))
            )
            for _ in range(50)
        ),
    )
    def test_random_string_regex(self, test_input):
        assert bool(RANDOM_STR_REGEX.match(test_input))

    def test_custom_filename(self, custom_zw):
        assert bool(RANDOM_STR_REGEX.match(custom_zw.zip_filename))

    def test_custom_callback(self, custom_zw):
        assert custom_zw.processed_size_callback(None) == "custom_callback"


def check_unsupported(cmd: str, args: list):
    cmd_args = [cmd]
    cmd_args.extend(args)
    skip = False

    try:
        subprocess.check_call(cmd_args)
    except Exception:
        skip = True

    return pytest.mark.skipif(skip, reason="Command {!r} not supported".format(cmd))


@contextmanager
def live_server(web):
    server = make_server("127.0.0.1", 0, web.app)
    port = server.socket.getsockname()[1]
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()

    url = "http://127.0.0.1:{}".format(port)
    req = Request(url)

    try:
        attempts = 20
        while True:
            try:
                urlopen(req)
                break
            except Exception:
                attempts -= 1
                if attempts > 0:
                    time.sleep(0.5)
                else:
                    raise

        yield url + "/download"
    finally:
        server.shutdown()
        thread.join(timeout=5)


@contextmanager
def live_waitress_server(web):
    """Run the web app in Waitress, the way OnionShare does, and yield its port"""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    thread = Thread(target=web.start, args=(port,), daemon=True)
    thread.start()
    try:
        for _ in range(50):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError:
                time.sleep(0.1)
        yield port
    finally:
        web.stop(port)
        thread.join(timeout=10)
        assert not thread.is_alive()


class TestRangeRequests:

    VALID_RANGES = [
        (None, 500, [(0, 499)]),
        ("bytes=0", 500, [(0, 499)]),
        ("bytes=100", 500, [(100, 499)]),
        ("bytes=100-", 500, [(100, 499)]),  # not in the RFC, but how curl sends
        ("bytes=0-99", 500, [(0, 99)]),
        ("bytes=0-599", 500, [(0, 499)]),
        ("bytes=0-0", 500, [(0, 0)]),
        ("bytes=-100", 500, [(400, 499)]),
        ("bytes=-500", 500, [(0, 499)]),
        ("bytes=-99999999", 500, [(0, 499)]),  # a suffix longer than the file
        ("bytes=0-99,100-199", 500, [(0, 199)]),
        ("bytes=0-100,100-199", 500, [(0, 199)]),
        ("bytes=0-99,101-199", 500, [(0, 99), (101, 199)]),
        ("bytes=0-199,100-299", 500, [(0, 299)]),
        ("bytes=0-99,200-299", 500, [(0, 99), (200, 299)]),
    ]

    INVALID_RANGES = [
        "bytes=200-100",
        "bytes=0-100,300-200",
        "bytes=500",
        "bytes=500-",
        "bytes=600-700",
        "bytes=-0",
    ]

    def test_parse_ranges(self):
        for case in self.VALID_RANGES:
            (header, target_size, expected) = case
            parsed = parse_range_header(header, target_size)
            assert parsed == expected, case

        for invalid in self.INVALID_RANGES:
            with pytest.raises(RequestedRangeNotSatisfiable):
                parse_range_header(invalid, 500)

    @pytest.mark.parametrize(
        "method, headers",
        [
            ("HEAD", {}),
            ("GET", {"If-Unmodified-Since": "Thu, 01 Jan 1970 00:00:00 GMT"}),
        ],
    )
    def test_download_without_body_is_not_a_download_in_progress(
        self, temp_dir, common_obj, method, headers
    ):
        """
        The GUI only hears that a download started once the file is being sent.
        A HEAD or 304 response sends nothing, and would never be followed by a
        progress or canceled event, keeping the share from auto-stopping.
        """
        web = web_obj(temp_dir, common_obj, "share", 1)
        with web.app.test_client() as client:
            res = client.open("/download", method=method, headers=headers)
            res.get_data()
            assert res.status_code in (200, 304)

        events = []
        while not web.q.empty():
            events.append(web.q.get()["type"])
        assert web.REQUEST_STARTED not in events

        # A real download still reports it started, then finished
        with web.app.test_client() as client:
            res = client.get("/download")
            res.get_data()
        events = []
        while not web.q.empty():
            events.append(web.q.get()["type"])
        assert events[0] == web.REQUEST_STARTED
        assert web.REQUEST_PROGRESS in events

    def test_individual_file_visitor_disconnect_is_canceled(self, temp_dir, common_obj):
        """
        A visitor going away part way through an individual file download is
        reported as canceled, and the share isn't left looking busy.
        """
        web = web_obj(temp_dir, common_obj, "share")
        web.settings.set("share", "autostop_sharing", False)
        share_dir = tempfile.mkdtemp(dir=temp_dir.name)
        with open(os.path.join(share_dir, "big.bin"), "wb") as f:
            f.write(os.urandom(40 * 1024 * 1024))
        with open(os.path.join(share_dir, "small.txt"), "w") as f:
            f.write("small")
        web.share_mode.set_file_info([share_dir])
        path = "/big.bin"

        with live_waitress_server(web) as port:
            sock = socket.socket()
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            sock.settimeout(10)
            sock.connect(("127.0.0.1", port))
            sock.sendall(f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n".encode())
            received = sock.recv(65536)
            assert received.startswith(b"HTTP/1.1 200")
            while len(received) < 256 * 1024:
                received += sock.recv(65536)
            sock.close()

            events = []
            for _ in range(100):
                while not web.q.empty():
                    events.append(web.q.get()["type"])
                if web.REQUEST_INDIVIDUAL_FILE_CANCELED in events:
                    break
                time.sleep(0.1)
            assert web.REQUEST_INDIVIDUAL_FILE_CANCELED in events
            assert web.done is True

    def test_autostop_sharing_unsatisfiable_range_does_not_lock_share(
        self, temp_dir, common_obj
    ):
        """
        A Range starting past the end of the file is refused before the download
        starts, so it can't leave the share stuck in "download in progress".
        """
        web = web_obj(temp_dir, common_obj, "share", 1)
        web.settings.set("share", "autostop_sharing", True)

        with web.app.test_client() as client:
            for range_header in ["bytes=999999-", "bytes=-0"]:
                res = client.get("/download", headers={"Range": range_header})
                res.get_data()
                assert res.status_code == 416

            assert web.share_mode.download_in_progress is False

            res = client.get("/download")
            res.get_data()
            assert res.status_code == 200
            assert web.share_mode.transfer_complete is True

    def test_autostop_sharing_visitor_disconnect_releases_share(
        self, temp_dir, common_obj
    ):
        """
        If a visitor goes away part way through a download, the share is free
        again for the next download instead of refusing everyone.
        """
        web = web_obj(temp_dir, common_obj, "share")
        web.settings.set("share", "autostop_sharing", True)
        filename = os.path.join(temp_dir.name, "disconnect.bin")
        # Bigger than Waitress' output buffer (16 MiB), so the download can't
        # be finished on the server's side before the visitor goes away
        with open(filename, "wb") as f:
            f.write(os.urandom(40 * 1024 * 1024))
        web.share_mode.set_file_info([filename])

        with live_waitress_server(web) as port:
            sock = socket.socket()
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            sock.connect(("127.0.0.1", port))
            sock.sendall(b"GET /download HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            received = 0
            while received < 256 * 1024:
                received += len(sock.recv(65536))
            assert web.share_mode.download_in_progress is True
            sock.close()

            for _ in range(100):
                if not web.share_mode.download_in_progress:
                    break
                time.sleep(0.1)
            assert web.share_mode.download_in_progress is False
            assert web.share_mode.transfer_complete is False

    def test_headers(self, temp_dir, common_obj):
        web = web_obj(temp_dir, common_obj, "share", 3)
        web.settings.set("share", "autostop_sharing", False)
        url = "/download"

        with web.app.test_client() as client:
            resp = client.get(url)
            assert resp.headers["ETag"].startswith('"sha256:')
            assert resp.headers["Accept-Ranges"] == "bytes"
            assert resp.headers.get("Last-Modified") is not None
            assert resp.headers.get("Content-Length") is not None
            assert "Accept-Encoding" in resp.headers["Vary"]

    def test_basic(self, temp_dir, common_obj):
        web = web_obj(temp_dir, common_obj, "share", 3)
        web.settings.set("share", "autostop_sharing", False)
        url = "/download"
        with open(web.share_mode.download_filename, "rb") as f:
            contents = f.read()

        with web.app.test_client() as client:
            resp = client.get(url)
            assert resp.status_code == 200
            assert resp.data == contents

    def test_reassemble(self, temp_dir, common_obj):
        web = web_obj(temp_dir, common_obj, "share", 3)
        web.settings.set("share", "autostop_sharing", False)
        url = "/download"
        with open(web.share_mode.download_filename, "rb") as f:
            contents = f.read()

        with web.app.test_client() as client:
            headers = Headers()
            headers.extend({"Range": "bytes=0-10"})
            resp = client.get(url, headers=headers)
            assert resp.status_code == 206
            content_range = resp.headers["Content-Range"]
            assert content_range == "bytes {}-{}/{}".format(
                0, 10, web.share_mode.download_filesize
            )
            bytes_out = resp.data

            headers.update({"Range": "bytes=11-100000"})
            resp = client.get(url, headers=headers)
            assert resp.status_code == 206
            content_range = resp.headers["Content-Range"]
            assert content_range == "bytes {}-{}/{}".format(
                11,
                web.share_mode.download_filesize - 1,
                web.share_mode.download_filesize,
            )
            bytes_out += resp.data

            assert bytes_out == contents

    @pytest.mark.parametrize(
        "accept_encoding", ["gzip", "gzip, deflate, br", "identity"]
    )
    def test_resume_single_file(self, temp_dir, common_obj, tmp_path, accept_encoding):
        contents = b"A resumable file download.\n" * 1024
        filename = tmp_path / "download.txt"
        filename.write_bytes(contents)
        web = web_obj(temp_dir, common_obj, "share")
        web.settings.set("share", "autostop_sharing", False)
        web.share_mode.set_file_info([str(filename)])

        with web.app.test_client() as client:
            headers = {"Accept-Encoding": accept_encoding}
            landing = client.get("/", headers=headers)
            assert landing.status_code == 200
            if accept_encoding == "gzip":
                assert landing.headers["Content-Encoding"] == "gzip"
            displayed_filesize = web.share_mode.filesize

            initial = client.get("/download", headers=headers)
            assert initial.status_code == 200
            initial_data = initial.data
            etag = initial.headers["ETag"]

            # A browser resumes using offsets in the saved, decoded file.
            offset = 1024
            headers.update({"Range": f"bytes={offset}-", "If-Range": etag})
            resumed = client.get("/download", headers=headers)
            assert resumed.status_code == 206
            assert displayed_filesize == len(contents)
            assert "Content-Encoding" not in initial.headers
            assert initial_data == contents
            assert initial.content_length == len(contents)
            assert "Content-Encoding" not in resumed.headers
            assert resumed.headers["ETag"] == etag
            assert resumed.headers["Content-Range"] == (
                f"bytes {offset}-{len(contents) - 1}/{len(contents)}"
            )
            assert resumed.content_length == len(contents) - offset
            assert initial_data[:offset] + resumed.data == contents

            # Changing accepted encodings must not change the representation or ETag.
            headers["Accept-Encoding"] = "identity"
            resumed_identity = client.get("/download", headers=headers)
            assert resumed_identity.status_code == 206
            assert resumed_identity.headers["ETag"] == etag
            assert resumed_identity.data == contents[offset:]

            # Individual file views do not support ranges and can still use gzip.
            individual = client.get(
                "/download.txt", headers={"Accept-Encoding": "gzip"}
            )
            assert individual.headers["Content-Encoding"] == "gzip"
            assert gzip.decompress(individual.data) == contents

    def test_single_file_gzip_is_removed_when_sharing_stops(
        self, temp_dir, common_obj, tmp_path
    ):
        contents = b"A temporary compressed copy.\n" * 1024
        filename = tmp_path / "download.txt"
        filename.write_bytes(contents)
        web = web_obj(temp_dir, common_obj, "share")
        web.settings.set("share", "autostop_sharing", False)

        # Restarting the same share must also clean up its new compressed copy.
        for _ in range(2):
            web.share_mode.set_file_info([str(filename)])
            with web.app.test_client() as client:
                response = client.get(
                    "/download.txt", headers={"Accept-Encoding": "gzip"}
                )
                assert response.status_code == 200
                assert response.headers["Content-Encoding"] == "gzip"
                assert gzip.decompress(response.data) == contents
                response.close()

            gzip_files = list(web.share_mode.gzip_individual_files.values())
            assert gzip_files
            assert all(os.path.exists(path) for path in gzip_files)
            assert web.running
            web.cleanup()
            assert all(not os.path.exists(path) for path in gzip_files)
            assert filename.read_bytes() == contents

    def test_share_compression_does_not_affect_website(
        self, temp_dir, common_obj, tmp_path
    ):
        contents = b"A streamed text file.\n" * 1024
        filename = tmp_path / "download.txt"
        filename.write_bytes(contents)
        share = web_obj(temp_dir, common_obj, "share")
        website = web_obj(temp_dir, common_obj, "website")
        website.website_mode.set_file_info([str(filename)])

        assert share.app is not website.app
        with website.app.test_client() as client:
            response = client.get(
                "/download.txt", headers={"Accept-Encoding": "deflate"}
            )
            assert response.status_code == 200
            assert response.headers["Content-Encoding"] == "deflate"
            assert zlib.decompress(response.data) == contents

    def test_mismatched_etags(self, temp_dir, common_obj):
        """RFC 7233 Section 3.2
        The "If-Range" header field allows a client to "short-circuit" the second request.
        Informally, its meaning is as follows: if the representation is unchanged, send me the
        part(s) that I am requesting in Range; otherwise, send me the entire representation.
        """
        web = web_obj(temp_dir, common_obj, "share", 3)
        web.settings.set("share", "autostop_sharing", False)
        url = "/download"
        with open(web.share_mode.download_filename, "rb") as f:
            contents = f.read()

        with web.app.test_client() as client:
            headers = Headers()
            resp = client.get(url, headers=headers)
            assert resp.status_code == 200

            headers.extend({"If-Range": "mismatched etag", "Range": "bytes=10-100"})
            resp = client.get(url, headers=headers)
            assert resp.status_code == 200
            assert resp.data == contents

    def test_if_unmodified_since(self, temp_dir, common_obj):
        web = web_obj(temp_dir, common_obj, "share", 3)
        web.settings.set("share", "autostop_sharing", False)
        url = "/download"

        with web.app.test_client() as client:
            headers = Headers()
            resp = client.get(url, headers=headers)
            assert resp.status_code == 200
            last_mod = resp.headers["Last-Modified"]

            headers.extend({"If-Unmodified-Since": last_mod})
            resp = client.get(url, headers=headers)
            assert resp.status_code == 304

    def test_firefox_like_behavior(self, temp_dir, common_obj):
        web = web_obj(temp_dir, common_obj, "share", 3)
        web.settings.set("share", "autostop_sharing", False)
        url = "/download"

        with web.app.test_client() as client:
            headers = Headers()
            resp = client.get(url, headers=headers)
            assert resp.status_code == 200

            # Firefox sends these with all range requests
            etag = resp.headers["ETag"]
            last_mod = resp.headers["Last-Modified"]

            # make a request that uses the full header set
            headers.extend(
                {
                    "Range": "bytes=0-10",
                    "If-Unmodified-Since": last_mod,
                    "If-Range": etag,
                }
            )
            resp = client.get(url, headers=headers)
            assert resp.status_code == 206

    @pytest.mark.skipif(sys.platform != "linux", reason="requires Linux")
    @check_unsupported("curl", ["--version"])
    def test_curl(self, temp_dir, tmpdir, common_obj):
        web = web_obj(temp_dir, common_obj, "share", 3)
        web.settings.set("share", "autostop_sharing", False)

        download = tmpdir.join("download")

        with live_server(web) as url:
            # Debugging help from `man curl`, on error 33
            #       33     HTTP range error. The range "command" didn't work.
            subprocess.check_call(
                [
                    "curl",
                    "--output",
                    str(download),
                    "--continue-at",
                    "10",
                    url,
                ]
            )

    @pytest.mark.skipif(sys.platform != "linux", reason="requires Linux")
    @check_unsupported("wget", ["--version"])
    def test_wget(self, temp_dir, tmpdir, common_obj):
        web = web_obj(temp_dir, common_obj, "share", 3)
        web.settings.set("share", "autostop_sharing", False)

        # wget needs a file to exist to continue
        download = tmpdir.join("download")
        download.write("x" * 10)

        with live_server(web) as url:
            subprocess.check_call(
                [
                    "wget",
                    "--continue",
                    "-O",
                    str(download),
                    url,
                ]
            )

    @pytest.mark.skipif(sys.platform != "linux", reason="requires Linux")
    @check_unsupported("http", ["--version"])
    def test_httpie(self, temp_dir, common_obj):
        web = web_obj(temp_dir, common_obj, "share", 3)
        web.settings.set("share", "autostop_sharing", False)

        with live_server(web) as url:
            subprocess.check_call(["http", url, "Range: bytes=10"])


class TestGeneratorCancel:
    @pytest.mark.parametrize("kind", ["download", "individual"])
    def test_canceled_stream_never_yields_again(self, temp_dir, common_obj, kind):
        """
        Once a download is canceled (the visitor went away), its generator stops,
        even if another download sets web.done back to False meanwhile.
        """
        web = web_obj(temp_dir, common_obj, "share")
        web.settings.set("share", "autostop_sharing", False)
        filename = os.path.join(temp_dir.name, "cancel.bin")
        with open(filename, "wb") as f:
            f.write(os.urandom(1024 * 1024))
        web.share_mode.set_file_info([filename])

        if kind == "download":
            size = web.share_mode.download_filesize
            gen = web.share_mode.generate((0, size - 1), filename, "/download", 0, size)
        else:
            with web.app.test_request_context("/cancel.bin"):
                gen = web.share_mode.stream_individual_file(filename).response

        # Another download in progress keeps setting web.done back to False
        original_add_request = web.add_request

        def add_request(request_type, path=None, data=None):
            original_add_request(request_type, path, data)
            web.done = False

        web.add_request = add_request

        next(gen)
        gen.close()  # raises RuntimeError if the generator yields again
        assert web.done is False  # the other download keeps going
