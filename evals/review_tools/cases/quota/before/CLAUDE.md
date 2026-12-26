# Project rules

- Text from outside (mail, web pages) goes into a prompt only through `guard.wrap_untrusted(source, text)`.
- Errors are never swallowed: handle them, or log them with `log.exception` and let the caller know.
- A limit of N means at most N.
- Every new branch gets a test.
