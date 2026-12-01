"""배포 전 운영 확인 (#473 / #475 / #481). update.md의 "73f608d → f5fe2b1" 메모에서 쓴다.

새 코드를 받은 뒤(git pull), 서버를 시작하기 전에 앱 폴더(.env, data/app.db가 있는 곳)에서 실행한다.
새 코드에만 있는 함수를 쓰므로 73f608d 이전 코드에서는 돌지 않는다.

  PYTHONPATH=. .venv/bin/python scripts/prod_check.py check    # 읽기만: 평가기준 스토어 이름, 다시 올려야 하는 업로드, users 표
  PYTHONPATH=. .venv/bin/python scripts/prod_check.py backup   # 서버를 멈춘 채로: 백업 + 사본 리허설

운영 DB(data/app.db)에는 쓰지 않는다. backup은 백업 파일을 새로 만들고, 리허설은 그 사본에만 한다.
"""

import asyncio
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime
from pathlib import Path

from app.config import settings

PREFIX = "sqlite+aiosqlite:///"


def db_path() -> Path:
    assert settings.DATABASE_URL.startswith(PREFIX), settings.DATABASE_URL
    p = Path(settings.DATABASE_URL[len(PREFIX) :])
    assert p.exists(), f"DB 없음: {p}"
    return p


def users_report(conn: sqlite3.Connection) -> list:
    ddl = conn.execute(
        "select sql from sqlite_master where type='table' and name='users'"
    ).fetchone()[0]
    print("  users DDL:", " ".join(ddl.split()))
    print(
        "  users 행 수 / 최대 id:",
        conn.execute("select count(*), max(id) from users").fetchone(),
    )
    fk = conn.execute("pragma foreign_key_check").fetchall()
    print("  FK 위반:", fk if fk else "없음")
    return fk


def check() -> int:
    bad = 0
    print("[#475] 평가기준 스토어 이름")
    want = settings.FS_RUBRIC_STORE_NAME
    print("  FS_RUBRIC_STORE_NAME =", repr(want))
    from app.services.file_search_service import FileSearchService, list_stores

    names = [s.display_name for s in list_stores(FileSearchService().client)]
    rubric = [n for n in names if "rubric" in (n or "")]
    print("  클라우드의 rubric 스토어:", rubric)
    if names.count(want) == 1:
        print("  OK: 정확히 1개 일치")
    else:
        bad = 1
        print(f"  문제: {want!r} 일치 {names.count(want)}개 (1개여야 함)")
    if want == "dev-rubric-store":
        bad = 1
        print("  문제: 운영에서 dev-rubric-store를 쓰고 있음")

    print("[#481] 다시 올려야 하는 업로드")
    conn = sqlite3.connect(f"file:{db_path()}?mode=ro", uri=True)
    rows = conn.execute(
        "select count(*), count(distinct user_id) from lessonplan_uploads"
        " where coalesce(fs_document_id,'')!='' and coalesce(fs_store_id,'')=''"
    ).fetchone()
    print(f"  fs_store_id가 빈 색인 업로드: {rows[0]}행, 사용자 {rows[1]}명")
    print("[#473] 현재 users 표 (읽기만)")
    users_report(conn)
    conn.close()
    return bad


def backup() -> int:
    src = db_path()
    dst = src.with_name(f"{src.name}.bak-{datetime.now():%Y%m%d-%H%M%S}")
    s, d = sqlite3.connect(src), sqlite3.connect(dst)
    s.backup(d)
    d.execute("pragma journal_mode=DELETE")  # 백업을 파일 하나로 (-wal 없이)
    d.close()
    s.close()
    print("[백업]", dst)
    conn = sqlite3.connect(f"file:{dst}?mode=ro", uri=True)
    assert conn.execute("pragma integrity_check").fetchone()[0] == "ok"
    fk_before = users_report(conn)
    before = conn.execute("select * from users order by id").fetchall()
    cols = [r[1] for r in conn.execute("pragma table_info(users)")]
    conn.close()

    print("[리허설] 백업의 임시 사본을 전환")
    from sqlalchemy.ext.asyncio import create_async_engine

    from app.migrations import ensure_users_id_autoincrement

    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "rehearsal.db"
        shutil.copy(dst, copy)
        engine = create_async_engine(f"{PREFIX}{copy}")

        async def run():
            try:
                return await ensure_users_id_autoincrement(engine)
            finally:
                await engine.dispose()

        print("  전환 실행:", asyncio.run(run()), "(이미 전환돼 있으면 False)")
        conn = sqlite3.connect(copy)
        fk_after = users_report(conn)
        ddl = conn.execute(
            "select sql from sqlite_master where name='users'"
        ).fetchone()[0]
        seq = conn.execute(
            "select seq from sqlite_sequence where name='users'"
        ).fetchone()
        after = conn.execute(
            f"select {', '.join(cols)} from users order by id"
        ).fetchall()
        conn.close()

    ok = {
        "AUTOINCREMENT": "AUTOINCREMENT" in ddl.upper(),
        "다음 id 바닥값 >= 1000": bool(seq) and seq[0] >= 1000,
        "users 행 값 동일": before == after,
        "FK 위반 늘지 않음": len(fk_after) <= len(fk_before),
    }
    for k, v in ok.items():
        print(f"  {'OK ' if v else '실패'} {k}")
    print("  sqlite_sequence:", seq)
    if all(ok.values()):
        print("리허설 성공. 이제 새 코드를 배포하고 서버를 시작하세요.")
        print('로그에서 "users.id AUTOINCREMENT 전환 완료"를 확인하세요.')
        return 0
    print(f"리허설 실패. 배포하지 말고 결과를 공유하세요. 백업: {dst}")
    return 1


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode == "check":
        sys.exit(check())
    if mode == "backup":
        sys.exit(backup())
    sys.exit(__doc__)
