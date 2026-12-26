# ScribeFlow

[MIT License](LICENSE) · [원격 설치 및 완전 제거](docs/cloud-run.md) · [저비용 클라우드 운영](docs/cloud-run.md#저비용-운영-구성) · [내부 설계](docs/design.md)

다양한 언어의 긴 녹음을 OpenAI `gpt-transcribe`(기본) 또는 Google `gemini-3.5-transcribe` 모델로 전사하는 오픈소스 프로젝트입니다. **로컬 CLI** 또는 **Google Cloud Run에 배포한 개인용 Remote MCP 서버**로 사용할 수 있습니다. 최종 산출물은 원본 오디오 옆에 저장되는 같은 이름의 `.txt`(기본값) 또는 `.md` 파일 하나입니다. 전사문 끝에는 원본과 전사 작업의 정보를 기록합니다.

**어떤 방식을 선택해야 하나요?**

| 사용 방식 | 설치할 곳 | 이후 사용 |
| --- | --- | --- |
| **ChatGPT 원격 전사** | Google Cloud에 1회 배포하고 ChatGPT에 MCP 연결 | 다른 기기는 같은 ChatGPT 계정·워크스페이스에서 사용. 맥북은 꺼도 됨 |
| **로컬 CLI** | 전사할 컴퓨터에 1회 설치 | 해당 컴퓨터에서 녹음 파일을 직접 지정 |

ChatGPT 원격 전사가 목표라면 **[처음부터 배포하고, 나중에 완전히 제거하는 안내](docs/cloud-run.md)**부터 시작하세요. 별도 유료 인증 업체나 항상 켜두는 PC는 필요 없습니다. 단, Google Cloud 결제 및 OpenAI API 사용료는 별도이며, 원격 서버의 최초 연결에는 Google OAuth 인증이 필요합니다.

**동작 구조:** ChatGPT·Claude·Gemini 등 Remote MCP 호스트 → Google OAuth가 적용된 Cloud Run MCP 서버 → 요청당 실행되는 Cloud Run Job → 공식 Google Drive MCP 및 gwscli로 원본·기존 전사문 확인 → 필요한 경우 선택한 음성인식 모델 → 공식 Drive MCP로 TXT 또는 Markdown 저장·갱신. 서버는 유휴 상태에서 0개 인스턴스로 축소됩니다. 로컬 CLI의 Drive 전사도 같은 파일 ID 기반 처리 코드와 모델 갱신 정책을 사용합니다.

원격 서비스의 OAuth 연결과 전사 이력 조회, 대용량 원본 다운로드 및 재사용 전용 작업을 실제 ChatGPT 호스트에서 검증했습니다. 다른 호스트나 모바일 앱에서 연결이 자동 승계되는지는 환경별로 확인해야 합니다.

## 로컬 CLI 설치 (선택)

- [uv](https://docs.astral.sh/uv/), FFmpeg/FFprobe (Python 3.10+는 uv가 관리 가능)
- OpenAI API 키와 사용 가능한 API 크레딧
- Google Drive 직접 사용 시 에이전트용 Google OAuth 자격 증명 및 `scribeflow[drive]` 추가 설치 (로컬 파일 처리에는 불필요)

```bash
uv tool install "git+https://github.com/LJY0317/ScribeFlow.git"
scribeflow auth set       # macOS 전용: API 키를 키체인에 저장
scribeflow auth status
```

macOS가 아닌 환경에서는 `auth set` 대신 `OPENAI_API_KEY` 환경변수를 설정하세요. FFmpeg 설치는 macOS(Homebrew `brew install ffmpeg`), Windows(`winget install Gyan.FFmpeg`), Linux(배포판 패키지 관리자) 등을 이용할 수 있습니다. Drive를 사용하는 로컬 CLI와 원격 MCP는 공식 Drive MCP를 사용합니다. rclone 설치는 필요 없습니다. 개발용 소스 설치는 `git clone` → `uv sync` → `uv run scribeflow ...` 순서입니다.

키는 채팅, 저장소 또는 명령 인수에 붙여넣지 마세요. macOS 이외에서는 `OPENAI_API_KEY` 환경변수를 사용합니다. `auth status`는 키 저장 여부만 검사합니다.

## 사용법

```bash
# 로컬 녹음 → 같은 폴더에 '녹음.txt'
scribeflow inspect '/path/to/녹음.m4a'
scribeflow transcribe '/path/to/녹음.m4a' --json

# 전문용어가 실제로 등장하는 녹음에만 인식 힌트를 선택적으로 제공
scribeflow transcribe '/path/to/다른녹음.m4a' --keyword 'GitLab' --keyword 'EC2'
# 기본적으로 자동 감지; 한국어가 확실할 때는 언어 힌트 지정
scribeflow transcribe '/path/to/한국어녹음.m4a' --language ko
# 원본 발언을 Markdown(.md)으로 직접 저장
scribeflow transcribe '/path/to/한국어녹음.m4a' --format md
```

### Google Drive

로컬 CLI와 원격 서버는 공통 Drive 코드를 사용합니다. 검색·파일 정보·전사문 저장은 Google 공식 MCP를 사용하고, 녹음과 기존 TXT/Markdown의 내용은 공식 Workspace CLI(gwscli)로 읽습니다. Google Docs로 변환한 전사문의 내용은 Google 공식 MCP로 읽습니다. CLI에는 연결된 계정의 권한만 전달하며 별도 로그인이 필요 없습니다.

1. Google Cloud 프로젝트에서 Drive MCP 서비스를 활성화하고 [Google의 MCP 인증 안내](https://developers.google.com/workspace/drive/api/guides/configure-mcp-server)에 따라 AI 에이전트용 데스크톱 OAuth 클라이언트를 준비합니다.
2. 내려받은 OAuth 클라이언트 JSON은 저장소 외부의 비공개 위치에 보관합니다. 공식 Google OAuth 라이브러리로 데스크톱 브라우저에서 Drive 권한만 승인합니다. 공용 gcloud ADC 및 Cloud 관리 권한은 사용하지 않습니다.
3. [공식 Google Workspace CLI](https://developers.google.com/workspace/guides/workspace-cli) **1.0.24 이상**을 설치합니다. 위에서 승인한 인증을 그대로 사용하므로 CLI에서 따로 로그인하지 않습니다.
4. Google이 표시하는 추가 파일별 승인은 직접 확인하고 선택합니다. 비대화형 실행에서는 자동 승인하지 않습니다.

```bash
uv tool install "scribeflow[drive] @ git+https://github.com/LJY0317/ScribeFlow.git"
export SCRIBEFLOW_AUTH_DIR="$HOME/.config/scribeflow/oauth"
mkdir -p "$SCRIBEFLOW_AUTH_DIR"
chmod 700 "$SCRIBEFLOW_AUTH_DIR"
# Desktop OAuth JSON을 private 경로에 저장하고 권한을 600으로 제한.
chmod 600 "$SCRIBEFLOW_AUTH_DIR/local.json"
export SCRIBEFLOW_DRIVE_CREDENTIALS="$SCRIBEFLOW_AUTH_DIR/authorized-user.json"
# 소스 체크아웃에서 한 번 실행. 로그인할 계정을 정확히 지정.
uv run --no-project --with google-auth-oauthlib python scripts/authorize-local-drive.py \
  --client "$SCRIBEFLOW_AUTH_DIR/local.json" \
  --output "$SCRIBEFLOW_DRIVE_CREDENTIALS" --email 'YOUR_GOOGLE_LOGIN_EMAIL'

# 공식 사이트에서 받은 gwscli 실행 파일을 기본 경로에 배치.
base="$HOME/.config/scribeflow"
mkdir -p "$base/tools"
chmod 700 "$base"
# 기본 실행 파일: $base/tools/gwscli
# 다른 경로라면 SCRIBEFLOW_GWSCLI_PATH를 지정.
# 동일한 전용 인증을 재사용하므로 다음 실행 때 재로그인할 필요 없음.
# 기본 인증 파일: ~/.config/scribeflow/oauth/authorized-user.json

scribeflow scan root --recursive --json
scribeflow scan '폴더_ID' --models --limit 50 --json
scribeflow scan '폴더_ID' --models --verify --limit 1 --json
scribeflow paths 'https://drive.google.com/file/d/파일_ID/view'
scribeflow transcribe '파일_ID' --json
scribeflow transcribe '파일_ID' --format md --output '전사문.md'
```

파일은 Drive URL 또는 ID, 폴더는 URL·ID 또는 root로 지정합니다. 결과에는 실제 Drive 파일 ID·URL이 포함되며, paths는 예상 출력 파일명을 표시합니다.

**원격 전송:** 연결한 모든 Google 계정이 같은 방식으로 파일을 읽으며, 원본 용량은 Cloud Run 임시 디스크의 여유 공간에 따라 판단합니다. 검토한 CLI 사본을 비공개로 고정하므로 Google이 새 버전을 배포해도 운영이 멈추지 않습니다. 실제 승인 복구, 연결 해제와 삭제된 인프라 전체의 재해 복구는 별도 확인이 필요합니다. [원격 대용량 전송 구성](docs/cloud-run.md#원격-대용량-전송)

### 기존 전사문과 모델 갱신 정책

CLI와 MCP에 똑같이 적용됩니다.

- **전사문 판별 기준은 하나입니다.** 목록·재사용·재전사·삭제 모두 ScribeFlow 말꼬리 줄이 있는 텍스트 파일(30MB까지)이나 Google Docs를 전사문으로 봅니다. 말꼬리 아래에 메모를 덧붙여도 인식하며, 이때는 직접 수정한 전사문으로 취급합니다. 매우 긴 Google Docs는 Google이 내용을 일부만 반환하면 인식하지 못할 수 있습니다.
- 같은 원본 SHA-256의 전사문이 없으면 신규 전사합니다. 요청한 이름이 다른 원본의 파일이거나 출처를 검증할 수 없으면 덮어쓰지 않습니다.
- 기존 전사문 모델이 현재 모델과 같거나, 성능 개선 관계를 알 수 없거나, 더 전문적인 모델이면 `skipped_existing`으로 재사용합니다. 같은 원본의 다른 형식에 재사용 가능한 전사문이 있으면 추가 전사하지 않습니다.
- 현재 설정이 `gpt-transcribe`이고 기존 모델이 `whisper-1`, `gpt-4o-transcribe`, `gpt-4o-mini-transcribe` 또는 명시된 mini 스냅샷인 경우에는 사용자가 선택한 음성을 새 모델로 전사해 갱신합니다(`upgraded`, `previous_model`과 `model` 반환). [OpenAI의 일반 파일 전사 권장 모델](https://developers.openai.com/api/docs/guides/speech-to-text)에 근거한 명시적 전환이며, 모든 녹음에서 품질이 개선된다고 보장하지 않습니다. 파일 ID·위치·형식은 유지합니다. 유료 전사에 실패하면 기존 내용을 보존합니다.
- 기록된 본문 SHA-256과 실제 본문이 일치할 때만 자동 갱신합니다. 본문 해시가 없거나 변경된 전사문은 기존 내용을 보존하며, 사용자가 직접 재전사를 요청할 때만 갱신합니다. Drive의 일반 버전 기록 정책을 사용하고 별도 영구 백업은 만들지 않습니다. 같은 모델 ID의 비공개 내부 변경이나 알려지지 않은 모델 차이를 추측하지 않습니다.
- `--replace-existing` 또는 `retranscribe_audio`는 원본 SHA-256이 확인된 기존 파일을 명시적으로 재전사합니다. 기존 파일의 형식에 맞추어 요청해야 합니다. 전체 Drive를 자동으로 순회하거나 일괄 갱신하지 않습니다.
- Drive 일반 전사에서 인접 전사문이 없으면 같은 이름 또는 원본 SHA-256이 검색되는 현재 접근 가능한 TXT·MD·Google Docs를 확인합니다. Google Docs 사본은 재사용만 하고 수정하지 않습니다. 원본 해시와 모델·세부 옵션이 맞는 이동된 전사문은 원래 위치와 내용을 유지한 채 재사용합니다. 본문 검색 색인 지연·누락 때문에 이름까지 바뀐 모든 전사문을 반드시 찾는다고 보장하지는 않습니다.

`scan`은 녹음과 같은 폴더의 동명 전사문을 비교합니다. 원본 해시를 확인하기 전의 후보는 `unverified_existing`으로 표시합니다. `--models`는 전사문에 기록된 모델과 해시를 읽고, `--verify`는 `--limit`개까지 원본을 내려받아 SHA-256을 비교한 뒤 임시 파일을 지웁니다. 둘 다 전사 API를 호출하거나 Drive에 쓰지 않습니다.

### ChatGPT 원격 MCP 사용

[Cloud Run 배포 안내](docs/cloud-run.md)를 마친 뒤 `ScribeFlow` MCP를 선택하고 Drive **파일 링크 또는 파일 ID**를 전달합니다. 연결한 Google 계정이 접근할 수 있는 파일만 처리합니다. 기존 설치는 [업데이트 절차](docs/cloud-run.md#기존-배포-업데이트)로 갱신합니다.

**전사**

- `transcribe_audio(file_id, ...)`: 녹음이나 영상 한 개를 전사합니다. 같은 파일의 실행 중 작업은 재사용하고, 기존 전사문은 위 정책에 따라 재사용하거나 갱신합니다. 실패한 작업은 `retry=True`로 다시 시도하며 요금이 다시 발생할 수 있습니다.
- `transcribe_audio(file_id, reuse_only=True)`: 원본을 확인해 기존 전사문만 돌려줍니다. 없으면 `reuse_not_found`로 끝나며 전사 요금과 Drive 쓰기가 없습니다. 갱신할 수 있는 모델이 있으면 `upgrade_candidate_model`로 알려 줍니다.
- `retranscribe_audio(file_id, transcript_file_id="")`: 다시 전사해 원본 해시가 일치하는 기존 파일의 내용을 바꿉니다. 파일 ID와 위치는 유지합니다. 이름이 바뀌었거나 후보가 여럿이면 `transcript_file_id`로 지정합니다(CLI는 `--replace-existing --transcript-file-id ID`).
- `get_transcription_status(operation)`: 진행 상태와 결과(파일 ID·링크·모델·오류 코드)를 조회합니다.
- `publish_transcription(operation)`: Google이 추가 승인을 요구한 저장을 이어서 진행합니다.

| 옵션 | 기본값 | 설명 |
| --- | --- | --- |
| `output_format` | `txt` | `md`를 지정하면 Markdown으로 저장 |
| `language` | `auto` | `ko`, `en` 같은 언어 힌트 |
| `keywords` | 없음 | 실제로 나오는 고유명사·전문용어, 최대 20개 |
| `prompt` | 없음 | 500자 이내의 녹음 맥락, GPT 전용 |
| `model` | `gpt-transcribe` | `gemini-3.5-transcribe`를 고르면 `녹음 (gemini-3.5-transcribe).txt`처럼 별도 파일로 저장. [권한 설정](docs/cloud-run.md#gemini-전사-모델-선택) 필요 |
| `detail` | `plain` | Gemini 전용 실험 옵션 `speakers`, `words`, `speakers_and_words`. 화자 번호와 시각은 각 구간 기준이며 별도 파일로 저장 |

**조회와 삭제**

- `get_transcription_capabilities()`: 등록된 모델과 지원 옵션·한도를 보여 줍니다. 공급자의 실시간 상태는 확인하지 않습니다.
- `list_transcriptions()`: 접근 가능한 전사문을 옮긴 파일까지 찾습니다. `scope="owned"`는 소유 파일만 봅니다. 색인에서 빠진 파일이 의심될 때만 `scan_all=true`를 쓰고, `next_page_token`이 없어질 때까지 이어서 조회합니다.
- `get_transcription_history(file_id)`: 한 녹음의 전사문을 찾습니다. 원본 ID가 없는 예전 전사문은 `source_sha256`으로 찾습니다. 두 이력 도구는 녹음을 내려받지 않으므로 원본이 그대로인지는 확인하지 않습니다.
- `trash_transcriptions(transcript_file_ids)`: ScribeFlow 말꼬리가 있는 파일을 Drive 휴지통으로 옮깁니다. 이름·위치·본문이 바뀐 전사문과 Google Docs 사본도 포함하며, 원본 녹음은 거부합니다. Google이 파일마다 허용 여부를 묻고 30일 안에 복원할 수 있습니다.
- `search_drive_files`, `list_google_shared_drives`, `check_drive_file`: 파일을 찾고 전사 가능 여부를 확인합니다. 검색에 `incompleteSearch`가 표시되면 `include_shared_drives=false`로 조회하거나 공유 드라이브를 하나씩 조회합니다.
- `get_profile`, `get_google_profile_photo`: 연결된 계정을 확인합니다.

**형식 변환은 재전사가 아닙니다.** TXT를 Google Docs·Sheets·Slides 등으로 바꿀 때는 새 전사를 요청하지 말고 기존 Google Drive 플러그인을 사용하세요.

## 원문 보존과 오디오 처리

- **본문에는 인식된 발언과 원본 오디오의 시간 범위를 출력**합니다. 문단 구분과 공백을 정리합니다. TXT·MD 끝에는 원본 파일명, 음성 길이, 원본 크기(바이트), 감지 언어 목록, API 공급자, 요청 모델 ID, 공개 스냅샷, UTC 전사 완료 시각, ScribeFlow 버전을 기록합니다. `gpt-transcribe`의 스냅샷은 `미공개`로 표시합니다. 감지 언어는 API가 보고한 언어 코드를 구간 순서로 모아 중복을 제거하며, 보고된 코드가 없으면 `확인 불가`로 표시합니다. 새로 생성한 전사문의 `Run` JSON에는 실제 적용한 언어·키워드·참고 문구(미사용은 빈 값), 세부 옵션, 출력 형식, 요청 분할·겹침 설정, 실제 요청 범위·개수·추가 분할 원인, 처리 시간, 제공된 경우 API 응답 식별자·모델 버전·사용량 및 컨테이너 소스 리비전·Cloud Run 실행 이름을 기록합니다. 예전 캐시의 기록이 없으면 미확인(null)으로 유지합니다. 소요 시간은 다운로드·최종 업로드를 제외한 이번 처리 시간이며, 재개된 전사의 요청 기록은 이전에 저장된 요청을 포함합니다. 사용자가 제공한 문구는 결과 파일에 남으므로 비밀을 힌트에 넣지 마세요. 전체 응답·인증 정보·추정 청구액은 기록하지 않습니다. 이전 전사문은 수정하지 않습니다. 원본의 SHA-256은 기존과 같은 형식으로 마지막 줄에 기록합니다. 본문 SHA-256도 메타데이터에 기록해 이후 수동 편집 여부를 확인합니다.
- SHA-256은 파일명·Drive 파일 ID가 달라져도 **동일한 바이트의 음성 파일인지** 비교할 수 있습니다. 공식 MCP에서 제공하지 않는 원본 SHA-256은 선택된 음성 파일을 다운로드하여 계산합니다. 다만 파일 재인코딩 시 값이 달라지며, 해시 일치는 전사문 발언 내용의 정확성을 증명하지 않습니다.
- 새 Drive 전사문의 `Run`에는 원본 Drive 파일 ID(`source_drive_file_id`)도 기록합니다. 기존 지문에는 이 항목이 없을 수 있으며 임의로 보완하지 않습니다. 계정 이메일·인증 정보는 지문에 추가하지 않습니다.
- **지원 입력 형식:** `.flac`, `.mp3`, `.mp4`, `.mpeg`, `.mpga`, `.m4a`, `.ogg`, `.wav`, `.webm`, 영상 `.mov`, `.m4v`, `.mkv`, `.avi`, `.3gp` (대소문자 구분 없음). Google Drive 파일 스캔·파일 ID 처리·전사 엔진이 같은 목록을 사용합니다. `.aac`, `.qta`, `.opus`, `.wma` 등은 자동으로 손실 변환하지 않고 명확히 거부합니다.
- **영상은 음성만 전사:** 화면이 있는 파일은 크기와 관계없이 음성 트랙만 꺼내 전송하며, 25MB 한도와 분할도 꺼낸 음성 기준으로 계산합니다. AAC·MP3·Opus·Vorbis·FLAC은 그대로 복사하고, 무압축 음성은 무손실 FLAC으로, 전사 API가 받지 않는 나머지 코덱만 AAC로 변환합니다. 전사문에는 원본 영상의 이름·크기·SHA-256을 기록합니다. 음성이 없거나 음성 트랙이 여러 개인 영상은 전사 요금 없이 중단합니다.
- **큰 영상:** 원격 서버는 9GB까지 처리하고, 더 크면 작업을 시작하지 않습니다. 이때는 컴퓨터에서 `scribeflow transcribe 'Drive_파일_ID'`를 실행하세요. 영상을 임시로 내려받아 음성을 꺼낸 즉시 영상을 삭제하고, 전사문만 Drive에 저장합니다. 영상 크기 이상의 여유 공간이 필요합니다.
- **같은 제목의 다른 원본:** `회의.m4a`의 전사문 `회의.txt`가 이미 있으면 `회의.mp4`의 전사문은 `회의.mp4.txt`로 저장합니다. 출처를 확인할 수 없는 기존 파일은 덮어쓰지 않고 중단합니다.
- **원본 음성 보존:** 지원 형식이며 선택한 모델의 크기·길이 상한을 충족하면 원본을 그대로 전송합니다(OpenAI 최대 25MB, 일반 Gemini 최대 25분·38MB). 상한을 초과하면 FFmpeg 스트림 복사(`-c:a copy`)로 원래 압축된 오디오를 유지하며 독립적으로 재생 가능한 조각을 만듭니다. 각 조각의 실제 크기를 API 호출 전에 검사하고, 크면 길이를 줄여 다시 분할합니다. 손실 재인코딩은 자동으로 하지 않습니다. 지원하지 않는 형식은 안내 후 중단합니다.
- 한 번에 전사하면 본문 앞에 `[00:00:00–00:08:24]`처럼 녹음 전체의 범위를 표시합니다. 분할해서 전사하면 발언이 있는 각 조각의 본문 앞에 원본 기준 범위를 표시합니다.
- **적응형 분할(일반 전사):** 명시적인 HTTP 413 용량 거절, Gemini 출력 한도 또는 120초 초과 구간의 명시적 빈 완료 응답에 한해 실패한 구간만 절반가량으로 나누어 처리합니다. 성공한 구간은 재사용합니다. 추가 분할 깊이 2단계, 추가 계획 음성 길이 합계는 최초 계획 길이(겹침 포함) 이내로 제한합니다. 인증·정책·할당량·불명확한 응답 등에는 자동 재요청하지 않습니다. 유료 호출 전 기록을 남기고 결과가 확정되지 않은 로컬 캐시는 임의 재전송하지 않습니다. 화자 분리·단어 시간 옵션은 기존 상한을 유지하며 자동 분할 복구를 적용하지 않습니다.
- **업체 자동 전환(Drive 전사):** 선택한 업체가 크레딧 소진, 지출·사용 한도, 키·권한·결제 문제로 요청을 거절하면 설정된 다른 업체로 자동 전환합니다. 이때 녹음은 그 업체로 전송되고 비용도 그쪽에서 발생하며, 실제 사용한 모델과 이유를 결과(`provider_refusals`)에 표시합니다. 이름은 일반 전사문과 같아 나중에 중복 전사문이 생기지 않습니다. 모든 업체가 거절하면 `providers_unavailable`과 업체별 이유를 알립니다. 시간 초과처럼 요금 발생 여부가 불확실한 실패와, 다른 업체가 지원하지 않는 화자 구분·단어 시간 요청은 전환하지 않습니다.
- 큰 파일은 가급적 침묵 지점에서 나누고, 말 중간에서 나누는 경우 짧게 겹치도록 합니다. 코덱 프레임 경계에 따라 실제 절단 시각이 표시된 범위와 약간 다를 수 있습니다. 분할 경계에서는 발언이 중복되거나 누락될 수 있습니다.
- 기본 언어는 자동 감지(`auto`)입니다. 한국어 등 입력 언어가 확실하면 CLI `--language ko` 또는 MCP `language="ko"`로 힌트를 줄 수 있습니다. 자동 감지 실패를 이유로 한국어 강제 재전사나 음질 변환을 수행하지 않습니다.
- 선택한 모델의 상한 이내인 다중 오디오 트랙 음성 파일은 원본 그대로 전달합니다. 분할이 필요한 다중 트랙 파일은 일부 트랙을 조용히 누락시키지 않도록 명시적으로 중단합니다.
- 최종 사용자 폴더에는 원본 오디오와 같은 이름의 `.txt`(기본) 또는 `.md`(선택) 한 개만 추가됩니다. Markdown은 구간 표시를 `##` 제목으로 표현하며 발언 내용은 변경하지 않습니다. Drive 원본도 변경하지 않습니다.
- 전사 시 사용자가 선택한 오디오 내용은 선택한 OpenAI 또는 Google 전사 API로 전송됩니다. 개인정보 및 녹음 활용 권한을 확인하세요. Google Drive 조회는 전사와 별개이며, 실제 전사 요청에 필요한 데이터만 사용합니다. 원격 전사문은 저장 복구가 필요할 때 암호화하여 제한된 기간 동안 보관하고, 정상 저장 후 본문을 제거합니다. 데이터 처리 방식은 [내부 설계](docs/design.md)를 참고하세요.

## 임시 캐시와 재시도

GitHub에서 받은 소스 폴더에서 실행하는 경우 캐시는 **프로젝트 내부 `.scribeflow/cache/`**에 저장됩니다. 이 폴더는 Git 업로드 대상에서 제외됩니다. 별도로 패키지만 설치해 사용하는 경우에는 OS 표준 사용자 캐시 폴더를 사용합니다. 필요하면 `SCRIBEFLOW_CACHE_DIR`로 경로를 변경할 수 있습니다. 필요한 경우 원본 코덱을 보존한 분할본, 구간별 전사문, manifest 및 잠금 파일은 이 캐시에만 생성됩니다.

- **성공한 전사는 최종 전사문만 게시하고 중간 작업 파일을 즉시 제거합니다.** 큰 녹음은 각 오디오 구간의 전사문이 저장되는 즉시 해당 오디오 조각도 제거합니다. Google Drive에는 원본 녹음과 최종 전사문만 남으며, 인식된 발언이 없으면 빈 전사문을 게시하지 않습니다.
- 로컬 CLI에서 **실패한 전사 캐시의 기본 보존 기간은 24시간**, 전체 **256MiB는 소프트 용량 예산**입니다. 만료되거나 초과해도 다음 전사 또는 수동 정리 시에만 정리되므로 실시간 절대 상한은 아닙니다. 활성 작업은 잠금으로 보호합니다. 로컬 Drive 다운로드는 정상 종료 즉시 제거하며, 비정상 종료 후 남은 다운로드는 다음 캐시 정리에서 제거하고 용량 집계에 포함합니다. 실패·취소 시 영상과 음성 조각은 바로 삭제합니다.
- 실패 시에도 중간 파일을 즉시 폐기하려면 `SCRIBEFLOW_FAILED_CACHE_MODE=discard`로 실행합니다. 기본값 `retry`는 부분 전사문과 요청 기록을 잠깐 남겨 같은 조건의 재개 때 API 비용을 줄입니다. 처리 여부가 불확실한 구간은 자동 재전송하지 않습니다. **`discard`는 실패 후 재시도할 때 이미 처리된 음성도 다시 과금될 수 있습니다.**
- `scribeflow cache status`로 남은 용량을 확인하고 `scribeflow cache clean`으로 정리합니다. 별도의 상시 청소 서비스는 없습니다.
- 원격 Cloud Run Job은 실행용 임시 파일시스템이 종료 시 사라집니다. 원격 Worker는 전체 분할본을 보관하지 않고 각 검증된 조각을 처리합니다. 작업 결과·중복 방지 기록은 Firestore의 7일 TTL로, 연결을 해제했거나 90일 동안 쓰지 않은 인증 데이터는 자동 삭제됩니다. SDK의 자동 재요청은 사용하지 않으며, 명시적 재시도는 이미 처리한 구간을 다시 과금할 수 있습니다.

## 전사 정확도 비교 (별도 API 요금 없음)

같은 녹음을 대상으로 기존·개선 방식으로 만든 TXT와 **사람이 직접 검수한 기준 TXT**가 있으면 문자 오류율(CER)을 비교할 수 있습니다. 이 명령은 로컬 파일 세 개를 읽고 결과를 화면에 출력할 뿐, 녹음이나 TXT를 수정하거나 OpenAI API를 호출하지 않습니다.

```bash
scribeflow evaluate 기준.txt 기존.txt 개선.txt --keyword '하나손해보험' --keyword '대인접수'
```

출력되는 `baseline.cer`와 `candidate.cer`는 각각 기준 원문에 대한 정규화된 문자 편집 거리 비율로 **낮을수록 좋습니다**. 비교할 때 공백·문장부호·오디오 구간 표시·TXT 끝의 메타데이터와 해시를 제외하고 영문 대소문자를 통일합니다. `cer_reduction`은 기존 오류율에서 개선 오류율을 뺀 값입니다. `keyword_occurrences_unaligned`는 전사문 전체에 나타난 용어 수만 세므로 특정 발언을 정확하게 맞혔다는 증거는 아닙니다. 사람 검수본이 없으면 정확도를 검증했다고 주장할 수 없습니다.

## 테스트

```bash
uv run --locked --extra cloud --python 3.11 python -m unittest discover -s tests -v
```

별도의 웹 UI, 화자의 실제 신원 식별 또는 AI 요약 모델은 포함하지 않습니다. 등록된 지원 모델의 화자 구분·단어별 시간 정보는 실험적 옵션이며, 필요할 때만 선택합니다.

## 제거 및 잔여 파일

**원격 사용:** [클라우드·OAuth·Google 프로젝트·API 키 제거 가이드](docs/cloud-run.md#완전-제거)를 참고하세요. GitHub 저장소·사용자 원본 음성·완성된 TXT는 명시적으로 삭제하지 않는 한 보존합니다.

**로컬 CLI:** Google Drive 연결까지 완전히 해제하는 경우에는 [전체 계정 연결 해제와 로컬 인증 정리](docs/cloud-run.md#완전-제거)를 먼저 참고하세요. 다른 호스트가 공유하는 Google 권한을 임의로 철회하지 마세요. 패키지 설치 방식이라면 전사 종료 후 다음 순서로 제거합니다.

```bash
scribeflow auth remove   # macOS 키체인에 저장한 ScribeFlow 전용 키만 제거
uv tool uninstall scribeflow
```

소스 폴더에서 사용했다면 전사가 끝난 뒤 해당 폴더 전체(`.venv/`, `.scribeflow/`, `dist/` 포함)를 휴지통으로 보내면 됩니다. 구형 macOS 캐시 `~/Library/Caches/ScribeFlow/` 및 패키지 설치 캐시는 별도 확인하세요.

`SCRIBEFLOW_CACHE_DIR`을 별도 지정했다면 그 경로도 확인하세요. 공용 `uv` 다운로드 캐시, `rclone` 인증 설정, FFmpeg, Python 등은 다른 프로그램에서도 사용하므로 제거 스크립트가 건드리지 않습니다. 원본 음성과 완성된 TXT·Markdown은 사용자 폴더나 Google Drive에 그대로 남습니다.
