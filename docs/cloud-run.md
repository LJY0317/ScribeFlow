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

### 원격 대용량 전송

파일 내용은 배포 스크립트가 준비하는 공식 Workspace CLI(`gwscli`)로 내려받으므로 계정별 추가 로그인이 필요 없습니다. 원격 서버는 9GB까지 처리하며, 더 큰 파일은 작업을 시작하지 않고 컴퓨터에서 처리하는 방법을 안내합니다. 동작 방식은 [내부 설계](design.md#drive-읽기와-쓰기)에 있습니다.

**CLI 갱신:** 새 릴리스를 검토해 `scripts/gwscli-release.json`을 바꾸고 `python3 scripts/check-gwscli-release.py`로 확인한 뒤 [업데이트 절차](#기존-배포-업데이트)를 실행합니다. 공식 파일이 검토된 릴리스와 다르면 변경 전에 중단합니다.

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

   **계속 사용할 서버는 대상(Audience) 화면에서 앱을 게시해 '프로덕션'으로 바꾸세요.** 테스트 상태에서는 Google이 Drive 로그인을 [7일 뒤 만료](https://developers.google.com/identity/protocols/oauth2#expiration)시켜 매주 다시 연결해야 합니다. 본인과 지인만 쓰는 100명 미만의 앱은 [인증 심사 없이](https://support.google.com/cloud/answer/13464323) 사용할 수 있으며, 로그인할 때 '확인되지 않은 앱' 경고가 표시됩니다. 게시해도 ScribeFlow는 설정한 이메일만 허용합니다. 게시한 뒤에는 각 호스트에서 한 번 다시 연결하세요.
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

**다른 Remote MCP 호스트:** 같은 MCP URL을 사용하고 별도 서버를 배포하지 않습니다. [Claude](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp)는 Customize → Connectors → Add → Custom → Web에서 URL, OAuth, 자동 등록(DCR)을 선택합니다. [Gemini Apps](https://support.google.com/gemini/answer/17209137)는 지원 지역·언어·계정 조건을 충족할 때 Connected Apps → Custom apps에 같은 URL을 입력합니다(2026-12-08 현재 미국·영어 제한). [Gemini CLI](https://geminicli.com/docs/tools/mcp-server/)는 `httpUrl`로 같은 주소를 등록하고 OAuth 자동 탐색을 사용합니다. 각 호스트의 최초 로그인은 별도 승인하며, 우선 get_profile과 check_drive_file로 과금 없는 연결 검증을 합니다. Claude와 Gemini는 연결 성공만 확인했고, 실제 전사 실행은 독립 검증하지 않았습니다.

### 추가 계정 (선택)

기본 설치는 `SCRIBEFLOW_GOOGLE_EMAIL`의 한 계정만 허용합니다. 여러 계정을 사용하려면 Google OAuth 테스트 사용자를 추가하고 배포 전에 다음 값을 설정합니다.

```bash
export SCRIBEFLOW_GOOGLE_ADDITIONAL_EMAILS='second@example.com third@example.com'
```

추가 이메일은 공백으로 구분합니다. 허용된 사용자는 자신의 Google 계정으로 인증하고 해당 계정의 Drive 권한만 사용합니다. Worker에 전달되는 단기 Drive 자격 증명은 암호화되며 작업 시간은 최대 45분입니다. 결과 조회는 해당 작업을 요청한 계정만 할 수 있습니다. [Google Drive 범위](https://developers.google.com/workspace/drive/api/guides/api-specific-auth) · [Google 인증 검증 예외](https://support.google.com/cloud/answer/13464323)

## 6. 사용 · 시험 · 운영

도구 사용법은 [README](../README.md#chatgpt-원격-mcp-사용), 기존 전사문의 재사용·갱신 규칙은 [모델 갱신 정책](../README.md#기존-전사문과-모델-갱신-정책)에 있습니다.

**첫 시험:** 같은 이름의 TXT가 없는 녹음으로 전사를 요청하고 `completed`를 확인한 뒤, 원본 Drive 폴더에 새 TXT가 생겼는지 봅니다. 전사 API 요금이 발생합니다.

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

같은 역할이 이미 있으면 권한을 확인하고 재사용합니다. 완전 제거할 때 이 역할과 바인딩도 제거합니다. 설정 후 `model="gemini-3.5-transcribe"`를 지정하면 됩니다. 로컬 사용에는 `scribeflow[gemini]`(Python 3.11 이상)와 ADC, `GOOGLE_CLOUD_PROJECT`가 필요합니다. 모델 등록과 요청 한도는 [내부 설계](design.md#모델과-분할)에 있습니다.

### 기존 배포 업데이트

기존 OAuth·이메일·리전·Secret 설정은 유지되고 두 이미지와 고정된 CLI 해시만 바뀝니다. CI를 통과한 이미지의 다이제스트를 확인하고, 승인한 이전·신규 이미지를 비공개 JSON에 기록한 뒤 실행합니다. 형식과 차단 조건은 [배포 안전장치](design.md#배포-안전장치)를 참고하세요. 업데이트 중에는 새 전사를 요청하지 마세요.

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

여러 리전에 Gateway가 있다면 `SCRIBEFLOW_REGION`으로 대상을 고릅니다. 현재 리비전과 이미지는 다음 명령으로 읽기 전용 확인합니다.

```bash
python3 scripts/cloud-run-resources.py rollout-plan
```

임시 디스크가 없는 예전 Worker에는 리전의 지원 여부를 확인하고 Cloud Run Job에 다음 옵션을 추가합니다.

```text
--add-volume=name=scratch,type=ephemeral-disk,size=10Gi
--add-volume-mount=volume=scratch,mount-path=/scratch
--update-env-vars=SCRIBEFLOW_SCRATCH_DIR=/scratch
```

**설정 변경:** Cloud Run 콘솔 또는 해당 `gcloud run services/jobs update` 옵션을 이용해 필요한 설정만 변경합니다. 최초 설치용 스크립트의 `--reconfigure`는 설치 중단 후 복구나 의도적인 재구성에만 사용합니다.

**배포 후 확인:** `bash scripts/update-cloud-run.sh --dry-run`으로 두 이미지가 같은지 봅니다. 배포 자체는 전사 API를 호출하지 않습니다.

### 현재 운영 설정 복구

검증된 불변 이미지와 현재 Gateway·Worker의 `gcloud run services/jobs describe --format=export` 결과를 비공개 디렉터리(권한 700, 파일 600)에 보관합니다. 실제 자격 증명 값은 내보내거나 Git에 기록하지 않습니다. 기존 프로젝트, 리전, 리소스 이름, 서비스 계정, Secret 참조 및 IAM을 유지하며, 현재 이미지가 레지스트리에 남아 있는지 확인합니다. 구형 인증·Worker 프로토콜로 되돌리지 않습니다.

기존 자원의 설정 복구는 다음 공식 명령을 사용합니다. `BASE`는 확인된 현재 복구 설정 디렉터리, 나머지 변수는 실제 기존 배포의 프로젝트와 리전입니다. 활성 또는 완료 여부가 불명확한 실행이 없음을 먼저 확인하고, 복구 과정에서는 새 전사를 시작하지 않습니다.

```bash
gcloud run services replace "$BASE/gateway.yaml" --project="$GCP_PROJECT" --region="$GATEWAY_REGION" --dry-run
gcloud run jobs replace "$BASE/worker.yaml" --project="$GCP_PROJECT" --region="$WORKER_REGION"
gcloud run services replace "$BASE/gateway.yaml" --project="$GCP_PROJECT" --region="$GATEWAY_REGION"
```

재적용한 뒤 두 리소스의 설정·IAM·이미지, 기존 연결과 이력, 익명 요청 거부를 확인합니다. 프로젝트·DB·비밀이 삭제된 상태는 이 절차로 복구할 수 없습니다.

### 배포 검증 후 정리

활성 전사가 없고 Gateway·Worker의 현재 불변 이미지로 실제 작업 완료(재사용 전용 검증 포함)를 확인한 후, 비공개 복구 기준점(checkpoint.json: 프로젝트, Gateway/Worker 이름·리전, gateway_revision, image, phase=verified_current_baseline)을 보존합니다. 기존 복구 기준점과 별도로 보존할 이전 정상 리비전이 있다면 `--keep-revision`을 반복 지정합니다.

```bash
# 전용 프로젝트와 현재 검증된 리비전, 실제 복구 기준점을 지정합니다.
python3 scripts/cloud-run-resources.py prune --registry \
  --baseline "$RECOVERY_CHECKPOINT" --verified-revision "$VERIFIED_REVISION" \
  --keep-revision "$ROLLBACK_REVISION"
# 위 계획에서 삭제 대상과 보존 대상을 확인한 뒤 같은 인수로 --apply 추가
```

명령은 기본적으로 읽기 전용입니다. 현재·복구 리비전과 그 이미지, 활성 브랜치의 빌드, 사용자 태그는 보호하며, 7일 지난 완료 실행은 정리합니다. 기준점이 없거나 CI가 실행 중이면 삭제하지 않습니다. `--registry`에는 패키지 삭제와 Actions 관리 권한이 있는 GitHub CLI가 필요합니다. 다른 프로젝트가 같은 이미지를 다이제스트로 참조한다면 먼저 확인하세요.

### 저비용 운영 구성

공개 저장소의 표준 GitHub Actions 러너가 이미지를 빌드하고 GitHub Container Registry(GHCR)에 게시합니다. Cloud Run에는 그 이미지를 직접 배포합니다. 이 경로에는 프로젝트 소유 Artifact Registry나 Cloud Build 스테이징 버킷이 필요 없습니다. 롤백할 이미지는 GHCR에 보관합니다. Google Cloud 소스 빌드 배포나 Artifact Registry에 직접 업로드하는 방식으로 바꾸면 저장 비용이 다시 생길 수 있습니다. [GitHub Actions 요금](https://docs.github.com/en/billing/concepts/product-billing/github-actions) · [GHCR 요금](https://docs.github.com/en/billing/concepts/product-billing/github-packages)

비용은 결제 보고서에서 **SKU와 리전**으로 나눠 보고, 무료 할당량 할인은 남겨 둔 채 프로모션 크레딧만 제외해 확인합니다. Cloud Run 실행 시간과 외부 전송량에는 무료 한도가 있으며, ScribeFlow 자체에는 월간 전송 차단 한도가 없습니다. 새 음성을 전사할 때 OpenAI API 사용료는 별도로 발생합니다. Google Cloud 무료 체험은 자동으로 유료 전환되지 않으며, 전환 없이 체험이 끝나면 Cloud Run도 멈춥니다. [Cloud Run 요금](https://cloud.google.com/run/pricing) · [Cloud Billing 보고서](https://docs.cloud.google.com/billing/docs/how-to/reports) · [Google Cloud 무료 체험](https://cloud.google.com/signup-faqs) · [OpenAI API 요금](https://platform.openai.com/pricing)

### 저장 데이터와 점검

- **Drive:** 원본 폴더에 TXT 또는 Markdown 한 개만 남습니다. 작업용 원본과 음성 조각은 작업이 끝나면 사라집니다.
- **서버:** 작업 결과와 중복 방지 기록은 7일, 저장 복구용 암호화 초안은 24시간, 쓰지 않는 연결은 90일 뒤 만료됩니다.
- **로그:** 녹음 내용과 API 키는 기록하지 않지만 오류 유형과 작업 정보는 남을 수 있습니다. `_Default` 버킷은 통상 30일, `_Required`는 400일 보관됩니다.

```bash
export GCP_PROJECT='YOUR_EXISTING_PROJECT_ID'
bash scripts/audit-cloud-storage.sh
```

이 점검은 읽기 전용입니다. 출력에 프로젝트 정보가 있으므로 공개된 곳에 그대로 올리지 마세요. 만료 정책이 없는 예전 배포는 `python3 scripts/cloud-run-resources.py retention`으로 설정합니다. 보안 검사와 사용량 한도는 [내부 설계](design.md#악성-콘텐츠-검사와-정책)를 참고하세요.

### 연결 해제와 계정 초기화

호스트 하나만 해제할 때는 그 호스트에서 연결을 삭제합니다. Google 계정의 앱 권한을 철회하면 **같은 프로젝트를 쓰는 다른 호스트의 연결도 끊깁니다.** 호스트가 서버에 알리지 않은 해제는 즉시 감지하지 못하며 90일 뒤 만료됩니다.

**서버를 보존하는 전체 계정 초기화:** 모든 호스트의 연결을 해제하고 Google 계정의 제3자 앱 권한을 실제로 철회한 뒤, 전사가 없는 상태에서 다음 명령을 실행합니다. 첫 명령은 읽기 전용 미리보기입니다.

```bash
export GCP_PROJECT='YOUR_PROJECT_ID'
python3 scripts/cloud-run-resources.py disconnect-all
# 전체 계정의 Google 권한을 철회한 뒤에만:
python3 scripts/cloud-run-resources.py disconnect-all --apply --google-grant-revoked
```

앱 전용 Firestore의 모든 문서와 완료 실행 기록을 지우고 Gateway는 비공개로 둡니다. 버킷·DB·설치 설정과 Drive 원본·전사문은 유지합니다. 전용 단일 계정 프로젝트에만 사용하며, 원본 권한 재승인 후 다시 연결합니다. 실제 Google 권한 철회는 사용자 조치입니다. Cloud Logging 등 플랫폼 보존 정책은 별도로 적용됩니다. 로컬 CLI를 함께 사용했다면 아래 완전 제거 항목의 로컬 인증 정리도 수행하되, 서버와 패키지를 계속 사용할 경우 삭제하지 않아도 됩니다.

### 문제 해결

| 현상 | 확인할 설정 |
| --- | --- |
| `redirect_uri_mismatch` | Google Cloud OAuth 웹 클라이언트의 **승인된 리디렉션 URI**가 `.../auth/callback`인지 |
| `invalid_target` / Resource mismatch | ChatGPT의 **서버 URL**이 `.../mcp`인지 (`.../auth/callback` 아님) |
| 연결 시 `403` | Cloud Run 서비스의 비공개 상태. `scripts/enable-mcp-access.sh` 실행 |
| Google 계정 권한 오류 | OAuth 테스트 사용자, 로그인 이메일, Cloud Run `SCRIBEFLOW_GOOGLE_EMAIL` 일치 여부 |
| 전사 작업 실패 | [Cloud Run Job 실행 로그](https://console.cloud.google.com/run/jobs)의 `scribeflow-transcribe` 확인 (토큰·비밀은 공유하지 않음) |
| `google_workspace_cli_unavailable` / `google_workspace_cli_error` | 고정된 CLI를 읽거나 검증하지 못함 / 파일 전송 실패 |
| `google_mcp_error` | Drive 검색·정보·저장 실패 |
| `cloud_scratch_capacity` | 임시 디스크 공간 부족 |
| `no_audio_track` / `multiple_audio_tracks` | 음성이 없거나 음성 트랙이 여러 개인 영상 |
| `providers_unavailable` | 사용할 수 있는 모든 전사 업체가 요청을 거절함. `provider_refusals`에서 업체별 이유를 확인하고 크레딧·한도·키·권한을 해결한 뒤 `retry=True`로 재시도 |
| `unreadable_media` / `audio_extraction_failed` | 읽거나 음성을 꺼낼 수 없는 파일 |
| 공유받은 폴더의 파일 검색 실패 | 연결한 Google 계정의 해당 파일 접근 권한 확인 |

## 완전 제거

**ScribeFlow 소유 리소스와 공용 사용자 자산을 구분합니다.** 기본 제거 스크립트는 **Google Cloud 프로젝트, 기존 OpenAI/rclone 키, 음성 원본·TXT·MD, GitHub 저장소를 보존**합니다. 전용 Google Cloud 프로젝트라면 마지막에 프로젝트 자체를 삭제하는 방식이 가장 깔끔합니다.

1. **모든 MCP 호스트**: ScribeFlow 연결을 삭제합니다. ScribeFlow 자체를 완전히 해제할 때에는 Google 계정의 [제3자 앱 연결](https://myaccount.google.com/connections)에서 접근 권한도 철회합니다. 하나의 호스트만 연결 해제하는 경우 다른 호스트의 연결과 공유되는 Google 권한은 임의로 철회하지 않습니다.
2. **Cloud Shell**: 저장소를 다시 클론하거나 기존 `~/ScribeFlow`에서 아래 스크립트를 실행합니다. 먼저 **dry-run으로 제거 대상 목록**을 확인합니다.

   진행 중인 전사가 끝난 뒤 제거하세요. 실행이 남아 있거나 목록을 조회하지 못하면 스크립트가 Worker와 인증 데이터를 보존하고 중단하므로, 실행이 끝난 뒤 다시 실행하세요. 프로젝트 ID만 지정하면 모든 리전에서 실제 ScribeFlow 서비스·Job·Registry를 찾습니다. 이전 리전의 표준 Job이나 Gateway 제거 후 남은 Job도 포함됩니다. 앱 전용 서비스 계정과 데이터베이스를 공유하므로 일부 리전만 제거하는 명령이 아닙니다. 수동 연결한 별도 이름의 Job은 전용 Worker 계정을 사용하는 경우에만 제거합니다.

   ```bash
   export GCP_PROJECT='YOUR_PROJECT_ID'
   cd ~/ScribeFlow
   bash scripts/uninstall-cloud-run.sh
   # 검토 후 앱 전용 리소스 실제 삭제:
   bash scripts/uninstall-cloud-run.sh --apply
   ```

   이 프로젝트가 소유한 `PROJECT_ID-scribeflow-tools` 버킷도 미리보기에 표시하고 제거합니다. 기존 Worker에서 OpenAI Secret 참조를 확인해 앱 전용 접근 권한만 해제하며 키 자체는 보존합니다. 이미 Worker를 수동으로 삭제했다면 사용자 지정 Secret 이름을 `SCRIBEFLOW_OPENAI_SECRET`로 지정할 수 있습니다.

   제거 범위: `scribeflow-mcp` Cloud Run 서비스, `scribeflow-transcribe` Job, `scribeflow-oauth` Firestore 데이터베이스·OAuth 로그인 상태, `scribeflow` Artifact Registry 저장소와 이미지, `scribeflow-worker`·`scribeflow-gateway` 서비스 계정 및 관련 IAM, `scribeflow-google-client-secret`·`scribeflow-oauth-seed`·구형 앱 전용 인증 비밀. 비공개 Workspace CLI 버킷 및 Remote OAuth·Desktop 설정용 앱 비밀도 포함합니다. Firestore·이미지 및 복구 정책이 없는 버킷 삭제는 되돌릴 수 없습니다.

3. **Google Auth Platform**의 [클라이언트](https://console.cloud.google.com/auth/clients)에서 ScribeFlow 전용 OAuth **웹 및 데스크톱 클라이언트**를 삭제합니다. 브랜드·테스트 사용자 설정은 프로젝트에 남을 수 있으나, 공용 프로젝트라면 다른 앱을 위해 보존하세요.
4. **Secret Manager**: 전사 API 키를 저장한 Secret은 *ScribeFlow 전용이고 더 이상 필요하지 않은 경우에만* 수동으로 삭제합니다. 다른 서비스가 사용하는 기존 비밀이면 유지합니다. **OpenAI API 키도** 다른 용도가 없다면 [OpenAI 대시보드](https://platform.openai.com/api-keys)에서 별도로 폐기합니다. rclone 인증 설정도 다른 프로그램에서 사용한다면 유지합니다.
5. **과금·잔여 리소스**: [예산 알림](https://console.cloud.google.com/billing/budgets), Cloud Build 스테이징 스토리지, Cloud Logging 및 기타 Google Cloud 자원을 검토합니다. 공용 결제 계정·공용 Cloud Shell 설정은 자동 삭제하지 않습니다.
6. **Google Cloud 프로젝트 자체 폐기(선택):** 이 프로젝트에 ScribeFlow 외의 데이터나 서비스가 없다는 것을 확인한 뒤 [리소스 관리자](https://console.cloud.google.com/cloud-resource-manager)에서 **해당 프로젝트를 종료**하면 남은 프로젝트 소유 자원도 정리할 수 있습니다. 프로젝트 삭제는 광범위하게 파괴적이므로 앱 제거 스크립트가 자동 수행하지 않습니다. Google Cloud 결제 계정과 OpenAI 계정은 별도입니다.
7. **로컬 인증 및 설치물**: 모든 연결을 해제하고 실제로 Google 권한을 철회할 때에는 ScribeFlow 전용 OAuth 인증 파일(기본 `~/.config/scribeflow/oauth/authorized-user.json`)을 정리합니다. `SCRIBEFLOW_DRIVE_CREDENTIALS`, `SCRIBEFLOW_GWSCLI_PATH`, `SCRIBEFLOW_CACHE_DIR`를 별도 설정했다면 실제 앱 소유 경로를 확인하세요. 철회된 토큰 기록을 앱 백업에 남기지 않습니다. 설치물까지 제거하는 경우 실행 중인 전사가 없을 때 `scribeflow auth remove`(macOS 전용), `uv tool uninstall scribeflow`, 소스 체크아웃·전용 캐시를 정리합니다. 공용 인증과 도구, **사용자 원본 오디오 및 완성된 TXT·Markdown**은 자동 삭제하지 않습니다.

포트폴리오로 보존하려면 **GitHub의 공개 소스 저장소는 그대로 두세요.** GitHub 저장소는 Cloud Run 인스턴스·로컬 설치와 별개입니다.
