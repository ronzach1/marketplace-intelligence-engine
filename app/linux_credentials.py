"""Read service credentials supplied by systemd."""

import json
import os
import re
import stat
from pathlib import Path


MARKETPLACE_FIELDS = ("KEYBIN_API_TOKEN", "G2A_CLIENT_ID", "G2A_CLIENT_SECRET")
DRIVE_FILE = "https://www.googleapis.com/auth/drive.file"
TOKEN_URI = "https://oauth2.googleapis.com/token"
SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets"
MAX_BYTES = 16_384


class CredentialError(ValueError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__("The scanner's systemd credential is unavailable or invalid")


def text_field(value):
    if not isinstance(value, str) or not value or value.strip() != value or any(
        ord(char) < 32 or ord(char) == 127 for char in value
    ):
        raise ValueError("Invalid service credential")
    return value


def google_fields(info):
    if not isinstance(info, dict) or info.get("scopes") != [DRIVE_FILE] or info.get("token_uri") != TOKEN_URI:
        raise ValueError("Google authorization must use the existing Drive per-file scope")
    result = {field: text_field(info.get(field)) for field in ("client_id", "client_secret", "refresh_token")}
    return {**result, "token_uri": TOKEN_URI, "scopes": [DRIVE_FILE]}


def google_service_account_fields(info):
    if not isinstance(info, dict) or info.get("type") != "service_account":
        raise ValueError("Expected a Google service account credential")
    email = text_field(info.get("client_email"))
    key_id = text_field(info.get("private_key_id"))
    private_key = info.get("private_key")
    if (not re.fullmatch(r"[a-z0-9][a-z0-9.-]*@[a-z0-9.-]+\.iam\.gserviceaccount\.com", email)
            or not re.fullmatch(r"[a-f0-9]{40}", key_id)
            or not isinstance(private_key, str)
            or not re.fullmatch(r"-----BEGIN PRIVATE KEY-----\n[A-Za-z0-9+/=\n]+-----END PRIVATE KEY-----\n?", private_key)
            or info.get("token_uri") not in {TOKEN_URI, "https://accounts.google.com/o/oauth2/token"}
            or info.get("universe_domain", "googleapis.com") != "googleapis.com"):
        raise ValueError("Invalid Google service account credential")
    return {"type": "service_account", "client_email": email, "private_key_id": key_id,
            "private_key": private_key, "token_uri": TOKEN_URI}


def server_google_fields(info):
    if isinstance(info, dict) and info.get("type") == "service_account":
        return google_service_account_fields(info)
    return google_fields(info)


def read_credential(name):
    directory = os.environ.get("CREDENTIALS_DIRECTORY")
    if not directory or not Path(directory).is_absolute():
        raise CredentialError("credential_directory_missing")
    if name not in {"marketplace.json", "google.json"}:
        raise CredentialError("credential_name_invalid")
    try:
        directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        raise CredentialError("credential_directory_unavailable") from None
    try:
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
        except OSError:
            raise CredentialError("credential_file_unavailable") from None
    finally:
        os.close(directory_fd)
    try:
        with os.fdopen(fd, "rb") as stream:
            metadata = os.fstat(stream.fileno())
            # systemd owns the delivery directory and controls access for the unit UID.
            # The ACL mask can appear as group-read in st_mode.
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o037:
                raise CredentialError("credential_file_access")
            if not 0 < metadata.st_size <= MAX_BYTES:
                raise CredentialError("credential_size_invalid")
            raw = stream.read(MAX_BYTES + 1)
    except OSError:
        raise CredentialError("credential_read_failed") from None
    if not 0 < len(raw) <= MAX_BYTES:
        raise CredentialError("credential_size_invalid")
    try:
        info = json.loads(raw)
    except (ValueError, RecursionError):
        raise CredentialError("credential_json_invalid") from None
    if not isinstance(info, dict):
        raise CredentialError("credential_json_invalid")
    return info


def marketplace_credentials():
    info = read_credential("marketplace.json")
    try:
        token, client_id, client_secret = (text_field(info.get(key)) for key in MARKETPLACE_FIELDS)
    except ValueError:
        raise CredentialError("credential_fields_invalid") from None
    return token, (client_id, client_secret)
