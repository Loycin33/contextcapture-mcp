# Contributing

Use a clean Windows x64 checkout, Python 3.10 and Install.cmd. Install pytest and run `.\.venv\Scripts\python.exe -B -m pytest -q`. Tests must use temporary projects and mock production boundaries. Never submit real processing in CI. Include tool profile, sanitized error code, versions, expected behavior and a minimal synthetic reproduction. Remove paths, user identifiers, coordinates and native project content. See SECURITY.md for private reports.
