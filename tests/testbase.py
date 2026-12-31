# This file is part of Supysonic.
# Supysonic is a Python implementation of the Subsonic server API.
#
# Copyright (C) 2017-2022 Alban 'spl0k' Féron
#
# Distributed under terms of the GNU AGPLv3 license.

import gc
import inspect
import os
import os.path
import shutil
import sys
import tempfile
import time
import unittest

from supysonic.db import release_database
from supysonic.config import DefaultConfig
from supysonic.managers.user import UserManager
from supysonic.web import create_application


def remove_test_database(path):
    """Release SQLite cursor cycles and briefly allow Windows to release handles."""
    for delay in (0, 0.025, 0.1, 0.25):
        try:
            os.remove(path)
            return
        except PermissionError as exc:
            if getattr(exc, "winerror", None) != 32:
                raise
        # The traceback can itself retain a query result until this except
        # block has exited. Let outstanding finalizers finish before retrying.
        if delay:
            time.sleep(delay)
        gc.collect()
    os.remove(path)


class TestConfig(DefaultConfig):
    TESTING = True
    LOGGER_HANDLER_POLICY = "never"
    MIMETYPES = {"mp3": "audio/mpeg", "weirdextension": "application/octet-stream"}
    TRANSCODING = {
        "transcoder_mp3_mp3": "echo -n %srcpath %outrate",
        "transcoder_mp3_rnd": "dd if=/dev/urandom bs=1kB count=52 status=none",
        "decoder_mp3": "echo -n Pushing out some mp3 data...",
        "encoder_cat": "cat -",
        "encoder_md5": "md5sum",
    }

    def __init__(self, with_webui, with_api):
        super().__init__()

        for cls in reversed(inspect.getmro(self.__class__)):
            for attr, value in cls.__dict__.items():
                if attr.startswith("_") or attr != attr.upper():
                    continue

                if isinstance(value, dict):
                    setattr(self, attr, value.copy())
                else:
                    setattr(self, attr, value)

        self.WEBAPP.update({"mount_webui": with_webui, "mount_api": with_api})

        with tempfile.NamedTemporaryFile() as tf:
            if sys.platform == "win32":
                self.DAEMON["socket"] = "\\\\.\\pipe\\" + os.path.basename(tf.name)
            else:
                self.DAEMON["socket"] = tf.name


class MockResponse:
    def __init__(self, response):
        self.__status_code = response.status_code
        self.__data = response.get_data(as_text=True)
        self.__mimetype = response.mimetype
        self.__json = response.get_json(silent=True)
        self.__headers = response.headers

    @property
    def status_code(self):
        return self.__status_code

    @property
    def data(self):
        return self.__data

    @property
    def mimetype(self):
        return self.__mimetype

    @property
    def json(self):
        return self.__json

    @property
    def headers(self):
        return self.__headers

    @property
    def location(self):
        return self.__headers.get("Location")


def patch_method(f):
    original = f

    def patched(*args, **kwargs):
        rv = original(*args, **kwargs)
        try:
            return MockResponse(rv)
        finally:
            rv.close()

    return patched


class TestBase(unittest.TestCase):
    __with_webui__ = False
    __with_api__ = False

    def setUp(self):
        self.__db = tempfile.mkstemp()
        self.__dir = tempfile.mkdtemp()
        self.config = TestConfig(self.__with_webui__, self.__with_api__)
        self.config.BASE["database_uri"] = "sqlite:///" + self.__db[1]
        self.config.WEBAPP["cache_dir"] = self.__dir

        self.__app = create_application(self.config)
        self.client = self.__app.test_client()

        UserManager.add("alice", "Alic3", admin=True)
        UserManager.add("bob", "B0b")

    def _patch_client(self):
        self.client.get = patch_method(self.client.get)
        self.client.post = patch_method(self.client.post)

    def app_context(self, *args, **kwargs):
        return self.__app.app_context(*args, **kwargs)

    def request_context(self, *args, **kwargs):
        return self.__app.test_request_context(*args, **kwargs)

    def tearDown(self):
        release_database()
        shutil.rmtree(self.__dir)
        os.close(self.__db[0])
        remove_test_database(self.__db[1])
        for attr in (
            "BASE",
            "WEBAPP",
            "DAEMON",
            "MUSICBRAINZ",
            "DISCOGS",
            "LASTFM",
            "LISTENBRAINZ",
            "SPOTIFY",
        ):
            if attr in TestConfig.__dict__:
                delattr(TestConfig, attr)
