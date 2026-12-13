"""Print a new random device token:   python -m visionav_server.make_token"""
import secrets

if __name__ == "__main__":
    print(secrets.token_urlsafe(32))
