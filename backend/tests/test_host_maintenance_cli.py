"""``python -m app.cli.host_maintenance`` (dec-sec step 00): the host agent closes and reopens admission.

The agent runs it inside the backend container. Exit status: 0 done; 3 another operation holds
admission; 2 bad arguments. Output is one fixed line; nothing else is printed.
"""

import pytest

from app.cli import host_maintenance as cli
from app.services import host_maintenance_admission as admission

pytestmark = pytest.mark.asyncio


@pytest.fixture
def cli_session(monkeypatch, session):
    class _Ctx:
        async def __aenter__(self):
            return session

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(cli, "_session", lambda: _Ctx())
    return session


async def test_close_then_reopen(cli_session, capsys):
    assert await cli.run(["admission-close", "op-5"]) == 0
    closed = await admission.current(cli_session)
    assert closed is not None and closed["operation_id"] == "op-5"
    assert await cli.run(["admission-reopen", "op-5"]) == 0
    assert await admission.current(cli_session) is None
    assert capsys.readouterr().out.count("\n") == 2


async def test_another_operation_cannot_reopen_or_close(cli_session):
    assert await cli.run(["admission-close", "op-5"]) == 0
    assert await cli.run(["admission-reopen", "op-6"]) == cli.EX_HELD
    assert await cli.run(["admission-close", "op-6"]) == cli.EX_HELD
    assert await cli.run(["admission-reopen", "op-5"]) == 0


@pytest.mark.parametrize("argv", [[], ["admission-close"], ["admission-close", "bad id!"], ["shell", "op-1"]])
async def test_bad_arguments_change_nothing(cli_session, argv):
    assert await cli.run(argv) == cli.EX_USAGE
    assert await admission.current(cli_session) is None
