# 운영 서버 업데이트 절차

운영 서버의 앱 폴더(`.env`와 `data/app.db`가 있는 곳)에서 `git pull`로 새 버전을 받는 절차입니다. 명령은 그 폴더에서 실행하며, 운영이 `.venv`가 아닌 Python을 쓰면 경로를 맞게 바꿉니다. 매번 **공통 절차**를 따르고, 이번 업데이트에 해당하는 **버전별 메모**가 있으면 함께 봅니다.

## 1. 미리 확인 (서버를 켠 채로)

1. 작업 트리가 깨끗한지 봅니다.
   ```bash
   git status            # 수정한 파일이 없어야 한다 (.env, data/ 는 git이 무시한다)
   git log -1 --oneline  # 지금 운영 버전
   ```
   수정한 파일이 있으면 pull이 멈추거나 충돌합니다. 그 파일을 어떻게 할지 먼저 정합니다.
2. 무엇이 바뀌는지 봅니다.
   ```bash
   git fetch origin
   git log --oneline HEAD..origin/main
   git diff --stat HEAD..origin/main -- app/config.py app/migrations app/models pyproject.toml uv.lock .env.example
   git show origin/main:update.md   # 새 버전의 버전별 메모를 pull 전에 먼저 읽는다
   ```
   | 바뀐 파일 | 해야 할 일 |
   |---|---|
   | `app/config.py`에서 **없어진** 설정 | 운영 `.env`에서 그 줄을 지운다. 설정 클래스가 모르는 항목을 받지 않아, 남아 있으면 앱이 시작하지 못한다 |
   | `app/config.py`에 **새로 생긴** 설정 | 기본값이 운영에 맞는지 본다. 아니면 `.env`에 넣는다 |
   | `.env.example` | 새 항목이나 설명이 운영 `.env`에 필요한지 본다 |
   | `app/migrations`, `app/models` | 서버를 시작할 때 DB 구조가 바뀐다. 아래 3의 백업을 반드시 하고, 버전별 메모를 본다 |
   | `pyproject.toml`, `uv.lock` | pull 뒤에 의존성을 다시 설치한다(`pip install -e .`) |
3. 제시 그림 폴더를 봅니다. 3·5에서도 같은 첫 줄로 폴더를 정합니다. `SIM_PICTURES_DIR`를 `.env`나 서비스 환경에서 바꿨으면 실제로 쓰는 그 경로를 끝의 `/` 없이 넣고, 링크면 `readlink -f`로 본 실제 폴더를 넣습니다.
   ```bash
   PICS=data/simulation_pictures
   if [ -d "$PICS" ]; then du -sh "$PICS"; fi   # 아무것도 안 나오면 아직 그림이 없는 것
   df -h data   # 3의 백업 사본을 두는 data 가 있는 곳에, 폴더를 통째로 복사할 여유가 있는지
   ```

## 2. 업데이트

1. 서버를 멈춥니다.
2. 1-2에서 찾은 `.env` 변경을 반영합니다.
3. 새 코드를 받습니다.
   ```bash
   git pull --ff-only
   git log -1 --oneline   # 받을 버전인지 확인
   ```
   의존성이 바뀌었으면 여기서 `pip install -e .`을 실행합니다.

## 3. DB 백업 (서버를 멈춘 채로)

DB 구조가 바뀌는 업데이트에서는 반드시, 그 밖에도 가능하면 매번 합니다.

```bash
export TS=$(date +%Y%m%d-%H%M%S)   # DB 와 그림 사본에 같은 시각을 붙인다
python - <<'EOF'
import os, sqlite3
src = "data/app.db"
dst = f"data/app.db.bak-{os.environ['TS']}"
s, d = sqlite3.connect(src), sqlite3.connect(dst)
s.backup(d); d.execute("pragma journal_mode=DELETE"); d.close(); s.close()
c = sqlite3.connect(f"file:{dst}?mode=ro", uri=True)
print(dst, c.execute("pragma integrity_check").fetchone()[0])
EOF
```

마지막 줄에 `ok`가 나와야 합니다. `DATABASE_URL`이 `data/app.db`가 아니면 `src`를 그 경로로 바꿉니다. 버전별 메모에 전용 확인 스크립트가 있으면 이 단계에서 그것을 씁니다.

제시 그림 폴더도 같은 셸에서 이어서 복사합니다. DB에는 그림 파일 이름만 있고 그림은 이 폴더에만 있습니다. 사본은 설정한 폴더가 어디든 DB 사본과 같은 `data/`에 둡니다. `SIM_PICTURES_DIR`를 `.env`나 서비스 환경에서 바꿨으면 실제로 쓰는 그 경로를 끝의 `/` 없이 넣고, 링크면 `readlink -f`로 본 실제 폴더를 넣습니다.

```bash
PICS=data/simulation_pictures
DEST="data/simulation_pictures.bak-$TS"
if [ -z "$TS" ]; then echo "TS가 비어 있습니다. 먼저 TS를 정하세요"
elif [ -e "$DEST" ]; then echo "$DEST 가 이미 있습니다. 새 TS로 3을 처음부터 다시 하세요"
elif [ -d "$PICS" ]; then cp -a "$PICS" "$DEST" && echo "그림 사본: $DEST"
else echo "그림 폴더가 없어 복사하지 않습니다"; fi
ls -d data/*.bak-"$TS"   # DB 사본과 (그림이 있으면) 그림 사본이 같은 시각으로 보여야 한다
```

`그림 사본:`이나 `그림 폴더가 없어` 줄이 나와야 합니다. 사본은 항상 새 이름으로만 만듭니다. 복사가 중간에 실패했으면 그 사본은 두고 새 `TS`로 3을 다시 합니다.

버전별 메모의 `scripts/prod_check.py backup`으로 DB를 백업했으면, 위 `export TS=…`와 Python 블록 대신 스크립트가 `[백업] data/app.db.bak-<시각>`으로 출력한 그 시각을 `export TS=<시각>`으로 정하고 그림 복사만 합니다. 그래야 5에서 두 사본을 같은 `TS`로 함께 되돌립니다. 백업 사본은 `git status` 에 추적 안 하는 파일로 보이지만 pull 과는 무관합니다.

## 4. 시작과 확인

1. 서버를 평소 방법으로 시작합니다.
2. 로그에 시작 오류(Traceback, `ERROR`)가 없는지 보고, 버전별 메모에 적힌 줄이 찍혔는지 봅니다.
3. 로그인, 업로드, QnA, 분석, 시뮬레이션을 한 번씩 써 봅니다.

## 5. 되돌리기

1. 서버를 멈춥니다.
2. `git checkout <이전 버전>`으로 돌리고, 의존성이 바뀌었으면 `pip install -e .`을 다시 실행합니다.
3. 2-2에서 지운 `.env` 항목은 대개 옛 코드에 기본값이 있어 다시 넣지 않아도 됩니다. 버전별 메모를 봅니다.
4. DB가 실제로 망가졌을 때만, **서버를 멈춘 채로** 3에서 같은 시각에 만든 DB 사본과 제시 그림 사본을 함께 되돌립니다. 백업 뒤에 생긴 데이터는 잃습니다. 지금 파일과 폴더는 지우지 않고 이름을 바꿔 둡니다. `SIM_PICTURES_DIR`를 `.env`나 서비스 환경에서 바꿨으면 실제로 쓰는 그 경로를 끝의 `/` 없이 넣고, 링크면 `readlink -f`로 본 실제 폴더를 넣습니다.
   ```bash
   TS=<3의 사본 시각>   # ls data/*.bak-* 로 고른다
   PICS=data/simulation_pictures   # 3과 같은 경로
   (
     set -e   # 한 줄이라도 실패하면 거기서 멈춘다
     NOW=$(date +%Y%m%d-%H%M%S)
     if [ ! -f "data/app.db.bak-$TS" ]; then echo "DB 사본 data/app.db.bak-$TS 가 없습니다. 멈춥니다"; exit 1; fi
     for f in data/app.db data/app.db-wal data/app.db-shm; do
       if [ -e "$f" ]; then mv "$f" "$f.broken-$NOW"; fi
     done
     cp -a "data/app.db.bak-$TS" data/app.db
     if [ -d "$PICS" ]; then mv "$PICS" "$PICS.broken-$NOW"; fi
     if [ -d "data/simulation_pictures.bak-$TS" ]; then cp -a "data/simulation_pictures.bak-$TS" "$PICS"; fi
     echo "복구 끝: DB와 그림을 $TS 사본으로 되돌렸습니다"
   )
   ```
   마지막에 `복구 끝:` 줄이 나와야 합니다. 안 나오면 서버를 시작하지 말고 출력된 오류를 보고 고친 뒤 다시 합니다. 이미 옮긴 파일은 `.broken-<시각>` 이름으로 남아 있습니다. `DATABASE_URL`이 `data/app.db`가 아니면 DB 경로를 그것으로 바꿉니다. 그림 사본이 없으면(백업 때 그림이 없었으면) 그림 폴더 없이 시작합니다. 그림 파일이 없는 발화는 화면에 "(제시 그림을 불러오지 못했습니다)"로 보이고, 그 장면의 학생 반응은 그림 없이 만들어집니다.
5. 서버를 시작합니다.
6. 이렇게 되돌린 뒤에 다시 올릴 때는 `git checkout main`을 먼저 한 다음 pull 합니다.

---

## 버전별 메모

### QnA `POST /api/qna/sessions`·`/api/qna/sessions/{id}/ask` 삭제 (#542)

화면이 부른 적 없는 QnA 주소 두 개를 지웠습니다. 화면이 쓰는 `POST /api/qna/<문서 id>`와 지난 대화 목록·이력(`GET /api/qna/sessions…`)은 그대로입니다. 설정·DB 변경은 없습니다.

**pull 전에(1단계에서) 두 주소를 쓴 흔적이 있는지 봅니다.** 모두 읽기 전용이고 운영 앱 폴더에서 실행합니다.

```bash
# 1) DB 흔적. POST /api/qna/sessions 가 성공하면 document_id 가 빈 세션이 남는다.
python - <<'EOF'
import sqlite3
c = sqlite3.connect("file:data/app.db?mode=ro", uri=True)
print(c.execute("SELECT COUNT(*), MIN(created_at), MAX(created_at) FROM chat_sessions WHERE document_id IS NULL").fetchone())
for row in c.execute("SELECT s.id, s.user_id, s.created_at, s.title, COUNT(m.id) FROM chat_sessions s LEFT JOIN chat_messages m ON m.session_id = s.id WHERE s.document_id IS NULL GROUP BY s.id ORDER BY s.created_at DESC LIMIT 20"):
    print(row)   # 세션 id, 사용자 id, 만든 시각, 제목, 메시지 수
# 문서 id 가 sessions 로 시작하는 세션: 건수, 사용자 id 목록
print(c.execute("SELECT COUNT(*), GROUP_CONCAT(DISTINCT user_id) FROM chat_sessions WHERE document_id = 'sessions' OR document_id LIKE 'sessions/%'").fetchone())
EOF
# 2) 접근 로그: 주소·상태 코드별 건수
P='"POST /api/qna/sessions(/[^/ ?]+/ask)?[ ?]'
zgrep -hE "$P" /var/log/nginx/access.log* | awk '{sub(/\?.*/,"",$7); sub(/sessions\/[^\/]+\/ask/,"sessions/{id}/ask",$7); print $7, $9}' | sort | uniq -c
# 호출자별 건수: 건수, 상태 코드, IP, User-Agent
zgrep -hE "$P" /var/log/nginx/access.log* | awk -F'"' '{split($1,a," "); split($3,s," "); print s[1], a[1], $6}' | sort | uniq -c | sort -rn
# 최근 일치 원문 20줄
zgrep -hE "$P" /var/log/nginx/access.log* | LC_ALL=C sort -s -t ' ' -k4.9,4.12n -k4.5,4.7M -k4.2,4.3n -k4.14,4.21 | tail -n 20
# 3) 앱 로그(uvicorn 출력을 받는 곳): 두 주소의 핸들러만 찍던 줄의 수
journalctl -u <서비스 이름> --no-pager | grep -cE 'QnA 세션 생성: session_id=|QnA 질문 처리: session_id=|QnA 세션 생성 실패|QnA 질문 처리 (실패|일시 실패|타임아웃)'
```

읽는 법:

- 1이 `(0, None, None)`이면 이 DB가 생긴 뒤로 `POST /api/qna/sessions`가 성공한 적이 없습니다(그 뒤 지워진 세션은 제외). 로그 보존 기간보다 긴 기간을 덮는 가장 확실한 답입니다. 0이 아니면 만든 시각과 사용자 id로 누구인지 봅니다. 메시지 수가 0보다 크면 `/ask`도 쓴 것입니다. 2026-10-21(#175) 전에 만든 행은 옛 코드가 남긴 것일 수 있으므로 시각을 같이 봅니다. `DATABASE_URL`이 `data/app.db`가 아니면 경로를 그것으로 바꿉니다.
- 1의 마지막 줄은 `(0, None)`이어야 합니다. 0이 아니면 누군가 옛 주소를 `POST /api/qna/<문서 id>`의 `:path`로 흘려 보내 `document_id`가 `sessions…`인 세션을 만든 것입니다. 함께 나온 사용자 id를 보고 다른 흔적과 같이 pull 을 멈춥니다.
- 2는 상태 코드로 읽습니다. 화면이 쓰는 `GET /api/qna/sessions…`와 `POST /api/qna/fileSearchStores/…`는 이 명령에 잡히지 않습니다. 업데이트 뒤에는 모두 404·422·401이 되므로 pull 전의 줄만 봅니다.

  | 상태 코드 | 뜻 |
  |---|---|
  | 201(`/sessions`), 200(`/ask`) | 실제로 쓴 것입니다 |
  | 404·422·429·500·503·504 | 로그인한 사람이 쓰려다 실패한 것입니다. 쓴 것과 같게 봅니다 |
  | 401 | 로그인 없이 온 요청입니다. 사용이 아닙니다 |
- `/ask`만 부르는 호출자는 1로는 구분되지 않습니다(화면이 만든 세션에 질문하면 화면과 같은 흔적이 남습니다). 그 경우는 2와 3으로만 보입니다.
- 3은 0이어야 합니다. uvicorn 출력을 파일로 받으면 `journalctl …` 대신 그 파일에 같은 `grep -cE`를 씁니다.
- **1·2·3 어디에도 쓴 흔적이 없으면 pull 합니다. 쓴 흔적(1의 `document_id`가 빈 세션이나 `sessions…`인 세션, 2의 표 첫 두 줄, 3의 0이 아닌 수)이 하나라도 있으면 pull 하지 말고 멈춥니다.** 둘째 명령의 IP·User-Agent와 셋째 명령의 원문으로 호출자를 찾은 뒤, 지울지 다시 정합니다(#542).
- 로그 경로·형식·읽기 권한은 아래 `/api/evaluations` 메모의 "로그 경로가 다르면 바꿉니다" 줄과 같습니다.

**업데이트 뒤:** 두 주소는 로그인한 요청에 404 "지원하지 않는 주소입니다."로 답합니다(`POST /api/qna/sessions/…`로 시작하는 다른 주소도 같습니다). 옛 세션 생성 본문(`lessonplan_filename`)은 422, 로그인 없는 요청은 401입니다. 대시보드의 질문·답변과 지난 대화는 그대로입니다. `document_id`가 빈 세션이 있었다면 지난 대화 목록과 이력에는 계속 보이지만 이어서 질문할 수는 없습니다.

**되돌리기:** 코드만 되돌리면 됩니다.

### `/api/evaluations` 삭제 (#530)

화면에서 부르는 곳이 없던 평가 경로와 그 전용 코드를 지웠습니다. 설정·DB 변경은 없습니다. `.env`의 `GEMINI_EVAL_MODEL`은 지도안 분석이 계속 쓰므로 그대로 둡니다.

- **pull 전에(1단계에서) 남은 파일과 호출자를 봅니다.**
  ```bash
  ls -ld data/analys 2>/dev/null || echo "data/analys 없음"
  find data/analys -type f -name '*.md' -printf '%TY-%Tm-%Td %TH:%TM %p\n' 2>/dev/null | sort
  # 접근 로그: 상태 코드별 건수
  zgrep -hE '"(GET|POST) /(api/evaluations|eval/)' /var/log/nginx/access.log* | awk '{print $9}' | sort | uniq -c
  # 호출자별 건수: 건수, 상태 코드, IP, User-Agent
  zgrep -hE '"(GET|POST) /(api/evaluations|eval/)' /var/log/nginx/access.log* | awk -F'"' '{split($1,a," "); split($3,s," "); print s[1], a[1], $6}' | sort | uniq -c | sort -rn
  # 최근 일치 원문 20줄
  zgrep -hE '"(GET|POST) /(api/evaluations|eval/)' /var/log/nginx/access.log* | LC_ALL=C sort -s -t ' ' -k4.9,4.12n -k4.5,4.7M -k4.2,4.3n -k4.14,4.21 | tail -n 20
  ```
  - `data/analys`가 있으면 안의 `.md`를 한 번 본 뒤 폴더째 지웁니다(`rm -r data/analys`). 새 코드는 이 폴더를 읽지도 만들지도 않습니다. git이 무시하는 폴더가 아니라서 남아 있으면 `git status`에 추적 안 하는 파일로 보입니다.
  - 접근 로그는 상태 코드로 읽습니다. 업데이트 뒤에는 모두 404가 되므로 pull 전의 줄만 봅니다.

    | 상태 코드 | 뜻 |
    |---|---|
    | 200·201 | 이 경로를 실제로 쓴 것입니다 |
    | 400·422·500, `/api/evaluations/<파일명>`의 404 | 로그인한 사람이 쓰려다 실패한 것입니다. 쓴 것과 같게 봅니다 |
    | 401·302 | 로그인 없이 온 요청입니다. 사용이 아닙니다 |
    | `/eval/…`의 404, 405 | 원래 없던 주소입니다. 사용이 아닙니다 |
  - 위 두 줄에 해당하는 것이 있으면 둘째 명령에서 IP와 User-Agent를, 셋째 명령의 원문에서 시각과 주소를 대조해 누구인지 찾습니다. 성공한 호출은 `data/analys/<사용자 id>/` 폴더로도 남습니다. 업데이트 뒤에는 404가 되므로 대시보드의 지도안 분석을 쓰도록 알립니다.
  - 로그 경로가 다르면 바꿉니다. 명령은 nginx 기본(combined) 형식 기준이고, 셋째 명령은 요청 시각(`[02/Dec/2026:10:11:12 +0900]`)으로 정렬하므로 서버의 로그가 한 시간대로 적혀 있어야 합니다(시간대 부분은 비교하지 않습니다). 읽기 권한이 없으면 각 명령 맨 앞의 `zgrep`을 `sudo zgrep`으로 바꿉니다. `sudo`는 바로 뒤 명령에만 적용되며, 파이프 뒤의 `awk`·`sort`에는 필요 없습니다.
- **`prompt/prompt.md`가 바뀝니다**(`## evaluation` 절 삭제). 관리자 프롬프트 화면에서 프롬프트를 고친 적이 있으면 1-1의 `git status`에 이 파일이 수정으로 나오고 pull이 멈춥니다. 고친 내용을 어떻게 할지 먼저 정합니다.
- **업데이트 뒤:** 관리자 프롬프트 화면에 "평가" 카드가 없고 나머지 유형은 그대로입니다.
- **되돌리기:** 코드만 되돌리면 됩니다. 지운 `data/analys`는 되돌아오지 않습니다.

### 제시 그림 (#508, PR #511, 2026-12-01 병합)

**반드시 할 것**

- **`.env`:** 넣을 것은 없습니다. 새 설정 5개(`GEMINI_SIM_IMAGE_MODEL`, `GEMINI_SIM_IMAGE_THINKING`, `GEMINI_SIM_IMAGE_TIMEOUT_MS`, `SIM_PICTURES_DIR`, `SIM_PICTURE_MAX_BYTES`)는 기본값이 있습니다. `GEMINI_SIM_IMAGE_THINKING`에 `minimal`·`low`·`medium`·`high` 밖의 값을 넣으면 앱이 시작하지 못합니다.
- **이미지 모델 권한:** 운영 `GOOGLE_API_KEY`로 `gemini-4-hydrogen`(`GEMINI_SIM_IMAGE_MODEL`)을 한 번 불러 되는지 확인합니다. 안 되면 그림이 붙은 턴만 실패합니다.
- **DB:** 구조 변경이 없습니다. 그림 정보는 교사 발화 행의 `structured`에 들어갑니다.

**백업**

- 3의 백업 절차에 그림 폴더 복사가 들어 있습니다. 첫 그림을 저장할 때 폴더가 생깁니다.
- 용량 점검: `du -sh data/simulation_pictures`. 그림은 계정을 삭제할 때만 지워집니다.

**되돌리기**

- 새 그림만 막기: `SIM_PICTURE_MAX_BYTES=0`(모든 그림이 422). 이미 저장된 그림은 그 장면에 계속 붙습니다.
- 코드를 되돌리면 옛 코드는 `structured.picture`와 그림 파일을 무시합니다. DB는 되돌릴 것이 없습니다.

**화면·내보내기 (#510)** — 대화록·피드백·관리자 시뮬레이션 로그의 그 교사 발화 옆에 그림이 보입니다(세션 주인과 관리자만). 관리자 Markdown 다운로드·전체 내보내기에는 그림 주소 없이 `(제시 그림 있음)`만 적힙니다. 설정·DB 변경은 없습니다.

### `73f608d` → `f5fe2b1` (2026-12-01)

PR #422–#505, 커밋 43개. 의존성 변경은 없습니다.

**반드시 할 것**

- **`.env`:** `SIM_MAX_TEACHER_TURNS` 줄을 지웁니다(#495에서 40회 상한이 없어짐). 남아 있으면 앱이 시작하지 못합니다.
- **DB:** 처음 시작할 때 `users` 표를 한 번 다시 만듭니다(#468, id를 AUTOINCREMENT로 바꿈). 기존 id와 값은 그대로이고, 새 가입자 id만 1000 이상(최대 id가 그보다 크면 다음 천 단위)부터 시작합니다.
- **확인 스크립트 `scripts/prod_check.py`:** pull로 함께 받습니다. 새 코드에만 있는 함수를 쓰므로 **2-3의 pull 뒤에**, 서버를 시작하기 전에 실행합니다.
  ```bash
  PYTHONPATH=. .venv/bin/python scripts/prod_check.py check    # 평가기준 스토어 이름, 다시 올려야 하는 업로드 수, users 표 상태
  PYTHONPATH=. .venv/bin/python scripts/prod_check.py backup   # 3의 백업 대신: 백업 + 사본에서 users 표 전환 리허설
  ```
  - `check`가 "문제"를 내면 서버를 켜지 않습니다. 평가기준 스토어가 `rubric-store`(`FS_RUBRIC_STORE_NAME`)와 정확히 1개 맞아야 합니다(#470).
  - `backup`이 "리허설 성공"을 낼 때만 서버를 시작합니다.

**시작 뒤 확인**

- 로그에 `users.id AUTOINCREMENT 전환 완료`가 한 번 찍혀야 합니다.

**사용자에게 달라지는 것**

- `check`가 센 업로드(스토어 id가 빈 업로드)만 가진 사용자는 QnA·분석에서 "다시 업로드" 안내를 받습니다(#468, #481).
- 업로드마다 새 스토어를 만들고, 지울 때는 DB에 적힌 id로만 지웁니다(#481). 옛 방식(`user-<id>-store`)으로 남은 스토어는 배포 1주 뒤 #489로 정리합니다.
- 시뮬레이션 교사 발화 40회 상한이 없어집니다(#495).
- 회원가입에 IP당 분당 30회 제한이 생깁니다(#452).
  - nginx 뒤에서 uvicorn이 전달된 IP를 쓰지 않으면, 모든 사용자를 합쳐 분당 30회가 됩니다.
- 서버를 다시 켜는 순간 진행 중이던 분석의 진행 표시만 사라집니다. 저장된 보고서·세션·대화는 그대로입니다.

**되돌리기**

- `git checkout 73f608d` 뒤 다시 시작합니다. 옛 코드는 전환된 `users` 표에서도 동작합니다.
- 지운 `SIM_MAX_TEACHER_TURNS`는 다시 넣지 않아도 됩니다(옛 코드 기본값 40).
