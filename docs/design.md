# ScribeFlow 내부 설계

원격 서버와 로컬 CLI를 고치거나 감사할 때 필요한 내용입니다. 설치·업데이트·제거는 [원격 설치 안내](cloud-run.md), 사용법은 [README](../README.md)에 있습니다.

## Drive 읽기와 쓰기

- 검색·파일 정보·저장은 공식 Drive MCP가, 저장된 파일 내용 읽기는 모두 공식 Workspace CLI(`gwscli`)가 담당합니다. 내려받을 파일이 없는 Google Docs만 MCP `read_file_content`로 읽습니다. 이 도구는 자연어 표현을 반환하므로 원본 바이트의 일치를 보장하지 않습니다. REST·rclone 대체 경로는 없습니다.
- **검색:** 항상 최근 수정순으로 요청합니다. 정렬이 없으면 Google이 여러 페이지에 걸친 결과의 일부를 오류 없이 빠뜨립니다. 불완전한 결과로 파일의 부재나 유일성을 단정하지 않습니다.
- **인증:** 연결된 계정의 액세스 토큰을 `GWSCLI_OAUTH_TOKEN`으로 CLI 자식 프로세스에만 전달합니다. 명령 인수·파일·로그에 남기지 않고, 매번 빈 임시 HOME을 사용합니다.
- **무결성:** 녹음은 크기와 전후 ETag를 확인하고 SHA-256을 계산한 뒤에만 전사합니다. 텍스트는 30MB까지 읽습니다. 다운로드에 실패하면 유료 전사를 시작하지 않습니다.
- **CLI 고정:** [검토된 릴리스](../scripts/gwscli-release.json)의 크기와 SHA-256을 확인해 비공개 버킷 `PROJECT_ID-scribeflow-tools`에 보관하고, Gateway와 Worker는 `SCRIBEFLOW_GWSCLI_SHA256`과 일치하는 사본만 실행합니다. 버킷에 사용자 데이터나 토큰을 두지 않고, 공개 이미지에 Google 바이너리를 넣지 않습니다.
- **파일 식별:** 원본·부모·전사문 ID를 사용하며, 이름만으로 중복 파일을 고르지 않습니다. 갱신 전후 ETag로 변경 여부를 확인합니다.

## 모델과 분할

- 모델 ID, 기능, 요청 한도, 검증된 갱신 관계는 `src/scribeflow/models.py`에 등록합니다. 등록되지 않은 모델은 거부합니다. 새 모델은 지원 옵션·한도·실제 API 동작을 검토한 뒤 등록합니다. 기본 모델은 Gateway와 Worker의 `SCRIBEFLOW_TRANSCRIPTION_MODEL`에 같은 ID로 설정하며, 요청을 접수할 때 확정해 Worker로 전달합니다.
- OpenAI는 요청당 25,000,000바이트 한도, 24,000,000바이트 목표로 나눕니다. 무음 지점을 우선하고, 연속 발화에서는 기본 3초를 겹치며, 다시 인코딩하지 않습니다. Gemini 일반 전사는 25분·38MB, 화자·단어 시간 옵션은 125초·25MB에서 시작합니다. 이는 ScribeFlow의 상한이며 공급자의 보장 한도가 아닙니다.
- 일반 전사에서 명시적인 413 거절, 출력 한도, 120초를 넘는 구간의 빈 완료 응답이 있을 때만 실패 구간을 다시 나눕니다. 최대 두 단계이고 추가 처리 길이는 최초 계획 길이 이내입니다. 인증·정책·할당량·불확실한 응답에는 재요청하지 않습니다.
- 통합 테스트는 합성 음성과 실제 FFmpeg를 사용하고 Drive 통신과 전사 응답만 모사합니다.

## 작업과 중복 과금 방지

- 원격 Worker는 Linux x86_64, 비루트, 단일 태스크, 자동 재시도 0회, 최대 2,700초로 실행합니다. 분할 조각은 하나씩 만들고 처리합니다.
- `scribeflow-oauth` Firestore의 `scribeflow_job_claims`에 원본 ID의 해시, 작업 ID·형식·소유자, 최소 결과를 7일간 기록합니다. 같은 파일의 실행 중 요청은 기존 작업을 재사용합니다. 만료는 애플리케이션에서도 검사하므로 TTL 삭제가 늦어도 만료 기록을 반환하지 않습니다.
- 유료 호출 전에 표식을 남깁니다. `inference_started`가 남은 작업은 자동으로 다시 전사하지 않습니다. 실행 여부가 불확실하면 2시간 뒤 명시적 재시도만 허용합니다.
- 저장 실패에 대비해 전사문을 암호화한 초안을 24시간 보관합니다(최대 500KB). 저장이 확인되면 암호문을 지우고 영수증만 남깁니다. 불확실한 쓰기는 조회·비교만 하고 다시 실행하지 않습니다.
- 작업 봉투는 파일 ID, 액세스 토큰, 만료 시각, 연결별 grant 키, Google subject의 다섯 필드만 지원하고 암호화합니다. 누락되거나 형식이 다르면 전사 전에 거부합니다.

## 승인 처리

Google이 추가 승인을 요구하면 `publish_transcription(operation)`으로 재개합니다. Google의 원본 폼과 요청 상태를 유지하고, 계정·OAuth 연결·실행·문서 버전·원본 인수에 묶인 암호화 상태를 사용합니다. 인수가 바뀌면 기존 승인을 적용하지 않으며, 승인 화면을 지원하지 않는 호스트에서 대신 승인하지 않습니다.

## 연결 철회

- 호스트가 표준 `/revoke`에 자신의 MCP 토큰을 제출하면 그 연결의 Google 토큰 기록만 폐기합니다. Google의 `/revoke`는 다른 호스트와 다른 클라이언트에도 영향을 주므로 호출하지 않습니다. 갱신 요청이 `invalid_grant`를 반환한 경우에도 확인된 해당 버전만 폐기합니다.
- 폐기 표시는 24시간, 자격 증명 없는 차단 표시는 최소 366일 및 원래 만료 하루 뒤까지 보관해 늦게 저장된 기록이 되살아나지 않게 합니다.
- Worker는 실행 직전과 각 Drive 호출·유료 요청·저장 전에 연결 상태를 확인합니다. 철회·만료·확인 불가이면 새 요청을 시작하지 않습니다. 이미 보낸 요청은 취소할 수 없습니다.
- 철회된 연결의 초안과 완료 영수증은 삭제하고, 중복 과금 방지 기록은 원래 만료까지 유지합니다. 다른 연결과 Drive 파일은 건드리지 않습니다. 정리에 실패해도 접근은 계속 거부됩니다.
- 90일 동안 쓰지 않은 연결은 만료됩니다. 갱신할 때마다 기한이 연장됩니다.
- OAuth 저장 키·JWT·암호화 키는 클라이언트 ID와 서버 주소별로 분리합니다.
- **미완료:** 호스트가 알리지 않은 연결 해제와 Google 쪽 권한 철회의 자동 감지, 그에 따른 전체 데이터 삭제. [RISC](https://developers.google.com/identity/protocols/risc)는 등록하지 않았고, Workspace 계정에는 이벤트가 제공되지 않습니다. TTL만으로 연결 해제 시 삭제 의무를 충족한다고 보지 않습니다.

## 악성 콘텐츠 검사와 정책

- Google은 MCP와 `gwscli`의 [프롬프트·응답 검사](https://developers.google.com/workspace/guides/configure-mcp-security)를 요구합니다. [Model Armor](https://docs.cloud.google.com/model-armor/model-armor-mcp-google-cloud-integration)는 프로젝트 단위로 적용되지만, **CLI로 읽는 파일 내용이 그 검사를 거친다고 가정하지 마세요.** ScribeFlow는 녹음을 전사 API에만, 전사문은 지문 확인에만 쓰고 파일 본문을 에이전트에게 반환하지 않습니다. 원본과 전사문의 문자열은 지시가 아니라 데이터로 취급합니다. 이 위험을 받아들일 수 없다면 사용하지 마세요.
- 검사 설정이 적용됐다는 사실만으로 정책 준수나 정상 동작을 단정하지 않습니다. 읽기 실패를 파일 부재로 해석하거나 유료 전사로 대체하지 않습니다. `provider_internal_error`는 JSON-RPC -32603이며 차단과 서버 장애를 구분해 주지 않습니다.
- Drive MCP의 일일 한도는 Standard 등급에서 프로젝트당 5,000회입니다. Cloud Monitoring의 `serviceruntime.googleapis.com/quota/rate/net_usage`에서 `drivemcp.googleapis.com/daily_free_requests`로 사용량을 확인합니다. 데이터가 없는 날을 0회로 보지 않습니다. [사용량 등급](https://developers.google.com/workspace/guides/quota-usage-tiers) · [Drive 쿼터](https://developers.google.com/workspace/drive/api/guides/quotas)
- 사용자 데이터와 기술 정보를 불필요하게 보존하거나 평가 데이터로 쓰지 않습니다. [AI Tools Addendum](https://workspace.google.com/terms/ai-tools/) · [Google OAuth 정책](https://developers.google.com/identity/protocols/oauth2/policies)

## 배포 안전장치

- 저장소의 `scripts/cloud-release-status.json`은 닫힌 상태가 기본입니다. 승인한 이전·신규 이미지 다이제스트와 성공한 CI를 저장소 밖 비공개 JSON(권한 600)에 기록하고 `SCRIBEFLOW_RELEASE_STATUS`로 지정합니다. 파일이 없거나 잘못되면 배포를 막습니다. Cloud IAM 자체의 제한은 아닙니다.
- `--primary-update`는 `compatible_primary_update`에 기록된 정확한 이미지 쌍만 허용합니다. 준비된 Gateway 리비전 하나에 트래픽 100%가 있고, Worker 이미지가 같고, 실행 중이거나 불명확한 작업이 없을 때만 두 이미지와 CLI 해시를 바꿉니다.
- 작업 프로토콜이 바뀌면 이미지 쌍을 `strict_cutover_review`에 기록하고 `--strict-cutover`로 Worker, Gateway 순서로 한 번에 넘어갑니다. 전환 중에는 새 작업을 요청하지 않고, 이전 Worker로 되돌리지 않습니다.
- `rollout-plan`은 현재 리비전과 이미지를 읽기만 합니다. 롤백 가능 여부를 검증하지 않습니다.

## 확인하지 못한 것

실제 호스트의 연결 철회와 승인 복구, 장기 인증 갱신, 수 GB 영상, 삭제된 인프라 전체의 복구, 매우 긴 Google Docs는 실제 환경에서 확인하지 않았습니다. 단순 회귀 시험을 위해 유료 전사를 반복하지 않습니다.
