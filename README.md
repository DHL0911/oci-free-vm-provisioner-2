# OCI Always Free VM Provisioner

Cloudflare Workers Cron이 매시 10·25·40·55분(KST)에 GitHub Actions의 실행 상태를 확인합니다. GitHub 자체 예약도 매시 07·22·37·52분에 유지합니다. 두 서비스에서 지연이나 누락이 발생할 수 있고 실제 VM 생성 작업은 GitHub Actions에서 실행됩니다.

수동 실행과 재실행은 허용하지 않습니다. GitHub 자체 예약과 전용 앱의 `oci-clock` 이벤트만 첫 실행에서 처리합니다. `main`에 푸시하면 단위 테스트만 자동 실행합니다.

실행당 최대 13분 30초간 **70초(+0~10초 지터) 간격**으로 OCI `VM.Standard.A1.Flex` (`2 OCPU / 12GB` ↔ `1 OCPU / 6GB` 교대) 생성을 자동 시도합니다.

Secret `OCI_AD`가 `all`이면 리전의 모든 가용 도메인을 시도마다 번갈아 사용합니다. 쉼표로 구분한 이름을 넣으면 그 목록만 사용합니다.

## 자동 예약 운영
- `scheduler/wrangler.jsonc`에 Cloudflare 예약을, `.github/workflows/oci-provision.yml`에 GitHub 예약과 전용 앱의 계정명·발신자 ID를 지정합니다.
- Worker는 공개 HTTP 주소 없이 예약으로만 동작합니다. GitHub App 인증 정보는 암호화된 Worker Secret `GH_APP`에 보관합니다. 설치 토큰은 이 저장소의 Actions 읽기와 Contents 쓰기로 범위를 제한합니다. Contents 쓰기는 GitHub의 `repository_dispatch`에 필요합니다.
- Worker는 대기 중인 실행이나 최근 14분 안에 예약된 시도가 있으면 신호를 보내지 않습니다. 이전 실행이 429 대기 등으로 예약 간격을 넘겨 진행 중이면 다음 실행을 하나만 대기시키고, 이전 실행이 끝난 뒤 이어서 시작합니다. GitHub 자체 예약도 최근 외부 예약을 확인하며, 두 경로는 같은 동시 실행 제한을 공유합니다.
- 워크플로우가 비활성화되면 Worker가 상태만 확인하고 신호를 보내지 않습니다. 상태 확인까지 멈추려면 Cloudflare의 `oci-free-vm-clock-2`에서 Cron Trigger를 제거합니다.

## 안전장치
- **비밀값 격리**: 모든 OCI 인증 정보·OCID·SSH 공개키·Slack 웹훅은 GitHub Encrypted Secrets에만 저장되며 코드와 로그에 출력되지 않습니다.
- **Fail-closed 무료 한도 검증**:
  - 시작 시 설정된 리전이 계정의 **홈 리전**인지 확인합니다.
  - 매 회차 전체 페이지네이션으로 모든 활성 컴파트먼트의 `VM.Standard.A1.Flex` 사용량(한도 `2 OCPU / 12GB`)과 부트·블록 볼륨 사용량(한도 `200GB`, 신규 부트 볼륨 `50GB`)을 합산합니다.
  - 가용 영역 목록이 비거나 이름이 누락된 항목이 있거나 설정한 가용 영역이 목록에 없으면 부트 볼륨 합계를 확정할 수 없어 생성을 보류합니다.
  - 한도 조회가 실패하면(권한·네트워크·429 등) 예외를 무시하지 않고 **생성을 보류**합니다.
  - *(참고: 같은 달 이미 삭제된 A1 인스턴스의 과거 월 누적 OCPU/GB 시간은 Compute API만으로는 조회할 수 없으므로 운영자가 별도 확인해야 합니다.)*
- **중복 생성 방지 (`RUNNING` 확인 및 404 안전 처리)**:
  - `launch_instance` 접수 후 최대 180초간 `get_instance`로 `RUNNING` 도달을 확인합니다.
  - 상태값이 비어 있으면 같은 인스턴스를 다시 조회합니다. 제한 시간까지 상태값을 확인하지 못하면 `UNCONFIRMED_STATE`로 기록하고 추가 생성 없이 워크플로우 비활성화와 Slack 경고를 시도한 뒤 오류로 종료합니다.
  - `get_instance`에서 `404`가 발생해도 권한 부족 또는 반영 지연 가능성이 있으므로 `TERMINATED`로 간주하지 않고, 중복 생성을 막기 위해 워크플로우를 비활성화한 뒤 경고 알림과 비정상 종료(`exit 1`)로 운영자 확인을 요청합니다.
- **종료 순서 및 실패 감지**:
  - 종료 시 **워크플로우 비활성화를 먼저 실행**하고 그 실제 결과를 Slack 알림에 반영합니다.
  - 워크플로우 비활성화 또는 Slack 발송이 실패하면 비정상 종료(`exit 1`)를 반환해 실패가 묻히지 않도록 합니다.
- **429 쿨다운 보존**: `429 TooManyRequests` 시 지수 백오프(`180초 → 360초 → 최대 600초`)를 실제로 대기한 뒤 종료해 `concurrency` 락이 다음 스케줄 실행을 쿨다운 동안 보류합니다.

## 테스트 실행
```sh
python3 -m unittest discover -v
node --test scheduler/worker.test.mjs
```
