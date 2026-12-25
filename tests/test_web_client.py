"""Регрессии браузерного клиента с локальными подстановками для Node.js."""

import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    "scenario",
    [
        "warnings", "initial", "analyzed", "sorted", "reconnect", "switchJob", "leavePage",
        "lateRefreshError", "returnToFirst", "currentRefreshError", "interrupted",
        "distinctFolderSuccess", "distinctFolderError", "distinctSpace", "distinctNoBreak",
        "clearPendingSuccess", "clearPendingError", "failedPickRefresh", "malformedPickRefresh",
        "emptyPickRefresh", "invalidActionPickRefresh",
        "staleAfterUndo", "restoreError", "restoreOverlap", "restoreDone",
        "latePickSuccess", "latePickError", "latePickCancel", "latePickCheckSuccess",
        "latePickCheckError", "lateInitialSuccess", "lateInitialError", "lateVideoSuccess", "lateVideoError",
    ],
)
def test_web_client(scenario: str) -> None:
    subprocess.run(
        ["node", str(Path(__file__).with_name("web_client.mjs")), scenario],
        check=True,
        timeout=15,
    )
