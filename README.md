# write-police-report

Codex의 답변을 경찰·공공기관 일반보고 형식으로 정리하고, 포함된 템플릿과 조립 런타임으로 HWPX 파일을 생성하는 KNP AI Devteam 플러그인입니다.

## 지원 환경

플러그인은 운영체제와 CPU에 맞는 `rhwp_layout_cli`를 자동 선택합니다.

| 운영체제 | CPU |
| --- | --- |
| macOS | Apple Silicon(arm64), Intel(x86_64) |
| Windows | arm64, x86_64 |
| Linux(glibc) | arm64, x86_64 |

Python 3.12와 `lxml`, `Pillow`, `pydantic`, `tzdata`가 필요합니다. Codex Desktop의 번들 Python을 우선 탐색하며, 별도 환경을 사용할 때는 `WRITE_POLICE_REPORT_PYTHON`에 실행 파일 경로를 지정할 수 있습니다.

## 설치

### macOS·Linux

```bash
git clone https://github.com/KNP-AI-DevTeam/write-police-report.git ~/.codex/marketplaces/write-police-report
codex plugin marketplace add ~/.codex/marketplaces/write-police-report
codex plugin add write-police-report@knp-ai-devteam
```

### Windows PowerShell

```powershell
git clone https://github.com/KNP-AI-DevTeam/write-police-report.git "$env:USERPROFILE\.codex\marketplaces\write-police-report"
codex plugin marketplace add "$env:USERPROFILE\.codex\marketplaces\write-police-report"
codex plugin add write-police-report@knp-ai-devteam
```

설치하거나 업데이트한 뒤 새 Codex 작업에서 `$write-police-report`를 사용합니다.

## 사용

```text
$write-police-report를 사용해 다음 내용을 경찰 일반보고 HWPX로 작성해 주세요.
```

스킬은 답변 내용을 먼저 구성한 뒤 보고서 작성 규칙을 적용하고, 새 HWPX 파일을 조립·검증하여 결과로 반환합니다.

## 저장소 구성

- `.agents/plugins/marketplace.json`: KNP AI Devteam 마켓플레이스 항목
- `plugins/write-police-report/.codex-plugin/plugin.json`: 플러그인 매니페스트
- `plugins/write-police-report/skills/write-police-report`: 스킬, 템플릿, 조립 코드, 플랫폼별 실행 파일
- `native`: 플랫폼별 `rhwp_layout_cli` 재현 빌드 소스
- `.github/workflows`: 네이티브 빌드와 운영체제별 HWPX 스모크 테스트

## 직접 검증

```bash
python3 -m unittest discover -s tests -v
python3 ~/.codex/skills/.system/skill-creator/scripts/quick_validate.py \
  plugins/write-police-report/skills/write-police-report
python3 ~/.codex/skills/.system/plugin-creator/scripts/validate_plugin.py \
  plugins/write-police-report
```

제3자 구성요소와 라이선스는 [`plugins/write-police-report/THIRD_PARTY_NOTICES.md`](plugins/write-police-report/THIRD_PARTY_NOTICES.md)에서 확인할 수 있습니다.
