"""Flask application factory."""

import os

from flask import Flask, send_from_directory

from config import Config
from app.errors import register_error_handlers
from app.security import RateLimiter, hash_password
from app.utils.logging import setup_logging


def _cleanup_partials(upload_dir: str) -> None:
    """Remove leftovers from an interrupted previous run:
    .filehub_part_* temp transfers under uploads, filehub_zip_* archives
    staged in the system temp dir."""
    for root, dirs, files in os.walk(upload_dir):
        dirs[:] = [d for d in dirs if not d.startswith('.filehub')]
        for f in files:
            if f.startswith('.filehub_part_'):
                try:
                    os.remove(os.path.join(root, f))
                except OSError:
                    pass
    import tempfile
    for f in os.listdir(tempfile.gettempdir()):
        if f.startswith('filehub_zip_') and f.endswith('.zip'):
            try:
                os.remove(os.path.join(tempfile.gettempdir(), f))
            except OSError:
                pass


def create_app(config: type = Config) -> Flask:
    app = Flask(__name__, static_folder='../static', static_url_path='')
    app.config.from_object(config)

    # Plaintext env override is hashed once at startup; never kept in config
    plain = os.environ.get('UPLOAD_PASSWORD')
    if plain is not None:
        app.config['PASSWORD_HASH'] = hash_password(plain)

    # Per-IP failed-attempt limiter shared by all auth-required routes
    app.config['AUTH_RATE_LIMITER'] = RateLimiter(
        app.config['AUTH_MAX_ATTEMPTS'], app.config['AUTH_LOCKOUT_SECONDS'])

    # Ensure upload directory exists
    os.makedirs(app.config['UPLOAD_DIR'], exist_ok=True)

    # Clean up leftover partial downloads from a previous run
    _cleanup_partials(app.config['UPLOAD_DIR'])

    # Structured logging
    setup_logging(app, app.config['LOG_LEVEL'], app.config['LOG_FILE'])

    # Global error handlers
    register_error_handlers(app)

    # Register blueprints
    from app.routes.files import bp as files_bp
    from app.routes.upload import bp as upload_bp
    from app.routes.admin import bp as admin_bp
    from app.routes.realtime import bp as realtime_bp
    from app.routes.tasks import bp as tasks_bp

    app.register_blueprint(files_bp)
    app.register_blueprint(upload_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(realtime_bp)
    app.register_blueprint(tasks_bp)

    # Serve index.html at root
    @app.route('/')
    def index():
        return send_from_directory(app.static_folder, 'index.html')

    app.logger.info('FileHub application initialized')
    return app
