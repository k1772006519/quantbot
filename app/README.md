# 퀀트봇 안드로이드 앱

미국주식 AI 퀀트봇(Python v2.1, 모의 운용) 대시보드를 Capacitor로 감싼 안드로이드 앱.
**조회 전용** — 실전 매수·매도 버튼과 잠금 해제 기능이 없다.

- appId: `app.quantbot.ops` / appName: `퀀트봇`
- Capacitor 8.6.3, webDir `www` (로컬 번들만 사용, 원격 URL 없음)
- 웹 번들: `www/` (다른 에이전트가 작성, `READY.md` 마커로 확인)
- 버전: 1.0 (versionCode 1), minSdk 24, targetSdk 36, compileSdk 36

## 빌드 (GitHub Actions)

이 VM에서는 샌드박스 정책상 Java 프로세스의 이그레스 TCP가 차단돼 Gradle이
의존성을 받을 수 없으므로, 클라우드 빌드를 사용한다 (상세: `../BUILD-NOTES.md`).

- 워크플로우: 저장소 루트 `.github/workflows/android-apk.yml`
  (원본은 이 프로젝트의 `.github/workflows/android-apk.yml` — GitHub는
  루트 위치의 워크플로우만 실행하므로 푸시 시 루트에도 같은 파일을 둔다)
- 트리거: `main`에 `app/**` 변경 푸시, 또는 수동 실행(workflow_dispatch)
- 결과물: `quantbot-debug-apk` 아티팩트 (`app-debug.apk`, debug 서명)
- 받는 방법: `gh run download <run-id> -n quantbot-debug-apk`

## 로컬 빌드 (이 VM — 현재 불가)

```sh
# 선행: JDK 17 + Android SDK는 app/ 아래에 이미 설치됨
./../build.sh assembleDebug   # app/quantbot-app/android 에서 실행됨
```

로컬 빌드가 막히는 이유와 시도 기록은 `../BUILD-NOTES.md` 참고.
정책이 바뀌면 로컬 빌드를 다시 시도할 것 (APK 검증은 aapt2/apksigner로 수행).

## 구조

```
quantbot-app/
  package.json / capacitor.config.ts   Capacitor 설정
  www/                                 웹 번들 (index.html, app.js, styles.css, data.json)
  android/                             Capacitor 생성 네이티브 프로젝트 (Gradle 8.14.3, AGP 8.13.0)
  .github/workflows/android-apk.yml    클라우드 빌드 워크플로우 (원본)
```
