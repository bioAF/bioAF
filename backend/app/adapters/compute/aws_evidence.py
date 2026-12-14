"""The evidence rules every AWS observation in the quota reader follows, independent of what is measured.

- ``traced``: every SDK call failure becomes a ``QuotaReadIncomplete`` naming that call's IAM action, so
  diagnostics name the operation that actually failed, including in code the traced clients are handed to.
- ``pages``: a NextToken listing under page, item and deadline bounds; past them it is incomplete.
- ``Kind`` / ``once`` / ``listing``: identity and once. Each resource is keyed by its own ID and counted once;
  an observation without an ID, or repeats of one resource that disagree on what the decision uses, are
  rejected rather than guessed between.
- ``Failures``: per dimension. A rejected observation or a failed lookup leaves unchecked only the dimensions
  it would count toward.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Protocol


class Bounds(Protocol):
    """The listing bounds a read observes (``aws_quota.AwsQuotaBudgets``)."""

    max_pages: int
    max_items: int


class QuotaReadIncomplete(Exception):
    """A read could not be completed within its bounds, or its evidence did not hold together.

    ``operation`` is the IAM action of the AWS call involved; ``code`` the provider error code, if any.
    """

    def __init__(self, category: str, operation: str | None = None, code: str = ""):
        super().__init__(category)
        self.category = category
        self.operation = operation
        self.code = code


@dataclass
class Deadline:
    at: float

    def check(self) -> None:
        if time.monotonic() >= self.at:
            raise QuotaReadIncomplete("deadline")


def error_code(exc: BaseException) -> str:
    if isinstance(exc, QuotaReadIncomplete):
        return exc.code
    response = getattr(exc, "response", None) or {}
    return str((response.get("Error") or {}).get("Code") or "")


def failure_category(exc: BaseException) -> str:
    """A stable, secret-free category for an SDK failure."""
    if isinstance(exc, QuotaReadIncomplete):
        return exc.category
    from app.adapters.credentials.aws import AwsCredentialsProvider

    provider = AwsCredentialsProvider()
    if provider.is_permission_denied(exc):
        return "denied"
    code = error_code(exc)
    if code in {"Throttling", "ThrottlingException", "TooManyRequestsException", "RequestLimitExceeded"}:
        return "throttled"
    if code in {"NoSuchResourceException"}:
        return "no_applied_value"
    kind = provider.credential_failure_kind(exc)
    if kind:
        return kind
    return "unavailable"


@contextmanager
def traced_operation(name: str | None):
    """Report any failure inside as a ``QuotaReadIncomplete`` naming the AWS operation ``name``."""
    try:
        yield
    except QuotaReadIncomplete as exc:
        if exc.operation is None:
            exc.operation = name
        raise
    except Exception as exc:
        raise QuotaReadIncomplete(failure_category(exc), name, error_code(exc)) from exc


def as_incomplete(exc: BaseException) -> QuotaReadIncomplete:
    return exc if isinstance(exc, QuotaReadIncomplete) else QuotaReadIncomplete(failure_category(exc))


# --- SDK calls, traced to their IAM action ----------------------------------------------------------------

_IAM_SERVICE = {"service-quotas": "servicequotas"}


def iam_action(service: str, method: str) -> str:
    return f"{_IAM_SERVICE.get(service, service)}:{''.join(part.capitalize() for part in method.split('_'))}"


class Traced:
    """An SDK client whose every call failure is a ``QuotaReadIncomplete`` naming that call's IAM action (the
    same for code in other modules, such as the root-volume reader, that is handed these clients)."""

    def __init__(self, client: Any, service: str):
        self._client = client
        self._service = service

    def __getattr__(self, name: str):
        attr = getattr(self._client, name)
        if name.startswith("_") or not callable(attr):
            return attr
        action = iam_action(self._service, name)

        def call(*args, **kwargs):
            with traced_operation(action):
                return attr(*args, **kwargs)

        call.operation = action  # type: ignore[attr-defined]
        return call


def traced(clients: Callable[[str], Any]) -> Callable[[str], Any]:
    built: dict[str, Traced] = {}

    def factory(service: str) -> Traced:
        if service not in built:
            built[service] = Traced(clients(service), service)
        return built[service]

    return factory


def pages(call: Callable[..., dict], result_key: str, budgets: Bounds, deadline: Deadline, **params):
    """Every item of a NextToken-paginated listing, or QuotaReadIncomplete past the page or item bound."""
    with traced_operation(getattr(call, "operation", None)):
        items: list[dict] = []
        token = None
        for _ in range(budgets.max_pages):
            deadline.check()
            response = call(**params, **({"NextToken": token} if token else {}))
            if result_key == "Reservations":
                for reservation in response.get("Reservations") or []:
                    items.extend(reservation.get("Instances") or [])
            else:
                items.extend(response.get(result_key) or [])
            if len(items) > budgets.max_items:
                raise QuotaReadIncomplete("incomplete")
            token = response.get("NextToken")
            if not token:
                return items
        raise QuotaReadIncomplete("incomplete")


@dataclass(frozen=True)
class Kind:
    """How one resource type is identified, compared and attributed to quota dimensions."""

    id_key: str
    projection: Callable[[dict], tuple]  # what two observations of one resource must agree on
    codes: Callable[[dict], set[str]]  # the dimensions an observation could count toward


@dataclass
class Listed:
    """A listing under the identity and once rules: each resource once, and the observations rejected (no ID,
    or a repeat that disagrees), with the operation that produced them."""

    items: list[dict]
    rejected: list[dict]
    operation: str | None

    def ids(self, kind: Kind) -> set[str]:
        return {i[kind.id_key] for i in self.items}


def once(items: list[dict], kind: Kind, operation: str | None) -> Listed:
    first: dict[str, dict] = {}
    conflicted: dict[str, list[dict]] = {}
    rejected: list[dict] = []
    for item in items:
        key = item.get(kind.id_key)
        if not key:
            rejected.append(item)
            continue
        seen = first.setdefault(key, item)
        if seen is not item and kind.projection(seen) != kind.projection(item):
            conflicted.setdefault(key, [seen]).append(item)
    for group in conflicted.values():
        rejected.extend(group)
    return Listed([i for k, i in first.items() if k not in conflicted], rejected, operation)


def listing(call, result_key: str, kind: Kind, budgets: Bounds, deadline: Deadline, **params) -> Listed:
    return once(pages(call, result_key, budgets, deadline, **params), kind, getattr(call, "operation", None))


def listing_by_id(
    call, result_key: str, kind: Kind, filter_name: str, ids: list[str], budgets: Bounds, deadline
) -> Listed:
    items: list[dict] = []
    for start in range(0, len(ids), 100):
        chunk = ids[start : start + 100]
        items.extend(pages(call, result_key, budgets, deadline, Filters=[{"Name": filter_name, "Values": chunk}]))
    return once(items, kind, getattr(call, "operation", None))


class Failures(dict):
    """The per-dimension rule: why each dimension (among those wanted) could not be measured; the first reason
    stands."""

    def __init__(self, wanted: Iterable[str]):
        super().__init__()
        self.wanted = set(wanted)

    def add(self, codes: Iterable[str], reason: QuotaReadIncomplete) -> None:
        for code in set(codes) & self.wanted:
            self.setdefault(code, reason)

    def reject(self, listed: Listed, kind: Kind) -> None:
        for item in listed.rejected:
            self.add(kind.codes(item), QuotaReadIncomplete("inconsistent", listed.operation))

    def attempt(self, codes: Iterable[str], read: Callable[[], Any]) -> Any:
        """``read()``, or None with ``codes`` failed for its reason."""
        try:
            return read()
        except QuotaReadIncomplete as exc:
            self.add(codes, exc)
            return None

    def ok(self, code: str) -> bool:
        return code in self.wanted and code not in self
