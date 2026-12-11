from flask import Flask

from app.deals.routes import bp as deals_blueprint
from app.quarterly_review.assistant import money
from app.quarterly_review.routes import download_sample, home, large_upload


def create_app():
    app = Flask(__name__, template_folder="quarterly_review/templates")
    app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024
    app.jinja_env.filters["money"] = money
    app.add_url_rule("/", view_func=home, methods=["GET", "POST"])
    app.add_url_rule("/sample-workbook", view_func=download_sample)
    app.register_error_handler(413, large_upload)
    app.register_blueprint(deals_blueprint)
    return app
