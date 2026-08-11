# hwp-pretext

> `pretext`에서 영감을 받았습니다.
> 원문 자동 생성을 넘어서, HWPX 문서의 구조를 조립하고 실제 조판 결과를 측정하는 MCP 플랫폼을 지향합니다.

`hwp-pretext`는 **AI 기반 자율형 HWPX 문서 생성 및 최적화 플랫폼**을 지향합니다. 핵심 방향은 데이터와 렌더링을 분리하고, 서버에서는 빠른 구조 해석과 템플릿 조립을 수행한 뒤, 조립된 HWPX를 Rust `rhwp` sidecar로 측정해 실제 줄바꿈, 문단/표 배치, 페이지 overflow를 판단하는 것입니다.

현재 저장소는 그 전체 비전 중에서도 특히 다음 축을 중심으로 구현을 확장하고 있습니다.

1. 템플릿 추출과 구조화된 문서 조립
2. `rhwp` sidecar 기반 조판 측정과 overflow 진단
3. 자간/장평 후보 HWPX materialization 및 보수적 자동 보정
4. MCP 도구를 통한 분석, 제안, preview/apply 오케스트레이션

향후 배포 형태는 경찰청 내부망 자체개발 플랫폼에 붙는 **단일 문서 생성 workflow 엔드포인트**를 전제로 합니다. 내부 플랫폼은 문서 생성, 미리보기, 수정 적용 요청을 하나의 경계로 전달하고, `hwp-pretext`는 템플릿 조립, RAG 참고자료 정규화, LLM 초안 생성, `rhwp` 조판 측정, preview/apply 패치를 내부 orchestration으로 처리합니다.

자체개발 RAG 시스템은 core Template Engine 또는 `rhwp` 측정 계층에 직접 결합하지 않고 Orchestrator의 `ReferenceProvider` 계약 뒤에 둡니다. RAG 결과는 `reference_snippets` 형태의 구조화된 참고자료로만 전달되며, 문서 생성은 항상 template payload와 preview-first workflow를 거칩니다. 자세한 연동 방향은 [내부망 플랫폼 통합 설계](docs/product/internal-platform-integration.md)와 [RAG 연동 계약](docs/product/rag-integration-contract.md)을 기준으로 합니다.


![hwp-pretext 아키텍처 다이어그램](Diagram.png)

## 제품 목표

- **Local-first HWPX Engine**: HWP 실행 없이 템플릿 추출, 조립, preview/apply orchestration을 로컬에서 끝낸다.
- **rhwp-backed Layout Truth**: 제품 경로의 줄바꿈, 줄 수, 문단/표/페이지 배치는 조립된 HWPX를 `rhwp` sidecar로 측정한 결과를 기준으로 한다.
- **Zero-Editing 지향**: 사용자의 후가공을 최소화하도록 톤앤매너, 레이아웃, 패치 흐름을 자동화한다.

PRD에 정의된 핵심 KPI는 다음과 같습니다.

- 문서 생성 및 조판 측정 처리 5초 이내
- 오버셋 미발생 비율 99%
- 사내 표준 용어 및 문체 준수율 100%

## 제품 범위

### 1. Template Management

- `*.hwpx`에서 placeholder와 스타일 정보를 추출
- 재사용 가능한 템플릿 패키지로 저장
- 구조화된 입력을 템플릿에 조립할 수 있는 기반 제공

### 2. AI Pre-processing & Assembly

- 사내 용어 사전과 문체 규칙 적용
- 텍스트, 표, 섹션 단위의 조립 파이프라인 확장
- 자유형 작성보다 템플릿 기반 생성 우선

### 3. Rhwp Measurement & Fit

- 조립된 HWPX를 `rhwp` sidecar로 측정
- 문단 줄 수, text run 폭, 표/페이지 배치, overflow 탐지
- 후보 HWPX를 materialize한 뒤 `rhwp`로 재측정해 자간 우선 자동 보정
- 필요 시 보수적 축약 후보 제안

### 4. Preview & QA

- preview-first patch 생성과 적용
- `rhwp` 측정 근거, 실패 이유, 후보 평가를 diagnostics로 보존
- 이후 단계에서 선택적 시각 QA 루프 확장

## 아키텍처 레이어

기능을 추가할 때는 아래 레이어를 섞지 않는 것이 이 저장소의 가장 중요한 규칙입니다.

- **Parser/Editor**: HWPX XML 읽기/쓰기, 구조 추출, 템플릿 자산 관리
- **Template Engine**: placeholder 매핑, 템플릿 패키지, 섹션/컴포넌트 조립
- **Rhwp Measurement**: 조립된 HWPX 기준 줄바꿈, 문단/표/페이지 배치, overflow 측정
- **Fit Orchestrator**: 자간/장평 후보 HWPX 생성, `rhwp` 재측정, 가장 덜 파괴적인 패치 선택
- **Orchestrator**: MCP 인터페이스, preview/apply, workflow 연결

원칙은 간단합니다. **로컬 우선 rhwp sidecar first**.

## 구현 현황 전수조사

이 절은 현재 코드와 테스트 기준으로 확인한 구현 범위입니다. 제품 화면, API, MCP, 엔진 모듈을 함께 보되, 레이어 경계는 Parser/Editor, Template Engine, Rhwp Measurement, Fit Orchestrator, Orchestrator로 나누어 정리합니다.

### 제품 및 사용자 흐름

| 기능 | 구현 위치 | 현재 구현 내용 |
| --- | --- | --- |
| 웹 에디터 | `apps/editor` | React/Vite 기반 로컬 편집 화면. 템플릿 선택, 문서 생성, HWPX 미리보기, 선택 문단 수정, 전체 문서 채팅 수정, 되돌리기/다시 실행, 저장, 다운로드 흐름을 제공 |
| 템플릿 선택 화면 | `apps/editor/src/main.jsx`, `src/hwp_fit_mcp/api/template_repository.py` | `일반보고`, `보도자료`, `주요업무`, `지역경찰_부산청`을 주요 진입 템플릿으로 노출. `보도결과분석`, `이슈분석` 등은 카탈로그에는 있으나 엔트리 화면에서는 제외 |
| 문서 생성 세션 | `src/hwp_fit_mcp/api/session_store.py` | 생성 payload, preview, HWPX 산출물, manifest, 저장 시각, warning, 첨부 파일 메타데이터를 세션 단위로 관리 |
| 문서 이력 | `src/hwp_fit_mcp/api/document_index.py`, `src/hwp_fit_mcp/api/app.py` | 생성 run 기록, 모델 프로필, 생성 모드, session id, artifact path, 성공/실패 상태를 로컬 index에 저장하고 이력 API로 조회 |
| 사용자별 설정 | `src/hwp_fit_mcp/api/render_settings.py`, `src/hwp_fit_mcp/api/current_user.py` | 사용자 id, 부서/팀 헤더, 렌더링 옵션, 모델 설정을 API에서 읽고 저장 |
| 첨부 자료 | `src/hwp_fit_mcp/api/attachments.py` | 문서 생성 전 staging 첨부와 문서 세션 첨부를 지원. 추출 텍스트는 길이 제한을 두고 검색 snippet으로 rewrite/chat에 활용 |
| 문서 다운로드 | `src/hwp_fit_mcp/api/app.py` | 생성된 세션 HWPX를 `/api/document/{session_id}/download`로 내려받음 |

내부망 배포의 웹 에디터 기준 브라우저는 MS Edge `83.0.478.45`입니다. `apps/editor/vite.config.js`는 Vite build target과 CSS target을 Chromium 83(`chrome83`)으로 고정합니다. 프론트엔드 제품 코드는 Edge 83에 없는 최신 runtime API, 예를 들어 `Array.prototype.at`이나 `String.prototype.replaceAll`, 에 직접 의존하지 말고 호환 코드 또는 명시적 polyfill을 사용해야 합니다.

### FastAPI 제품 API

`hwp-pretext-api` 또는 `src/hwp_fit_mcp/api/cli.py`가 로컬 편집 API를 실행합니다.

| API 영역 | 엔드포인트 | 현재 구현 내용 |
| --- | --- | --- |
| 상태 확인 | `GET /api/health` | API 헬스 체크 |
| 렌더링 설정 | `GET/PUT /api/settings/render` | 괄호 축소, 내어쓰기, 자간 기반 줄수 축소, Markdown 표 폭 정책 등 렌더링 옵션 조회/저장 |
| 모델 설정 | `GET/PUT /api/settings/models`, `POST /api/settings/models/connection/check` | 템플릿별 LLM provider/model/base URL/API key env 설정과 모델 연결 확인 |
| 템플릿 관리 | `GET /api/templates`, `GET /api/templates/{template_id}` | 템플릿 카탈로그, 필드, 반복 블록, 샘플 payload 조회 |
| 템플릿 업로드 | `POST /api/templates/stage`, `POST /api/templates/stage/{stage_id}/extract`, `POST /api/templates/stage/{stage_id}/apply` | HWPX 업로드, placeholder 추출, staged 템플릿 적용 |
| 템플릿 샘플 | `PUT /api/templates/{template_id}/sample-payload` | 템플릿별 샘플 payload 저장 |
| 템플릿 보관 | `DELETE /api/templates/{template_id}` | 실제 삭제 대신 archive 경로로 soft delete |
| 첨부 staging | `POST /api/attachments/stage` | 문서 생성 전 참고 파일 staging |
| 주요업무 | `GET /api/major-work/context`, `POST /api/major-work/draft` | 사용자별 주요업무 이력/RAG context 조회와 주요업무 draft 생성 |
| 문서 생성 | `POST /api/document/generate` | 템플릿 payload, source text, 첨부 자료, live LLM 옵션을 받아 세션과 HWPX preview 생성 |
| 문서 세션 | `GET /api/document/history`, `GET/DELETE /api/document/{session_id}`, `POST /api/document/{session_id}/save` | 문서 이력, 상세, 저장, 삭제 |
| 세션 첨부 | `POST/GET /api/document/{session_id}/attachments`, `DELETE /api/document/{session_id}/attachments/{attachment_id}` | 문서별 첨부 추가/조회/삭제 |
| 미리보기 | `GET /api/document/{session_id}/preview` | 현재 payload를 다시 조립해 preview 반환 |
| 부분 수정 | `POST /api/document/{session_id}/patch` | 선택 JSON path에 대해 자간 보정, 직접 교체, LLM rewrite preview 생성 |
| 수정 적용 | `POST /api/document/{session_id}/pending-patch/apply` | preview-first pending patch를 payload에 적용하고 재조립 |
| 설명 추가 | `POST /api/document/{session_id}/annotations/explanation` | 일반보고 선택 항목에 설명 문장을 생성해 붙이는 preview |
| 인라인 rewrite 제안 | `POST /api/document/{session_id}/rewrite/suggestion`, `POST /api/document/{session_id}/patch/apply-direct` | 선택 텍스트 제안을 만들고 revision 확인 후 직접 반영 |
| payload 복원 | `POST /api/document/{session_id}/restore-payload` | 이전 payload나 사용자가 편집한 payload로 되돌리는 pending patch 생성 |
| 채팅 수정 | `POST /api/chat` | 선택 문단 수정, 전체 문서 수정, 원페이지 맞춤 요청을 자연어로 받아 preview-first 패치 생성 |

모델 연결은 UI의 모델 설정으로 저장할 수 있고, 운영 배포에서는 `config/model_endpoints.toml` 하나로 제품 전체 endpoint와 모델 역할을 고정할 수 있습니다. 기본 예시는 `config/model_endpoints.example.toml`에 있고, 경찰청 내부망 Docker 배포 예시는 `config/model_endpoints.internal.example.toml`에 있습니다. 로컬 Mac 개발 기본값은 `config/model_endpoints.local.toml`이며 Ollama cloud writer와 llama-server BGE-family embedding/reranker endpoint를 사용합니다. Docker local override는 컨테이너에서 Mac host를 보도록 `config/model_endpoints.local.docker.toml`을 mount합니다. Dockerfile은 내부망 예시 파일을 image 내부 `config/model_endpoints.toml`로 복사합니다. 다른 위치의 설정 파일을 쓰려면 `.env`에 `HWP_PRETEXT_MODEL_ENDPOINT_CONFIG=/path/to/model_endpoints.toml`을 지정합니다. vLLM 컨테이너 구성 출발점은 `deploy/docker-compose.vllm.example.yml`에 두었습니다. API key 값 자체는 설정 파일이나 프로필 DB에 저장하지 않고 환경변수 이름만 저장합니다.

내부망 Docker 배포에서는 `base_url` host를 서버 IP나 host port가 아니라 같은 Docker network의 컨테이너 DNS 이름으로 둡니다. 예를 들어 문서 작성 모델은 `http://gemma-main:8000/v1`, 임베딩 모델은 `http://bge-m3:8000/v1`, 재정렬 모델은 `http://bge-reranker:8000/v1`처럼 설정합니다. 단, `profiles.*.model` 값은 컨테이너 이름이 아니라 vLLM이 노출하는 served model id여야 합니다. 배포 전에 각 vLLM 컨테이너에서 `/v1/models` 응답을 확인하고 `config/model_endpoints.internal.example.toml` 또는 운영 override 파일의 `model` 값을 맞춥니다.

```bash
curl -sS http://gemma-main:8000/v1/models
curl -sS http://bge-m3:8000/v1/models
curl -sS http://bge-reranker:8000/v1/models
```

구형 `.hwp` 첨부를 읽는 parser sidecar는 Docker 이미지 안에 함께 빌드됩니다. 내부망 기본 경로는 `HWP_PRETEXT_HWP_PARSER_CLI=/opt/hwp-pretext/bin/unhwp`이며, 이 wrapper는 `unhwp` Rust library `0.3.2`의 plain-text extraction만 사용합니다. 별도 호스트 바이너리를 mount하지 않아도 외부망에서 빌드한 Docker image tar를 내부망에 반입하면 `.hwp` 텍스트 추출까지 같이 동작합니다.

PostgreSQL 배포 경로는 `pgvector` 확장을 전제로 합니다. `db/migrations/report/0001_initial.sql`이 `CREATE EXTENSION IF NOT EXISTS vector;`를 실행하고 `VECTOR` 타입을 사용하므로, deploy repo의 공통 DB 이미지는 `pgvector/pgvector:pg16`처럼 vector 확장이 포함된 이미지를 사용해야 합니다.

### 내부망 통합 예정 인터페이스

경찰청 내부망 자체개발 플랫폼에는 여러 내부 API를 직접 노출하기보다 단일 workflow endpoint를 facade로 제공하는 것을 권장합니다. 이 endpoint는 문서 생성과 수정 요청을 받아 내부적으로 템플릿 조립, RAG 참고자료 조회, LLM draft 생성, `rhwp` 조판 측정, patch preview/apply를 순서대로 오케스트레이션합니다.

| 외부 공개 경계 | 예정 역할 |
| --- | --- |
| `POST /api/v1/document-workflows` | `generate_preview`, `revise_preview`, `apply_preview`, `cancel` 같은 operation을 받아 문서 workflow를 진행 |
| `ReferenceProvider` | 자체개발 RAG 시스템을 호출하고 결과를 `reference_snippets`로 정규화 |
| `workflow_id` | preview/apply, 감사 로그, 재시도, 사용자 확인 흐름을 연결하는 세션 식별자 |
| `manifest` | template version, RAG snippet id, LLM provider, patch 근거, warning을 남기는 감사 가능 산출물 |

이 통합 경계는 폐쇄망 배포를 기본값으로 삼습니다. 런타임에서 외부 웹 리소스에 의존하지 않고, RAG 또는 LLM 호출 실패를 샘플/규칙 기반 결과로 조용히 대체하지 않습니다. 실패 시에는 명확한 오류 상태와 다음 조치를 반환해야 합니다.

### 배포 산출물 저장소

`hwp-pretext`는 생성 payload, preview JSON, HWPX 산출물, 첨부 파일 메타데이터, manifest를 세션 단위 파일로 저장합니다. 컨테이너가 삭제되거나 재빌드되어도 문서 세션을 잃지 않으려면 이 경로를 compose volume에 연결해야 합니다.

report 서비스의 컨테이너 내부 기본 경로는 `HWP_PRETEXT_SESSION_ROOT=/data/report_artifacts`입니다. deploy repo의 `docker-compose.yml`에서는 이 경로를 named volume으로 연결합니다.

```yaml
services:
  report-service:
    build:
      context: ./services/report
    environment:
      HWP_PRETEXT_SESSION_ROOT: /data/report_artifacts
      DATABASE_URL: ${DATABASE_URL:-postgresql://police_ai:change_me@postgres:5432/police_ai}
      JWT_SECRET_KEY: ${JWT_SECRET_KEY:-change_me_to_long_random_secret}
    volumes:
      - report_artifacts:/data/report_artifacts

volumes:
  report_artifacts:
```

기본 운영 방식은 named volume입니다. 특정 서버 디스크, 백업 대상 경로, NAS, 암호화 마운트가 확정된 경우에만 bind mount를 별도 override compose로 분리합니다.

```yaml
services:
  report-service:
    volumes:
      - ${REPORT_ARTIFACTS_DIR:-/home/police/data/report_artifacts}:/data/report_artifacts
```

이 경우 호스트 경로 생성, 권한, 백업, 용량 관리는 deploy 운영 경계에서 책임져야 합니다. report 컨테이너를 root가 아닌 사용자로 실행하도록 바꾸면 Dockerfile에서 `/data/report_artifacts` 소유권을 그 사용자에게 맞춰야 합니다.

다른 서비스도 같은 규칙을 따릅니다. 서비스 코드는 내부 저장 경로를 환경변수로 받게 만들고, deploy repo가 volume 연결을 결정합니다. 아래 `rag`와 `assembly` 항목은 아직 확정 계약이 아니라 같은 패턴을 적용할 때의 예시입니다.

| 서비스 | 내부 경로 예시 | 환경변수 예시 | compose volume 예시 |
| --- | --- | --- | --- |
| report | `/data/report_artifacts` | `HWP_PRETEXT_SESSION_ROOT` | `report_artifacts:/data/report_artifacts` |
| rag 예시 | `/data/rag_index` | `RAG_INDEX_ROOT` | `rag_index_data:/data/rag_index` |
| assembly 예시 | `/data/assembly_cache` | `ASSEMBLY_CACHE_ROOT` | `assembly_cache:/data/assembly_cache` |

재시작 뒤에도 보존되는지 확인할 때는 volume을 지우지 않는 재생성 흐름으로 검증합니다.

```bash
docker compose --profile report up -d --build
docker compose --profile report exec report-service sh -lc 'echo ok > /data/report_artifacts/.volume-check'
docker compose --profile report down
docker compose --profile report up -d
docker compose --profile report exec report-service cat /data/report_artifacts/.volume-check
```

마지막 명령이 `ok`를 출력하면 컨테이너 재생성 뒤에도 report 산출물 volume이 유지되는 상태입니다. `docker compose down -v`는 named volume까지 삭제하므로 보존성 검증이나 일반 운영 재시작에는 사용하지 않습니다.

### MCP 도구 표면

`python -m hwp_fit_mcp`를 인자 없이 실행하면 FastMCP 서버가 시작됩니다. 현재 공개 도구는 아래 18개입니다.

| 도구 | 현재 역할 |
| --- | --- |
| `generate_general_report_draft` | source text에서 일반보고 초안 생성. 개요는 JSON structured output, 본문은 Markdown 생성 후 기존 draft payload로 변환 |
| `validate_general_report_draft` | 일반보고 초안 schema/문체 제약 검증 |
| `convert_general_report_draft_to_payload` | 검증된 일반보고 draft를 템플릿 조립 payload로 변환 |
| `run_general_report_workflow` | draft 생성, payload 변환, HWPX 조립, layout summary까지 임시 workflow 실행 |
| `transpose_general_report_tables` | 일반보고 payload 표를 HWPX 파일 변경 없이 전치 |
| `measure_rendered_hwpx` | 조립된 HWPX page/line layout을 `rhwp` render layer로 측정 |
| `generate_target_page_general_report` | 일반보고를 생성하고 `rhwp` 측정 기준으로 목표 페이지 수에 맞게 반복 조정 |
| `estimate_document_height` | legacy-compatible 높이 추정. 제품 판단은 `measure_rendered_hwpx` 우선 |
| `propose_line_spacing_fit` | legacy 줄간격 축소 preview. 제품 경로는 `rhwp` target-page generation 우선 |
| `propose_overflow_preview` | legacy overflow preview. 제품 판단은 `rhwp` 측정 우선 |
| `analyze_hwpx` | HWPX 또는 fixture JSON을 Document IR로 읽고 overflow 분석 |
| `list_overflow` | legacy 휴리스틱 기준 overflow 문단 목록화 |
| `propose_spacing_fix` | legacy 휴리스틱 기준 단일 문단 자간 proposal 생성 |
| `propose_rewrite_fix` | legacy 휴리스틱 기준 사전 기반 축약 및 선택적 장평 proposal 생성 |
| `replace_paragraph_text` | 문단 전체 교체 patch를 파일 변경 없이 preview |
| `replace_sentence_text` | 특정 문장 occurrence 교체 patch를 파일 변경 없이 preview |
| `propose_llm_rewrite_fix` | 명시적으로 enabled일 때만 LLM rewrite preview 생성 |
| `preview_patch` | 자간/장평/텍스트 교체 patch preview |
| `apply_patch` | patch를 적용하고 가능한 경우 HWPX 산출물로 materialize |

### Parser/Editor 레이어

| 기능 | 구현 위치 | 현재 구현 내용 |
| --- | --- | --- |
| HWPX XML 파싱 | `src/hwp_fit_mcp/parser/hwpx_xml_parser.py` | HWPX zip 내부 XML을 읽어 문단, run, style ref, table context를 추출 |
| `python-hwpx` adapter | `src/hwp_fit_mcp/adapters/python_hwpx_adapter.py` | HWPX 또는 fixture JSON을 `DocumentIR`로 로드. Optional dependency 오류를 명확히 분리 |
| XML 유틸 | `src/hwp_fit_mcp/editor/xml_utils.py` | namespace/local-name 기반 XML 탐색과 수정 보조 |
| HWPX patch editor | `src/hwp_fit_mcp/editor/hwpx_patch_editor.py` | paragraph id 기반 텍스트/스타일 patch를 HWPX에 materialize하는 편집 경로 |
| 동적 표 생성 | `src/hwp_fit_mcp/editor/hwpx_table_editor.py`, `src/hwp_fit_mcp/editor/markdown_table.py` | Markdown 표 또는 JSON `TableSpec`을 HWPX 표 XML로 생성 |
| 표 이미지 삽입 | `src/hwp_fit_mcp/editor/hwpx_image.py` | 표 셀 placeholder에 PNG/JPEG를 inline `treatAsChar` 방식으로 삽입 |
| 기본 표 스타일 | `src/hwp_fit_mcp/editor/default_table_style.py` | 패키지된 기본 HWPX 표 스타일을 표 생성 CLI와 조립 엔진에서 재사용 |

### Template Engine 레이어

| 기능 | 구현 위치 | 현재 구현 내용 |
| --- | --- | --- |
| 템플릿 추출 | `src/hwp_fit_mcp/templates/extract_package.py` | `{{필드}}`, `{{필드:설명}}`, `@shared`, repeat marker, page break directive를 찾아 `manifest.json`, `content_schema.json`, `style_profile.json` 생성 |
| 템플릿 검증 | `src/hwp_fit_mcp/templates/validate_template.py` | dangling marker, page break directive 위치, repeat 경계 등 구조 오류를 추출 전에 검증 |
| 템플릿 카탈로그 | `src/hwp_fit_mcp/templates/catalog.py`, `src/hwp_fit_mcp/api/template_repository.py` | 로컬 템플릿 폴더 목록화, staging, archive, 샘플 payload 관리 |
| 템플릿 조립 | `src/hwp_fit_mcp/template_engine/assemble.py` | scalar 치환, shared field 재사용, body/table-cell/table-row repeat 복제, page break materialize, header table 제어, page number 정책 반영 |
| 렌더링 옵션 | `src/hwp_fit_mcp/template_engine/render_config.py`, `config/template_rendering.toml` | 괄호 텍스트 축소/색상, 자동 내어쓰기, 자간 기반 줄수 축소, Markdown 표 폭 정책을 템플릿별로 해석 |
| Markdown 입력 변환 | `src/hwp_fit_mcp/template_engine/general_report_markdown.py`, `markdown_blocks.py`, `markdown_utils.py` | 일반보고용 bullet Markdown과 혼합 Markdown 표를 구조화 payload로 변환 |
| 일반보고 draft adapter | `src/hwp_fit_mcp/template_engine/general_report_draft.py` | JSON draft 또는 Markdown에서 변환된 draft를 템플릿 payload로 변환 |
| 날짜 정규화 | `src/hwp_fit_mcp/template_engine/date_normalizer.py` | 사용자 입력 날짜를 문서 필드에 맞게 정규화 |
| 지원 템플릿 패키지 | `templates/*` | `일반보고`, `보도자료`, `주요업무`, `지역경찰_부산청`, `이슈분석`, `보도결과분석` 및 일부 하위 표 템플릿 패키지 포함 |

### Rhwp Measurement 및 Fit 레이어

| 기능 | 구현 위치 | 현재 구현 내용 |
| --- | --- | --- |
| 기본 layout backend | `src/hwp_fit_mcp/layout_backends/registry.py`, `src/hwp_fit_mcp/layout_backends/rhwp_layer.py` | 기본 backend는 `rhwp_layer`. assembled HWPX 밖에서 조판을 추정하지 않고 명확히 실패 처리 |
| rhwp sidecar bridge | `src/hwp_fit_mcp/rhwp_layer/sidecar.py`, `crates/rhwp_layout_cli` | `render_document`, `measure_paragraph`, `measure_text_run`, `fit_spacing` JSON 계약으로 Rust `rhwp` 측정 호출 |
| preview render layer | `src/hwp_fit_mcp/preview/builder.py` | `rhwp` PageLayerTree와 line/table overlay를 preview page에 연결 |
| 자간 fit | `src/hwp_fit_mcp/template_engine/assemble.py`, `src/hwp_fit_mcp/generation/propose_spacing.py` | 후보 HWPX를 materialize하고 `rhwp`로 재측정해 가장 덜 파괴적인 자간 패치 선택 |
| 장평 fit | `src/hwp_fit_mcp/generation/propose_ratio.py` | 명시적으로 허용된 경우에만 보수적으로 후보를 만들고 preview/apply 흐름에 연결 |
| 사전 기반 rewrite | `src/hwp_fit_mcp/layout/rewrite_rules.py`, `src/hwp_fit_mcp/generation/propose_rewrite.py` | 보수적 축약 후보를 생성하고, LLM rewrite는 별도 opt-in 경로로 분리 |
| 보조 휴리스틱 | `src/hwp_fit_mcp/layout/*` | 실험, 진단, legacy 비교용 계산 모듈. 제품 조판 기준은 `rhwp_layer`에 둠 |

### Generation 및 문서 작성 레이어

| 기능 | 구현 위치 | 현재 구현 내용 |
| --- | --- | --- |
| OpenAI/호환 LLM provider | `src/hwp_fit_mcp/generation/llm_provider.py` | OpenAI SDK 기반 structured output, embedding, local base URL 지원. schema 실패를 조용히 숨기지 않고 예외로 노출 |
| 일반보고 생성 | `src/hwp_fit_mcp/generation/openai_report_draft.py`, `report_models.py`, `templates/일반보고/SYSTEM_PROMPT_MARKDOWN.md` | 개요는 JSON structured output으로 생성하고, 개요별 본문은 Markdown으로 생성한 뒤 parser를 통해 기존 draft/payload로 변환. 관리자 설정의 `JSON 기반 생성 허용` 또는 `HWP_PRETEXT_GENERAL_REPORT_GENERATION_BACKEND=json`으로 legacy JSON 본문 생성을 선택 가능 |
| 보도자료 생성 | `src/hwp_fit_mcp/generation/press_release.py`, `press_release_models.py` | source text 분류, 구조 catalog/few-shot 참조 선택, dynamic body Markdown 생성, Markdown 표 parser 변환, template payload 변환, 품질 risk flag 평가. `HWP_PRETEXT_PRESS_RELEASE_GENERATION_BACKEND=json`으로 legacy JSON 동적 본문 생성 선택 가능 |
| 보도자료 자산 | `src/hwp_fit_mcp/assets/press_release/*`, `corpora/press_release_sources/*` | 구조 catalog, few-shot catalog, 수집된 원문/정형화 sample, 품질 report |
| 선택 문단 rewrite | `src/hwp_fit_mcp/generation/edit_rewrite.py` | 선택 텍스트와 instruction으로 구조화 수정안 생성. local provider는 mock fallback이 아니라 명시적 provider로 분리 |
| 전체 문서 rewrite | `src/hwp_fit_mcp/generation/document_rewrite.py` | 전체 payload 수정을 구조화 output과 tool call 형식으로 생성 |
| 설명 주석 생성 | `src/hwp_fit_mcp/generation/explanation_annotation.py` | 일반보고 항목에 붙일 설명 문장을 생성하고 문체를 정규화 |
| 지역경찰 보고 모델 | `src/hwp_fit_mcp/generation/region_police_report.py` | 지역경찰 원페이지 입력 schema와 template payload 변환 |
| text replacement | `src/hwp_fit_mcp/generation/text_replacement.py` | 문단 전체/문장 occurrence 교체 preview |
| patch preview/apply | `src/hwp_fit_mcp/generation/preview_patch.py`, `apply_patch.py` | patch schema 생성, reverse patch, preview-first 적용, 가능 시 HWPX materialize |

### Workflow 및 Orchestrator 레이어

| 기능 | 구현 위치 | 현재 구현 내용 |
| --- | --- | --- |
| 일반보고 workflow | `src/hwp_fit_mcp/workflows/general_report.py` | source text 또는 draft에서 JSON/HWPX artifact, validation summary, layout summary, smoke manifest 생성 |
| 지역경찰 workflow | `src/hwp_fit_mcp/workflows/region_police_report.py` | 지역경찰 draft 조립, 사진 삽입/제거, 제목 한 줄 맞춤, 날짜 문단 정리, manifest 작성 |
| 원페이지 맞춤 planner | `src/hwp_fit_mcp/orchestrator/page_fit.py`, `planner.py`, `executor.py` | 문서 payload와 preview를 보고 보수적 page-fit plan을 만들고 실행 |
| orchestrator models/tools | `src/hwp_fit_mcp/orchestrator/models.py`, `tools.py` | preview/apply workflow에서 쓰는 계획, 패치, 실행 결과 모델 |
| preview 모델 | `src/hwp_fit_mcp/preview/*` | preview JSON, JSON path get/set, 단위 변환 보조 |

### Rhwp Sidecar 레이어

| 기능 | 구현 위치 | 현재 구현 내용 |
| --- | --- | --- |
| Rust sidecar | `crates/rhwp_layout_cli` | forked `rhwp` 소스를 호출 가능한 CLI로 감싸고 JSON stdout 계약을 유지 |
| upstream source | `third_party/rhwp-layout/rhwp` | 실제 HWPX parser/typesetting/rendering 코드. Python으로 재구현하지 않음 |
| Python adapter | `src/hwp_fit_mcp/rhwp_layer/*` | sidecar 실행, schema validation, HWPUNIT 변환, render context cache 담당 |
| sidecar tests | `tests/rhwp_layer` | sidecar schema, 오류 처리, paragraph/text run 측정 context 검증 |

### CLI 및 실험 도구

| 명령 | 현재 역할 |
| --- | --- |
| `uv run python -m hwp_fit_mcp template extract` | HWPX 템플릿에서 manifest/content schema/style profile 추출 |
| `uv run python -m hwp_fit_mcp template assemble` | JSON 또는 일반보고 Markdown을 HWPX로 조립 |
| `uv run python -m hwp_fit_mcp template table-generate` | Markdown 또는 JSON `TableSpec`에서 HWPX 표 생성 |
| `uv run python -m hwp_fit_mcp template table-width-demo` | measured width와 equal split 표 폭 비교 demo 생성 |
| `uv run python -m hwp_fit_mcp report smoke` | 일반보고 offline/live smoke artifact 생성 |
| `uv run python -m hwp_fit_mcp report estimate-height` | HWPX 높이/원페이지 적합성 추정 |
| `uv run python -m hwp_fit_mcp report measure-rendered` | 조립된 HWPX를 `rhwp`로 측정하고 page/line diagnostics JSON 작성 |
| `uv run python -m hwp_fit_mcp report propose-line-spacing-fit` | 줄간격 축소 proposal JSON 작성 |
| `uv run python -m hwp_fit_mcp report fit-line-spacing` | 줄간격 축소를 적용한 HWPX materialize |
| `uv run python -m hwp_fit_mcp report target-pages` | 일반보고를 생성하고 `rhwp` 측정 기준으로 목표 페이지 수에 맞게 반복 조정 |
| `uv run python -m hwp_fit_mcp report region-police` | 지역경찰 원페이지 보고서 생성 |
| `md-to-hwpx` | Markdown 파일을 HWPX로 변환 |
| `press-release-collect-samples`, `press-release-build-assets` | 보도자료 sample 수집과 구조/few-shot 자산 빌드 |
| `hwp-pretext-api` | FastAPI 기반 로컬 편집 API 실행 |

### 테스트 커버리지

| 영역 | 대표 테스트 |
| --- | --- |
| Adapter/Parser | `tests/adapters`, `tests/parser` |
| Template extraction/assembly | `tests/templates`, `tests/template_engine` |
| Layout/rhwp | `tests/layout`, `tests/rhwp_layer` |
| Generation/rewrite | `tests/generation` |
| Workflow | `tests/workflows` |
| API/editor contract | `tests/api`, `tests/frontend` |
| MCP | `tests/mcp/test_server.py` |
| CLI | `tests/cli` |

### 아직 제품 비전 대비 남은 부분

- VLM 기반 시각 QA 루프는 PRD 범위에는 있으나 현재 제품 경로에는 구현되어 있지 않습니다.
- AI 생성 실패 시 제품 생성 경로에서 sample/mock 결과로 조용히 대체하지 않는 방향으로 구현되어 있으며, offline smoke나 local provider는 개발/명시 선택 경로로 분리합니다.
- `rhwp` sidecar가 없거나 JSON 계약이 깨지거나 target을 찾지 못하면, 제품 경로에서는 조용히 다른 계산식으로 대체하지 않고 명확한 오류와 diagnostics를 남겨야 합니다.

## 핵심 정책

### HWPUNIT 우선

- 내부 계산, IR, schema, `rhwp` 측정 artifact는 기본적으로 `HWPUNIT`를 사용합니다.
- `mm`, `pt`는 CLI, 로그, 사용자 설명 같은 경계면에서만 사용합니다.
- 변수명은 단위를 드러내야 합니다. 예: `width_hwpunit`, `font_size_pt`

### 보정 우선순위

overflow를 다룰 때는 반드시 아래 순서를 우선합니다.

1. 자간 조절
2. 장평 조절
3. 사전 기반 축약
4. LLM 재작성

즉, 구조와 시각 형태를 가장 덜 흔드는 방법부터 시도합니다.

### Template-first

- 일회성 보고서를 하드코딩하지 않습니다.
- 자유형 LLM 초안보다 템플릿과 구조화된 입력을 우선합니다.
- 조립 규칙은 재사용 가능한 패키지 단위로 남깁니다.

## 빠른 시작

Python `3.12.x` 기준입니다.

```bash
uv sync
uv run pytest
```

MCP 서버를 실행합니다.

```bash
uv run python -m hwp_fit_mcp
```

HWPX에서 템플릿 패키지를 추출합니다.

```bash
uv run python -m hwp_fit_mcp template extract \
  --source 보도자료양식.hwpx \
  --template-dir templates/보도자료 \
  --overwrite
```

추출된 템플릿에 구조화된 입력을 조립해 새 HWPX를 생성합니다.

```bash
uv run python -m hwp_fit_mcp template assemble \
  --template-dir templates/보도자료 \
  --payload-file templates/보도자료/sample_input.json \
  --output-path templates/보도자료/sample_output.hwpx
```

Markdown 표나 JSON `TableSpec`에서 직접 HWPX 표를 생성할 때는 아래 CLI를 사용합니다. `--source`를 생략하면 패키지 기본 표 스타일 파일인 `default_table_style.hwpx`를 사용합니다.

```bash
uv run python -m hwp_fit_mcp template table-generate \
  --markdown-file table.md \
  --table-id weekly_report \
  --output-path output/weekly_report.hwpx
```

실제 폭 기반 열 너비와 균등분배를 비교하는 demo 문서는 아래처럼 생성합니다.

```bash
uv run python -m hwp_fit_mcp template table-width-demo \
  --output-path output/dynamic_table_width_demo.hwpx
```

`rhwp` sidecar를 직접 빌드해야 할 때는 아래 명령을 사용합니다.

```bash
cargo build --manifest-path crates/rhwp_layout_cli/Cargo.toml
```

특정 sidecar 바이너리를 쓰려면 `HWP_PRETEXT_RHWP_LAYOUT_CLI=/path/to/rhwp_layout_cli`를 지정합니다. 지정하지 않으면 저장소 안의 기본 후보 경로에서 찾습니다.

조립된 HWPX를 `rhwp`로 측정하는 기본 smoke는 아래처럼 실행할 수 있습니다.

```bash
uv run python -m hwp_fit_mcp report measure-rendered \
  --source templates/주요업무/sample_output.hwpx \
  --output-json output/rhwp_measurement.json
```

실제 HWPX regression manifest는 `tests/fixtures/real_hwpx_regression_manifest.json`에 둡니다. `sample_output.hwpx`나 `sample_input.json`을 의도적으로 갱신했다면 이 manifest와 `tests/rhwp_layer`, `tests/preview`, `tests/template_engine/test_real_hwpx_assembly_regression.py`도 같이 확인해야 합니다.

빠른 로컬 회귀는 아래 두 스위트를 우선 돌립니다.

```bash
uv run pytest tests/rhwp_layer tests/template_engine/test_real_hwpx_assembly_regression.py
```

preview에 `rhwp` render layer가 잘 붙는지 확인하려면 아래 스위트를 추가로 돌립니다.

```bash
uv run pytest tests/preview/test_builder.py -k rhwp
```

## rhwp 기여와 동기화

`hwp-pretext`는 `rhwp`를 Python으로 다시 만드는 프로젝트가 아닙니다. HWPX parser와 조판 동작은 `third_party/rhwp-layout/rhwp`에 두고, 제품 경로는 `crates/rhwp_layout_cli`와 `src/hwp_fit_mcp/rhwp_layer`의 JSON 계약으로만 호출합니다.

`rhwp` 관련 기여는 아래 순서를 지킵니다.

- 조판 규칙 수정은 가능한 한 `third_party/rhwp-layout/rhwp`의 실제 renderer/composer/parser 계층에 둡니다.
- 제품이 필요한 측정값은 `crates/rhwp_layout_cli`에 명시적인 JSON operation과 schema로 노출합니다.
- Python adapter는 sidecar 실행, schema validation, HWPUNIT 변환, 오류 메시지 정규화만 담당합니다.
- `px` 값은 raw diagnostic으로만 남기고, 제품 판단과 schema에는 변환된 `HWPUNIT` 값을 남깁니다.
- sidecar 실패, 빈 page, invalid JSON, target mismatch는 제품 경로에서 명확히 실패시킵니다.

`rhwp` 조판 결과에 영향을 주는 Rust 코드나 sidecar JSON 계약을 바꾼 뒤에는 최소한 아래를 확인합니다.

```bash
cargo check --manifest-path third_party/rhwp-layout/rhwp/Cargo.toml
cargo build --manifest-path crates/rhwp_layout_cli/Cargo.toml
uv run pytest tests/rhwp_layer
```

템플릿 조립이나 preview/apply 결과까지 바뀌는 경우에는 focused pytest나 샘플 조립으로 산출 HWPX까지 확인합니다.

```bash
uv run pytest tests/template_engine/test_real_hwpx_assembly_regression.py
uv run pytest tests/preview/test_builder.py -k rhwp
```

기여 시 특히 피해야 할 것은 다음과 같습니다.

- Python에 별도 `rhwp` clone 또는 renderer를 새로 만드는 것
- `rhwp` 실패를 휴리스틱 계산으로 조용히 대체하는 것
- 특정 fixture나 한 문서만 통과시키는 keyword special-case
- sidecar JSON 계약을 깨는 rename, 단위 변경, 빈 diagnostics 반환

## 템플릿 작성과 CLI 사용

템플릿 작성자는 한글에서 평소처럼 문서를 만들고, AI가 채울 위치에만 placeholder를 넣습니다. 공통 템플릿 엔진 기준 문법은 아래 6가지입니다.

- 단일 필드: `{{제목:보도자료 제목}}`
- 공유 필드: `{{연락처@shared:대표 연락처}}`
- 반복 블록 시작: `{{#보도목록}}`
- 반복 블록 종료: `{{/보도목록}}`
- 블록 내부 필드: `{{뉴스명:기사 제목}}`
- 새 페이지 시작 anchor: `{{!page_break_before}}`

추가 규칙은 아래처럼 고정합니다.

- 설명 없는 필드도 허용: `{{책임자명}}`
- 같은 값을 여러 곳에서 재사용하려면 `@shared`를 붙입니다.
- 반복 블록은 `{{#블록명}}` 와 `{{/블록명}}` 사이의 XML 청크 전체를 복제합니다.
- 블록 내부 field는 plain placeholder로 적고, repeat 여부는 field가 아니라 블록 경계가 결정합니다.
- 글머리표 문맥은 `prefix_text`, `bullet_text`로 style profile에 보존됩니다.
- `{{!page_break_before}}` 는 바로 다음 top-level 문단 또는 표 host 문단을 새 페이지 첫머리에서 시작하게 합니다.
- `{{!page_break_before}}` 는 조립 결과물에서 제거되고, 대상 문단의 `paraPr.breakSetting.pageBreakBefore=1` 로 materialize됩니다.
- `{{!page_break_before}}` 를 repeat marker 바로 앞에 두는 것은 v1에서 지원하지 않습니다.
- `{{!page_break_before}}` 를 연속으로 두거나 section/cell 끝에 dangling 상태로 두면 template extraction 단계에서 실패합니다.

repeat block의 실제 해석 단위는 아래 3가지입니다.

- `body_paragraph`: 표 밖 일반 문단 묶음 반복
- `table_cell`: 같은 셀 `subList` 안 문단 묶음 반복
- `table_row`: 같은 표의 한 `tr` 전체 반복

현재 엔진은 **가장 작은 컨테이너 우선** 규칙으로 해석합니다.

- start/end marker가 같은 셀 안에서 닫히면 `table_cell`
- start/end marker가 같은 row 안 서로 다른 셀에 걸쳐 있으면 `table_row`
- 표 밖에서 닫히면 `body_paragraph`

row-repeat를 쓸 때는 표 머리행은 고정으로 두고, 샘플 body row 하나만 repeat template로 쓰는 것을 권장합니다.

```text
[머리행]
과 | 추진 사항

[샘플 body row]
왼쪽 셀
{{#과목록}}
{{과명:과명}}

오른쪽 셀
{{#업무목록}}
▸{{업무명:업무명}}
{{/업무목록}}
{{/과목록}}
```

빈 배열일 때는 표 머리행은 유지되고 repeat body row만 제거됩니다.

현재 기본 CLI 흐름은 아래 두 단계입니다.

1. 템플릿 카탈로그 추출
2. 구조화 JSON을 HWPX로 조립

보도자료 템플릿을 다시 추출하는 예시는 다음과 같습니다.

```bash
uv run python -m hwp_fit_mcp template extract \
  --source templates/보도자료/template_raw.hwpx \
  --template-dir templates/보도자료 \
  --overwrite
```

이슈 분석 템플릿도 같은 방식으로 template화할 수 있습니다.

```bash
uv run python -m hwp_fit_mcp template extract \
  --source templates/이슈분석/template_raw.hwpx \
  --template-dir templates/이슈분석 \
  --overwrite
```

추출 결과물은 공통으로 아래 4개입니다.

- `template_raw.hwpx`
- `manifest.json`
- `content_schema.json`
- `style_profile.json`

`content_schema.json`은 LLM에 넘길 최소 입력 계약이고, `style_profile.json`은 조립 엔진과 `rhwp` 측정 경로가 참조할 위치/스타일 메타데이터입니다. 공통 입력 계약은 scalar 값과 repeat block의 `list[object]` 조합입니다.

scalar 값은 기본적으로 문자열을 사용합니다.

- 일반 텍스트: `"경찰청 보도자료 제목"`
- 표 셀 이미지: `{"path": "tests/fixtures/table_cell_image/real_fixture.png"}`

현재 이미지 조립은 아래 제약으로 공식 지원합니다.

- 표 셀 placeholder만 지원
- placeholder는 셀 안에서 자기 문단을 단독으로 차지해야 함
- PNG/JPEG만 지원
- 그림은 inline `treatAsChar` + 가운데 정렬 + 비율 유지 `contain` + shrink-only 로 삽입

## 예시 템플릿

### 보도자료

- 템플릿 폴더: `templates/보도자료`
- 입력 예시: `templates/보도자료/sample_input.json`
- 출력 예시: `templates/보도자료/sample_output.hwpx`

조립 예시:

```bash
uv run python -m hwp_fit_mcp template assemble \
  --template-dir templates/보도자료 \
  --payload-file templates/보도자료/sample_input.json \
  --output-path templates/보도자료/sample_output.hwpx
```

### 이슈분석

- 템플릿 폴더: `templates/이슈분석`
- 입력 예시: `templates/이슈분석/sample_input.json`
- 출력 예시: `templates/이슈분석/sample_output.hwpx`

이슈분석 템플릿은 이슈 1건을 객체 1개로 관리합니다. 즉, `뉴스명`, `키워드`, `주요내용`, `부가설명`, `부가내용`, `리스트`를 모두 같은 block id 아래 넣습니다.

```text
□ 경찰 관련 주요 보도
{{#경찰관련보도목록}}
▸{{뉴스명:기사 제목}}
  ◦ <{{키워드:키워드}}> {{주요내용:핵심 내용}}
    ※ {{부가설명:배경 설명}}
   - {{부가내용:추가 설명}}
▸{{리스트:리스트형 요약}}
{{/경찰관련보도목록}}
```

조립 예시:

```bash
uv run python -m hwp_fit_mcp template assemble \
  --template-dir templates/이슈분석 \
  --payload-file templates/이슈분석/sample_input.json \
  --output-path templates/이슈분석/sample_output.hwpx
```

### Row Repeat 사용 예시

주간업무 보고처럼 “과가 추가될 때 row 자체가 늘어나야 하는 표”는 row-repeat를 사용합니다.

입력 예시는 다음처럼 잡습니다.

```json
{
  "과목록": [
    {
      "과명": "미래치안정책",
      "업무목록": [
        { "업무명": "업무 A" },
        { "업무명": "업무 B" }
      ]
    },
    {
      "과명": "데이터정책",
      "업무목록": [
        { "업무명": "업무 C" }
      ]
    }
  ]
}
```

실행 순서는 동일합니다.

```bash
uv run python -m hwp_fit_mcp template extract \
  --source templates/주요업무/template_raw.hwpx \
  --template-dir templates/주요업무 \
  --overwrite
```

```bash
uv run python -m hwp_fit_mcp template assemble \
  --template-dir templates/주요업무 \
  --payload-file templates/주요업무/sample_input.json \
  --output-path templates/주요업무/sample_output.hwpx
```

핵심은 다음처럼 구분해서 쓰는 것입니다.

- 셀 안 bullet만 늘리고 싶다: 같은 셀 안에서 `{{#리스트}} ... {{/리스트}}`
- 과/부서 row 자체를 늘리고 싶다: 같은 row를 가로질러 `{{#과목록}} ... {{/과목록}}`

주요업무 에디터는 저장된 사용자별 이력을 기반으로 빈 메모 추천도 제공합니다. 자세한 설계와 검증 시나리오는 [사용자별 주요업무 이력 추천](docs/project/major-work-history-recommendations.md)을 참고합니다.

### 이슈 분석

- 템플릿 폴더: `templates/이슈분석`
- 원본 초안: `templates/이슈분석/report_4.json`
- 재구성 입력 예시: `sample_input.json`
- 조립 출력 예시: `sample_output.hwpx`

`report_4.json`처럼 LLM 초안이 크고 메타데이터가 많은 경우, 조립 전에 템플릿이 실제로 요구하는 필드만 남긴 `sample_input.json`으로 한 번 더 정규화하는 것이 좋습니다. 예를 들면 `tone`, `quality_meta`, `source_ref`, `run_id` 같은 항목은 템플릿 조립에 직접 쓰이지 않으므로 제거하고, block 배열의 item object에 `뉴스명`, `키워드`, `주요내용`, `부가설명`, `부가내용`, `리스트`만 매핑합니다.

조립 예시:

```bash
uv run python -m hwp_fit_mcp template assemble \
  --template-dir templates/이슈분석 \
  --payload-file templates/이슈분석/sample_input.json \
  --output-path templates/이슈분석/sample_output.hwpx
```

## 디렉터리 가이드

```text
src/hwp_fit_mcp/
  adapters/      # HWPX / 외부 시스템 경계
  analysis/      # 문서 분석, overflow 진단
  cli/           # 콘솔 진입점
  domain/        # IR, schema, typed models
  engine/        # layout 기능 re-export
  generation/    # spacing/rewrite 제안, preview/apply
  jobs/          # 상위 workflow 묶음
  layout/        # 보조 layout 계산, fit solver, legacy 진단
  layout_backends/
  mcp/           # MCP 서버 등록
  rhwp_layer/    # rhwp sidecar adapter와 render context
  telemetry/     # calibration 추적과 리포트
  templates/     # 템플릿 패키지 추출과 모델

crates/
  rhwp_layout_cli/

third_party/
  rhwp-layout/

corpora/
  benchmarks/
  fixtures/
  goldens/

templates/
  보도자료/
```

## 문서와 제품 정의

- [PRD.md](PRD.md)
- [docs/product/prd.md](docs/product/prd.md)
- [docs/project/development-plan.md](docs/project/development-plan.md)
- [AGENTS.md](AGENTS.md)

루트의 [PRD.md](PRD.md)는 현재 제품 비전과 요구사항을 가장 직접적으로 설명하는 문서입니다. 구현 세부 방향은 [docs/project/development-plan.md](docs/project/development-plan.md)를 함께 참고하면 됩니다.

## 한 줄 요약

`hwp-pretext`는 **로컬 환경에서 템플릿 기반 HWPX 문서를 생성하고, 조립된 결과를 `rhwp` sidecar로 측정해 보수적으로 보정하는 문서 자동화 플랫폼**입니다.
