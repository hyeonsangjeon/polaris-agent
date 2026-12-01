# Polaris Agent 한국어 안내

![kill -9 강제 종료 후 SQLite WAL 자동 복구 및 승인 게이트 데모](../assets/crash-recovery-demo.gif)

*[`scripts/demo/record_crash_recovery_demo.py`](../../scripts/demo/record_crash_recovery_demo.py)로 실제 녹화: 데몬 `kill -9` 강제 종료 → 커밋된 단계 재실행 없는 SQLite WAL 자동 복구 및 실패-닫힘(fail-closed) CLI/Telegram 승인 게이트.*

Polaris Agent는 프로세스 종료·절전·재부팅 이후에도 **복구 판단을 기록하고
검사할 수 있게 하는 로컬 우선 에이전트 런타임**입니다. Python CLI
`polaris`, 데몬 `polarisd`, 독립적인 Tauri macOS 운영 콘솔을 제공하며,
분석·크래시 리포트·사용 핑을 어디에도 보내지 않는 **무텔레메트리(Zero
telemetry)** 설계를 유지합니다.

> **v0.3 베타:** 먼저 일회성 작업 공간에서 검증하세요. 임의의 외부 부작용에
> 대한 exactly-once를 보장하지 않습니다. 실행 여부를 확인할 수 없는 셸·외부
> MCP·원격 부작용은 자동 재시도하지 않고 `uncertain` 상태로 멈춰 운영자 승인을
> 기다립니다.

[English README](../../README.md) ·
[내구성 계약](../durability.md) ·
[보안 모델](../security.md)

## 제공 모드

- **single**: 모델과 도구를 사용하는 단일 내구성 실행
- **fan-out**: Polaris K-worker 엔진이 여러 Ollama 역할을 병렬 실행한 뒤
  검증·종합하며, 이견과 근거 산출물을 보존
- **foundry-router**: Microsoft Foundry의 `model-router` 배포를 Responses
  API로 호출하는 얇은 전략. 실제 하위 모델 선택/장애 조치는 Foundry가
  담당하며 Polaris는 `response.model`, 저널, 예산, 근거, 재생을 기록

## 3분 Ollama 빠른 시작

Python 3.11+, uv, Ollama가 필요합니다.

```bash
git clone https://github.com/hyeonsangjeon/polaris-agent.git
cd polaris-agent
uv sync --dev
ollama pull llama3.2
uv run polaris setup --root "$PWD"
```

첫 번째 터미널에서 데몬을 계속 실행합니다.

```bash
uv run polarisd
```

이 터미널을 닫으면 데몬도 종료됩니다. macOS launchd를 쓰려면
`uv run polaris daemon install` 후 `uv run polaris daemon start`를
실행합니다.

두 번째 터미널:

```bash
uv run polaris doctor
uv run polaris run "README.md의 핵심을 요약해 줘." \
  --provider ollama --call-limit 8 --token-limit 12000 --wait
uv run polaris runs
```

기본 설정은 `llama3.2`, `http://127.0.0.1:11434`, 데몬
`127.0.0.1:8765`입니다. 읽기 전용 도구는 자동 승인되지만 파일 쓰기와
셸 명령은 기본적으로 일시 정지됩니다. 운영 콘솔 또는
`GET /v1/runs/{run_id}/approvals?pending=true`에서 인자를 확인한 뒤:

```bash
uv run polaris runs --status paused
uv run polaris approve APPROVAL_ID --reason "경로와 명령을 검토함"
# 거부:
uv run polaris deny APPROVAL_ID --reason "허용 범위 밖"
```

`--wait`로 기다리는 CLI는 승인 대기 중에도 연결된 상태이므로 다른
터미널이나 운영 콘솔에서 결정해야 합니다.

## 로컬 fan-out

```bash
uv run polaris run "이 저장소의 복구 위험을 역할별로 검토해 줘." \
  --mode fan-out \
  --worker ollama:recovery \
  --worker ollama:security \
  --worker ollama:operations \
  --verifier ollama \
  --synthesizer ollama \
  --call-limit 24 --token-limit 32000 --wait
```

Ollama가 fan-out을 제공한다고 주장하지 않습니다. 작업 동시성, 고정 예산
배분, 검증·종합 단계는 Polaris 엔진이 담당합니다.

## 중단 후 복구와 재생

실행 중 데몬을 종료한 뒤 다시 `uv run polarisd`로 시작하면 만료된 lease의
복구 가능한 작업만 이어갑니다. 커밋된 단계는 다시 실행하지 않고, 활성
lease는 빼앗지 않으며, 불명확한 opaque 부작용은 승인을 기다립니다.

```bash
uv run polaris resume RUN_ID
uv run polaris replay RUN_ID
```

`replay`는 기록된 결과와 해시 산출물을 읽을 뿐 모델/도구를 다시 호출하지
않습니다. 새 실행은 비용과 부작용이 생길 수 있는 rerun입니다.

## Ollama / Apple Silicon MLX 루프백 프리셋 & 벤치마크 하네스

Ollama와 Apple Silicon `mlx_lm.server`용 내장 루프백 프리셋을 조회하고 바로
설정할 수 있습니다.

```bash
uv run polaris presets
uv run polaris setup --preset mlx-qwen2.5-7b --root "$PWD"
```

- **`mlx_local` 루프백 전용 정책:** 비루프백 URL, 자격 증명 포함 URL,
  쿼리/프래그먼트는 생성 시점에 실패-닫힘으로 거부하며 `trust_env=False`로
  프록시 환경변수 우회를 차단합니다. `polaris doctor`는 `/v1/models`로 서버와
  모델 가용성을 확인합니다.
- **추정치·가공 수치 없음:** 이 저장소에는 가공되거나 추정된 tok/s·지연
  시간·메모리 수치를 싣지 않습니다. 실제 Apple Silicon 성능은
  [`scripts/benchmarks/bench_local_llm.py`](../../scripts/benchmarks/bench_local_llm.py)로
  로컬 장비에서 직접 측정하세요(`--mock-server`는 실제 모델 성능이 아닌 CI
  하네스 회귀 검증 전용).

자세한 프리셋 표와 실행 방법은
[Ollama & Apple Silicon MLX 프리셋·벤치마크 가이드](../providers/mlx-benchmark.md)를
참고하세요.

## 실패-닫힘 stdio MCP 브리지 & `SKILL.md` 예약 실행

Polaris v0.3은 외부 stdio MCP 도구와 파일 기반 `SKILL.md` 워크플로를 동일한
SQLite 저널과 승인 경계 안에서 실행합니다.

- **stdio MCP 브리지 (`polaris mcp serve`):** 설정된 루트 범위의 Polaris 도구를
  stdio로 노출하며 승인 결정 노출은 `--allow-approvals`를 명시하기 전까지
  비활성화됩니다. `mcp.servers`로 연결한 외부 stdio MCP 서버는 명시적 환경변수
  allowlist만 전달받고, 가져온 모든 외부 도구는 기본 `opaque_side_effect`로
  분류되어 운영자 승인 없이 실행되지 않습니다.
- **`SKILL.md` 워크플로:** 표준 라이브러리 전용 프런트매터 파서(PyYAML
  불필요), 실패-닫힘 `ThreatScanner` 위협 스캔, 예약 실행 전 원본 바이트
  SHA-256 핀 검증, 권한 확장을 막는 narrow-only `allowed_tools` 축소를
  적용합니다.

```bash
uv run polaris mcp serve
uv run polaris skills list --root examples/skills
uv run polaris skills inspect examples/skills/daily-repo-audit/SKILL.md
uv run polaris skills run examples/skills/daily-repo-audit/SKILL.md
uv run polaris skills schedule examples/skills/daily-repo-audit/SKILL.md
```

자세한 명세는 [MCP 브리지 & SKILL.md 가이드](../mcp-and-skills.md)와
[`examples/skills/daily-repo-audit/SKILL.md`](../../examples/skills/daily-repo-audit/SKILL.md)를
참고하세요.

## 60초 NAS `docker compose up` & 무텔레메트리

단일 스크립트로 로컬 상태 디렉터리, 예제 설정, `0600` Bearer 토큰, 빈 `0600`
시크릿 파일을 초기화한 뒤 읽기 전용 비특권 컨테이너로 실행합니다.

```bash
./deploy/docker/init-nas.sh
docker compose -f compose.yaml -f deploy/docker/compose.secrets.yaml up -d
curl -fsS http://127.0.0.1:8765/health
```

- **무텔레메트리(Zero telemetry):** 분석 데이터, 크래시 리포트, 사용 핑을
  외부로 전혀 전송하지 않습니다.
- **로컬 SQLite 유지:** `.polaris-data`(`journal.sqlite3`)는 반드시 로컬
  호스트/컨테이너 스토리지에 두고 SMB/NFS에 올리지 마세요. NAS 공유는 암호화
  백업 및 내보내기용 `/exports`에만 마운트합니다. Linux NAS에서는 `up -d` 전에
  `POLARIS_UID=$(id -u)`와 `POLARIS_GID=$(id -g)`를 설정하세요.

스크립트와 상세 옵션은 [`deploy/docker/init-nas.sh`](../../deploy/docker/init-nas.sh)와
[Docker 및 NAS 배포 가이드](../../deploy/docker/README.md)를 참고하세요.

## 다음 문서

- [Ollama 설정, context/tool probe, 오프라인 프로필](../providers/ollama.md)
- [Ollama & Apple Silicon MLX 프리셋·벤치마크 가이드](../providers/mlx-benchmark.md)
- [MCP 브리지 & SKILL.md 워크플로](../mcp-and-skills.md)
- [Foundry Model Router 설정](../providers/foundry-model-router.md)
- [Docker 및 NAS 배포 가이드](../../deploy/docker/README.md)
- [아키텍처](../architecture.md)
- [기여 방법](../../CONTRIBUTING.md)
