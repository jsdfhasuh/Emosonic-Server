"""Mount the archived r22 server only for the V2 history/rollback test suite."""

from unittest import mock

from supysonic.emo import legacy_ws
from supysonic.web import create_application as create_app


def create_application(config):
    with mock.patch("supysonic.emo.ws.init_socketio", legacy_ws.init_socketio):
        return create_app(config)
