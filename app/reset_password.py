"""Forgot the password? docker exec projector python -m app.reset_password"""
from . import db

if __name__ == "__main__":
    with db.connect() as con:
        con.execute("DELETE FROM settings WHERE key='password'")
        con.execute("DELETE FROM sessions")
    print("Password cleared. Open Projector now and choose a new one.")
