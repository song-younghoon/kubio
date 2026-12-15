# Kubio 릴리스 빌드

선택형 [M23 이식 도구](migrate-cli.md)는 `python3 -B scripts/build_migrate.py --out "$KUBIO_WORK/kubio-migrate"`로 별도 패키징한다. 서버 설치나 일반판·PGO 파이프라인은 바뀌지 않는다. 배포 대상에서 Python 3.11 이상과 신뢰하는 Kubio 검사기를 준비한다.

**M22.5부터** [프로젝트 도구 체인](../rust-toolchain.toml)에 Rust 1.100.1을 고정한다. 두 패키지의 edition은 2024이며 별도 MSRV는 선언하지 않는다. Rust 1.98.0·LLVM 22.1.8로 만든 M19 파일은 당시 소스와 함께 로컬에 보존한다. M22.5의 LLVM은 23.1.5이고 의존성 잠금 파일도 달라져 선택형 PGO는 **새 학습이 필요하다**. 이번 단계에서는 학습이나 발행을 실행하지 않았다. 독립 호스트에서 고정 부하 지연을 검증할 때까지 운영 전환은 보류한다. [후속 검증](deferred-validation.md)과 [M22.5 판정](../bench/M22_5.md)을 확인한다.

일반 배포본은 M18과 같은 `cargo build --release --locked`로 만든다. 프로파일이 필요 없다. M19에서 채택한 선택형 PGO는 Linux x86_64 GNU 전용 명시적 경로다. 두 경로 모두 기본 기능과 HTTP/3를 켠다. [M19 측정 및 한계](../bench/M19.md)와 [수동 CI](../.github/workflows/release-build.yml)를 함께 확인한다.

## 빌드 준비

Python 3.13과 venv, rustup, CC, CMake, GNU binutils, GNU time, OpenSSL과 curl의 HTTP/2 지원이 필요하다. 실행 위치는 저장소 루트다. 작업 폴더는 전용 디스크에 두고 경로에서 공백과 쉼표를 피한다. 의존성은 최초 1회 내려받는다. 설치된 Cargo 캐시는 사용하지 않는다.

```bash
set -euo pipefail
unset KUBIO_WORK RUSTUP_TOOLCHAIN
source scripts/env.sh
rustup toolchain install --no-self-update
rustup show active-toolchain
rustc -Vv
cargo -V
export CARGO_HOME="$KUBIO_WORK/cargo" PYTHONDONTWRITEBYTECODE=1
python3 -m venv "$KUBIO_WORK/venv"
source "$KUBIO_WORK/venv/bin/activate"
python3 -m pip install --no-cache-dir -r tests/requirements.txt
```

[rustup의 프로젝트 설정](https://rust-lang.github.io/rustup/overrides.html)을 사용한다. 상위 셸의 도구 체인 지정이나 디렉터리별 override가 남아 있으면 적용된 버전을 확인한다. 배포 스크립트는 프로젝트에 지정한 정식 버전과 rustc·Cargo 버전이 일치할 때만 진행한다. 사용자 기본 채널을 바꿀 필요가 없다.

## 일반판과 PGO 사전 확인

일반판 계획은 LLVM 도구 없이도 검사할 수 있다. PGO에는 같은 도구 체인의 `llvm-tools-preview`가 필요하다. 기본 경로는 `$(rustc --print sysroot)/lib/rustlib/x86_64-unknown-linux-gnu/bin/llvm-profdata`다. 별도 설치본은 `LLVM_PROFDATA`로 지정할 수 있다. rustc에 내장된 LLVM과 세 자리 버전이 일치해야 한다.

```bash
python3 -B scripts/release.py baseline --dry-run
rustup component add llvm-tools-preview
python3 -B scripts/release.py all --dry-run
python3 -B bench/test_release.py
```

`--dry-run`에서 버전, CPU 기준, 도구 위치와 SHA-256, 빌드·학습 입력 해시를 확인한다. 저장된 입력이나 지정한 프로파일 묶음도 검사하며 컴파일·학습·프로파일 복사는 하지 않는다. 제품 소스와 잠금 파일, 도구 체인, 컴파일 설정, 도구 체인 지정 파일, 빌드 스크립트가 바뀌면 이전 빌드 기록을 거부한다. 원점 및 학습 도구·계획이 바뀌거나 llvm-profdata 버전·해시가 다르면 이전 프로파일을 거부한다.

학습을 별도 승인받은 경우 서버의 관리 소켓이 생긴 뒤 첫 세대가 준비되었는지 `status`로 확인한다. 준비 대기는 3초 이내이며 전체 학습에는 외부 타이머 30초를 적용한다. 기존 코퍼스의 35초보다 짧은 제한이다. TLS 시험 도구와 공통 검증 코드도 학습 입력에 포함한다.

일반판·진단판·PGO는 전용 작업 디렉터리를 각각 만든다. 같은 파일명과 수정 시각을 가진 복사본도 Cargo가 이전 작업의 실행 파일을 재사용할 수 있다. CI는 새 작업 폴더에 빌드하며 작업 간 target 캐시를 복원하지 않는다. 아래의 A·L·I·P는 M19 빌드 과정의 식별자다. M22.5 성능 비교의 A·R·X와 경로를 공유하지 않는다.

## 별도 승인된 선택형 PGO 학습과 검증

아래 절차는 새 학습을 수행할 때만 사용한다.

```bash
python3 -B scripts/release.py all --dry-run
python3 -B scripts/release.py all
python3 -B scripts/release.py baseline
python3 -B scripts/release.py rebuild --arm P
python3 -B scripts/package.py "$KUBIO_WORK/export" --pgo
(cd "$KUBIO_WORK/export" && sha256sum -c SHA256SUMS)
```

`all`은 prepare → instrument → train → merge → build → verify 순서다. 학습은 로컬 임시 인증서와 Rust 원점, 별도 gRPC 백엔드를 쓰며 짧은 실제 트래픽을 발생시킨다. 학습 진행 중 다른 측정이나 컴파일을 실행하지 않는다. [학습 분포](../bench/m19_train.py)는 경로·연결·스트림별 건수를 고정한다. [rustc PGO 절차](https://doc.rust-lang.org/rustc/profile-guided-optimization.html)에 따라 빌드 스크립트와 프로시저 매크로를 대상 프로파일에서 분리하고 계측 서버에만 `LLVM_PROFILE_FILE`을 전달한다.

단계 이름을 `all` 대신 넣어 독립 실행할 수 있다. 모든 단계는 `--dry-run`을 받는다. `baseline`은 A, `lto`는 선별 전용 L, `instrument`는 학습 전용 I, `build`는 P를 만든다. 일반판만 자동화하려면 `prepare`와 `baseline`만 실행하고 `package.py`에서 `--pgo`를 생략한다. [Cargo 프로파일](https://doc.rust-lang.org/cargo/reference/profiles.html)은 일반 release 설정을 그대로 두고 후보 빌드의 자식 프로세스에서만 재정의한다. 충돌할 수 있는 Cargo 설정 파일과 플래그가 있으면 키나 파일 위치를 표시하고 중단한다.

## 중단·복구·재현

- 정상 종료한 단계는 `KUBIO_WORK`의 JSON과 해시로 확인한다. 같은 셸에서 `python3 -B scripts/release.py all --resume --dry-run`으로 남은 단계를 보고 `--dry-run`을 빼면 이어 간다. 검증은 다시 실행한다. 빌드 실패 시 해당 단계가 새로 생성한 target만 정리한다. 강제 종료로 불완전한 target이 남으면 기존 증거를 보관하고 새 전용 폴더를 쓴다.
- 프로파일이 없는 P 빌드, 버전·소스·의존성·기능·플래그·학습 내용 불일치, 계측 프로세스 실패, 잘못된 카운터, Kubio의 프로파일 누락 경고는 배포를 막는다. 학습에 실패한 폴더는 재학습하지 않는다. 새 검증 예산에서 새 전용 폴더를 만든다. 병합만 실패했다면 정상 학습 결과와 단일 raw 해시를 확인하고 `merge`부터 재개한다. 기존 manifest 재병합은 검산으로 끝난다.
- 완료된 번들의 프로파일을 사용할 때는 신뢰 가능한 경로에서 별도 보관한 해시와 대조한 뒤 **새 작업 폴더**에서 다음 명령을 쓴다. 학습을 반복하지 않는다. 일반판 및 선택형을 묶으려면 이어서 `baseline`과 `package.py … --pgo`를 실행한다.

```bash
# PROFILE_DIR에는 동일한 입력으로 새로 검증한 번들의 private/pgo 경로를 지정한다.
python3 -B scripts/release.py build --profile-dir "${PROFILE_DIR:?}" --dry-run
python3 -B scripts/release.py prepare
python3 -B scripts/release.py build --profile-dir "$PROFILE_DIR"
python3 -B scripts/release.py verify
```

- 같은 입력의 바이트 재현에는 툴체인, 시스템 링커·헤더, 소스와 의존성 경로, 기능, 플래그, 병합 파일까지 고정한다. 절대 Cargo 소스 경로가 실행 파일에 들어간다. 전용 CI 이미지에 같은 위치로 작업 볼륨을 마운트하고 `KUBIO_WORK`를 그 안의 비어 있는 전용 경로로 지정한다. 현재 체크아웃의 절대 경로를 Cargo 기본 설정에 쓰지 않는다. 새 학습은 커널·스케줄링에 따라 카운터가 달라진다.
- 배포 서버에는 `general/kubio` 또는 선택한 `pgo/kubio` 하나만 전달한다. `private/`는 경로·심볼 주소가 포함된 링크 맵, 프로파일 및 빌드 기록이다. 디버그 행 번호는 포함하지 않는다. 접근을 제한한 별도 아티팩트 저장소에 보관한다. 압축되지 않은 map이나 프로파일을 Git에 추가하지 않는다.
- M19 공급 파일의 동적 심볼 요구에는 GLIBC_2.38이 있다. 배포 호스트에서 ABI 호환성과 인증서·설정 검증을 확인한다. `verify`는 프로파일, 해시, 버전, 예제 설정을 검증한다. 네트워크 동등성은 [별도 L1](../bench/results/m19/reproduce.md)에서 확인한다. 배포 실패 시 동일 설정으로 검증한 일반판에 복귀한다. 이 자동화는 서비스 기동 설정이나 트래픽을 변경하지 않는다.
