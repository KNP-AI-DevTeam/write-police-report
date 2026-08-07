# write-police-report

경찰·공공기관 일반보고 본문을 구조화하고, 포함된 일반보고 템플릿과 조립 런타임으로 HWPX 파일을 생성하는 Codex 스킬입니다.

## 주요 기능

- 사용자 자료를 공공문서 문체의 파서 친화적 Markdown으로 재구성
- `□`, `◦`, `-`, `▸`, `※`, 표 구조 검증
- 부서명·작성일자·제목을 일반보고 HWPX 템플릿에 반영
- HWPX 패키지 유효성 및 조판 경고 확인

## 설치

저장소를 Codex 스킬 경로에 복제합니다.

```bash
git clone <repository-url> ~/.codex/skills/write-police-report
```

## 사용

Codex에서 `$write-police-report`를 호출하거나 경찰·공공기관 보고서를 HWPX로 작성해 달라고 요청합니다.

직접 조립할 때는 다음 명령을 사용합니다.

```bash
cd ~/.codex/skills/write-police-report
python3 scripts/assemble_report.py \
  --markdown-file /absolute/path/report.md \
  --title "보고서 제목" \
  --department "부서명" \
  --output-path /absolute/path/report.hwpx
```

현재 포함된 `rhwp_layout_cli`는 macOS arm64용입니다. Python 3.12와 `lxml`, `numpy`, `Pillow`, `pydantic`이 설치되어 있어야 하며, 필요하면 `WRITE_POLICE_REPORT_PYTHON`으로 호환 Python 경로를 지정할 수 있습니다.

## 저장소 구성

- `SKILL.md`: 스킬 동작 지침
- `scripts/`: 문서 조립 및 검증 진입점
- `references/`: 작성·검증 기준
- `assets/runtime/templates/일반보고`: 일반보고 템플릿과 스키마
- `assets/runtime/src/hwp_fit_mcp`: HWPX 조립 런타임
- `assets/runtime/bin/rhwp_layout_cli`: 조판 측정 도구
- `THIRD_PARTY_NOTICES.md`: 번들 실행 파일의 주요 제3자 라이선스 고지

실행 중 생성되는 문서와 세션 DB는 저장소에 포함하지 않습니다.
