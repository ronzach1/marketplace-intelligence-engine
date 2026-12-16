"""Google desktop OAuth with a separate, current-user Windows DPAPI token cache."""

import ctypes
import json
import logging
import os
import sys
import tempfile
from ctypes import wintypes
from pathlib import Path

from redaction import remember

DRIVE_FILE = "https://www.googleapis.com/auth/drive.file"
SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets"
TOKEN_URI = "https://oauth2.googleapis.com/token"
TOKEN_ERRORS = {"invalid_grant", "invalid_client", "invalid_scope", "unauthorized_client", "access_denied",
                "invalid_request", "temporarily_unavailable"}
API_ERRORS = {"UNAUTHENTICATED", "PERMISSION_DENIED", "NOT_FOUND", "INVALID_ARGUMENT",
              "RESOURCE_EXHAUSTED", "FAILED_PRECONDITION", "INTERNAL", "UNAVAILABLE"}


class GooglePublicationError(ValueError):
    def __init__(self, operation, code, status=None):
        self.operation, self.code, self.status = operation, code, status
        super().__init__(f"Google {operation.replace('_', ' ')} failed ({code}"
                         + (f", HTTP {status})" if status is not None else ")"))

    def diagnostic(self):
        return {"operation": self.operation, "code": self.code, "http_status": self.status}

    @classmethod
    def response(cls, operation, response):
        try:
            code = response.json().get("error", {}).get("status")
        except (ValueError, AttributeError):
            code = None
        status = response.status_code
        fallback = {401: "UNAUTHENTICATED", 403: "PERMISSION_DENIED", 404: "NOT_FOUND",
                    429: "RESOURCE_EXHAUSTED"}.get(status, "HTTP_ERROR")
        return cls(operation, code if isinstance(code, str) and code in API_ERRORS else fallback, status)


def server_credentials(info):
    from google.oauth2 import service_account
    from google.oauth2.credentials import Credentials
    from linux_credentials import SHEETS_SCOPE, server_google_fields

    info = server_google_fields(info)
    if info.get("type") == "service_account":
        return service_account.Credentials.from_service_account_info(info, scopes=[SHEETS_SCOPE])
    return Credentials.from_authorized_user_info(info, scopes=[DRIVE_FILE])


def guarded_google_session(creds):
    from google.auth import exceptions
    from google.auth.transport.requests import AuthorizedSession, Request

    token_status = None
    transport = Request()

    def token_request(*args, **kwargs):
        nonlocal token_status
        response = transport(*args, **kwargs)
        token_status = response.status
        return response

    class Session(AuthorizedSession):
        def close(self):
            try:
                super().close()
            finally:
                transport.session.close()

        def request(self, *args, **kwargs):
            nonlocal token_status
            token_status = None
            try:
                return super().request(*args, **kwargs)
            except exceptions.RefreshError as error:
                details = next((arg for arg in error.args if isinstance(arg, dict)), {})
                code = details.get("error")
                raise GooglePublicationError("token_refresh",
                    code if isinstance(code, str) and code in TOKEN_ERRORS else "refresh_failed", token_status) from None
            except exceptions.TransportError:
                raise GooglePublicationError("token_refresh", "transport_error", token_status) from None

    return Session(creds, auth_request=token_request)


def token_path():
    local = os.environ.get("LOCALAPPDATA")
    if local and os.name == "nt":
        return Path(local) / "Marketplace Intelligence Engine" / "sheets.dpapi"
    return None


def dpapi(data, protect):
    if os.name != "nt":
        raise ValueError("Desktop Google authorization requires Windows DPAPI")

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]

    api = ctypes.WinDLL("crypt32", use_last_error=True)
    operation = api.CryptProtectData if protect else api.CryptUnprotectData
    operation.argtypes = [ctypes.POINTER(Blob), wintypes.LPCWSTR if protect else ctypes.c_void_p,
                          ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
                          ctypes.POINTER(Blob)]
    operation.restype = wintypes.BOOL
    release = ctypes.WinDLL("kernel32", use_last_error=True).LocalFree
    release.argtypes, release.restype = [ctypes.c_void_p], ctypes.c_void_p
    buffer = ctypes.create_string_buffer(data)
    source, result = Blob(len(data), ctypes.addressof(buffer)), Blob()
    try:
        if not operation(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
            raise ValueError("Windows could not open or protect the Google authorization for this user")
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.memset(ctypes.addressof(buffer), 0, ctypes.sizeof(buffer))
        if result.data:
            ctypes.memset(result.data, 0, result.size)
            release(result.data)


def authorized_session():
    try:
        import google.auth
        from google.oauth2.credentials import Credentials
    except ImportError:
        raise ValueError("Install requirements-sheets.txt to enable Google Sheets publishing") from None
    path = token_path()
    try:
        if sys.platform == "linux" and os.environ.get("CREDENTIALS_DIRECTORY"):
            from linux_credentials import read_credential

            creds = server_credentials(read_credential("google.json"))
        elif not os.environ.get("GOOGLE_APPLICATION_CREDENTIALS") and path and path.is_file():
            info = json.loads(dpapi(path.read_bytes(), protect=False))
            creds = Credentials.from_authorized_user_info(info, scopes=[DRIVE_FILE])
        else:
            file = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
            if not file:
                raise ValueError("Configure an explicit Google credential or authorize the desktop client")
            creds, _ = google.auth.load_credentials_from_file(file, scopes=[SHEETS_SCOPE])
    except (OSError, ValueError, google.auth.exceptions.GoogleAuthError):
        raise GooglePublicationError("credential_load", "credential_unavailable") from None
    remember(*(getattr(creds, key, None) for key in ("token", "refresh_token", "client_secret")))
    return guarded_google_session(creds)


def authorize(client_file):
    path = token_path()
    if path is None:
        raise ValueError("Desktop Google authorization requires the authorized Windows user")
    try:
        from google.auth.transport.requests import AuthorizedSession
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError:
        raise ValueError("Install requirements-sheets.txt before setting up Google authorization") from None
    try:
        config = json.loads(client_file.read_bytes())
        app = config.get("installed", {})
        if (app.get("token_uri") != TOKEN_URI or app.get("auth_uri") not in {
                "https://accounts.google.com/o/oauth2/auth", "https://accounts.google.com/o/oauth2/v2/auth"}
                or not isinstance(app.get("client_id"), str) or not isinstance(app.get("client_secret"), str)):
            raise ValueError
        remember(app["client_secret"])
        flow = InstalledAppFlow.from_client_config(config, [DRIVE_FILE], autogenerate_code_verifier=True)
    except (OSError, ValueError, AttributeError, TypeError):
        raise ValueError("Select the Google OAuth Desktop app JSON downloaded from your Cloud project") from None
    print("Complete Google's consent in the browser using the account that will own Wholesale Opportunities.", flush=True)
    try:
        logging.getLogger("google_auth_oauthlib.flow").setLevel(logging.WARNING)
        creds = flow.run_local_server(host="127.0.0.1", port=0, timeout_seconds=240,
                                      authorization_prompt_message="", prompt="consent", open_browser=True)
    except Exception:
        raise ValueError("Google browser authorization did not complete. Retry setup-sheets.") from None
    if not creds.refresh_token:
        raise ValueError("Google did not issue a reusable authorization. Retry setup-sheets.")
    remember(creds.token, creds.refresh_token)
    # The only file ever written contains DPAPI ciphertext, including the temporary file.
    encrypted = dpapi(creds.to_json().encode(), protect=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        pending = Path(stream.name)
        stream.write(encrypted)
    try:
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)
    return AuthorizedSession(creds)
