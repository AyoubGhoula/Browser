# Course Browser

A Python desktop browser for studying DNS, TCP, TLS, and HTTP/1.1. Open an address and select **What happened?** to inspect the requests and responses. The **Details** tab shows HTTP headers, body sizes, and timings. The **Schema** tab draws the exchanges between the client and the server or DNS resolver.

## Run on Windows

Install Python 3.12 or later, then run these commands in PowerShell from the project folder.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m browser
```

If `pip` hangs while contacting PyPI on Windows, use pip's bundled CA certificates.

```powershell
.\.venv\Scripts\python.exe -m pip --use-deprecated legacy-certs install -r requirements.txt
```

You can pass an address on the command line, for example `.\.venv\Scripts\python.exe -m browser https://example.com`.

On macOS and Linux, use `python3 -m venv .venv` and `.venv/bin/python` for the remaining commands.

## Try it

1. Visit an HTTP or HTTPS page and open **What happened?**. In **Details**, select a request to see the request line and headers. Select its response to see the status, headers, and body size.
2. Switch to **Schema** to see the order and direction of the exchanges. If the browser reuses an open connection, the trace shows the new HTTP exchange on that connection.
3. Visit a page with images or an external stylesheet. The trace includes each resource request sent by the browser. Revisiting a fresh cached address can skip the network. **Reload** asks the server to validate a cached copy when it has an ETag or Last-Modified value.
4. For a local HTTP test, run `.\.venv\Scripts\python.exe -m http.server 8000 --bind 127.0.0.1 --directory browser` in a second terminal. Visit `http://127.0.0.1:8000/` and `http://127.0.0.1:8000/missing` to compare a `200` with a `404`.

JavaScript is disabled. Pages that rely on it or load nested resources through CSS may render with missing content or styles. Use demo credentials for HTTP Basic authentication. Cache entries, cookies, and sign-in state are held in memory for the session.

HTTPS checks the certificate chain and hostname. On Windows, the browser supplements the system roots with the `certifi` bundle when no custom certificate path is configured.

## Tests

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest --basetemp=.venv\test-run
```

The tests use loopback HTTP, DNS, and HTTPS servers and open the Qt window to check navigation, rendering, and the inspector. They run without internet access after the dependencies are installed.
