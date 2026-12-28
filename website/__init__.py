from flask import Flask
from pymongo import MongoClient
from dotenv import load_dotenv
import os

from datetime import timedelta

from .fancy.froutes import fancy
from .navaratri.nroutes import navaratri
from .general.groutes import general


load_dotenv()

def create_app():
    app = Flask(__name__)
    
    secret_key = os.environ.get("key")
    if not secret_key or not str(secret_key).strip():
        raise RuntimeError(
            "CRITICAL SERVER CONFIGURATION ERROR: 'key' environment variable is missing or empty. "
            "A cryptographically strong SECRET_KEY is required for session signing."
        )
    app.config['SECRET_KEY'] = str(secret_key).strip()
    app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=60)
    app.config['SESSION_COOKIE_HTTPONLY'] = True
    app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'

    app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024  # 16 MB max payload

    from .views import views
    from .auth import auth  
    from .general.security import apply_security_headers, apply_cors_headers

    app.register_blueprint(views, url_prefix='/')
    app.register_blueprint(auth, url_prefix='/')
    app.register_blueprint(fancy, url_prefix='/')
    app.register_blueprint(navaratri, url_prefix='/')
    app.register_blueprint(general, url_prefix='/')

    from .general.db import APP_ENV

    @app.context_processor
    def inject_app_env():
        from flask import session as _session, request as _request
        ctx = {
            'APP_ENV': APP_ENV,
            'IS_TESTING': (APP_ENV == 'testing')
        }
        if _session.get('logged_in'):
            try:
                from .general.admin_shell import get_sidebar_context
                ctx['admin_shell'] = get_sidebar_context(_request.path)
            except Exception:
                ctx['admin_shell'] = {'show_shell': False}
        else:
            ctx['admin_shell'] = {'show_shell': False}
        return ctx

    @app.after_request
    def security_middleware(response):
        response = apply_security_headers(response)
        response = apply_cors_headers(response)
        return response

    return app