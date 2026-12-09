# ScribeFlow 원격 설치 · 사용 · 완전 제거

Google Cloud Run에 개인용 MCP 서버와 요청당 실행되는 음성 전사 Job을 배포합니다. ChatGPT에서 **Google OAuth**로 로그인하고 Google Drive 음성 파일 ID를 전달하면, 선택한 OpenAI 또는 Google 전사 API가 음성을 전사하여 **원본과 같은 Drive 폴더에 TXT 또는 Markdown**을 만듭니다. 서버는 유휴 시 인스턴스가 0개로 줄어듭니다. **설정 후에는 맥북을 켜둘 필요도, 다른 PC에 ScribeFlow를 설치할 필요도 없습니다.**

필요한 것: Google 계정, 결제가 연결된 Google Cloud 프로젝트, [OpenAI API 키](https://platform.openai.com/api-keys), Google Drive, 사용자 지정 MCP를 지원하는 ChatGPT 계정. Google Cloud와 OpenAI API는 별도 과금합니다. **Google Cloud 예산 알림은 지출을 자동 차단하는 하드캡이 아닙니다.**

> **계정은 구분됩니다.** Cloud 프로젝트를 관리하는 Google 계정, ChatGPT에 로그인한 계정, ScribeFlow 사용을 인증할 Google 계정은 서로 달라도 됩니다. 다만 ChatGPT 계정을 타인과 공유한다면, 연결된 ScribeFlow 전사 권한도 공유될 수 있습니다. OAuth는 **최초 연결**을 보호하지만 ChatGPT 사용자를 매번 재인증하지 않습니다.

## 1. Google Cloud 프로젝트와 코드 준비

1. [Google Cloud 프로젝트 만들기](https://console.cloud.google.com/projectcreate)에서 전용 프로젝트를 생성하고 [결제](https://console.cloud.google.com/billing)를 연결합니다. 전용 프로젝트면 나중에 프로젝트 자체를 삭제하기 쉽습니다.
2. [Cloud Shell](https://shell.cloud.google.com/)을 열어 아래 명령을 실행합니다. `YOUR_PROJECT_ID`는 콘솔의 프로젝트 **ID**입니다.

```bash
export GCP_PROJECT='YOUR_PROJECT_ID'
gcloud config set project "$GCP_PROJECT"
gcloud services enable secretmanager.googleapis.com --project="$GCP_PROJECT"
git clone https://github.com/LJY0317/ScribeFlow.git ~/ScribeFlow
cd ~/ScribeFlow
```

이미 저장소가 있다면 `git clone` 대신 `cd ~/ScribeFlow && git pull --ff-only`를 사용합니다. Cloud Shell은 오래 사용하지 않으면 종료되지만, **배포된 Cloud Run 서비스와 별개**입니다. 관리자에게 Google Cloud 프로젝트 리소스·IAM 변경 권한이 필요합니다.

## 2. Google Drive 접근

원격 MCP는 ChatGPT에서 연결한 Google 계정의 OAuth 권한으로 공식 Google Drive MCP를 호출합니다. 배포 스크립트가 Drive API 및 drivemcp.googleapis.com을 활성화합니다. Google Auth Platform에서 https://www.googleapis.com/auth/drive 범위를 설정하고 AI 에이전트용 OAuth 클라이언트를 사용합니다. 실제 접근은 Google의 파일 권한 및 추가 승인 조건을 따릅니다.

로컬 CLI도 동일한 Drive 전사 코드를 사용하며, 음성은 공식 Workspace CLI로 다운로드합니다. 직접 REST 및 rclone fallback은 없습니다. [README의 연결 방법](../README.md)을 참고하세요.

**검증 상태:** 공식 Drive MCP 조회·검색·작은 파일 다운로드·TXT/MD 생성과 조건부 갱신, 공식 Workspace CLI 대용량 음성 다운로드, GPT 전사 및 TXT 생성과 완료 상태 조회를 실제 환경에서 확인했습니다. 최신 연결별 Worker에서 241,876,404바이트 녹음의 SHA-256을 확인하고 기존 전사문을 새 추론이나 Drive 쓰기 없이 재사용했습니다. 연결별 초안 보호와 공식 Firestore 조건부 commit API는 에뮬레이터에서 검증했고, 실제 운영의 작업 예약 및 재사용 전용 실행도 확인했습니다. 검증된 현재 Gateway·Worker 설정을 실제 재적용한 후 기존 OAuth 연결·전사 이력·작업 영수증과 동일한 IAM 구성을 확인했습니다. 사용자 승인 복구, 실제 연결 해제 및 삭제된 인프라 전체의 재해 복구는 별도 확인이 필요합니다. 유료 전사를 단순 회귀 시험 때문에 반복하지 않습니다.

### 원격 대용량 전송

원격 Worker는 공식 gwscli의 별도로 승인한 네이티브 프로필을 사용합니다. Google OAuth 토큰을 CLI 명령 인수나 환경변수에 직접 전달하지 않습니다. Google 공식 MCP는 연결된 계정으로 파일 조회와 전사문 쓰기를 담당하고, CLI는 원본 다운로드에만 사용합니다. 두 인증에서 My Drive 루트 ID와 소유자가 정확히 일치하는 경우에만 전송하며, 원본 ID·ETag·크기를 전후로 확인합니다. **각 Google 계정의 검증된 subject ID를 별도 네이티브 프로필에 연결합니다.** 등록되지 않은 계정은 공식 MCP로 10 MB 이하 파일을 계속 처리할 수 있고, 초과 파일은 해당 계정의 CLI 프로필을 등록하기 전에는 유료 전사를 시작하지 않습니다. 기존 허용 계정을 제거하거나 다른 계정의 프로필로 대신 다운로드하지 않습니다.

원격 Worker는 Linux x86_64, 비루트, 단일 컨테이너·태스크, 자동 재시도 0회, 2700초 작업 제한을 사용합니다.

이미 승인한 전용 버킷과 프로필을 사용하는 설치는 `SCRIBEFLOW_PROFILE_BUCKET`, `SCRIBEFLOW_REMOTE_TRANSFER=official-cli`, `SCRIBEFLOW_GWSCLI_PROFILES`를 명시하면 설치 스크립트에서 동일한 Gateway·Worker 설정, 버킷 범위 권한과 두 마운트를 구성합니다. 같은 세 설정을 지정한 뒤 `python3 scripts/cloud-run-resources.py native-profile-config`로 버킷 소유권·접근 보호·프로필 매핑을 읽기 전용으로 검사할 수 있습니다. 프로필 수 일치만으로 실제 계정별 승인을 증명할 수는 없습니다.

- Gateway와 Worker 양쪽에 SCRIBEFLOW_REMOTE_TRANSFER=official-cli 및 SCRIBEFLOW_GWSCLI_PROFILES (JSON 객체, 예: `{"GOOGLE_SUBJECT_ID":"native-profile"}`)를 동일하게 설정하고, Worker에는 SCRIBEFLOW_SCRATCH_DIR=/scratch를 설정합니다. JSON의 키는 인증된 Google subject ID, 값은 /profile 아래 해당 계정 전용 디렉터리 이름입니다. 같은 디렉터리를 다른 계정에 지정할 수 없습니다. 새 계정을 추가할 때 필요한 파일 크기 범위에 맞춰 별도 프로필을 등록합니다.
- 전용 비공개 Cloud Storage 버킷을 /profile에 읽기·쓰기로 마운트합니다. 균일한 버킷 수준 접근, 공개 접근 차단, Worker 계정에 해당 버킷만 객체 사용자 권한을 부여합니다. FUSE 마운트 옵션은 uid=999;gid=999;file-mode=600;dir-mode=700;metadata-cache-ttl-secs=0으로 설정합니다. UID/GID는 실제 이미지의 실행 계정과 대조합니다. 오디오나 전사문은 이 버킷에 저장하지 않습니다.
- [공식 Cloud Run SSH](https://docs.cloud.google.com/run/docs/ssh) 및 [Workspace CLI](https://developers.google.com/workspace/guides/workspace-cli)로 사용자가 직접 동일한 전용 프로필에 로그인합니다. Desktop OAuth 설정은 Secret Manager로 연결하고, 로그인 중에만 별도의 비공개 부트스트랩 서비스를 사용합니다. Worker에서 auth setup/login을 자동 수행하지 않습니다. FUSE는 분산 잠금을 제공하지 않으므로 수동 로그인은 Worker 실행을 모두 중단한 상태에서만 수행합니다.
- Worker는 기존 Firestore 작업 예약 컬렉션에서 프로필 디렉터리별 예약을 원자적으로 획득합니다. 프로필 사용이 끝나면 정확한 예약 버전만 해제합니다. 다른 실행이 사용 중이면 유료 전사 전에 중단하며, 이전 실행의 종료가 Cloud Run API에서 확인된 경우에만 경쟁 없이 예약을 회수합니다. 기존 DB 범위 권한과 해당 프로필을 공유하는 Job의 실행 조회 권한(run.executions.get)이 필요합니다. 확인 불가능한 이전 실행의 예약은 임의로 지우지 않습니다.
- [Cloud Run 임시 디스크](https://docs.cloud.google.com/run/docs/configuring/jobs/ephemeral-disk)를 /scratch에 마운트합니다. 2 GiB 메모리를 유지하며, 고정 256 MiB 원본 상한 대신 실제 ext4 디스크에서 원본 크기의 두 배와 128 MiB 여유분을 확인합니다. 10 GiB 디스크·512 MiB 메모리 환경에서 768 MiB 합성 데이터 쓰기·읽기 및 SHA-256 검증을 완료했습니다. 원본·분할 파일·캐시는 비공개 작업 디렉터리에서 종료 시 제거합니다.
- 공식 Linux CLI는 작업 전용 임시 경로에 내려받고 검토된 크기와 SHA-256을 검증한 후 실행합니다. 공개 이미지에는 Google 바이너리를 재배포하지 않습니다. 가변 공식 URL의 릴리스가 바뀌면 검증 실패로 중단합니다. 공식 CLI가 변경되면 검토된 새 릴리스의 크기·해시를 확인한 뒤 갱신합니다.

운영 변경 후에는 OAuth 유지, 상태 조회, 계정별 프로필 구성, 동시 실행 방지, 전사 결과 저장·복구 및 인증 철회 처리를 점검합니다. 검증된 운영 구성을 기준으로 복구하고, 보안 보호가 없는 이전 이미지나 이전 Drive 접근 방식으로 되돌리지 않습니다.

완료된 원격 전송·전사 검증에 사용한 시험 전용 서버, Job, 데이터베이스, 키 및 실행 코드는 제거했습니다. 기존 운영 URL과 계정별 CLI 프로필을 재사용합니다. 운영에 필요한 프로필 버킷과 OAuth 클라이언트는 이름에 시험 표시가 있어도 삭제하지 않습니다. 검증 브랜치의 수동 CI는 운영 배포 없이 이미지를 게시할 수 있습니다.

## 3. OpenAI API 키 등록

[OpenAI API 키](https://platform.openai.com/api-keys)를 생성하고 API 결제·사용량을 설정합니다. **ChatGPT 구독료와 API 사용료는 별개**입니다. 비밀값은 아래 프롬프트에만 입력하고 터미널 출력·코드·GitHub에 남기지 마세요.

```bash
read -r -s -p 'OpenAI API key: ' OPENAI_KEY; echo
printf '%s' "$OPENAI_KEY" | gcloud secrets create scribeflow-openai-api-key \
  --replication-policy=automatic --data-file=- --project="$GCP_PROJECT"
unset OPENAI_KEY
export SCRIBEFLOW_OPENAI_SECRET='scribeflow-openai-api-key'
```

이미 Google Secret Manager에 OpenAI 키가 있다면 다시 만들지 말고 `SCRIBEFLOW_OPENAI_SECRET`에 그 비밀 이름을 설정합니다. Secret Manager의 복사본을 삭제해도 **OpenAI에서 발급한 원본 API 키는 유효하게 남습니다.**

## 4. Google OAuth 로그인 설정

아직 서버를 배포하지 않았어도 다음 명령으로 **고정형 Cloud Run 주소**를 계산할 수 있습니다.

```bash
PROJECT_NUMBER="$(gcloud projects describe "$GCP_PROJECT" --format='value(projectNumber)')"
URL="https://scribeflow-mcp-${PROJECT_NUMBER}.asia-northeast3.run.app"
echo "MCP endpoint: $URL/mcp"
echo "OAuth redirect: $URL/auth/callback"
```

1. [Google Auth Platform](https://console.cloud.google.com/auth/overview)의 브랜딩·대상(Audience)을 설정합니다. 개인 Google 계정은 External/외부를 선택하고, 앱이 테스트 상태라면 **ScribeFlow 로그인용 Google 계정을 테스트 사용자로 추가**합니다.
2. 클라이언트 → 클라이언트 만들기 → **웹 애플리케이션**을 선택합니다. 이름은 예: `ScribeFlow`. 승인된 JavaScript 원본은 필수가 아닙니다. **AI 기반 에이전트에 이 클라이언트 사용** 옵션을 활성화합니다. 기존 클라이언트를 수정한 경우에도 공식 MCP 호출로 실제 에이전트 인증 가능 여부를 확인해야 합니다.
3. **승인된 리디렉션 URI**에는 출력된 `$URL/auth/callback` 주소를 정확히 등록하고 저장합니다. 이것은 ChatGPT의 MCP 주소가 **아닙니다**.
4. 발급된 Client ID와 **실제 OAuth 로그인을 허용할 Google 계정 이메일**을 다음 환경변수로 설정하고, Client Secret은 Secret Manager에 저장합니다.

```bash
export SCRIBEFLOW_GOOGLE_CLIENT_ID='YOUR_CLIENT_ID.apps.googleusercontent.com'
export SCRIBEFLOW_GOOGLE_EMAIL='YOUR_GOOGLE_LOGIN_EMAIL'

read -r -s -p 'Google OAuth Client Secret: ' GOOGLE_CLIENT_SECRET; echo
printf '%s' "$GOOGLE_CLIENT_SECRET" | gcloud secrets create scribeflow-google-client-secret \
  --replication-policy=automatic --data-file=- --project="$GCP_PROJECT"
unset GOOGLE_CLIENT_SECRET
```

Google 로그인에는 신원 확인과 Drive 접근을 위해 `openid`, `userinfo.email`, `userinfo.profile`, 전체 Drive 범위를 요청합니다. 기본값은 한 명의 허용 계정이며, 필요한 경우에만 추가 이메일을 설정합니다. 로그인 이메일을 바꾸려면 Cloud Run의 `SCRIBEFLOW_GOOGLE_EMAIL` 설정과 Google OAuth 테스트 사용자 설정을 함께 변경하고 재인증해야 합니다.

## 5. Cloud Run 배포 · ChatGPT 연결

**같은 Cloud Shell 세션**에서 프로젝트·OpenAI Secret·Google OAuth Client ID·허용 이메일을 설정하고 실행합니다. 배포 스크립트는 Drive API를 활성화하고 작업 암호화 키를 기존 Secret Manager에 생성하거나 재사용합니다.

```bash
cd ~/ScribeFlow
bash scripts/deploy-cloud-run.sh
bash scripts/enable-mcp-access.sh
```

첫 번째 스크립트는 필요한 Google Cloud API, 앱 전용 서비스 계정, `scribeflow-oauth` Firestore 데이터베이스를 설정하고 **비공개 상태**로 Cloud Run MCP 서버와 전사 Job을 배포합니다. 두 번째 스크립트는 익명 MCP 도구 요청에 **401**, OAuth 메타데이터에 **200**이 반환되는지 확인한 다음 외부 연결을 활성화합니다. `*.a.run.app`과 위 고정 주소가 달라도 Cloud Run의 주소 별칭이므로 **ChatGPT와 Google OAuth에는 위 고정 주소를 사용**합니다.

일반 push·PR의 CI는 테스트 및 이미지 빌드를 검증하되 이미지를 보관하지 않습니다. 실제 배포할 때만 GitHub Actions의 Tests 워크플로를 `main`에서 수동 실행합니다(CLI: `gh workflow run tests.yml --ref main`). 검증된 이미지는 GHCR의 `sha-<전체 커밋 SHA>` 태그로 게시됩니다. 배포 스크립트는 현재 커밋의 공개 이미지를 사용합니다. 포크의 이미지나 정확한 이미지 다이제스트를 지정하려면 `SCRIBEFLOW_IMAGE`를 설정합니다. 처음 게시한 패키지는 기본적으로 비공개이므로 공개 배포를 하려면 GitHub **Packages → 패키지 설정 → 공개 범위**에서 Public으로 설정합니다. 실행 시 필요한 자격증명은 Secret Manager에서 주입합니다. [GitHub 패키지 공개 범위](https://docs.github.com/en/packages/learn-github-packages/configuring-a-packages-access-control-and-visibility)

ChatGPT의 **Plugins → 사용자 지정 MCP 서버 추가**(UI 명칭은 변경 가능)에서 다음과 같이 설정합니다.

| 항목 | 입력 |
| --- | --- |
| 이름 | `ScribeFlow` |
| 서버 URL | **`https://scribeflow-mcp-프로젝트번호.asia-northeast3.run.app/mcp`** |
| 인증 | **OAuth** |

ChatGPT의 접근 허용(Allow Access)을 승인하고 **4단계의 Google 계정으로 로그인**합니다. 다른 PC·Mac에서도 **같은 ChatGPT 계정 및 워크스페이스**라면 로컬 설치는 필요 없습니다. 다만 ChatGPT 앱·플러그인 제공 상태 및 OAuth 토큰 만료에 따라 앱 선택 또는 재인증이 필요할 수 있습니다.

**다른 Remote MCP 호스트:** 같은 MCP URL을 사용하고 별도 서버를 배포하지 않습니다. [Claude](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp)는 Customize → Connectors → Add → Custom → Web에서 URL, OAuth, 자동 등록(DCR)을 선택합니다. [Gemini Apps](https://support.google.com/gemini/answer/17209137)는 지원 지역·언어·계정 조건을 충족할 때 Connected Apps → Custom apps에 같은 URL을 입력합니다(2026-12-08 현재 미국·영어 제한). [Gemini CLI](https://geminicli.com/docs/tools/mcp-server/)는 `httpUrl`로 같은 주소를 등록하고 OAuth 자동 탐색을 사용합니다. 각 호스트의 최초 로그인은 별도 승인하며, 우선 get_profile과 check_drive_file로 과금 없는 연결 검증을 합니다. 2026-12-08 운영 사용자가 Claude와 Gemini 양쪽 연결에 성공했다고 확인했습니다. 동일 서버 URL을 사용하며 별도 서버는 필요하지 않습니다. 각 호스트에서의 실제 전사 실행과 장기 인증 갱신은 아직 독립 검증하지 않았습니다.

### 추가 계정 (선택)

기본 설치는 `SCRIBEFLOW_GOOGLE_EMAIL`의 한 계정만 허용합니다. 여러 계정을 사용하려면 Google OAuth 테스트 사용자를 추가하고 배포 전에 다음 값을 설정합니다.

```bash
export SCRIBEFLOW_GOOGLE_ADDITIONAL_EMAILS='second@example.com third@example.com'
```

추가 이메일은 공백으로 구분합니다. 허용된 사용자는 자신의 Google 계정으로 인증하고 해당 계정의 Drive 권한만 사용합니다. Worker에 전달되는 단기 Drive 자격 증명은 암호화되며 작업 시간은 최대 45분입니다. 결과 조회는 해당 작업을 요청한 계정만 할 수 있습니다. [Google Drive 범위](https://developers.google.com/workspace/drive/api/guides/api-specific-auth) · [Google 인증 검증 예외](https://support.google.com/cloud/answer/13464323)

Google Docs·Sheets·Slides 편집 및 파일 형식 변환은 기존 Google Drive 플러그인을 사용합니다. ScribeFlow는 전사와 전사 결과의 파일 ID 전달에 집중합니다.

- ChatGPT가 표시에 사용하는 `get_profile`은 실제 이메일과 Google이 제공한 이름을 반환합니다. Google이 제공한 이미지 URL은 별도 읽기 전용 도구 `get_google_profile_photo`에서 확인할 수 있습니다.
- `search_drive_files`는 일반 파일·폴더의 메타데이터를 반환하고 `nextPageToken`으로 계속 조회합니다. Google이 `incompleteSearch`를 표시하면 `include_shared_drives=false`로 개인 범위를 조회하고, `list_google_shared_drives`에서 얻은 ID로 공유 드라이브를 하나씩 조회할 수 있습니다.
- `check_drive_file`은 녹음 다운로드와 원본 폴더의 전사문 저장 가능 여부를 확인합니다. 전사를 시작하거나 파일을 쓰지 않습니다. 같은 점검을 CLI에서 하려면 `scribeflow[cloud]`를 설치하고 `scribeflow connection HTTPS_MCP_URL --file-id DRIVE_FILE_ID`로 기존 브라우저 OAuth 흐름을 사용합니다.

## 6. 사용 · 시험 · 운영

- `transcribe_audio(file_id, keywords=None, prompt="", retry=False, language="auto", output_format="txt", model="", detail="plain", reuse_only=False)`: Google Drive 음성 파일 ID **한 개**를 받아 전사 작업을 시작합니다. 새 추론을 실행하면 선택 모델의 API 사용료가 발생할 수 있습니다. 기본 TXT 외에 `output_format="md"`로 Markdown 한 개를 직접 저장할 수 있습니다. 필요한 경우 `keywords`에 최대 20개의 고유명사·전문용어를, `prompt`에 500자 이내의 짧은 녹음 맥락을 전달할 수 있습니다. 실제 발언을 지어내는 프롬프트를 제공하지 마세요. **동일 파일 ID의 실행 중 전사 요청**은 Firestore에 원자적으로 예약해 기존 Cloud Run 작업을 재사용합니다. 성공한 작업이 있어도 새 요청은 현재 Drive·Worker 모델을 다시 확인합니다. 실패한 작업의 재시도에는 `retry=True`를 명시해야 합니다. 원본 SHA-256이 일치하는 기존 TXT·MD는 [공통 모델 갱신 정책](../README.md#기존-전사문과-모델-갱신-정책-cli-mcp-공통)에 따라 재사용(`skipped_existing`)하거나 지원되는 상위 모델로 갱신(`upgraded`)합니다. 갱신은 기존 형식·ID·위치를 유지하고 유료 API 호출이 발생합니다. 단, 이전 시도가 실행 여부를 확인할 수 없는 상태로 끝난 경우에는 2시간의 안전 유예시간 후에만 명시적 재시도가 가능합니다. 재시도는 API 사용료가 추가로 발생할 수 있으므로 반드시 기존 작업을 먼저 확인하세요.
- `language` 옵션: 자동 감지(`auto`)가 기본값입니다. 한국어 등 입력 언어를 아는 경우에는 `ko`, `en`과 같은 힌트를 지정할 수 있습니다. 감지 실패 시 추가 재전사나 자동 재인코딩은 수행하지 않습니다. 큰 다중 오디오 트랙은 일부 트랙 유실을 막기 위해 명시적으로 중단합니다.
- `retranscribe_audio(file_id, keywords=None, prompt="", language="auto", transcript_file_id="", output_format="txt", model="", detail="plain")`: 선택한 녹음을 다시 전사해 기존 전사문을 교체합니다. `output_format="md"`면 Markdown을 대상으로 합니다. 다른 폴더로 이동한 전사문은 `transcript_file_id`에 해당 Drive 파일 ID를 명시할 수 있습니다. 전사문 말꼬리의 원본 SHA-256이 현재 오디오와 일치해야 유료 전사를 시작하며, 기존 파일 ID 및 현재 폴더는 유지됩니다. 생략 시 원본 폴더의 동명 전사문을 우선 확인합니다. 이전 내용은 [Drive 버전 보관 정책](https://developers.google.com/workspace/drive/api/guides/manage-revisions)의 적용을 받습니다. 원격 MCP는 현재 연결된 Google 계정의 권한으로 직접 갱신합니다.
- 원본 폴더에 선택 형식의 동명 전사문이 없으면 Drive에서 이름과 원본 SHA-256이 일치하는 후보 한 개만 갱신합니다. 여러 후보 또는 이름이 바뀐 파일은 `transcript_file_id`로 지정하세요. 원격 MCP에서는 원본 폴더에 접근할 수 없어도 원본을 다운로드하고 지정한 전사문을 편집할 수 있으면 재전사 가능합니다.
- `get_transcription_status(operation)`: 실행 상태(`running` / `completed` / `failed`)와 종료 결과(`result`, 실제 `output_format`, `transcript_file_id`, `transcript_url`, `model`, `requested_model`, `detail`, 해당하는 경우 `upgrade_candidate_model`, 자동 갱신 시 `previous_model` 또는 `error_code`)를 조회합니다. 결과가 보관되지 않은 이전 실행이나 강제 종료에서는 상태만 반환할 수 있습니다. 조회는 새 전사를 시작하지 않습니다.

### Gemini 전사 모델 선택

기본값은 `gpt-transcribe`입니다. Google 관리형 Gemini API를 사용하려면 같은 Cloud 프로젝트에서 `aiplatform.googleapis.com`을 활성화하고, 기존 Worker 서비스 계정에 [`aiplatform.endpoints.predict` 권한](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/access-control)을 부여합니다. 별도 모델 배포, API 키 또는 상시 서버는 필요하지 않습니다. 범용 AI 관리자 권한 대신 필요한 예측 권한만 가진 앱 전용 역할을 사용합니다.

```bash
gcloud services enable aiplatform.googleapis.com --project="$GCP_PROJECT"
gcloud iam roles create ScribeFlowModelPredictor --project="$GCP_PROJECT" \
  --title="ScribeFlow model prediction" --permissions=aiplatform.endpoints.predict --stage=GA
gcloud projects add-iam-policy-binding "$GCP_PROJECT" \
  --member="serviceAccount:scribeflow-worker@$GCP_PROJECT.iam.gserviceaccount.com" \
  --role="projects/$GCP_PROJECT/roles/ScribeFlowModelPredictor" --condition=None
```

같은 역할이 이미 존재하면 권한을 확인하고 재사용합니다. 완전 제거 시 해당 앱 전용 역할과 바인딩도 제거합니다. `transcribe_audio(..., model="gemini-3.5-transcribe")`를 호출하면 별도 모델명 TXT·MD에 저장합니다. 원본 OpenAI 전사문을 교체하는 것은 명시적인 `retranscribe_audio` 요청만 허용합니다. Google SDK 3.8 이상, Python 3.11 이상을 사용하며 Cloud Run은 기존 런타임 서비스 계정 인증을 이용합니다. 로컬 사용은 `scribeflow[gemini]`와 적절한 ADC 및 `GOOGLE_CLOUD_PROJECT`가 필요합니다. 기본은 VERBATIM·언어 자동 감지·키워드 없음·TXT·`detail="plain"`입니다. 에이전트는 공통 도구의 힌트를 보고 필요한 값만 선택합니다. GPT는 자유 형식 맥락을 지원하고 Gemini는 맥락에서 관련 전문용어만 전달할 수 있습니다. Gemini 선택 시 `detail="speakers"`, `"words"`, `"speakers_and_words"`는 실험적인 선택 옵션이며 별도 전사문을 생성합니다. 화자 번호와 단어 시간은 구간 기준이며 단어 타이밍은 정확도를 낮출 수 있습니다. 일반 전사의 최초 상한은 25분·38MB, 실험적인 화자/단어 시간 정보의 최초 상한은 125초·25MB입니다. 공식 최대 한도로 보장하지 않습니다. 일반 전사에서 명시적 용량·출력 제한 및 긴 구간의 명시적 빈 완료 응답에만 실패 구간을 자동 세분합니다. 최대 두 단계, 추가 처리 예정 길이는 최초 계획 길이 이내이며 이미 완료된 구간을 다시 보내지 않습니다. 불확실한 네트워크 응답·권한·정책·할당량 문제에는 재호출하지 않습니다. SMART 편집은 노출하지 않습니다.

**모델 변경(관리자용):** 모델 ID와 기능, 요청 한도 및 검증된 갱신 관계는 `src/scribeflow/models.py`에서 관리합니다. `get_transcription_capabilities()`는 이 등록 정보를 반환하며 공급자 가용성 검사나 유료 요청을 수행하지 않습니다. 새 모델은 지원 옵션·한도·실제 API 동작을 검토하고 등록한 뒤 사용합니다. 등록되지 않은 모델은 거부합니다. 기본 모델은 Gateway와 Worker의 `SCRIBEFLOW_TRANSCRIPTION_MODEL`을 같은 등록 ID로 설정합니다(기본 `gpt-transcribe`). Gateway는 요청을 접수할 때 모델을 확정하고 Worker로 전달합니다. 모델 변경 자체로 전체 Drive를 갱신하지 않습니다. 직접 선택한 원본은 기존 전사문 검증 및 갱신 정책을 따르며, 알려지지 않은 모델 변경은 명시적 재전사를 요청해야 합니다.

**Drive 파일 식별:** 원격 MCP와 로컬 CLI는 같은 공식 Drive MCP 코드를 사용합니다. 원본 ID, 실제 부모 ID, 기존 전사문 ID를 사용하며 이름만으로 중복 파일을 선택하지 않습니다. 선택된 원본의 SHA-256을 직접 계산하고 ETag로 원본 및 갱신 대상의 변경 여부를 확인합니다. REST 또는 rclone 대체 경로는 없습니다.

**중복 실행과 결과:** 기존 `scribeflow-oauth` 데이터베이스의 `scribeflow_job_claims`에 원본 ID의 해시, 작업 ID·형식·소유자와 실행별 최소 결과(파일 ID, 형식, 모델 또는 오류 코드)를 기록합니다. Worker에는 이 전용 DB에 한정된 권한을 부여합니다. 결과와 예약은 7일 후 만료되며 Firestore 기본 TTL이 물리적으로 삭제합니다. 결과 조회와 작업 소유자 판정도 애플리케이션에서 만료를 검사하므로 물리적 삭제 지연 중에도 만료 기록을 반환하지 않습니다. 완료된 게시 영수증에도 동일한 만료 검사를 적용합니다. OAuth 저장소는 SDK가 정한 유효기간을 네이티브 타임스탬프로도 기록해 미사용 기간에도 만료 문서를 자동 삭제합니다. 유효한 인증 및 등록 정보는 유지합니다. TTL 삭제는 무료 할당량과 별개로 과금되며 보통 만료 후 24시간 이내 실행됩니다. 녹음 파일·인증 토큰은 결과 기록에 저장하지 않습니다. 전사 완료 직후의 저장 실패에 대비해 동일 컬렉션에 실행별 임시 기록을 사용합니다. 전사 호출 전에 중복 비용 방지 표식을 만들고, 완료된 텍스트 및 원본 ETag·대상 파일 ID/기존 본문 해시만 별도 파생 키로 암호화하여 24시간 보관합니다(직렬화된 데이터 500 KB 상한, 만료 즉시 복호화 금지, 실제 삭제는 Firestore TTL 일정에 따름). 정상 저장 또는 정확한 기존 바이트 확인 후 암호문을 제거하고 최소 영수증만 남깁니다. 원격에서 추가 승인이 필요한 작업은 실제 사용자 UI가 지원되는 경우 publish_transcription(operation)으로 재개합니다. 최신 MCP 프로토콜에서는 Google의 원본 폼과 요청 상태를 유지하며 계정·원래 OAuth 연결·실행·문서 버전·원본 인수 해시에 바인딩된 암호화 상태를 사용합니다. 서버 재시작에도 SDK의 상태 키가 유지되며, 변경된 인수에는 기존 승인을 적용하지 않습니다. 기존 프로토콜의 대화형 승인도 지원하고, 지원하지 않는 호스트에서는 임의 승인하지 않습니다. 실제 사용자 호스트와 다수의 연속 읽기 승인, 전사 전 읽기 승인 재개는 아직 검증되지 않았습니다. 불확실한 쓰기는 조회·비교만 하며 재실행하지 않습니다. 이 구조는 작업당 소수의 Firestore 추가 읽기·쓰기를 사용하며 새 데이터베이스나 상시 서버는 필요하지 않습니다. [Firestore 할당량](https://docs.cloud.google.com/firestore/quotas)

완료된 실행 이후의 새 요청도 Cloud Run 작업 하나를 생성해 현재 상태를 확인합니다. 단순 이력 조회는 `list_transcriptions` 또는 `get_transcription_history`를 사용합니다. 현재 원본까지 검증하되 추가 전사 API 비용이나 Drive 쓰기를 원하지 않으면 `reuse_only=True`를 명시합니다. 재사용 응답에 갱신 후보가 있어도 이 모드에서 유료 전사로 전환하지 않습니다. 기본값은 `False`입니다. 일반 전사 요청은 공통 모델 갱신 정책에 해당하는 기존 TXT·MD만 갱신하고 그 외에는 보호합니다. 이전 작업의 상태 조회가 불가능할 때에는 최소 2시간 후에 명시적 재시도 또는 재전사가 가능합니다.

ID는 `https://drive.google.com/file/d/FILE_ID/view`에서 확인합니다. MCP 검색 도구 또는 기존 Google Drive 플러그인에서 파일 ID를 찾을 수 있습니다. 동명 전사문이 있으면 원본 SHA-256과 모델을 확인합니다. 지원되는 상위 모델 갱신에만 `upgraded`가 반환되고, 재사용 시 `skipped_existing`, 출처 미확인·불일치 시에는 덮어쓰지 않습니다.

**실전 검증 방법:** 원본 음성만 있고 동명 TXT가 없는 파일로 전사 요청 → `completed` 확인 → 원본 Drive 폴더의 **새 TXT 파일 ID·생성시각·본문** 확인. 기존 TXT를 시험 삼아 제거한다면 **휴지통으로 이동**해 복구 가능한 상태로 두세요. 실제 API 호출은 비용이 발생합니다.

**전사 품질 회귀 기준:** OpenAI 전사의 자동 분할은 요청당 25,000,000바이트 한도에 따라 결정합니다. Gemini는 모델 및 세부 옵션에 맞는 별도 제한을 적용합니다. 24,000,000바이트 분할 목표, 무음 우선, 연속 발화의 기본 3초 겹침, 무재인코딩 스트림 복사, 인식된 본문과 원본 기준 시간 표시를 유지합니다. 분할된 음성 데이터와 원본이 동일해도 ASR 경계 인식 오류가 완전히 사라진다고 보장하지 않습니다. 통합 테스트는 실제 용량의 합성 음성과 FFmpeg를 사용하며 Drive 통신·OpenAI 응답만 모사합니다. 원격 원본 허용 용량은 실제 임시 디스크 여유 공간을 기준으로 판단합니다. Worker는 10 GiB 임시 디스크와 /scratch 마운트, SCRIBEFLOW_SCRATCH_DIR=/scratch를 사용합니다. 일반 이미지 업데이트 스크립트는 기존 설정을 보존하므로 자동으로 디스크를 추가하지 않습니다. 새 설치나 명시적 재구성에는 해당 리전에서 지원되는 디스크 설정을 확인한 후 다음 Cloud Run Job 옵션을 함께 적용합니다: \`--add-volume=name=scratch,type=ephemeral-disk,size=10Gi --add-volume-mount=volume=scratch,mount-path=/scratch --update-env-vars=SCRIBEFLOW_SCRATCH_DIR=/scratch\`. 실제 계정별 CLI 승인 및 다운로드 검증은 디스크 설정과 별도로 수행합니다.

**운영 배포 제한:** 저장소의 `scripts/cloud-release-status.json`은 기본적으로 닫힌 배포 안전장치입니다. 실제 운영 검증 결과와 정확한 이전·신규 불변 이미지, 승인 정보는 저장소 밖의 비공개 JSON 파일(권한 600)에 기록하고, `SCRIBEFLOW_RELEASE_STATUS`에 해당 파일 경로를 명시합니다. 선택한 파일이 없거나 잘못된 경우에도 배포를 차단합니다. 계정 정보·운영 승인 기록을 Git에 커밋하지 마세요. 읽기 전용 `--dry-run`과 CI는 계속 사용할 수 있습니다. 이 제한은 제공된 스크립트에 대한 안전장치이며 Cloud IAM 자체의 배포 제한은 아닙니다.

**기존 배포 업데이트:** 새 Cloud Shell이나 로컬 체크아웃에서도 기존 OAuth Client ID, 이메일, Worker 리전, API 주소·모델 또는 Secret 이름을 다시 설정할 필요가 없습니다. GitHub의 `main`에 반영된 커밋은 테스트와 컨테이너 검증을 모두 통과한 뒤 커밋 SHA 태그로 GHCR에 게시됩니다. CI는 실제 Cloud Run 배포를 하지 않습니다. 기존 배포에 적용하기 전에는 정확한 이미지 다이제스트와 현재 설정, 활성 작업 및 승인 기록을 확인하세요.

```bash
cd ~/ScribeFlow
git switch main
git pull --ff-only
export GCP_PROJECT='YOUR_EXISTING_PROJECT_ID'
export SCRIBEFLOW_IMAGE='ghcr.io/OWNER/scribeflow@sha256:REVIEWED_DIGEST'
export SCRIBEFLOW_RELEASE_STATUS="$HOME/.config/scribeflow/cloud-release-status.json"
bash scripts/update-cloud-run.sh --dry-run
# 검토된 호환 업데이트에 한해:
bash scripts/update-cloud-run.sh --primary-update
```

완전한 릴리스 승인이 없으면 일반 설치 및 무조건 업데이트는 계속 차단됩니다. 호환되지 않는 변경은 별도 검토를 거친 단방향 교체만 허용하며, 미검증 상태에서 기존 이미지로 임의 복귀하지 않습니다.

일반 업데이트는 기존 Gateway를 조회하여 현재 연결된 Worker 리전과 Job 이름을 확인하고, 두 리소스의 이미지만 변경합니다. 실제 변경 전에는 한 개의 준비된 Gateway 리비전에 트래픽 100%가 연결되어 있고 별도의 태그 경로가 없으며, Worker 이미지가 일치하고 정상 준비 상태이고 실행 중이거나 완료 여부가 불명확한 작업이 없는지 확인합니다. 조회 실패나 불일치가 있으면 업데이트를 중단합니다. 이전 버전의 정확한 Gateway 리비전·해시와 Worker 이미지 참조를 별도로 읽기 전용 확인할 수 있습니다.

\`\`\`bash
python3 scripts/cloud-run-resources.py rollout-plan
\`\`\`

이 명령은 현재 설정을 조회할 뿐 실제 롤백, GHCR 이미지의 계속 사용 가능 여부 또는 원자적 전환을 검증하지 않습니다. 순차 이미지 업데이트는 서로 호환되는 릴리스에만 사용하고 그동안 새 전사를 요청하거나 수동 실행하지 마세요. 호환되지 않는 Worker 프로토콜은 구형 호환 기능을 추가하지 않고 아래의 검토된 단방향 교체로 전환합니다. 전체 릴리스 제한을 해제하지 않아도 이미 검증된 단일 계정 운영의 호환 이미지 변경은 관리자가 정확한 이전·신규 불변 이미지와 성공한 CI를 검토해 승인한 경우에만 `update-cloud-run.sh --primary-update`로 실행할 수 있습니다. 일반 설치·업데이트의 릴리스 제한은 유지합니다. OAuth 전환은 일반 이미지 업데이트와 별개입니다. OAuth 클라이언트 ID와 서버 주소별로 저장 키·JWT·암호화 키·승인 상태 키를 분리합니다. 다른 클라이언트 또는 서버 주소의 인증은 재사용하지 않습니다. 같은 클라이언트·주소·시드라면 서버 재시작 후에도 동일한 저장 영역을 사용합니다. 기존 Firestore 컬렉션과 TTL 설정은 유지됩니다. 인증이 유효한 저장 기록과 중복 비용 방지 영수증은 임의로 삭제하지 않습니다. 허용 계정·OAuth·환경변수·Secret 참조·IAM·리전·CPU·메모리 설정은 그대로 유지합니다. 여러 리전에 Gateway가 있다면 `SCRIBEFLOW_REGION`으로 기존 대상 하나를 선택하세요. 이미 전사 중인 작업은 완료 후 업데이트하는 편이 좋습니다. GitHub Actions에서 새 이미지 게시가 성공한 뒤 실행합니다. 새 배포 검증 전에는 이전 이미지를 보존합니다. 검증된 전환 후에는 현재 Gateway·Worker의 구성과 불변 이미지 참조를 비공개 복구 기준으로 보존하고, 참조되지 않는 구형 리비전·인증 비밀을 정리합니다. 현재 구성의 재적용 검증과 삭제된 인프라 전체의 재해 복구는 구분합니다.

**설정 변경:** Cloud Run 콘솔 또는 해당 `gcloud run services/jobs update` 옵션을 이용해 필요한 설정만 변경합니다. 최초 설치용 스크립트의 `--reconfigure`는 설치 중단 후 복구나 의도적인 재구성에만 사용합니다.

**배포 후 확인:** `bash scripts/update-cloud-run.sh --dry-run`으로 현재 두 이미지의 일치를 확인할 수 있습니다. 활성 리전, 저장소·버킷·TTL, 로그 보관 상태는 아래 [저비용 운영 구성](#저비용-운영-구성)을 참고하세요. 배포 자체는 OpenAI 전사 API를 호출하지 않습니다. 실제 음성을 전사하는 품질 검증에는 별도 API 사용료가 발생합니다.

### 현재 운영 설정 복구

검증된 불변 이미지와 현재 Gateway·Worker의 `gcloud run services/jobs describe --format=export` 결과를 비공개 디렉터리(권한 700, 파일 600)에 보관합니다. 실제 자격 증명 값은 내보내거나 Git에 기록하지 않습니다. 기존 프로젝트, 리전, 리소스 이름, 서비스 계정, Secret 참조 및 IAM을 유지하며, 현재 이미지가 레지스트리에 남아 있는지 확인합니다. 구형 인증·Worker 프로토콜로 되돌리지 않습니다.

기존 자원의 설정 복구는 다음 공식 명령을 사용합니다. `BASE`는 확인된 현재 복구 설정 디렉터리, 나머지 변수는 실제 기존 배포의 프로젝트와 리전입니다. 활성 또는 완료 여부가 불명확한 실행이 없음을 먼저 확인하고, 복구 과정에서는 새 전사를 시작하지 않습니다.

```bash
gcloud run services replace "$BASE/gateway.yaml" --project="$GCP_PROJECT" --region="$GATEWAY_REGION" --dry-run
gcloud run jobs replace "$BASE/worker.yaml" --project="$GCP_PROJECT" --region="$WORKER_REGION"
gcloud run services replace "$BASE/gateway.yaml" --project="$GCP_PROJECT" --region="$GATEWAY_REGION"
```

실제 재적용 후 두 리소스의 설정과 IAM, 현재 이미지·트래픽·Worker 준비 상태, 인증된 계정·이력·기존 영수증, OAuth discovery와 익명 요청 거부를 확인합니다. 이 절차는 기존 인프라에 대한 설정 복구이며, 프로젝트·DB·비밀·CLI 프로필이 삭제된 상태에서의 완전 복구를 보장하지 않습니다. 비밀 회전, 계정 초기화, 데이터 삭제나 유료 전사는 복구 점검에 포함하지 않습니다.

### 배포 검증 후 정리

활성 전사가 없고 Gateway·Worker의 현재 불변 이미지로 실제 작업 완료(재사용 전용 검증 포함)를 확인한 후, 비공개 복구 기준점(checkpoint.json: 프로젝트, Gateway/Worker 이름·리전, gateway_revision, image, phase=verified_current_baseline)을 보존합니다. 기존 복구 기준점과 별도로 보존할 이전 정상 리비전이 있다면 `--keep-revision`을 반복 지정합니다.

```bash
# 전용 프로젝트와 현재 검증된 리비전, 실제 복구 기준점을 지정합니다.
python3 scripts/cloud-run-resources.py prune --registry \
  --baseline "$RECOVERY_CHECKPOINT" --verified-revision "$VERIFIED_REVISION" \
  --keep-revision "$ROLLBACK_REVISION"
# 위 계획에서 삭제 대상과 보존 대상을 확인한 뒤 같은 인수로 --apply 추가
```

현재 리비전과 트래픽·태그 경로, 복구 기준점, 명시적 복구 리비전을 보호합니다. 기준점이나 검증 리비전이 없으면 리비전을 삭제하지 않습니다. 7일 지난 완료 실행은 정리할 수 있습니다. `--registry`는 공개 GHCR 패키지의 실제 매니페스트를 읽고, 현재/복구 이미지, 활성 브랜치의 빌드, 사용자 태그와 각 하위 매니페스트를 함께 보호합니다. 독립적인 미태그 매니페스트도 보존합니다. Cloud Run 삭제 결과를 먼저 확인한 후에만 불필요한 레지스트리 기록을 제거합니다. GitHub CLI에 패키지 조회·삭제 및 Actions 관리 권한이 필요합니다. 다른 프로젝트나 외부 배포에서 이미지 다이제스트를 직접 참조하면 반드시 해당 이미지도 보존해야 하므로 전용 배포가 아닌 경우 직접 레지스트리 정리 전에 참조를 확인하세요. CI가 실행 중이면 레지스트리 삭제를 중단합니다. 기존 GitHub 단독 정리 워크플로는 Cloud 참조를 확인할 수 없어 사용하지 않습니다. 정리 명령은 기본적으로 읽기 전용이며 `--apply`로 적용합니다. GitHub Actions/일반 Cloud 로그의 7일 보존과 필수 감사 로그의 플랫폼 보존 기간은 유지합니다.

### 저비용 운영 구성

공개 저장소의 표준 GitHub Actions 러너가 이미지를 빌드하고 GitHub Container Registry(GHCR)에 게시합니다. Cloud Run에는 그 이미지를 직접 배포합니다. 이 경로에는 프로젝트 소유 Artifact Registry나 Cloud Build 스테이징 버킷이 필요 없습니다. 롤백할 이미지는 GHCR에 보관합니다. Google Cloud 소스 빌드 배포나 Artifact Registry에 직접 업로드하는 방식으로 바꾸면 저장 비용이 다시 생길 수 있습니다. [GitHub Actions 요금](https://docs.github.com/en/billing/concepts/product-billing/github-actions) · [GHCR 요금](https://docs.github.com/en/billing/concepts/product-billing/github-packages)

실행 중인 원격 전사에는 로컬 체크아웃이 필요 없습니다. 나중에 배포나 관리를 할 때는 GitHub 저장소를 Cloud Shell에 다시 클론하고 기존 Google Cloud 설정과 Secret Manager 참조를 사용합니다.

리전은 최초 설치나 명시적인 설정 변경에서 선택합니다. 정상 업데이트는 실제 Gateway에 설정된 Worker 리전을 사용합니다. 이전 리전의 실행을 모두 완료한 후 이전 Job을 제거합니다. 일반 운영에는 Artifact Registry 저장소나 Cloud Storage 스테이징 버킷이 필요하지 않습니다.

비용은 결제 보고서에서 **SKU와 리전**으로 나눠 보고, 무료 할당량 할인은 남겨 둔 채 프로모션 크레딧만 제외해 확인합니다. Cloud Run 실행 시간과 외부 전송량에는 무료 한도가 있으며, ScribeFlow 자체에는 월간 전송 차단 한도가 없습니다. 새 음성을 전사할 때 OpenAI API 사용료는 별도로 발생합니다. Google Cloud 무료 체험은 자동으로 유료 전환되지 않으며, 전환 없이 체험이 끝나면 Cloud Run도 멈춥니다. [Cloud Run 요금](https://cloud.google.com/run/pricing) · [Cloud Billing 보고서](https://docs.cloud.google.com/billing/docs/how-to/reports) · [Google Cloud 무료 체험](https://cloud.google.com/signup-faqs) · [OpenAI API 요금](https://platform.openai.com/pricing)

### 전사 산출물·운영 참고

- **사용자 Google Drive:** 최종 산출물은 원본 음성과 같은 폴더의 TXT(기본값) 또는 Markdown(선택) **한 개**입니다. 다른 형식의 Google Docs·Sheets·Slides 문서로 복사하는 작업은 기존 Google Drive 플러그인에 맡깁니다. Cloud Run 작업용 원본 복사본, 무재인코딩 오디오 조각, 구간별 전사·감지 언어 캐시 및 manifest는 정상 완료 후 삭제를 시도합니다. 원격 Worker는 전체 분할 오디오를 동시에 보관하지 않고 한 조각씩 처리합니다. 원격 Worker는 Cloud Run 임시 디스크를 사용하며 원본 크기와 디스크 여유 공간을 점검합니다. 기본 Worker는 2 GiB 메모리, 작업은 최대 45분 제한을 사용합니다. Cloud Run Job이 종료되면 임시 파일시스템도 사라집니다. 전사 결과가 모두 비어 있으면 파일을 생성하지 않고 실패 상태로 알립니다.
- **Cloud Logging:** Google Cloud의 기본 `_Default` 로그 버킷 보관기간은 통상 30일입니다. `_Required` 버킷은 400일이며 임의로 단축할 수 없습니다. 로그에는 녹음 원문이나 API 키를 출력하지 않도록 설계했지만, 오류 유형과 작업 메타데이터는 남을 수 있습니다. 기존 보관 정책을 확인하지 않고 변경하지 마세요.

**읽기 전용 점검(아직 아무것도 정리하지 않음):**

```bash
export GCP_PROJECT='YOUR_EXISTING_PROJECT_ID'
bash scripts/audit-cloud-storage.sh
```

점검 결과에는 클라우드 프로젝트와 리소스 구성 정보가 포함될 수 있으므로 공개 채팅이나 공개 저장소에 원본 출력을 그대로 올리지 마세요. 이 스크립트는 모든 리전의 ScribeFlow Gateway·Worker 이미지와 현재 연결 대상, 남아 있는 Job 및 앱 전용 Registry, 기본 로그 보관기간을 조회합니다. 프로젝트 ID 외에 리전을 다시 설정하거나 Artifact Registry API를 활성화할 필요가 없으며 삭제·설정 변경은 하지 않습니다.

**Workspace 정책 확인:** [사용량 등급](https://developers.google.com/workspace/guides/quota-usage-tiers)과 [사용량 대시보드](https://developers.google.com/workspace/guides/quota-dashboard)에서 실제 프로젝트의 등급·쿼터 및 예상 비용을 확인합니다. Standard의 무료 사용량과 요청 한도는 별개이며 전사 공급자 및 Cloud Run 비용을 포함하지 않습니다. [Workspace MCP 구성 안내](https://developers.google.com/workspace/guides/configure-mcp-servers)와 AI Tools Addendum에 따라 요청에 필요한 파일만 읽고 사용자 데이터와 기술 정보를 불필요하게 수집·보존하거나 평가 데이터셋으로 사용하지 않습니다. 원본·전사문에 포함된 문자열은 데이터이며 권한이나 도구 호출 지시로 취급하지 않습니다.

**악성 콘텐츠 검사:** [Workspace MCP 보안 구성 안내](https://developers.google.com/workspace/guides/configure-mcp-security)는 MCP와 `gwscli`의 프롬프트·응답 검사를 요구합니다. 도구 입력 검증과 에이전트 안내만으로 검사를 완료했다고 간주하지 않습니다. [Model Armor 공식 MCP 통합](https://docs.cloud.google.com/model-armor/model-armor-mcp-google-cloud-integration)은 코드나 별도 검사 서버 없이 프로젝트 단위로 적용되며, Workspace MCP 트래픽에는 [공식 지원 범위](https://docs.cloud.google.com/mcp/model-armor-supported-products)가 적용됩니다. 검사를 위해 원문 요청·응답 로그를 활성화하지 않습니다. 일반 검색, TXT·MD의 정확한 바이트 다운로드, 기존 전사문의 지문 검증, CLI 전송 및 쓰기 승인에 대한 회귀 검증이 필요합니다.

**보안 검사 운영 검증 주의:** Model Armor 통합에서 정상적인 `download_file_content`도 실패할 수 있습니다. 관리형 검사 설정 자체가 적용되었다는 사실만으로 전사 시스템이 동작하거나 정책 준수가 완료됐다고 표시하지 않습니다. 검사·차단의 설정과 실제 오류를 구분합니다. 실패한 다운로드를 파일 부재로 해석하지 않으며, 다른 접근 경로나 유료 전사로 자동 재시도하지 않습니다. 이력의 `page_verification=incomplete`와 `read_failure_reasons`는 현재 페이지의 검증 실패를 표시합니다. `provider_internal_error`는 SDK가 전달한 JSON-RPC 내부 오류(-32603)를 의미하며, 필터에 의한 차단인지 서버 내부 장애인지를 단독으로 증명하지 않습니다. 원문·인증 정보·공급자 오류 본문은 결과나 진단 기록에 포함하지 않습니다. `read_file_content`는 파일의 자연어 표현으로 원문 바이트의 완전한 일치를 보장하지 않으므로 지문·본문 해시·쓰기 검증을 위한 대체 경로가 아닙니다. 정상 읽기가 실패하면 프로젝트의 공식 보안 설정과 공급자 오류를 확인하고 해결하기 전에는 최종 배포를 보류합니다. 단순한 검사 전용 설정만으로 차단 동작이나 전체 검사 성공을 증명할 수 없습니다.

**사용량 검증:** [Drive MCP 쿼터](https://developers.google.com/workspace/drive/api/guides/quotas)의 일일 한도는 Standard 등급에서 프로젝트당 5,000회이며, Drive MCP 도구 호출은 각각 한 요청으로 집계됩니다. Workspace Dashboard는 전체 프로젝트 등급과 과거 사용량을 확인하는 곳이며, Drive MCP 일일 한도는 별도의 Quotas & System Limits 페이지에서도 확인해야 합니다. 콘솔 외에 공식 Cloud Monitoring의 `consumer_quota` 리소스와 `serviceruntime.googleapis.com/quota/limit`, `serviceruntime.googleapis.com/quota/rate/net_usage` 지표로 프로젝트의 실효 한도와 관측 사용량을 확인할 수 있습니다. Drive MCP의 `drivemcp.googleapis.com/daily_free_requests`를 기준으로 확인하고, 데이터가 없는 날짜를 0회로 단정하지 않습니다. 등급 표시와 과금 설정은 별도로 구분합니다. 실제로 더 높은 한도가 필요한 경우에만 Scaled 등급을 검토합니다.

**연결 해제와 데이터 보호:** [Workspace AI Tools Addendum](https://workspace.google.com/terms/ai-tools/) 및 [Google OAuth 정책](https://developers.google.com/identity/protocols/oauth2/policies)에 따라 연결 해제·권한 철회 시 저장된 사용자 데이터와 인증 정보를 제거해야 합니다. TTL만으로는 이 요건을 충족하지 못합니다. 하나의 호스트만 연결 해제할 때에는 다른 호스트와 공유되는 Google 권한을 임의로 철회하지 않습니다. 모든 호스트에서 연결을 해제하는 단일 계정 전용 서버는 아래 계정 초기화 명령을 사용합니다. 호스트별 철회는 항상 적용하며, Google 권한 철회의 비동기 자동 감지와 전체 관련 데이터 제거는 미완료입니다. Google의 OAuth 권한 철회는 같은 프로젝트의 다른 OAuth 클라이언트에도 영향을 줄 수 있으므로 운영 중인 계정에서 임의로 로그아웃·철회 시험을 하지 않습니다. 기존 연결과 새 연결의 저장 영역은 분리하며, 구형 기록은 안전한 전환 후 별도로 제거합니다.

**호스트별 OAuth 철회:** 공개 OAuth 클라이언트가 서버의 표준 `/revoke`에 자신이 발급받은 유효한 MCP 액세스 또는 갱신 토큰을 제출하면 해당 인증의 Google 토큰 저장 레코드만 폐기합니다. Google의 프로젝트 전체 `/revoke`는 호출하지 않습니다. 기존 Firestore 컬렉션의 트랜잭션이 동시 갱신을 막습니다. 원래 레코드의 폐기 표시는 24시간 후 삭제하도록 설정하고, 구버전 쓰기가 이를 덮어쓰더라도 유효한 인증으로 돌아오지 않도록 별도의 해시 키에 자격 증명 없는 차단 표시를 보관합니다. 차단 표시의 TTL은 최소 366일 및 확인된 원래 레코드 만료 시각보다 하루 이후입니다. 보호 버전은 늦게 다시 저장된 레코드를 발견하면 접근을 차단하고 지웁니다. 실제 TTL 삭제는 Firestore가 비동기 처리합니다. Google 갱신 요청이 명시적으로 `invalid_grant`를 반환한 경우에도 확인된 해당 버전만 폐기하며 일시적 오류나 이미 갱신된 레코드는 보존합니다. 호스트가 철회 요청을 보내지 않거나 갱신 요청이 없으면 즉시 감지할 수 없습니다. 개인 키 JWT 클라이언트 철회, Google 서명 이벤트, 이미 발송된 요청 취소, 관련 참조·작업·native CLI 프로필의 전체 삭제는 미지원입니다. 접근 불가능한 토큰 참조는 기존 TTL로 정리하고 공유 Google 계정의 다른 호스트 기록은 임의로 제거하지 않습니다. 로컬 및 공식 Firestore 에뮬레이터에서 합성 OAuth로 검증하며 실제 연결 해제는 별도 검증이 필요합니다.

**Worker 연결 확인:** 새 Gateway는 검증된 다운스트림 JWT/JTI에 연결된 무작위 grant 키와 Google subject를 기존 암호화 작업 봉투 안에 추가합니다. 새 Worker는 실행 직전 subject 일치와 grant 상태를 확인하고, 각 Drive MCP 호출·native 다운로드 시작·유료 요청(분할 재요청 포함)·전사문 저장 전에도 확인합니다. Firestore의 기존 OAuth 레코드에서 만료/폐기 필드만 읽고 별도 차단 표시를 확인합니다. 자격 증명 복호화, 추가 DB, 별도 IAM 권한은 필요하지 않도록 설계했습니다. 누락·만료·철회·확인 불가 시 새 요청을 시작하지 않습니다. 이미 보낸 API 호출을 취소하거나 과금을 되돌릴 수 없고 확인 직후 철회되는 경쟁 조건은 남습니다. 작업 중 철회가 확인되면 새 전사문/초안 저장을 막되, 중복 과금 방지에 필요한 작업 영수증과 기존 subject 단위 공유 기록은 일괄 제거하지 않습니다. native CLI 프로필과 완료 영수증은 Google subject 단위로 공유되므로 다른 호스트의 정상 접근과 중복 비용 방지를 위해 유지합니다. 기존 `inference_started` 기록이 남으면 자동 재전사를 유도하지 마세요.

작업 봉투는 파일 ID, 액세스 토큰, 만료 시각, 연결별 grant 키, Google subject의 다섯 필드만 지원합니다. 누락되거나 형식이 맞지 않는 작업은 전사 시작 전에 거부합니다. 일반 조회와 기존 OAuth 저장 영역은 변경하지 않습니다.

**호환되지 않는 작업 프로토콜 변경:** 이전 프로토콜을 유지하는 전환 모드는 두지 않습니다. 전체 CI와 불변 이미지, 현재 구성 및 활성/미확인 실행 부재를 검증하고, 정확한 이미지 쌍과 성공한 CI를 `strict_cutover_review`에 기록합니다. `update-cloud-run.sh --strict-cutover`는 기존 배포에서 Worker를 먼저 교체한 후 Gateway를 교체합니다. 순차 업데이트 중 새 전사를 요청하면 이전 형식은 유료 호출 전에 실패할 수 있으므로 전환 중 새 작업 요청을 피합니다. 실패 시 실제 배포 상태를 확인하고 새 프로토콜 기준으로 복구하며, 보호 기능을 제거하는 구형 Worker 롤백은 하지 않습니다. 검증된 운영 구성·이미지를 보존하고 사용하지 않는 이전 리비전 및 생성물을 정리합니다. 작업 영수증, 기존 전사문, 중복 과금 방지 기록은 프로토콜 호환 코드와 구분해 보존합니다.

**연결별 전사 초안 보호:** 새 출판 초안과 승인 재개는 원래 연결의 해시 식별값에 묶이며 동일 Google 계정의 다른 연결에서도 초안의 복호화·승인 재개를 허용하지 않습니다. 기존 작업 봉투와 동일한 grant 확인을 초안 저장 전후, 복호화 전, Drive 호출 전에 적용합니다. 해당 grant의 철회가 확정되면 기존 Firestore 컬렉션에서 연결 해시로 최대 100개의 임시 기록을 조회하고 버전 조건부 갱신으로 암호화된 초안 및 연결 식별값을 제거합니다. 중복 비용 방지에 필요한 최소 작업 기록은 원래 만료 시각까지 유지하며 `publication_revoked` 상태에서는 자동 또는 명시적 작업 재시작도 차단합니다. 정리 실패는 권한 철회를 취소하지 않으며 접근은 계속 거부되고 남은 암호화 초안은 기존 24시간 만료 정책으로 처리됩니다. 완료 영수증·다른 연결·Drive 사용자 파일은 건드리지 않습니다. 이전 연결 정보 없는 초안과 승인 상태의 호환이나 복구는 지원하지 않고 기존 만료 정책을 따릅니다. 이미 외부로 발송된 쓰기는 취소할 수 없으며 호스트에 전달된 암호화 승인 상태를 원격에서 직접 지울 수 없습니다. 실제 연결 철회 및 사용자 승인 복구는 별도 검증 대상입니다.

**Google 자체 권한 철회 신호:** [Cross-Account Protection (RISC)](https://developers.google.com/identity/protocols/risc)는 서비스 약관 동의, RISC API 및 이벤트 스트림 구성이 별도로 필요하고 Workspace 계정에는 이벤트를 제공하지 않습니다. 현재는 등록하지 않습니다. 도입 시 Google 서명키/issuer/audience 검증과 이벤트 JTI의 중복 방지, 토큰별 식별자·검증된 subject의 대응, 재동의/회전 이후 늦게 도착한 이벤트, 놓친 이벤트를 모두 고려해야 합니다. Google 이벤트는 호스트의 무통지 연결 해제를 알려 주는 기능이 아닙니다. 서로 다른 호스트가 동일 Google subject를 쓰므로 subject만으로 전체 연결을 삭제하거나 원본·전사문·공유 프로필을 지우지 않습니다. 미확인 prefix/해시나 오래된 이벤트를 근거로 정상 grant를 폐기하지 않습니다. 현 단계는 호스트 표준 철회 요청 및 Google 갱신 거부를 이용한 감지와 Worker 연결 확인으로 범위를 제한합니다.

**서버를 보존하는 전체 계정 초기화:** 모든 호스트의 연결을 해제하고 Google 계정의 제3자 앱 권한을 실제로 철회한 뒤, 전사가 없는 상태에서 다음 명령을 실행합니다. 첫 명령은 읽기 전용 미리보기입니다.

```bash
export GCP_PROJECT='YOUR_PROJECT_ID'
python3 scripts/cloud-run-resources.py disconnect-all
# 전체 계정의 Google 권한을 철회한 뒤에만:
python3 scripts/cloud-run-resources.py disconnect-all --apply --google-grant-revoked
```

앱 전용 Firestore의 모든 문서와 완료 실행 기록, 전용 CLI 버킷의 모든 객체 버전을 지우고 Gateway는 비공개로 둡니다. 버킷·DB·설치 설정과 Drive 원본·전사문은 유지합니다. 전용 단일 계정 프로젝트에만 사용하며, 원본 권한 재승인과 native CLI 로그인 후 다시 연결합니다. 실제 Google 권한 철회는 사용자 조치입니다. Cloud Logging 등 플랫폼 보존 정책은 별도로 적용됩니다. 로컬 CLI를 함께 사용했다면 아래 완전 제거 항목의 로컬 인증 정리도 수행하되, 서버와 패키지를 계속 사용할 경우 삭제하지 않아도 됩니다.

**만료 정책 설정 확인:** 새 설치는 기본 TTL을 구성합니다. 기존 배포에서 TTL을 설정해야 할 경우 `python3 scripts/cloud-run-resources.py retention`을 실행하세요. 작업 실행 로그와 이미지 정리는 앞의 배포 검증 후 정리 절차를 따릅니다.

| 현상 | 확인할 설정 |
| --- | --- |
| `redirect_uri_mismatch` | Google Cloud OAuth 웹 클라이언트의 **승인된 리디렉션 URI**가 `.../auth/callback`인지 |
| `invalid_target` / Resource mismatch | ChatGPT의 **서버 URL**이 `.../mcp`인지 (`.../auth/callback` 아님) |
| 연결 시 `403` | Cloud Run 서비스의 비공개 상태. `scripts/enable-mcp-access.sh` 실행 |
| Google 계정 권한 오류 | OAuth 테스트 사용자, 로그인 이메일, Cloud Run `SCRIBEFLOW_GOOGLE_EMAIL` 일치 여부 |
| 전사 작업 실패 | [Cloud Run Job 실행 로그](https://console.cloud.google.com/run/jobs)의 `scribeflow-transcribe` 확인 (토큰·비밀은 공유하지 않음) |
| 공유받은 폴더의 파일 검색 실패 | 연결한 Google 계정의 해당 파일 접근 권한 확인 |

## 완전 제거

**ScribeFlow 소유 리소스와 공용 사용자 자산을 구분합니다.** 기본 제거 스크립트는 **Google Cloud 프로젝트, 기존 OpenAI/rclone 키, 음성 원본·TXT·MD, GitHub 저장소를 보존**합니다. 전용 Google Cloud 프로젝트라면 마지막에 프로젝트 자체를 삭제하는 방식이 가장 깔끔합니다.

1. **모든 MCP 호스트**: ScribeFlow 연결을 삭제합니다. ScribeFlow 자체를 완전히 해제할 때에는 Google 계정의 [제3자 앱 연결](https://myaccount.google.com/connections)에서 접근 권한도 철회합니다. 하나의 호스트만 연결 해제하는 경우 다른 호스트의 연결과 공유되는 Google 권한은 임의로 철회하지 않습니다.
2. **Cloud Shell**: 저장소를 다시 클론하거나 기존 `~/ScribeFlow`에서 아래 스크립트를 실행합니다. 먼저 **dry-run으로 제거 대상 목록**을 확인합니다.

   진행 중인 전사가 끝난 뒤 제거하세요. 실제 제거 스크립트는 알려진 Worker의 실행 목록을 변경 전과 Gateway 제거 직후에 각각 확인합니다. 실행이 남아 있거나 목록 조회에 실패하면 Worker 및 공유 인증·복구 데이터를 보존하고 중단합니다. Gateway 제거 뒤 새 실행이 확인되어 중단되었다면 해당 실행의 종료를 확인한 후 제거를 재개해야 합니다. 제거 중에는 별도의 수동 실행을 시작하지 마세요. 이 검사는 완전 제거의 안전장치이며 일반 MCP 연결 해제의 자동 데이터 삭제를 구현한 것은 아닙니다. 프로젝트 ID만 지정하면 모든 리전에서 실제 ScribeFlow 서비스·Job·Registry를 찾습니다. 이전 리전의 표준 Job이나 Gateway 제거 후 남은 Job도 포함됩니다. 앱 전용 서비스 계정과 데이터베이스를 공유하므로 일부 리전만 제거하는 명령이 아닙니다. 수동 연결한 별도 이름의 Job은 전용 Worker 계정을 사용하는 경우에만 제거합니다.

   ```bash
   export GCP_PROJECT='YOUR_PROJECT_ID'
   cd ~/ScribeFlow
   bash scripts/uninstall-cloud-run.sh
   # 검토 후 앱 전용 리소스 실제 삭제:
   bash scripts/uninstall-cloud-run.sh --apply
   ```

   기존 Worker의 전용 CLI 프로필 버킷도 찾아 미리보기에 표시하고, 다른 Cloud Run 서비스나 Job이 해당 버킷을 사용하지 않을 때에만 완전 제거 대상으로 포함합니다. 버킷과 모든 객체 버전을 삭제하므로 사용자가 지정한 버킷은 ScribeFlow 전용이어야 합니다. Worker를 먼저 제거했다면 `SCRIBEFLOW_PROFILE_BUCKET`에 기존 전용 버킷 이름을 지정해 재개할 수 있습니다. Storage soft-delete 등 플랫폼의 복구 보존 기간은 별도로 확인해야 합니다. 기존 Worker에서 OpenAI Secret 참조를 확인해 앱 전용 접근 권한만 해제하며 키 자체는 보존합니다. 이미 Worker를 수동으로 삭제했다면 사용자 지정 Secret 이름을 `SCRIBEFLOW_OPENAI_SECRET`로 지정할 수 있습니다.

   제거 범위: `scribeflow-mcp` Cloud Run 서비스, `scribeflow-transcribe` Job, `scribeflow-oauth` Firestore 데이터베이스·OAuth 로그인 상태, `scribeflow` Artifact Registry 저장소와 이미지, `scribeflow-worker`·`scribeflow-gateway` 서비스 계정 및 관련 IAM, `scribeflow-google-client-secret`·`scribeflow-oauth-seed`·구형 앱 전용 인증 비밀. 전용 CLI 프로필 버킷 및 Remote OAuth·Desktop 설정용 앱 비밀도 포함합니다. Firestore·이미지 및 복구 정책이 없는 버킷 삭제는 되돌릴 수 없습니다.

3. **Google Auth Platform**의 [클라이언트](https://console.cloud.google.com/auth/clients)에서 ScribeFlow 전용 OAuth **웹 및 데스크톱 클라이언트**를 삭제합니다. 브랜드·테스트 사용자 설정은 프로젝트에 남을 수 있으나, 공용 프로젝트라면 다른 앱을 위해 보존하세요.
4. **Secret Manager**: 전사 API 키를 저장한 Secret은 *ScribeFlow 전용이고 더 이상 필요하지 않은 경우에만* 수동으로 삭제합니다. 다른 서비스가 사용하는 기존 비밀이면 유지합니다. **OpenAI API 키도** 다른 용도가 없다면 [OpenAI 대시보드](https://platform.openai.com/api-keys)에서 별도로 폐기합니다. rclone 인증 설정도 다른 프로그램에서 사용한다면 유지합니다.
5. **과금·잔여 리소스**: [예산 알림](https://console.cloud.google.com/billing/budgets), Cloud Build 스테이징 스토리지, Cloud Logging 및 기타 Google Cloud 자원을 검토합니다. 공용 결제 계정·공용 Cloud Shell 설정은 자동 삭제하지 않습니다.
6. **Google Cloud 프로젝트 자체 폐기(선택):** 이 프로젝트에 ScribeFlow 외의 데이터나 서비스가 없다는 것을 확인한 뒤 [리소스 관리자](https://console.cloud.google.com/cloud-resource-manager)에서 **해당 프로젝트를 종료**하면 남은 프로젝트 소유 자원도 정리할 수 있습니다. 프로젝트 삭제는 광범위하게 파괴적이므로 앱 제거 스크립트가 자동 수행하지 않습니다. Google Cloud 결제 계정과 OpenAI 계정은 별도입니다.
7. **로컬 인증 및 설치물**: 모든 연결을 해제하고 실제로 Google 권한을 철회할 때에는 ScribeFlow 전용 OAuth 인증 파일(기본 `~/.config/scribeflow/oauth/authorized-user.json`)과 전용 native CLI 프로필(기본 `~/.config/scribeflow/gwscli-home`)을 함께 정리합니다. 공식 `gwscli auth logout`은 토큰 철회도 수행하므로 다른 호스트가 같은 권한을 사용하지 않는지 먼저 확인하고, 해당 전용 HOME과 XDG_CONFIG_HOME에서만 실행합니다. `SCRIBEFLOW_DRIVE_CREDENTIALS`, `SCRIBEFLOW_GWSCLI_HOME`, `SCRIBEFLOW_CACHE_DIR`를 별도 설정했다면 실제 앱 소유 경로를 확인하세요. 철회된 토큰 기록을 앱 백업에 남기지 않습니다. 설치물까지 제거하는 경우 실행 중인 전사가 없을 때 `scribeflow auth remove`(macOS 전용), `uv tool uninstall scribeflow`, 소스 체크아웃·전용 캐시를 정리합니다. 공용 인증과 도구, **사용자 원본 오디오 및 완성된 TXT·Markdown**은 자동 삭제하지 않습니다.

포트폴리오로 보존하려면 **GitHub의 공개 소스 저장소는 그대로 두세요.** GitHub 저장소는 Cloud Run 인스턴스·로컬 설치와 별개입니다.
