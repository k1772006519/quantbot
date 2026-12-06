import type { CapacitorConfig } from '@capacitor/cli';

const config: CapacitorConfig = {
  appId: 'app.quantbot.ops',
  appName: '퀀트봇',
  webDir: 'www',
  // 중요: 원격 URL(server.url)을 쓰지 않습니다. 빌드된 파일을 로컬 번들로 묶어야
  // 앱스토어 최소 기능(4.2) 심사에 부합합니다. server.url은 개발용 라이브 리로드 전용입니다.
  // 이 앱은 모의(PAPER) 운용 대시보드이며, 실전 매수·매도 기능은 없습니다.
  server: {
    androidScheme: 'https',
  },
};

export default config;
