# Kubio 릴리스 빌드

**M21 이후** 기존 dist/m19의 일반판과 선택형 PGO는 M18 소스의 역사적 배포본이다. 최신 작업 트리는 [M22 X](../bench/M22.md)다. 제품 재빌드와 진단에는 서로 다른 `CARGO_TARGET_DIR`을 사용한다. 소스 복사본 사이에 출력을 공유한 뒤에는 깨끗한 빌드와 배포 파일 해시를 대조한다. 고정 부하 지연이 미해결이라 운영 승격을 보류한다. M19 프로파일과 배포 파일을 재사용하거나 덮어쓰지 않는다. 새 PGO 학습과 비교는 [연기 목록](deferred-validation.md)에 있다.

일반 배포본은 M18과 같은 `cargo build --release --locked`로 만든다. 프로파일이 필요 없다. M19에서 채택한 선택형 PGO는 Linux x86_64 GNU 전용 명시적 경로다. 두 경로 모두 기본 기능과 HTTP/3를 켠다. [M19 측정 및 한계](../bench/M19.md)와 [수동 CI](../.github/workflows/release-build.yml)를 함께 확인한다.

## 빌드 준비

Python 3.13과 venv, Rust 1.98.0, CC, CMake, GNU binutils, GNU time, OpenSSL과 curl의 HTTP/2 지원이 필요하다. 실행 위치는 저장소 루트다. 작업 폴더는 전용 디스크에 두고 경로에서 공백과 쉼표를 피한다. 의존성은 최초 1회 내려받는다. 설치된 Cargo 캐시는 사용하지 않는다.

```bash
set -euo pipefail
unset KUBIO_WORK
source scripts/env.sh
export CARGO_HOME="$KUBIO_WORK/cargo" PYTHONDONTWRITEBYTECODE=1
python3 -m venv "$KUBIO_WORK/venv"
source "$KUBIO_WORK/venv/bin/activate"
python3 -m pip install --no-cache-dir -r tests/requirements.txt
```

PGO에는 같은 Rust 도구 체인의 `llvm-tools-preview`가 필요하다. 기본 경로는 `$(rustc --print sysroot)/lib/rustlib/x86_64-unknown-linux-gnu/bin/llvm-profdata`다. 다음은 설치된 Rust를 변경하지 않고 해당 구성 요소만 준비하는 선택지다. 로컬 Rust 배포 매니페스트에 기록된 URL과 SHA-256을 사용한다.

```bash
tools=$(mktemp -d "$KUBIO_WORK/llvm.XXXXXXXX")
python3 - "$tools" <<'PY'
import hashlib, pathlib, subprocess, sys, tomllib
root=pathlib.Path(subprocess.check_output(['rustc','--print','sysroot'], text=True).strip())
manifest=tomllib.loads((root/'lib/rustlib/multirust-channel-manifest.toml').read_text())
item=manifest['pkg']['llvm-tools-preview']['target']['x86_64-unknown-linux-gnu']
dst=pathlib.Path(sys.argv[1])/'tools.tar.xz'
subprocess.run(['curl','-fsS',item['xz_url'],'-o',dst],check=True)
if hashlib.sha256(dst.read_bytes()).hexdigest()!=item['xz_hash']:
    raise SystemExit('LLVM archive SHA-256 mismatch')
subprocess.run(['tar','xJf',dst,'--wildcards','*/bin/llvm-profdata'],cwd=dst.parent,check=True)
PY
export LLVM_PROFDATA=$(find "$tools" -name llvm-profdata -type f -print -quit)
```

## 한 번에 실행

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
python3 -B scripts/release.py prepare
python3 -B scripts/release.py build --profile-dir "$PWD/dist/m19/private/pgo"
python3 -B scripts/release.py verify
```

- 같은 입력의 바이트 재현에는 툴체인, 시스템 링커·헤더, 소스와 의존성 경로, 기능, 플래그, 병합 파일까지 고정한다. 절대 Cargo 소스 경로가 실행 파일에 들어간다. 전용 CI 이미지에 같은 위치로 작업 볼륨을 마운트하고 `KUBIO_WORK`를 그 안의 비어 있는 전용 경로로 지정한다. 현재 체크아웃의 절대 경로를 Cargo 기본 설정에 쓰지 않는다. 새 학습은 커널·스케줄링에 따라 카운터가 달라진다.
- 배포 서버에는 `general/kubio` 또는 선택한 `pgo/kubio` 하나만 전달한다. `private/`는 경로·심볼 주소가 포함된 링크 맵, 프로파일 및 빌드 기록이다. 디버그 행 번호는 포함하지 않는다. 접근을 제한한 별도 아티팩트 저장소에 보관한다. 압축되지 않은 map이나 프로파일을 Git에 추가하지 않는다.
- M19 공급 파일의 동적 심볼 요구에는 GLIBC_2.38이 있다. 배포 호스트에서 ABI 호환성과 인증서·설정 검증을 확인한다. `verify`는 프로파일, 해시, 버전, 예제 설정을 검증한다. 네트워크 동등성은 [별도 L1](../bench/results/m19/reproduce.md)에서 확인한다. 배포 실패 시 동일 설정으로 검증한 일반판에 복귀한다. 이 자동화는 서비스 기동 설정이나 트래픽을 변경하지 않는다.
