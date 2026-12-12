"""Dedicated operator API and cookie-authenticated browser routes."""

import hmac
import secrets
from datetime import timedelta
from pathlib import Path

from flask import Flask, abort, jsonify, redirect, render_template, request, session
from state import Conflict
from supervisor import configure, open_state


def application(state=None, token=None):
    if state is None:
        cfg = configure()
        state = open_state(cfg)
        token = lambda: Path(cfg["token_file"]).read_text().strip()
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=secrets.token_bytes(32),
        SESSION_COOKIE_NAME="__Host-firework-sandbox",
        SESSION_COOKIE_SECURE=True,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict",
        PERMANENT_SESSION_LIFETIME=timedelta(minutes=15),
        SESSION_REFRESH_EACH_REQUEST=False,
        MAX_CONTENT_LENGTH=4096,
    )

    def valid(value):
        expected = token()
        return bool(expected) and hmac.compare_digest(value.encode(), expected.encode())

    @app.before_request
    def authorize():
        if request.path.startswith("/sandbox"):
            header = request.headers.get("Authorization", "")
            if not header.startswith("Bearer ") or not valid(header[7:]):
                abort(401)
        else:
            if (
                request.method != "GET"
                and request.headers.get("Origin") != state.config["origin"]
            ):
                abort(403)
            if request.path != "/login" and not session.get("csrf"):
                return redirect("/login")
            if request.method != "GET" and request.path != "/login":
                if not secrets.compare_digest(
                    request.form.get("csrf", ""), session["csrf"]
                ):
                    abort(403)

    @app.after_request
    def protect(response):
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'; style-src 'self' 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
            }
        )
        return response

    @app.errorhandler(Conflict)
    def conflict(error):
        return jsonify(error=str(error)), 409

    @app.errorhandler(ValueError)
    def invalid(error):
        return jsonify(error=str(error)), 400

    @app.errorhandler(KeyError)
    def missing(error):
        return jsonify(error="unknown environment or missing field"), 404

    def detail(name):
        for item in state.items():
            if item["id"] == name:
                return item
        abort(404)

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            if not valid(request.form.get("token", "")):
                abort(401)
            session.clear()
            session.permanent = True
            session["csrf"] = secrets.token_hex(24)
            return redirect("/")
        return render_template("sandbox.html", login=True)

    @app.get("/sandbox")
    def list_api():
        return jsonify(state.items())

    @app.get("/sandbox/<name>")
    def get_api(name):
        return jsonify(detail(name))

    def mutate(name, action, body):
        methods = {
            "start": (state.start, "request_id"),
            "stop": (state.stop, "runtime_id"),
            "workspace": (state.delete, "workspace_id"),
        }
        if action not in methods:
            abort(404)
        method, key = methods[action]
        if (
            not hasattr(body, "get")
            or not isinstance(body.get(key), str)
            or not body[key]
        ):
            abort(400)
        return method(name, body[key])

    @app.post("/sandbox/<name>/<action>")
    def post_api(name, action):
        if action not in ("start", "stop"):
            abort(405)
        return jsonify(mutate(name, action, request.get_json())), 202

    @app.delete("/sandbox/<name>/workspace")
    def delete_api(name):
        return jsonify(mutate(name, "workspace", request.get_json())), 202

    @app.get("/")
    def index():
        items = state.items()
        counts = {
            s: sum(i["state"] == s for i in items)
            for s in ("running", "stopped", "not started", "failed")
        }
        query, selected = request.args.get("q", ""), request.args.get("state", "")
        return render_template(
            "sandbox.html",
            items=[
                i
                for i in items
                if query in i["id"] and (not selected or selected == i["state"])
            ],
            counts=counts,
            states=sorted({i["state"] for i in items}),
            query=query,
            selected=selected,
            nonce=secrets.token_hex,
        )

    @app.get("/ui/<name>")
    def show(name):
        return render_template(
            "sandbox.html", item=detail(name), nonce=secrets.token_hex
        )

    @app.post("/ui/<name>/<action>")
    def change(name, action):
        if action == "workspace" and request.form.get("confirm") != "yes":
            abort(400)
        mutate(name, action, request.form)
        return redirect("/")

    return app
