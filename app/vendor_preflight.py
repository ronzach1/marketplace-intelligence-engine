"""Single-attempt, read-only vendor preflight with sanitized stage events."""

import json
import shutil
import subprocess
import sys


NETWORK_FAILURES = {
    "G2A network error": "network_no_http_status",
    "Keybin transport error": "transport_no_http_status",
    "Invalid G2A JSON": "invalid_response",
    "Invalid Keybin JSON": "invalid_response",
    "G2A response exceeds size limit": "response_too_large",
    "Keybin response exceeds size limit": "response_too_large",
}


def http_status(status):
    return status if type(status) is int and 100 <= status <= 599 else None


def safe_result(status, ok):
    number = http_status(status)
    return {
        "status": number if number is not None else NETWORK_FAILURES.get(status, "no_http_status"),
        "ok": bool(ok),
    }


def checks(client, product, emit=lambda *_: None):
    from validated import MARKET, obj

    sku = product["product_id"]
    emit("g2a_oauth", "attempt")
    logged_in, oauth = client.login()
    result = {"g2a_oauth": safe_result(oauth, logged_in),
              "g2a_us_retail": {"status": None, "ok": False}}
    emit("g2a_oauth", "ok" if logged_in else "failed", result["g2a_oauth"]["status"])
    if logged_in:
        emit("g2a_us_retail", "attempt")
        body, status, _ = client.g2a_request(
            "G2A preflight US retail", f"/v3/products/{sku}/offers",
            {"countryCode": MARKET, "visibility": "retail", "page": 1, "itemsPerPage": 100},
            headers={"Authorization": "Bearer " + client.access},
        )
        ok = status == 200 and isinstance(obj(body).get("data"), list)
        result["g2a_us_retail"] = safe_result(status, ok)
        emit("g2a_us_retail", "ok" if ok else "failed", result["g2a_us_retail"]["status"])
    else:
        emit("g2a_us_retail", "skipped", "oauth_failed")

    # Keep Keybin last so a denial ends this procedure without another request.
    product_id = product["keybin_product_id"]
    emit("keybin_product", "attempt")
    body, status, _ = client.keybin_product(product_id)
    valid = (status == 200 and str(obj(body).get("id")) == product_id
             and str(obj(obj(body).get("marketplaceProductIds")).get("g2a")) == sku)
    result["keybin"] = {**safe_result(status, valid), "edge_block": client.keybin_edge_block is True}
    emit("keybin_product", "ok" if valid else "failed", result["keybin"]["status"])
    return result


def powershell_runtime():
    pwsh = shutil.which("pwsh")
    if pwsh is None:
        raise FileNotFoundError
    completed = subprocess.run(
        [pwsh, "-NoLogo", "-NoProfile", "-NonInteractive", "-Version"],
        stdin=subprocess.DEVNULL, capture_output=True, timeout=10, check=True,
    )
    if not completed.stdout.strip().startswith(b"PowerShell "):
        raise ValueError
    return pwsh


def main(config_path=None):
    stage = "python_runtime"
    attempt_count = known_http_responses = 0

    def emit(name, outcome, detail=None):
        nonlocal stage, attempt_count, known_http_responses
        stage = name
        event = {"preflight_stage": name, "result": outcome}
        if outcome == "attempt":
            attempt_count += 1
        if http_status(detail) is not None:
            event["http_status"] = detail
            known_http_responses += 1
        elif detail is not None:
            event["reason"] = detail
        print(json.dumps(event, separators=(",", ":")), flush=True)

    emit(stage, "ok")
    credential_error = ()
    try:
        emit("scanner_imports", "start")
        import validated as v
        from linux_credentials import CredentialError, marketplace_credentials
        from scanner import get_powershell, load_windows_credentials, probe_product, read_config
        from keybin_contract import load

        credential_error = CredentialError
        emit("scanner_imports", "ok")
        if sys.platform == "linux":
            emit("systemd_credential", "start")
            keybin, seller = marketplace_credentials()
            emit("systemd_credential", "ok")
        emit("powershell_runtime", "start")
        powershell_runtime()
        emit("powershell_runtime", "ok")
        emit("keybin_adapter", "start")
        pwsh = get_powershell()
        emit("keybin_adapter", "ok")
        if sys.platform != "linux":
            emit("windows_credential", "start")
            credentials = load_windows_credentials(pwsh)
            if credentials is None:
                raise ValueError
            keybin, seller = credentials
            emit("windows_credential", "ok")
        emit("client_initialization", "start")
        config = read_config(config_path)
        client = v.Client(keybin, seller, pwsh, attempts=1, keybin_contract=load(config["keybin_contract"]))
        product = probe_product(config, live=True)
        emit("client_initialization", "ok")
        result = checks(client, product, emit)
        success = all(item["ok"] for item in result.values())
    except credential_error as error:
        emit(stage, "failed", error.reason)
        success = False
    except subprocess.TimeoutExpired:
        emit(stage, "failed", "subprocess_timeout")
        success = False
    except Exception:
        # Raw exception strings and subprocess streams can contain credentials.
        emit(stage, "failed", "stage_failed")
        success = False
    print(json.dumps({
        "preflight_summary": "ok" if success else "failed",
        "request_stages_started": attempt_count,
        "known_http_responses": known_http_responses,
    }, separators=(",", ":")), flush=True)
    return 0 if success else 2


if __name__ == "__main__":
    import argparse
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--live", action="store_true", required=True)
    options = parser.parse_args()
    sys.exit(main(options.config))
