# Changelog

## 0.2.0

- Attachments: `send_feedback`, `request_support`, `capture_exception` and
  `capture_message` take `attachments=` (`pathlib.Path`s or `File(data, filename)`),
  uploaded once the item is sent. New `upload_attachment(target, item_id, file)` to
  attach a file to an item already sent. Needs a key with the `attachments` capability.
- `send_feedback` and `request_support` return a `SentItem`: still the ticket id
  `str`, now also carrying `attachments` and `failed_attachments`.
- New `upload_timeout` argument (default 2 minutes).

## 0.1.0

First release.

- `FeedbackClient` with `send_feedback`, `request_support`, `capture_exception`,
  `capture_message`, `add_breadcrumb`, `track`, `key_info`, `install_excepthook`
- `BreadcrumbHandler` and `ErrorReportingHandler` for the `logging` module
- No dependencies; Python 3.9+
