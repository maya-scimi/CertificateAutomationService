"""
database.py -- SQLAlchemy instance for the Payment / Stripe DB.

The Enrollment DB has its own instance in enrollment_db.py.
Both are registered on the same Flask app via SQLALCHEMY_BINDS.
"""

from flask_sqlalchemy import SQLAlchemy

db = SQLAlchemy()


def init_db(app):
    """Bind SQLAlchemy to the Flask app and create all payment-DB tables."""
    db.init_app(app)
    with app.app_context():
        db.create_all()
