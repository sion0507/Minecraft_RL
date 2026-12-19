## Agent skills

### Issue tracker

Issues and specs are tracked in GitHub Issues for `sion0507/Minecraft_RL`.
See `docs/agents/issue-tracker.md`.

### Domain docs

Single-context layout: root `GLOSSARY.md` and `docs/adr/`.
See `docs/agents/domain.md`.

## 스택

- Python + uv: 모델 추론, PPO 학습, 평가, `mc-diamond` CLI.
- Node.js + Mineflayer: Minecraft 연결, 제한 관측, 후보·매크로 실행.
- Minecraft Java Edition 1.16.5, Survival/Peaceful; 서버·클라이언트 정지는 실제 검증한다.
- A/B/J/S 계획기: 동일한 최종 `Qwen/Qwen2.5-7B-Instruct` 가중치·설정, 초기 4비트 추론. 기본은 공개 가중치 고정; 조건부 학습은 `PLAN.md` §5.6을 따른다.
- 행동 모델: `C-Tianyu/NanoJev` (`unified-games-v1`); Choice 및 local/full 가치 헤드만 학습.
- J: OpenRouter alpha decisions API의 기존 Jev; 실제 ID·응답·과금을 확인해 고정.
- F: 고정 DeepSeek V4.1 Flash 계획기(OpenRouter `deepseek/deepseek-v4.1-flash-1017`, 2026-11-17 사용자 결정으로 Astra 대체) + J와 동일한 Jev/설정의 핵심 참조 시스템; 추가 시간·비용을 본 학습 전에 우선 확인한다.
- S: 동일 최종 7B + 별도 규칙 기반 행동 선택기. PLAN §6.5의 공통 입력/후보 ID 계약과 고정 규칙을 따른다.
- 기본 장비: RTX 5070 Ti 16GB, RAM 32GB. Python/Node/Java/CUDA 버전은 설치 때 확인한다.

## 로컬 환경 설치 및 사용자 승인

- 구현에 필요한 시스템 패키지, Minecraft 서버, AI 모델 가중치, Python/Node.js/CUDA 의존성은 가능한 범위에서 에이전트가 직접 설치·설정하고 실제 작동까지 검증한다.
- sudo 권한, 라이선스 동의, API 키, 계정 인증, 유료 결제 등 사용자 개입이나 승인이 필요한 경우 임의로 진행하지 않고 사용자에게 요청한다.
- 설치·실행·검증 실패를 완료로 표시하지 않으며, 원인과 필요한 사용자 조치를 기록한다.

## 설치·실행·검사 명령

현재 doctor·smoke-episode·prepare-world·verify-clock·diagnose-g4·diagnose-initial·benchmark·budget·freeze-experiment·train·pytest·mypy와 Python/Node 패키지 설정을 구현했다. 기본 모의 검사는 configs/pilot.yaml, 기본 실제 Minecraft 검사는 configs/minecraft.yaml을 사용한다. 목재 파일럿 설정은 README.md의 목재 파일럿 절을 따른다. 서버 설치·snapshot 준비는 README.md의 실제 Minecraft 실행 절을 따른다. 아래 나머지 후속 실험 명령은 각 기능 구현 후 사용한다.
설치·실행 계약은 `PLAN.md` §14, 검사 도구는 아래 개발 명령을 설정할 때 의존성을 명시한다.
모든 명령은 저장소 루트에서 실행한다.

```bash
uv sync
npm --prefix bridge ci
uv run mc-diamond doctor --config configs/pilot.yaml
uv run mc-diamond smoke-episode --config configs/pilot.yaml
uv run mc-diamond verify-clock --config configs/minecraft.yaml
uv run mc-diamond audit-information --config configs/minecraft.yaml
uv run mc-diamond smoke-macros --config configs/pilot.yaml
uv run mc-diamond smoke-planner --config configs/pilot.yaml
uv run mc-diamond smoke-model --config configs/pilot.yaml
uv run mc-diamond smoke-jev --config configs/pilot.yaml
uv run mc-diamond pilot-wood --config configs/wood_pilot.yaml
uv run mc-diamond diagnose-g4 --phase pretrain --config configs/g4_pretrain.yaml --output runs/issue-16/pre-g4
uv run mc-diamond diagnose-initial --groups A,J --config configs/initial_diagnostic.yaml --output runs/issue-16/initial
uv run mc-diamond benchmark --config configs/experiment.yaml --output runs/issue-20/benchmark
uv run mc-diamond budget --config configs/experiment.yaml
uv run mc-diamond freeze-experiment --config configs/experiment.yaml
uv run mc-diamond train --config configs/curriculum.yaml --lock configs/experiment_lock.json --output runs/issue-21/main
uv run mc-diamond compare-checkpoints --lock configs/experiment_lock.json
uv run mc-diamond evaluate --groups A,B,J,F --task C4 --lock configs/experiment_lock.json
uv run mc-diamond evaluate --groups A,B --task G4 --lock configs/experiment_lock.json
uv run mc-diamond evaluate --groups S --task C4 --lock configs/experiment_lock.json
uv run mc-diamond analyze --runs runs --output artifacts --lock configs/experiment_lock.json
uv run pytest
uv run mypy .
```

`pytest`/`mypy` 의존성은 pyproject.toml의 dev 그룹이다. 실행 불가·미실행은 그대로 보고한다.

## 폴더 구조

- 현재: 기준 문서, `PROGRESS.md`, `src/mc_diamond/`, `configs/pilot.yaml`, `fixtures/`, `tests/`, `bridge/` 패키지 설정.
- `CONTEXT.md`가 있으면 작업 맥락을 읽고, 관련 `docs/adr/`가 있으면 결정을 따른다.
- 예정 `configs/`: base/pilot/experiment/goals/curriculum 설정 및 `experiment_lock.json`.
- 예정 `bridge/`: JSONL RPC, world/reset, clock/pause, 제한 관측, 매크로.
- 예정 Python 패키지(경로 미정): schema/env/rpc, 목표·후보, 모델·selector, PPO, 평가·CLI.
- 예정 `prompts/`: 공통 계획기·행동 선택 프롬프트; `tests/`: 공개 실행 흐름 검증.
- 예정 `third_party/README.md`: 출처·revision·허용 근거·자체 구현/재사용 구분.
- 예정 `runs/`, `artifacts/`, `checkpoints/`, `worlds/`: 실행 산출물; 대용량은 Git 제외.
- 기존 구현이 생기면 역할에 대응시키고 위 이름으로 강제 재구성하지 않는다.

## 규칙

- 구현 전 [스펙 이슈 #1](https://github.com/sion0507/Minecraft_RL/issues/1)의 본문·댓글과 관련 `PLAN.md` 절을 읽는다.
- 용어는 `GLOSSARY.md`를 따른다. ADR과 충돌하면 번호·이유를 명시한다.
- 구현 선택은 `DECISIONS.md`, 실제 실행 결과·실패·다음 작업은 `PROGRESS.md`에 기록한다.
- 기존 사용자 파일·Git 이력을 보존하고 기존 도구·표준 라이브러리·허용된 의존성을 우선한다.
- 테스트는 공개 CLI의 reset→관측→목표→후보→선택→실행→보상→학습/평가→요약 흐름을 검증한다.
- 최소 모의 backend와 짧은 수치 예제를 사용하고, 실제 물리·모델·과금은 실제 진단으로 확인한다.
- A/B/J/F/S는 공통 관측·지식 조회·목표·후보·실행·검증·복구·시간 규칙을 사용한다. BC는 제외한다. A↔B는 행동 PPO 효과, B↔J는 동일 7B에서 모델 비교, J↔F는 동일 Jev에서 계획기 비교, B↔F는 전체 시스템 비교다.
- 핵심 최종 평가는 기존 C4 17+F 5+G4 6=28회다. 사전 축소 시 A/B/J/F 주 평가 모두 각 3회로 총 20회이며 G4 6회를 유지한다. F 불가이면 예정 슬롯 미실행과 연구 질문 미검증을 명시한다. 별도 S C4 결정적 1회를 필수 진단으로 더해 총 29회/축소 21회이며 핵심/G4/S 결과·분모를 분리한다. S는 학습/G4를 추가하지 않고 1회로 통계적 우월성·일반적 신경망 대체를 주장하지 않는다.
- 계획기 문제는 진단→지식·입력·검증·재계획 보완→공통 6상태 DeepSeek V4.1 Flash 비교(#17 4차에서 수행)→§5.6의 여섯 조건 검토 순으로 대응한다. 7B 학습은 최후의 별도 제안이며 분석·비용 보고와 사용자 명시적 승인 후에만 실행한다. 실행 시 행동 PPO 전에 완료·검증하고 A/B/J/S 최종 7B를 동일하게 고정한다.
- S 구현은 T08, 슬롯 연결은 T12(기반을 먼저 구현하고 T08 이후 lock 전 연결), 규칙/hash·동률·실패 처리·선택/7B 계획 호출/GPU/PC 예산 고정은 T19, 최종 C4 1회는 T22, 별도 보고는 T24에서 담당한다. 규칙 복구/매크로 실행과 구분하고 B/J/F 결과를 보고 규칙을 조정하지 않는다.
- 본 학습은 B 1회, local/full 각 15,000결정이다. 필수 G4를 유지하고 추가 실험은 자동 실행하지 않는다.
- 본 학습 전 모델 revision/hash, snapshot, 난수, 설정, 시계·평가 방식과 예산을 lock에 고정한다.
- 정책·계획기·후보·경로·중단 판단은 같은 제한 관측을 사용한다. 숨은 광석/위험·시드·전체 청크·관리자 정보는 차단한다.
- 성공은 자연 다이아 광석의 적절한 도구 직접 파괴와 해당 드롭 획득으로 판정한다.
- RPC stdout은 JSONL 전용, 진단은 stderr다. 관리자 reset/freeze와 정책 step 권한을 분리한다.
- 후보는 최대 16개, 종류별 자리 배분(PLAN §5.2); 수집 당시 ID·내용·순서·마스크를 저장해 PPO에 사용한다.
- 단일 후보·무효·취소·fallback·critic-only 경험은 actor 학습에서 제외하고 시간·비용은 보존한다.
- 정지 실패는 먼저 수정한다. 실시간 대안은 본 학습 전 공통 검증·예산 확인 후 적용한다.
- 복구는 원자 저장한 에피소드 경계로 되돌린다. reset 게임과 중간 ledger를 섞지 않고 폐기 경험·시간·비용을 기록한다.
- 평가는 예정 슬롯 분모를 유지한다. 서버 오류만 같은 snapshot/RNG로 최대 1회 재시도하고 모든 시도를 기록한다.
- Jev 총 모델 API 비용은 J/F·진단·실패·재시도 포함 US$10 이내다(2026-11-10 사용자 결정, 이전 US$5). 모든 Jev 요청은 `~/.local/share/mc-diamond/jev_ledger.jsonl`에 남긴다. F의 DeepSeek V4.1 Flash 계획기 요청도 같은 ledger에 남기고 이 US$10 안에서 쓴다(2026-11-17). F 추가 시간/GPU/PC 점유는 별도 산정한다. S 추가 비용·7B 계획 호출·PC 점유도 사전 예산에 포함한다. 평가 실제 경과 상한과 180 PC시간 예산은 2026-12-20 사용자 결정으로 없앴다(과제 활성 틱 상한·US$10은 유지). 비밀키는 Git·문서·로그·lock에서 제외한다.
- 외부 코드·프롬프트는 명시적 허용 범위에서만 재사용하고 출처를 기록한다.
- 로봇 계층 구조는 연구 동기/후속 방향이다. 현재 로컬 7B·고수준 매크로 선택 정책의 결과를 실제 로봇/온디바이스·클라우드 분산·CPU 실시간/특정 로봇 하드웨어 검증으로 주장하지 않는다. 관련 실험은 추가하지 않는다.
- 미실행·mock 결과를 실제 검증으로 표시하지 않는다. 고정 환경 적응과 새로운 월드 일반화를 구분한다.
