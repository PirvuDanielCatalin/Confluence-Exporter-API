import sys
from urllib.error import URLError
from urllib.request import urlopen


def main() -> int:
    try:
        # The URL is fixed and local; no user-controlled value reaches urlopen.
        with urlopen(  # nosec B310
            "http://127.0.0.1:8000/healthz", timeout=65
        ) as response:
            if response.status == 200 and response.read() == b"OK":
                return 0
    except URLError as error:
        print(f"Health check failed: {error}", file=sys.stderr)
        return 1

    print("Health check returned an unexpected response.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
