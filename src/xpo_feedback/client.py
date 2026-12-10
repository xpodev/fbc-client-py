from __future__ import annotations

import atexit
import json
import logging
import mimetypes
import os
import platform
import random
import sys
import threading
import time
import traceback
import uuid
from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from types import TracebackType
from typing import Any, Dict, Iterable, List, Optional, Type, Union
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest

log = logging.getLogger("xpo_feedback")

_SDK = "xpo-feedback-python/0.2.0"
_LEVELS = ("fatal", "error", "warning", "info")


class FeedbackError(Exception):
    """Raised when the Feedback Center rejects a request or can't be reached."""

    def __init__(self, message: str, status: Optional[int] = None) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class User:
    """The end user of your software. With a public key this is unverified."""

    id: Optional[str] = None
    email: Optional[str] = None
    name: Optional[str] = None

    def to_json(self) -> Dict[str, str]:
        return {k: v for k, v in asdict(self).items() if v is not None}


@dataclass
class File:
    """A file to attach to feedback, a support request or an error.

    ``data`` is the file's bytes, or text (sent as UTF-8). ``content_type`` defaults to
    a guess from ``filename``, then ``text/plain`` for text or
    ``application/octet-stream`` for bytes. To attach a file on disk, pass its path
    (a ``pathlib.Path``) instead, or use :meth:`File.from_path`.
    """

    data: Union[bytes, bytearray, memoryview, str]
    filename: str
    content_type: Optional[str] = None

    @classmethod
    def from_path(
        cls, path: Union[str, "os.PathLike[str]"], *, filename: Optional[str] = None,
        content_type: Optional[str] = None,
    ) -> "File":
        """Read a file from disk. ``filename`` defaults to the path's last part."""
        with open(path, "rb") as f:
            data = f.read()
        return cls(data, filename or os.path.basename(os.fspath(path)), content_type)

    def _encoded(self) -> "tuple[bytes, str]":
        guessed = _guess_type(self.filename)
        if isinstance(self.data, str):
            if not guessed:
                guessed = "text/plain; charset=utf-8"
            elif guessed.startswith("text/"):
                guessed += "; charset=utf-8"
            return self.data.encode("utf-8"), self.content_type or guessed
        return bytes(self.data), self.content_type or guessed or "application/octet-stream"


#: What ``attachments=`` accepts: a :class:`File`, or the path of a file on disk.
FileLike = Union[File, "os.PathLike[str]"]


@dataclass
class Attachment:
    """A file the Feedback Center stored."""

    id: str
    filename: str
    content_type: str
    size: int
    sha256: str


@dataclass
class FailedAttachment:
    """A file that could not be attached, and why."""

    filename: str
    error: FeedbackError


class SentItem(str):
    """The id of the item that was sent (it *is* that id, a ``str``), and its files.

    ``attachments`` lists the files stored; ``failed_attachments`` the ones that were
    not, each with its :class:`FeedbackError`.
    """

    attachments: List[Attachment]
    failed_attachments: List[FailedAttachment]

    def __new__(
        cls, id: str, attachments: List[Attachment], failed: List[FailedAttachment]
    ) -> "SentItem":
        item = super().__new__(cls, id)
        item.attachments = attachments
        item.failed_attachments = failed
        return item

    @property
    def id(self) -> str:
        return str(self)


def _check_files(files: Iterable[FileLike]) -> List[FileLike]:
    checked = list(files)
    for file in checked:
        # A plain string is ambiguous (a path, or the file's text?), so it is refused.
        if not isinstance(file, (File, os.PathLike)):
            raise TypeError(
                f"Attach a File(...) or a pathlib.Path, not {type(file).__name__}"
            )
    return checked


def _filename(file: FileLike) -> str:
    return file.filename if isinstance(file, File) else os.path.basename(os.fspath(file))


#: Types guessed from file names, the same in every Xpo Feedback client (``mimetypes``
#: varies by system: it doesn't know ``.log`` on Windows, for one).
_CONTENT_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
    ".webp": "image/webp", ".txt": "text/plain", ".log": "text/plain", ".csv": "text/csv",
    ".json": "application/json", ".xml": "application/xml", ".zip": "application/zip",
    ".gz": "application/gzip", ".pdf": "application/pdf", ".mp4": "video/mp4",
    ".wav": "audio/wav",
}


def _guess_type(filename: str) -> Optional[str]:
    ext = os.path.splitext(filename)[1].lower()
    return _CONTENT_TYPES.get(ext) or mimetypes.guess_type(filename)[0]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class FeedbackClient:
    """Sends feedback, support requests, errors and analytics to the Feedback Center.

    Methods a user directly triggers (``send_feedback``, ``request_support``,
    ``upload_attachment``, ``key_info``) raise :class:`FeedbackError` on failure so
    your UI can react.
    Telemetry methods (``capture_exception``, ``capture_message``, ``track``)
    never raise: reporting must never break your application.
    """

    def __init__(
        self,
        key: str,
        *,
        base_url: str,
        release: Optional[str] = None,
        environment: Optional[str] = None,
        context: Optional[Dict[str, Any]] = None,
        timeout: float = 5.0,
        upload_timeout: float = 120.0,
        retries: int = 2,
        max_breadcrumbs: int = 50,
        analytics_batch_size: int = 20,
        analytics_flush_interval: float = 10.0,
        anonymous_id: Optional[str] = None,
    ) -> None:
        if not key:
            raise ValueError("A software key is required")
        self.key = key
        self.base_url = base_url.rstrip("/")
        self.release = release
        self.environment = environment
        self.timeout = timeout
        self.upload_timeout = upload_timeout
        self.retries = retries
        self.user: Optional[User] = None
        self.anonymous_id = anonymous_id or uuid.uuid4().hex
        self.session_id = uuid.uuid4().hex
        self.context: Dict[str, Any] = {
            "platform": sys.platform,
            "os": platform.platform(terse=True),
            "runtime": f"python {platform.python_version()}",
            "sdk": _SDK,
        }
        if release:
            self.context["app_version"] = release
        self.context.update(context or {})

        self._breadcrumbs: deque = deque(maxlen=max_breadcrumbs)
        self._events: List[Dict[str, Any]] = []
        self._events_lock = threading.Lock()
        self._batch_size = max(1, min(analytics_batch_size, 100))
        self._flush_interval = analytics_flush_interval
        self._flusher: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._closed = False
        atexit.register(self.close)

    # ------------------------------------------------------------------ transport

    def _request(
        self,
        method: str,
        path: str,
        body: Optional[Dict[str, Any]] = None,
        *,
        raw: Optional[bytes] = None,
        content_type: str = "application/json",
        timeout: Optional[float] = None,
    ) -> Any:
        data = json.dumps(body, default=str).encode() if body is not None else raw
        req = urlrequest.Request(
            f"{self.base_url}/v1{path}",
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {self.key}",
                "Content-Type": content_type,
                "User-Agent": _SDK,
            },
        )
        attempt = 0
        while True:
            try:
                with urlrequest.urlopen(req, timeout=timeout or self.timeout) as resp:
                    raw = resp.read()
                    return json.loads(raw) if raw else None
            except urlerror.HTTPError as exc:
                retryable = exc.code == 429 or exc.code >= 500
                if not retryable or attempt >= self.retries:
                    raise FeedbackError(self._describe(exc), exc.code) from None
            except (urlerror.URLError, OSError) as exc:
                if attempt >= self.retries:
                    raise FeedbackError(f"Feedback Center unreachable: {exc}") from None
            attempt += 1
            time.sleep(min(4.0, 0.5 * 2 ** (attempt - 1)) * (0.8 + random.random() * 0.4))

    @staticmethod
    def _describe(exc: urlerror.HTTPError) -> str:
        try:
            detail = json.loads(exc.read()).get("detail")
        except Exception:
            detail = None
        if isinstance(detail, list):
            detail = "; ".join(str(d.get("msg", d)) for d in detail)
        return f"{exc.code}: {detail or exc.reason}"

    def _merge_context(self, extra: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        return {**self.context, **(extra or {})}

    def _user_json(self, user: Optional[User]) -> Optional[Dict[str, str]]:
        u = user or self.user
        return u.to_json() if u else None

    # ------------------------------------------------------------------ identity

    def set_user(
        self, id: Optional[str] = None, email: Optional[str] = None, name: Optional[str] = None
    ) -> None:
        """Attach an end user to everything sent afterwards. Call with no args to clear."""
        self.user = User(id=id, email=email, name=name) if (id or email or name) else None

    def key_info(self) -> Dict[str, Any]:
        """Return what this key may do: ``{"application", "kind", "capabilities", ...}``."""
        return self._request("GET", "/key")

    # ------------------------------------------------------------------ feedback & support

    def send_feedback(
        self,
        message: str,
        *,
        category: Optional[str] = None,
        rating: Optional[int] = None,
        user: Optional[User] = None,
        context: Optional[Dict[str, Any]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        attachments: Iterable[FileLike] = (),
    ) -> SentItem:
        """Send end-user feedback. ``rating`` is 1–5. Returns the ticket id.

        ``attachments`` are uploaded once the feedback is stored. A file that fails is
        listed in the result's ``failed_attachments`` instead of raising, because the
        feedback itself was sent.
        """
        files = _check_files(attachments)
        body = {
            "message": message,
            "category": category,
            "rating": rating,
            "user": self._user_json(user),
            "context": self._merge_context(context),
            "metadata": metadata or {},
        }
        ticket_id = self._request("POST", "/feedback", body)["id"]
        return self._upload_all("feedback", ticket_id, files)

    def request_support(
        self,
        subject: str,
        message: str,
        *,
        category: Optional[str] = None,
        user: Optional[User] = None,
        context: Optional[Dict[str, Any]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        attachments: Iterable[FileLike] = (),
    ) -> SentItem:
        """Open a support request. Include the user's email so Xpo can reply.

        ``attachments`` work as in :meth:`send_feedback`.
        """
        files = _check_files(attachments)
        body = {
            "subject": subject,
            "message": message,
            "category": category,
            "user": self._user_json(user),
            "context": self._merge_context(context),
            "metadata": metadata or {},
        }
        ticket_id = self._request("POST", "/support", body)["id"]
        return self._upload_all("support", ticket_id, files)

    # ------------------------------------------------------------------ attachments

    def upload_attachment(self, target: str, item_id: str, file: FileLike) -> Attachment:
        """Attach a file to an item this key sent, using the id it returned.

        ``target`` is ``"feedback"``, ``"support"`` or ``"errors"`` (with the event id
        ``capture_exception`` returned). The key needs the ``attachments`` capability.
        Raises :class:`FeedbackError`.
        """
        if target not in ("feedback", "support", "errors"):
            raise ValueError("target must be 'feedback', 'support' or 'errors'")
        (checked,) = _check_files([file])
        f = checked if isinstance(checked, File) else File.from_path(checked)
        data, content_type = f._encoded()
        query = urlparse.urlencode({"filename": f.filename})
        path = f"/{target}/{urlparse.quote(str(item_id), safe='')}/attachments?{query}"
        stored = self._request(
            "POST", path, raw=data, content_type=content_type, timeout=self.upload_timeout
        )
        return Attachment(
            id=stored["id"],
            filename=stored["filename"],
            content_type=stored["content_type"],
            size=stored["size"],
            sha256=stored["sha256"],
        )

    def _upload_all(self, target: str, item_id: str, files: Iterable[FileLike]) -> SentItem:
        stored: List[Attachment] = []
        failed: List[FailedAttachment] = []
        # One at a time: the server counts files per item and rate-limits uploads.
        for file in files:
            name = _filename(file)
            try:
                stored.append(self.upload_attachment(target, item_id, file))
            except FeedbackError as exc:
                failed.append(FailedAttachment(name, exc))
            except OSError as exc:  # the file couldn't be read
                failed.append(FailedAttachment(name, FeedbackError(f"Could not read {name}: {exc}")))
        return SentItem(item_id, stored, failed)

    # ------------------------------------------------------------------ errors

    def add_breadcrumb(
        self,
        message: str,
        *,
        category: Optional[str] = None,
        level: Optional[str] = None,
        data: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Record something that happened; the latest ones are sent with the next error."""
        crumb: Dict[str, Any] = {"message": str(message)[:2000], "timestamp": _now()}
        if category:
            crumb["category"] = category
        if level:
            crumb["level"] = level
        if data:
            crumb["data"] = data
        self._breadcrumbs.append(crumb)

    def capture_exception(
        self,
        exc: Optional[BaseException] = None,
        *,
        level: str = "error",
        fingerprint: Optional[str] = None,
        user: Optional[User] = None,
        context: Optional[Dict[str, Any]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        attachments: Iterable[FileLike] = (),
    ) -> Optional[str]:
        """Report an exception (defaults to the one currently being handled).

        Returns the event id, or ``None`` if it couldn't be sent. ``attachments`` (a
        log, a save file) are uploaded afterwards; a file that fails is only logged.
        """
        if exc is None:
            exc = sys.exc_info()[1]
            if exc is None:
                return None
        stack = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        return self._send_error(
            {
                "type": type(exc).__name__,
                "message": str(exc),
                "stacktrace": stack,
                "level": level if level in _LEVELS else "error",
                "fingerprint": fingerprint,
            },
            user,
            context,
            metadata,
            attachments,
        )

    def capture_message(
        self,
        message: str,
        *,
        level: str = "info",
        fingerprint: Optional[str] = None,
        user: Optional[User] = None,
        context: Optional[Dict[str, Any]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        attachments: Iterable[FileLike] = (),
    ) -> Optional[str]:
        """Report a notable condition that isn't an exception."""
        return self._send_error(
            {
                "message": message,
                "level": level if level in _LEVELS else "info",
                "fingerprint": fingerprint,
            },
            user,
            context,
            metadata,
            attachments,
        )

    def _send_error(
        self,
        payload: Dict[str, Any],
        user: Optional[User],
        context: Optional[Dict[str, Any]],
        metadata: Optional[Dict[str, Any]],
        attachments: Iterable[FileLike] = (),
    ) -> Optional[str]:
        body = {
            **payload,
            "release": self.release,
            "environment": self.environment,
            "timestamp": _now(),
            "breadcrumbs": list(self._breadcrumbs),
            "user": self._user_json(user),
            "context": self._merge_context(context),
            "metadata": metadata or {},
        }
        try:
            event_id = self._request("POST", "/errors", body)["id"]
        except Exception as exc:  # never let reporting crash the app
            log.warning("Could not report error to Feedback Center: %s", exc)
            return None
        try:
            sent = self._upload_all("errors", event_id, _check_files(attachments))
            for failed in sent.failed_attachments:
                log.warning("Could not attach %s to the error report: %s", failed.filename, failed.error)
        except Exception as exc:
            log.warning("Could not attach files to the error report: %s", exc)
        return event_id

    def install_excepthook(self) -> None:
        """Report uncaught exceptions (main thread and other threads) as fatal errors."""
        previous = sys.excepthook

        def hook(
            exc_type: Type[BaseException], exc: BaseException, tb: Optional[TracebackType]
        ) -> None:
            if not issubclass(exc_type, KeyboardInterrupt):
                self.capture_exception(exc, level="fatal")
            previous(exc_type, exc, tb)

        sys.excepthook = hook

        previous_thread_hook = threading.excepthook

        def thread_hook(args: Any) -> None:
            if args.exc_value is not None and not isinstance(args.exc_value, KeyboardInterrupt):
                self.capture_exception(args.exc_value, level="fatal")
            previous_thread_hook(args)

        threading.excepthook = thread_hook

    # ------------------------------------------------------------------ analytics

    def track(
        self,
        name: str,
        properties: Optional[Dict[str, Any]] = None,
        *,
        user_id: Optional[str] = None,
    ) -> None:
        """Queue an analytics event. Events are sent in batches in the background."""
        if self._closed:
            return
        event = {
            "name": name,
            "timestamp": _now(),
            "anonymous_id": self.anonymous_id,
            "session_id": self.session_id,
            "user_id": user_id or (self.user.id if self.user else None),
            "properties": properties or {},
        }
        with self._events_lock:
            self._events.append(event)
            full = len(self._events) >= self._batch_size
            if len(self._events) > 10_000:  # server unreachable for a long time: drop oldest
                del self._events[: len(self._events) - 10_000]
        self._ensure_flusher()
        if full:
            self._wake.set()

    def flush(self) -> None:
        """Send all queued analytics events now."""
        while True:
            with self._events_lock:
                batch = self._events[:100]
                del self._events[:100]
            if not batch:
                return
            try:
                self._request("POST", "/events", {"events": batch, "context": self.context})
            except FeedbackError as exc:
                if exc.status is not None and 400 <= exc.status < 500 and exc.status != 429:
                    log.warning("Feedback Center rejected analytics batch: %s", exc)
                    continue  # bad data or no capability: drop it
                with self._events_lock:
                    self._events[:0] = batch  # keep for the next attempt
                log.debug("Analytics flush failed: %s", exc)
                return

    def _ensure_flusher(self) -> None:
        if self._flusher is None or not self._flusher.is_alive():
            self._flusher = threading.Thread(
                target=self._flush_loop, name="xpo-feedback-flush", daemon=True
            )
            self._flusher.start()

    def _flush_loop(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(self._flush_interval)
            self._wake.clear()
            try:
                self.flush()
            except Exception:  # pragma: no cover - defensive
                log.exception("Analytics flush crashed")

    # ------------------------------------------------------------------ lifecycle

    def close(self) -> None:
        """Flush pending analytics and stop the background thread."""
        if self._closed:
            return
        self._closed = True
        self._stop.set()
        self._wake.set()
        try:
            self.flush()
        except Exception:
            pass

    def __enter__(self) -> "FeedbackClient":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()
