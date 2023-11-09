import argparse
import http.client


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", type=int, nargs="?", default=5432)
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()
    conn = http.client.HTTPConnection(args.host, args.port, timeout=5)
    try:
        conn.request("GET", "/")
        response = conn.getresponse()
        print(response.read().decode())
    finally:
        conn.close()


if __name__ == "__main__":
    main()
