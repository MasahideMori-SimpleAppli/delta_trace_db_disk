# coding: utf-8
"""
(en) A small server that executes the queries sent from clients on a disk-based database.
Authentication and HTTPS are not included. Read the TODO comments before you use it for a real service.

(ja) クライアントから送られたクエリを、ディスク保存型のデータベースで実行する小さなサーバーです。
認証と HTTPS は含まれていません。実際のサービスに使う前に、TODO のコメントを読んでください。

    pip install delta-trace-db-disk fastapi uvicorn
    python server.py
"""
import logging
import os
import shutil
import threading
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

import uvicorn
from delta_trace_db import EnumQueryType, Permission
from delta_trace_db_disk import DeltaTraceDiskDatabase
from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, RootModel

DB_DIR = "data/db"  # a directory used only for the database
BACKUP_DIR = "data/backups"
KEEP_BACKUPS = 7
KEEP_HISTORY = timedelta(days=90)

logger = logging.getLogger("uvicorn.error")
db: Optional[DeltaTraceDiskDatabase] = None


class QueryRequest(RootModel[Dict[str, Any]]):
    """The JSON of a Query, TransactionQuery, DryRunQuery, HistoryQuery or UndoQuery."""


class QueryResponse(BaseModel):
    """The JSON of the result. The other keys depend on className."""
    model_config = ConfigDict(extra="allow")

    className: str
    version: str
    isSuccess: bool


@dataclass
class User:
    """What the user who sent the request may do."""
    permissions: Dict[str, Permission]
    allow_history: bool


def current_user() -> User:
    """
    (en) Returns the user who sent the request.

    (ja) 要求を送った利用者を返します。
    """
    # TODO Authenticate the request here (e.g. verify a JWT), and look up the permissions on the server.
    #  Never use permissions sent by the client.
    # Collections and types that are not listed are denied. deny_regex: a regular expression can block the server for a long time.
    # Note that update, patch, upsert, delete and similar types also allow reading the collection.
    users = Permission([EnumQueryType.add, EnumQueryType.getAll, EnumQueryType.search], deny_regex=True)
    # The history contains deleted and masked values, so allow it only for users who may see them.
    return User(permissions={"users": users}, allow_history=False)


def maintain() -> None:
    """
    (en) Makes the backup of the day, and deletes old backups and old history.

    (ja) その日のバックアップを作り、古いバックアップと古い履歴を削除します。
    """
    os.makedirs(BACKUP_DIR, exist_ok=True)
    now = datetime.now(timezone.utc)
    dest = os.path.join(BACKUP_DIR, now.strftime("%Y%m%d"))
    if not os.path.exists(dest):
        shutil.rmtree(dest + ".tmp", ignore_errors=True)  # left by a server that stopped during a backup
        db.backup(dest + ".tmp")
        os.rename(dest + ".tmp", dest)
        db.create_savepoint()  # the history can be deleted up to a savepoint
    names = sorted(n for n in os.listdir(BACKUP_DIR) if n.isdigit())
    for name in names[:-KEEP_BACKUPS]:
        shutil.rmtree(os.path.join(BACKUP_DIR, name))
    old = [commit_id for commit_id, time in db.list_savepoints().items() if time < now - KEEP_HISTORY]
    if old:
        db.purge_history(keep_from=max(old))


def maintain_every_hour(stop: threading.Event) -> None:
    """
    (en) Calls maintain at the start and every hour, until stop is set.

    (ja) stop が設定されるまで、開始時と1時間ごとに maintain を呼びます。

    Parameters
    ----------
    stop : threading.Event
        Set this to finish.
    """
    while True:
        try:
            maintain()
        except Exception:
            logger.exception("The maintenance failed. It is tried again in an hour.")
        if stop.wait(3600):
            return


@asynccontextmanager
async def lifespan(_: FastAPI):
    """
    (en) Opens the database while the server is running. Nothing has to be loaded or saved.

    (ja) サーバーが動いている間、データベースを開きます。読み込みや保存の処理は要りません。
    """
    global db
    with DeltaTraceDiskDatabase(DB_DIR) as db:
        stop = threading.Event()
        worker = threading.Thread(target=maintain_every_hour, args=(stop,))
        worker.start()
        yield
        stop.set()
        worker.join()


app = FastAPI(lifespan=lifespan)


@app.post("/backend", response_model=QueryResponse)
def backend(body: QueryRequest, user: User = Depends(current_user)) -> Dict[str, Any]:
    """
    (en) Executes a query. This is not async, so that other requests are accepted while waiting for the disk.

    (ja) クエリを実行します。ディスクを待つ間も他の要求を受けられるように、async にしていません。

    Parameters
    ----------
    body : QueryRequest
        The query sent from the client.
    user : User
        The user who sent it.
    """
    # TODO The cause of the query is kept in the history, but it is written by the client.
    #  If you use it for auditing, check that cause.who is the authenticated user.
    try:
        result = db.execute_query_object(body.root, collection_permissions=user.permissions,
                                         allow_history=user.allow_history)
    except (TypeError, ValueError, RecursionError) as e:
        # The reason helps the sender (e.g. an AI) to fix the query. It does not contain values of the database.
        raise HTTPException(status_code=400, detail=ascii(str(e))[1:-1])
    return result.to_dict()  # a failed query, also one that is not permitted, has isSuccess false


if __name__ == "__main__":
    # Only one process can open the database, so do not use two or more workers.
    uvicorn.run(app, host="127.0.0.1", port=8000)
