# 빌드 노트 (개발자용)

## 사용자 Windows PC / 일반 Windows 개발 환경

```powershell
cd quant-bot-rust
cargo test                     # 단위 118 + 퍼징 11 + 통합 7 = 136 통과
cargo build --release          # target\release\quant_bot.exe
```

- Rust 1.81 이상, MSVC 또는 GNU 툴체인 어느 쪽이든 빌드됩니다.
- `rusqlite` 는 `bundled` 라 SQLite 를 따로 설치할 필요가 없습니다.
- 한글 폰트(나눔고딕)는 `assets/NanumGothic-Regular.ttf` 로 `include_bytes!` 되어 실행 파일에 들어갑니다.

## 이 저장소를 만든 리눅스 컨테이너에서의 크로스 컴파일 기록

이 환경에는 `cc`/`gcc`가 없어서 **Zig 0.17.1**(`~/.local/zig/zig`, lib 는 `/workspace/.tmp/zigfull/zig-x86_64-linux-0.17.1/lib`)을
C 컴파일러·링커로 사용했습니다. `~/.cargo/config.toml` 에 다음 타깃 설정이 들어 있습니다.

```toml
[target.x86_64-unknown-linux-gnu]
linker = "cc-zig-linux"

[target.x86_64-pc-windows-gnu]
linker = "cc-zig-win"
ar = "ar-zig"

[env]
CC = "cc-zig-linux"
AR = "ar-zig"
CC_x86_64_pc_windows_gnu = "cc-zig-win"
AR_x86_64_pc_windows_gnu = "ar-zig"
HOST_CC = "cc-zig-linux"
ZIG_LIB_DIR = "/workspace/.tmp/zigfull/zig-x86_64-linux-0.17.1/lib"
```

- `cc-zig-linux` : `zig cc -target x86_64-linux-gnu` (cargo/cc-rs 의 `--target=` 인자는 제거)
- `cc-zig-win` : 파이썬 래퍼. `rustc` 가 주는 gcc 스타일 인자를 zig 링커용으로 변환한다.
  - `--target=…`, `-nodefaultlibs`, `-Wl,-Bdynamic`, `-Wl,-Bstatic` 제거
  - `-lNAME` → `-L` 경로에 `libNAME.a` 가 있으면 그 파일로 치환 (winapi/windows import 라이브러리)
  - `-lmsvcrt/-lmingwex/-lmingw32`, `-l:libpthread.a` 는 zig 기본 라이브러리가 대신하므로 제거
  - `-lsynchronization` → `-lkernel32`
  - `-lgcc_eh` 는 반드시 남겨야 한다(빼면 `_Unwind_Resume` 미정의로 링크 실패)
- `x86_64-w64-mingw32-dlltool` → `zig dlltool` (windows-sys 빌드 스크립트가 호출)
- `x86_64-w64-mingw32-ar` → `zig ar`

빌드 명령:

```bash
cargo build --release --target x86_64-pc-windows-gnu
# 산출물: target/x86_64-pc-windows-gnu/release/quant_bot.exe (PE32+ GUI, 약 18MB)
```

## 자체 점검

```bash
./quant_bot --selfcheck      # 결과를 selfcheck.txt 로 남기고, 실패가 있으면 종료코드 1
```

DB·설정·전략·안전장치(3중 격리·NaN)·DCA·포지션 계산·야후 시세/환율까지 25개 항목을 확인한다(v3.1 실측: 25/25 PASS).

실네트워크: `cargo test --test live_network -- --ignored` — 야후 시세/환율/VIX, 토스 미설정 오류, 임시 DB 모의 사이클 1회(회계 항등식 유지)까지 5종.
