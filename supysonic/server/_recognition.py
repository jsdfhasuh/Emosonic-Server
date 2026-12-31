"""Loopback-only recognition worker for a live server that cannot restart."""


def create_application(config):
    from base64 import b64decode
    from urllib.parse import urlsplit

    from flask import Flask, request
    from playhouse.db_url import connect

    from ..api import api
    from ..db import Meta, SCHEMA_VERSION, close_connection, connection_scope, db, open_connection
    from ..logging_manager import register_access_logging

    app = Flask(__name__, static_folder=None)
    app.config.from_object(config)
    uri = app.config["BASE"]["database_uri"]
    if not app.config["WEBAPP"]["mount_api"] or urlsplit(uri).scheme != "mysql+pool":
        raise RuntimeError("Expected an existing MySQL pool and an enabled API")
    # Use the existing schema only. Do not call web.create_application, start
    # its scheduler or Socket.IO, create missing records, or run migrations.
    db.initialize(connect(uri, charset="utf8mb4", binary_prefix=True,
                          max_connections=2, timeout=0.5, connect_timeout=2))
    with connection_scope():
        if Meta["schema_version"].value != SCHEMA_VERSION:
            raise RuntimeError("Unexpected music database schema")
        app.secret_key = b64decode(Meta["cookies_secret"].value)

    register_access_logging(app)

    @app.before_request
    def recognition_only():
        if request.path != "/rest/recognizeSong.view":
            return "", 404
        if request.endpoint != "api.recognize_song":
            return "", 405, {"Allow": "POST"}
        open_connection()

    app.teardown_request(lambda exc: close_connection())
    app.register_blueprint(api, url_prefix="/rest")
    return app


def main():
    from .gevent import GeventServer

    GeventServer.prepare_runtime()
    from gevent.pool import Pool
    from gevent.pywsgi import WSGIServer

    from ..config import IniConfig
    from ..logging_manager import configure_web_logging

    configure_web_logging({"log_level": "INFO"})
    config = IniConfig(["/app/supysonic.conf", "/etc/emosonic-recognition.conf"])
    app = create_application(config)
    # The Flask access logger elides the query and assigns its own request ID.
    # Do not emit a second, unredacted pywsgi request line on errors.
    server = WSGIServer(("127.0.0.1", 15013), app, spawn=Pool(8),
                        log=None, error_log=None)
    server.serve_forever()


if __name__ == "__main__":
    main()
