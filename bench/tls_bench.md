# TLS 1.3 연결 비용과 CPU 표본

Linux x86_64에서 Python 3.13, OpenSSL 3.5, `tests/requirements.txt`의 h2를 사용한다. 프로파일에는 glibc, C 컴파일러, objdump와 Rust lld 링크 맵이 필요하다. 결과와 판정은 [M7](M7.md)에 기록한다.

## 재현 절차

저장소 루트에서 [공식 Caddy 검증](README.md)과 [테스트 환경 준비](../README.md)를 마친 후 실행한다. 측정 직전과 측정 도중에는 빌드나 다른 부하를 겹치지 않는다. 모든 명령에 같은 로컬 시험용 인증서 디렉터리를 준다. 첫 실행 때 새로 만들고 기본 유효 기간은 하루다. 이 경로에는 시험 키가 있으므로 결과와 함께 저장하지 않는다.

```bash
source scripts/env.sh
python3 -B bench/test_tls_bench.py
cargo build --release --locked
out="$(mktemp -d "$KUBIO_WORK/tls.XXXXXXXX")"
cp "$KUBIO" "$out/original"
cargo rustc --release --locked -- -C link-arg="-Wl,-Map,$out/original.map"
cmp "$out/original" "$KUBIO" || exit 1
cert="$out/certs"
python3 -B bench/tls_bench.py --cert-dir "$cert" --reference --output "$out/reference.json"
python3 -B bench/tls_bench.py --cert-dir "$cert" --output "$out/tls.json"
python3 -B bench/tls_bench.py --cert-dir "$cert" --profile-map "$out/original.map" --output "$out/profile.json"
```

- `--reference`는 [기존 연결 시험](connections.md)의 `measure_requests`를 그대로 실행한다. 기본 그룹 전체 협상, 재사용, P-256 제한 전체 협상을 직렬 클라이언트 하나로 재검증한다.
- 기본 실행은 0.5초 예열 후 3초 측정을 서버마다 2회 교차한다. 32개 시료가 모두 있어야 요약을 쓴다. `--profile extended --formal`은 15초 예열, 60초 측정, 5회 교차로 총 80개 시료를 수집한다. 두 조건의 측정을 분리한다.
- 새 파일을 지정하면 매 시료마다 체크포인트를 갱신한다. 중단 후 같은 명령과 출력 경로에 `--resume`을 더한다. 실행 파일, 시험 코드, 설정, 환경과 인증서 지문을 대조하고 완료한 시료의 순서와 집계가 맞아야 이어간다.
- 최적화 실험은 변경 전 바이너리와 맵을 보존한 뒤 새 release와 새 맵도 위와 같은 방법으로 대조한다. 새 파일을 지정하고 `--previous-sha "$(sha256sum "$out/original" | cut -d' ' -f1)"`를 추가한다. `executable.kubio.sha256`과 `previous_sha256`을 함께 확인한다.

## 측정과 검증

모든 요청은 직접 띄운 루프백 서버의 `GET /probe`다. TLS 1.3, ALPN `http/1.1`, 임시 CA와 `manual.test` 이름 검증을 유지한다. 준비 단계에 서버 인증서의 DER SHA-256도 대조한다. 성공은 HTTP/1.1 상태 200, Content-Type, 길이 2, 본문 `ok`가 모두 맞아야 한다. 접근 로그·압축·HTTP/3은 양쪽 모두 끈다. 이 비용 측정은 1 KiB 프록시 지속 처리량과 구분한다.

사용 가능한 마지막 논리 CPU 여섯 개 중 앞의 두 개를 서버에 할당한다. 직렬은 발생기 프로세스 한 개, 병렬은 네 개를 각각 다른 CPU에 고정한다. 각 프로세스는 동시에 요청 하나만 처리한다. 서버 RSS 256 MiB, 새 계측 방식의 발생기 워커 RSS 합계 512 MiB가 상한이다. 부모가 약 100ms마다 확인하며 소켓 제한은 3초다. 워커별 전송 오류가 5건을 넘거나 재사용 소켓이 끊기거나 TLS 및 응답 검증이 실패하면 중단한다. 계측 단계의 워커 제한 시간은 예열과 측정 합계에 12초를 더한다.

| 모드 | 연결과 성공 집계 |
|---|---|
| full | 매번 새 TCP와 전체 TLS 협상을 수행한다. 기존 `connect()`의 재개 금지 검사를 통과해야 한다. |
| resume | 예열 중 첫 GET 후 받은 티켓을 같은 워커의 다음 새 연결에 제시한다. 응답을 확인한 뒤 받은 티켓으로 갱신한다. `session_reused`가 참인 경우만 성공 RPS와 지연에 포함한다. 전체 협상으로 끝난 유효 응답은 `fallback_full`과 `full`에 겹쳐 기록하므로 합산하지 않는다. |
| reuse | 예열 때 검증한 TLS 소켓을 그대로 유지하며 자동 재접속을 끈다. 측정 중 협상 수는 0이다. `warmup_last_handshake`에 초기 협상을 남긴다. |

기본 그룹을 주 비교로 삼는다. 클라이언트만 P-256으로 제한하는 항목은 진단용이다. 서버의 ECDSA P-256 인증서 키와 협상한 키 교환 그룹을 구분한다. [RFC 8446의 ServerHello](https://www.rfc-editor.org/rfc/rfc8446.html#section-4.1.3)와 [key_share](https://www.rfc-editor.org/rfc/rfc8446.html#section-4.2.8), [IANA 그룹 번호](https://www.iana.org/assignments/tls-parameters/tls-parameters.xhtml#tls-parameters-8)를 따라 CPython OpenSSL 메시지 콜백에서 HelloRetryRequest(HRR)의 고정 Random과 최종 그룹 번호를 읽는다. `groups`와 `hrr`은 본문까지 검증한 새 연결만 센다. 인증서나 핸드셰이크 원문, 티켓은 저장하지 않는다. 콜백과 첫 바이트 계측 비용이 포함되므로 이전 직렬 수치와 비교할 때는 `--reference`를 사용한다.

`latency`는 성공 응답의 p50·p95·p99(ms)를 담는다. 워커별 히스토그램을 합친 뒤 순위를 계산한다. 10ms 이하는 1µs, 그 위는 1ms 단위로 올린다.

| 필드 | 시작과 끝 |
|---|---|
| tcp | 클라이언트 생성 직전부터 TCP 연결 직후까지 |
| tls | TLS 래핑 시작부터 협상 완료까지 |
| first_byte_from_get | GET 전송 직전부터 복호화한 응답 버퍼에서 처음 바이트를 읽을 수 있을 때까지 |
| after_first_byte | 첫 바이트 관측부터 본문 검증 완료까지 |
| total | 연결 또는 기존 소켓 요청 시작부터 검증 완료까지 |

각 단계의 백분위수는 독립적으로 산출한다. 성공 RPS의 분모에는 연결 정리와 마지막 요청 대기도 포함한다. 서버 CPU는 /proc의 user와 system 차이, 발생기 CPU는 각 워커의 프로세스 CPU 시간 합계다. 성공당 서버 CPU에는 실패와 전체 협상 전환이 사용한 시간도 포함된다.

## CPU 프로파일

`--profile-map`은 Kubio만 별도로 실행한다. 기본 그룹, P-256 한정, P-384 한정을 네 프로세스로 각각 0.5초 예열하고 4초간 새 연결 전체 협상을 2회 측정한다. 개발 절차 변경 전 M7 원본은 0.25초 예열 후 8초 1회다. P-384 한정은 기본 그룹과 실제 선택 그룹이 같을 때 HRR 유무에 따른 차이를 확인하는 대조군이다. 그룹을 제한하면 클라이언트의 초기 키 생성 비용도 바뀌므로 시간 차이 전체를 HRR 비용으로 해석하지 않는다.

`tls_profile.py`는 실행 파일과 lld 맵의 .text 시작 주소와 길이를 대조한다. 임시 디렉터리에서 만든 [표본 수집기](tls_profile.c)를 해당 Kubio 자식에 한해 로드한다. glibc `profil()`과 1ms를 요청한 ITIMER_PROF를 사용한다. 기존 커널 성능 계측 권한은 바꾸지 않는다. 프로세스 시작부터 종료까지의 .text 명령 주소를 2바이트 단위로 집계하고 심볼별 횟수를 `profile.symbols`에 보존한다. 동일 주소의 심볼이 여러 개면 첫 이름을 사용한다. 주소에 대응하는 심볼이 없으면 `(unmapped)`로 센다. 분모 `text_samples`는 실행 파일 본체에서 포착한 표본만 포함한다. 외부 공유 라이브러리와 커널에 쓰인 시간이나 비동기 시그널의 손실은 이 비율로 알 수 없다. 측정 구간의 총 CPU 시간은 별도 /proc 계측으로 확인한다. 표본 수집을 켠 구간의 RPS는 서버 간 순위에 사용하지 않는다.
