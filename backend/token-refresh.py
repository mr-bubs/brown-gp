import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

from fastf1.exceptions import F1AuthError
from fastf1.internals.f1account import get_token


CONFIG_DIR = Path.home() / ".config" / "brown-gp"
CREDENTIALS_FILE = CONFIG_DIR / "f1-credentials"
TOKEN_FILE = CONFIG_DIR / "f1-token"


def load_credentials():
    if not CREDENTIALS_FILE.exists():
        raise RuntimeError(
            f"Credentials file not found: {CREDENTIALS_FILE}"
        )

    values = {}

    with CREDENTIALS_FILE.open("r", encoding="utf-8") as handle:
        for raw_line in handle:
            line = raw_line.strip()

            if not line or line.startswith("#"):
                continue

            if "=" not in line:
                raise RuntimeError(
                    "Invalid credentials file format. "
                    "Expected KEY=value lines."
                )

            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip()

            if (
                len(value) >= 2
                and value[0] == value[-1]
                and value[0] in ("'", '"')
            ):
                value = value[1:-1]

            values[key] = value

    username = values.get("F1_USERNAME")
    password = values.get("F1_PASSWORD")

    if not username or not password:
        raise RuntimeError(
            "Credentials file must contain F1_USERNAME and F1_PASSWORD"
        )

    return username, password


def write_token_atomically(token_value):
    CONFIG_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(CONFIG_DIR, 0o700)

    temp_path = None

    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=CONFIG_DIR,
            prefix=".f1-token.",
            delete=False,
        ) as handle:
            temp_path = Path(handle.name)
            handle.write(token_value)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())

        os.chmod(temp_path, 0o600)
        os.replace(temp_path, TOKEN_FILE)
        os.chmod(TOKEN_FILE, 0o600)

    finally:
        if temp_path is not None and temp_path.exists():
            temp_path.unlink()


def main():
    print("Brown GP F1 token refresh")
    print("Authenticating with F1...")

    username, password = load_credentials()

    # FastF1's password authentication reads these environment variables.
    os.environ["F1_USERNAME"] = username
    os.environ["F1_PASSWORD"] = password

    token = get_token(force_renew=True, method="password")
    token_value = getattr(token, "value", None)

    if not isinstance(token_value, str) or not token_value:
        raise RuntimeError("FastF1 returned an empty authentication token")

    write_token_atomically(token_value)

    print("Fresh token obtained ✓")
    print(f"Token file replaced: {TOKEN_FILE}")
    print("Permissions set to 600 ✓")

    expires_at = getattr(token, "expires_at", None)
    if expires_at:
        try:
            expiry = datetime.fromtimestamp(expires_at).astimezone()
            print(f"Token expires: {expiry:%Y-%m-%d %H:%M:%S %Z}")
        except Exception:
            pass

    claims = getattr(token, "claims", None)
    if isinstance(claims, dict):
        subscription = claims.get("SubscriptionStatus")
        product = claims.get("SubscribedProduct")

        if subscription is not None:
            print(f"Subscription status: {subscription}")
        if product is not None:
            print(f"Subscribed product: {product}")

    print(
        "If f1-auth-capture.py is running, it should detect the "
        "token-file change and reconnect automatically."
    )


if __name__ == "__main__":
    try:
        main()
    except F1AuthError as exc:
        # F1AuthError is safe to identify, but avoid dumping internal
        # request objects or credentials into terminal logs.
        print(f"Authentication failed: {exc}", file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        print(
            f"Token refresh failed: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        sys.exit(1)
