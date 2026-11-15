# #16 [T15] 사전 G4와 초기 A/J 단축 진단 결과 (2026-11-15)

모두 실제 Minecraft(정지 인증 `pause_verified=true`, `clock_mode=paused`)와 공개 NanoJev 초기 actor, 실제 Qwen2.5-7B(4비트), 실제 Jev API로 실행한 개발 진단이다. 최종 평가 슬롯이 아니고 A/J 우열을 판정하지 않는다. 고정 규칙은 DECISIONS 2026-11-15 #16 절(실행 전 기록)이다. 원시 자료는 Git 제외 `runs/issue-16/`에 있다.

## 실행

| 실행 | 명령 | 결과 |
|---|---|---|
| 사전 G4 2회 | `mc-diamond diagnose-g4 --phase pretrain --config configs/g4_pretrain.yaml --output runs/issue-16/pre-g4` | exit 0, 12:14–12:25 KST |
| A/J 단축 C4·6상태 | `mc-diamond diagnose-initial --groups A,J --config configs/initial_diagnostic.yaml --output runs/issue-16/initial` | exit 0, 12:25–12:55 KST |

코드 기준 main `956a6be`에 이 브랜치의 미커밋 변경(`runs/issue-16/working.diff`)을 더한 상태다. 실행 뒤 보상 연결 재생의 집계 방식을 고쳤고(아래 "보상 연결") 수정된 재생은 `runs/issue-16/rewards-replay.json`에 있다. 게임은 다시 실행하지 않았다.

**초기 actor:** 두 진단 모두 Choice head가 공개 `best.safetensors`와 같다(hash `28a79dd9…`, 전후 동일). critic head는 load 때 무작위로 초기화되는데 이번 두 실행은 seed를 주지 않아 서로 다르다. 후보 선택에는 쓰이지 않고 A 6상태의 `values` 값에만 영향을 준다. 이후 실행은 `model.seed`로 고정되도록 고쳤다(이번 실행에는 반영되지 않음). 실행 중 학습은 없었다(전후 전체 hash 동일).

## 사전 G4 (PLAN §7.2)

G4 snapshot(-146,12,96, 철 곡괭이), 목표 `mine_diamond` 고정, 7B 호출 0, 활성 3,600틱, sampling seed 16000/16001.

| | 1회 | 2회 |
|---|---|---|
| 종료 | 3,600틱 소진, 실제 324초 | 3,600틱 소진, 실제 341초 |
| 결정(복수 후보/단일) | 37 (34/3) | 45 (41/4) |
| 평균 후보 수 | 8.8 | 8.4 |
| 고른 종류 | tunnel 9, stair_down 8, move 7, 장비 5, pillar 4, stair_up 4 | tunnel 14, stair_down 11, move 9, 장비 4, pillar 4, stair_up 3 |
| 이동 거리·굴착 | 200m, dig 2,314틱 | 214m, dig 2,150틱 |
| y 범위 | 5–17 | 5–14 |
| 캔 것 | 돌 175, 화강암 31, 섬록암 12, 석탄 4, 레드스톤 1, 청금석 2 | 돌 134, 섬록암 36, 화강암 19, **철광석 7**(관리자 기록 natural 7) |
| 다이아 광석 관측 | 0결정 | 0결정 |
| 중단(정지 이유) | `cell_unobserved` 2, `distance_limit` 4 | `cell_unobserved` 5, `unsafe_floor` 1, `observed_hazard` 1, `distance_limit` 4 |

- 관측 갱신·터널/계단/이동/쌓기 선택·도구 재장착·위험 정지·reset이 실제로 이어졌다. 오류·무효·취소는 0이다. 다이아 성공은 요구하지 않았고 0이다.
- 초기 actor는 거의 균등하게 고른다(선택 후보 확률 ≈ 1/k). 위로 계단·쌓기도 자주 골라 안전 구역(y 5–12) 밖 y 13–17로도 나갔다.
- **후보·실행기 결함(미수정):** 다음 칸이 관측되지 않은 tunnel 후보가 1틱 만에 `cell_unobserved`로 멈춘 뒤 같은 후보가 다시 제시되어 다시 골라졌다(1회 #31–32, 2회 #29–30·#36–37). 이 정지는 `stopped` 사건만 있고 `failed` 사건이 없어 재계획 trigger·S의 실패 기억·재시도 상태 규칙이 보지 못한다. 수정하려면 bridge 변경으로 시계 인증을 다시 해야 하므로 이번에는 기록만 한다.
  - **후속(2026-11-16, #64):** 생성기가 가려진 첫 칸 cut을 내지 않고(PR #65), bridge가 `cell_unobserved` 정지에 `failed`를 남긴다(새 시계 fingerprint `5b14eaa5…930e`). 위 기록은 수정 전 상태다.
- `drop_count_mismatch`/`drop_gone_uncollected` 진단(기존에 알려진 것)이 stderr에 남았다.

## A/J 단축 C4 (PLAN §7.3)

C4 snapshot, 공통 7B 계획기·후보, 활성 6,000틱, A=초기 NanoJev sampling(16100), J=Jev sampling(16100).

| | A | J |
|---|---|---|
| 종료 | 6,000틱 소진, 실제 843초 | 6,000틱 소진, 실제 665초 |
| 선택 요청 | 92 (복수 후보 92) | 90 (복수 80, 단일 10) |
| 목표 결정 | 66 | 45 |
| 목표 출처 | 규칙 복구 66 | 규칙 복구 40, 재생성 4, 계획기 1 |
| 최초 오류 | 66/66 (precondition 66) | 44/45 (precondition 34, invalid_format 5, already_satisfied 5) |
| 재생성 오류 | 66/66 (precondition) | 40/44 (precondition 34, already_satisfied 5, invalid_format 1) |
| 직접 진행 | 없음(최고 단계 0) | 자작나무 원목 16(최고 단계 1), 제작 없음 |
| 선택 지연 | 평균 2.20초/결정(합 202초) | 평균 0.61초/결정(합 55초, API) |
| 7B 호출 | 132회, 평균 1.11초 | 89회, 평균 1.16초 |
| Jev 비용 | 0 | US$0.0251, fallback 0 |

### 계획기 오류(원문 확인)

- **빈 인벤토리:** 7B는 매번 `{"kind":"collect","target":"cobblestone"}`를 냈고(곡괭이 없음 → precondition), 오류 피드백 뒤에는 `craft stone_pickaxe`를 냈다(재료 없음 → precondition). A의 66결정이 전부 이 두 응답이고, A 관측 92개 중 85개에 원목이 보였는데도 원목 수집을 한 번도 제시하지 않았다. J 첫 결정들도 같다.
- **원목 보유 뒤:** 원목 16개를 들고도 `collect birch_log 16`을 반복했다(already_satisfied). 판자·작업대·나무 곡괭이로 넘어가지 않았다. `mine_diamond`(곡괭이 없음), `explore quantity 16`, `kind: birch_log`(형식) 오류도 있었다.
- **분류:** 계획기의 제작·채굴 지식(도구 전제조건, 체인 시작점)과 목표 순서 문제가 주된 병목이다. 같은 실패가 고쳐지지 않고 반복됐고 재생성 피드백을 반영하지 못했다. 목표가 유효했던 구간(J의 원목 수집 3목표)에서는 후보·실행이 원목 16개를 실제로 얻었다. 규칙 복구 `explore`는 이동 후보만 주므로 그 목표로는 수집 진행이 없다. 실행기 오류·무효·취소는 두 실행 모두 0이다. 행동 선택(A/J)이 진행을 막았다는 근거는 이번 자료에 없다. 진행이 갈린 것은 7B가 J 실행 중 한 번 유효한 원목 목표를 냈기 때문이며 A/J 차이로 해석하지 않는다.
- 같은 오류 응답의 반복 횟수(최초+재생성 요청, `runs/issue-16/planner-repeats.json`): A는 조약돌 precondition 88회·돌 곡괭이 44회, J는 조약돌 33회·돌 곡괭이 27회·원목 16개 already_satisfied 7회다. `repeated_unfinished`는 규칙 복구 explore가 매번 "완료"되므로 이 반복을 잡지 못한다. 관측-목표 불일치(원목이 보이는데 조약돌 요구)는 코드 지표가 없고 위 원문 확인으로만 기록한다.
- #51 E의 7B 고정 상태 진단(곡괭이 전 상태 모두 조약돌 직접 요구)과 같은 양상이다. §5.6 1단계(초기 진단) 결과로 #17(§5.5 지식 조회·입력·검증·재계획 보완)에 넘긴다. **계획기 학습은 시작하지 않는다.**

## 공통 6상태

### 행동 선택 6상태 (`runs/issue-16/initial/action_states.json`)

| 상황 | 출처 | 후보 | A argmax | J 선택(sampling) |
|---|---|---|---|---|
| 초기 자원 | G1 reset, 원목 4 | 이동 11 | 동쪽 16칸 걷기(0.117) | 북동 걷기(분포 최대는 보이는 원목 쪽 걷기 0.68) |
| 제작 | 미확보 | — | — | — |
| 철 확보 | G2 reset, 철광석 3 | 16 | 1칸 계단(0.079) | 4칸 계단(0.20) |
| 하강 | G3 reset | 13 | 4칸 계단(0.088) | 1칸 계단(0.17; 분포 최대 1칸 남쪽 0.39) |
| 탐색 | G4 reset | 12 | 4칸 계단(0.103) | 터널 서쪽(0.16) |
| 재시도 | 미확보 | — | — | — |

- 같은 관측·목표·후보·실패 목록을 A와 J에 줬다. A는 거의 균등(최대 0.08–0.12), J는 더 뾰족하다(초기 자원에서 보이는 원목 쪽 걷기 0.68). 이 차이는 통과 기준이 아니다.
- **미확보 2개:** 제작은 두 C4 trace에 `craft` 목표 결정이 없어서(계획기 오류로 제작 목표가 채택되지 않음), 재시도는 네 trace 어디에도 `failed` 사건이 없어서(위 `cell_unobserved` 결함) 고정 규칙에 맞는 결정이 없었다. 만들어 넣지 않았다. 사전 G4의 반복 정지 상태는 사건 기준으로는 재시도에 해당하지 않는다.

### 계획기 6상태 (#17용, `runs/issue-16/initial/planner_states.json`)

| 상황 | 출처 | 상태 |
|---|---|---|
| 초기 자원 | A C4 결정 1(`episode_start`, 빈 인벤토리) | 확보: 조약돌→돌 곡괭이 precondition 두 번, 규칙 복구 |
| 제작 | J C4 결정 19(원목 1 보유) | 확보: 원목 1개 already_satisfied → 재생성 원목 15 채택 |
| 철 확보·하강·탐색·재계획 | — | 미확보(5분 실행에서 도달 못 함, 재계획 trigger 0회) |

각 상태에는 허용 관측(기억 포함)·trigger·직전 목표 결과·계획기 입력 메시지·prompt hash·실제 7B 응답/오류를 저장했다. 이 이슈에서는 실행을 더 늘리지 않았다. 나머지 4개를 어디서 얻을지는 #17에서 정한다.

## 보상 연결 (사건 → 목표 완료 → 보상)

학습과 같은 GoalRegistry 완료 규칙과 `RewardLedger(tick_cost=1/1200)`를 실제 trace에 다시 돌렸다. 실제 로그의 재생이며 실행 중 학습 보상이 아니다.

| trace | 목적 | 완료 → 보상 | 미연결 |
|---|---|---|---|
| G2 철(#36 사람 선택) | local | `acquired:iron_ore` → 철광석 목표 완료 → 성공 +1 | 0 |
| 제작·제련(#54 T05) | full | 원목·작업대·나무 곡괭이·화로·돌 곡괭이·철광석·**철괴 제련**·철 곡괭이 각 진행 보상, 철 곡괭이 목표 +0.5 | 0 |
| 하강(#44 G3) | local | `safe_hold*20` → 하강 완료 → 성공 +1 | 0 |
| G4 다이아(#36 사람 선택) | local | `acquired:diamond` → 다이아 목표 완료 → 성공 +1 | 0 |
| 이번 사전 G4 2회 | local | 완료 없음(시간 비용만 −3) | 0 |
| 이번 A C4 | full | explore 첫 완료 +0.5, 이후 64회는 규칙상 같은 의미 목표라 미지급 | 0 |
| 이번 J C4 | full | explore·escape·원목 수집 각 첫 완료 +0.5, 첫 원목 진행 +1 | 0 |

- 연결이 없는 완료·완료 없는 보상은 모든 trace에서 0이다. 첫 집계는 full의 "같은 의미 목표는 한 번만 +0.5" 규칙에 따른 미지급(A 64, J 42)을 미연결로 셌다. 이는 집계 쪽 오류였다. `already_paid_by_rule`로 구분하도록 고친 뒤 재생했다.
- **미실행:** 실제 게임의 철괴 제련과 다이아 성공 연결은 이전 smoke trace에서만 확인했다. 이번 제한된 진단은 그 단계에 가지 못했다. 사람이 고른 G2/G4 trace는 사람이 후보를 골랐을 뿐이고, 사건과 보상은 실제 게임에서 나왔다. fixture 결과는 쓰지 않았다.

## 비용·시간

- Jev: 이 진단 84요청, US$0.0262(전부 provider 확인 비용). 공용 ledger 합계는 US$0.0354/상한 US$10이다. 이 진단의 자체 정지선은 ledger US$1이었다.
- PC: 사전 G4 약 11분, A/J 진단 약 29분(7B·NanoJev 동시 적재, OOM 없음). 7B 계획 비용은 로컬 GPU라 API 비용 0이다.

## 판단과 넘길 것

- 사전 G4: 후반 탐색·이동·굴착·중단 연결은 작동한다. 다이아 관측은 3분×2회에서 0이다. 후보 반복 결함(`cell_unobserved` 무실패 재제시)은 G4 학습 전에 고칠지 사용자 결정이 필요하다(bridge 변경 → 시계 재인증).
- 계획기: 초기 단계의 반복된 지식/순서 오류가 진행을 막았다. #17에서 §5.5 지식 조회와 입력·검증·재계획 보완을 먼저 하고, 저장한 계획기 상태(2/6 확보)로 보완 전후를 비교한다. 7B 학습은 하지 않는다.
- J 접근은 정상이었다(실행 불가 아님). F의 별도 단축 C4·추가 학습 파일럿은 추가하지 않았다.

## 기록 한계

- **실행한 코드의 정확한 보존:** `runs/issue-16/working.diff`는 실행 직전 tracked 파일(DECISIONS·cli.py)만 담았다. 새 파일 `initial_diagnostics.py`는 untracked라 그때의 사본이 없다. 실행 뒤 이 모듈에서 바꾼 것은 다음과 같다: 보상 재생의 `already_paid_by_rule`/`not_payable` 구분, 사망 벌점을 보상으로 세지 않음, 0틱 단계도 목표 카운터에 반영, critic 초기화 seed, actor hash의 Choice/critic 분리, `repeated_planner_errors`. 후보·선택·실행·계획기 경로(`run_one`, 선택기, `capture_reset`, 상태 선택 규칙)는 바꾸지 않았다. 재생 결과는 수정 전후로 같다(미연결 0, 보상 합 동일).
- **원시 summary의 낡은 필드:** `runs/issue-16/initial/summary.json`의 `rewards`·`linkage`는 수정 전 집계다(A 64·J 42를 미연결로 셈, `status` 없음). 판정에는 `runs/issue-16/rewards-replay.json`을 쓴다. `pre-g4/summary.json`의 에피소드 `reward_total`(234·199)은 `run_one`의 smoke 획득 개수이며 연구 보상이 아니다. 연구 보상 재생 값은 −3이다.
- **초기 actor hash:** 실행 summary에는 전체 모델 hash만 있다(critic 차이로 두 실행이 다름). Choice head 동일성은 저장된 `initial-heads.safetensors`를 실행 뒤 비교해 확인했다.
- **계획기 '제작' 상태:** 고정 인벤토리 규칙(원목 보유·곡괭이 없음)에 맞는 첫 경계인 J 결정 19이며 채택 목표는 원목 수집이다. 제작 목표 결정은 아니므로 #17의 보완 전후 비교에서 약한 상태다.
- **재시도 규칙 해석:** 코드는 run_episode가 S에 주는 최근 실패 3개 창이 비어 있지 않은 첫 결정을 고른다. 이번 실행에는 `failed` 사건이 0이라 결과에 영향이 없다.
