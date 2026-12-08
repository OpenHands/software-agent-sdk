from uuid import uuid4

import pytest

from openhands.agent_server.persistence.trajectory import main
from openhands.sdk.event import MessageEvent
from openhands.sdk.llm import Message, TextContent
from openhands.sdk.observability.trajectory_capture import TrajectoryCapture
from openhands.sdk.observability.trajectory_journal import SPOOL_ENV, iter_rows


@pytest.fixture
def journal(tmp_path, monkeypatch):
    spool = tmp_path / "spool"
    monkeypatch.setenv(SPOOL_ENV, str(spool))
    conversation_id = uuid4()
    capture = TrajectoryCapture.for_conversation(str(conversation_id), resumed=False)
    assert capture is not None
    for text in ("one", "two"):
        capture.event(
            MessageEvent(
                source="user",
                llm_message=Message(role="user", content=[TextContent(text=text)]),
            )
        )
    capture.close()
    (path,) = (spool / conversation_id.hex).glob("*.sqlite3")
    return path


def test_export_writes_the_uploaded_rows(journal, tmp_path, capsysbinary):
    expected = b"".join(row + b"\n" for row in iter_rows(journal))

    main(["export", str(journal), "-o", str(tmp_path / "rows.ndjson")])
    main(["export", str(journal)])

    assert expected.count(b"\n") == 4
    assert (tmp_path / "rows.ndjson").read_bytes() == expected
    assert capsysbinary.readouterr().out == expected


def test_export_rejects_a_missing_journal(tmp_path):
    with pytest.raises(SystemExit) as exit_info:
        main(["export", str(tmp_path / "missing.sqlite3")])
    assert exit_info.value.code == 2
