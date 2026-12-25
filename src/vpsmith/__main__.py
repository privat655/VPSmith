import os
import sys

from waitress import create_server

from vpsmith.studio import create_app


def main() -> None:
    port = int(os.environ.get("VPSMITH_PORT", "8080"))
    os.environ["VPSMITH_LAUNCHER"] = "1"  # this launcher announces the link after binding
    app = create_app()
    try:
        # Loopback only: Studio is a local tool for the administrator who started it.
        server = create_server(app, host="127.0.0.1", port=port, threads=8)
    except OSError as exc:
        app.extensions["vpsmith_shutdown"]()
        raise SystemExit(f"cannot listen on 127.0.0.1:{port}: {exc.strerror}") from None
    app.extensions["vpsmith_announce"]()
    # One process: the target-operation lock is process-local. SIGINT/SIGTERM end run().
    server.run()
    # A failed seal is a failed stop: deployment tooling must not treat the project as safe.
    sys.exit(0 if app.extensions["vpsmith_shutdown"]() else 1)


if __name__ == "__main__":
    main()
