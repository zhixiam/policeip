# app/__init__.py
from flask import Flask, redirect, url_for
from pathlib import Path
from dotenv import load_dotenv

def create_app() -> Flask:
    # 先載入 .env，讓 db.py 能拿到密碼
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")

    app = Flask(__name__)

    from app.blueprints.police_ip.db import db_init
    db_init()

    # 註冊藍圖
    #cgnat_bypass_CRUD
    from app.blueprints.cgnat_bypass.cgnat_api import cgnat_bp
    app.register_blueprint(cgnat_bp, url_prefix="/api/cgnat-bypass")

    #警政查詢
    from app.blueprints.police_ip.police_ip import police_bp
    app.register_blueprint(police_bp, url_prefix="/api")

    @app.route("/")
    def index():
        return redirect(url_for("static", filename="police_ip.html"))

    return app
