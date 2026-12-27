# This file is part of Supysonic.
# Supysonic is a Python implementation of the Subsonic server API.
#
# Copyright (C) 2017-2024 Alban 'spl0k' Féron
#
# Distributed under terms of the GNU AGPLv3 license.

import logging

from supysonic.logging_manager import _close_managed_handlers

from ..testbase import TestBase


class FrontendTestBase(TestBase):
    __with_webui__ = True

    def setUp(self):
        super().setUp()
        logging.getLogger("supysonic.frontend.user").addHandler(logging.NullHandler())
        self._patch_client()
        post = self.client.post

        def submit(*args, **kwargs):
            with self.client.session_transaction() as session:
                if session.get("userid"):
                    session.setdefault("web_csrf", "frontend-test-session")
                token = session.get("web_csrf")
            if kwargs.pop("with_csrf", True) and token:
                kwargs.setdefault("headers", {}).setdefault("X-CSRF-Token", token)
            return post(*args, **kwargs)

        self.client.post = submit

    def tearDown(self):
        # Windows cannot remove a per-test log directory while files are open.
        _close_managed_handlers(logging.getLogger("supysonic"))
        super().tearDown()

    def _login(self, username, password):
        return self.client.post(
            "/user/login",
            data={"user": username, "password": password},
            follow_redirects=True,
        )

    def _logout(self):
        return self.client.post("/user/logout", follow_redirects=True)
