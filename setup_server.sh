#!/bin/bash
# 서울 리전 서버(Ubuntu)에서 한 번만 실행: 키 입력 → 연결 점검 → 24시간 자동 실행 등록
set -e
cd "$(dirname "$0")"

echo "=============================================="
echo "  바이낸스 자동매매 서버 설정"
echo "=============================================="
echo "이 서버의 IP 주소: $(curl -s https://checkip.amazonaws.com || echo 확인실패)"
echo "(바이낸스 API 키의 'IP 제한'에 이 주소를 넣어주세요)"
echo

if ! command -v python3 >/dev/null 2>&1; then
  sudo apt-get update -y && sudo apt-get install -y python3
fi

read -r -p "바이낸스 API Key 붙여넣기: " K
read -r -p "바이낸스 Secret Key 붙여넣기: " S
read -r -p "텔레그램 봇 토큰 붙여넣기: " T
read -r -p "텔레그램 chat_id (TG_CHAT_ID 숫자): " C

umask 077
cat > .env <<EOF
BINANCE_API_KEY=$K
BINANCE_API_SECRET=$S
TG_TOKEN=$T
TG_CHAT_ID=$C
EOF
chmod 600 .env

echo
echo "바이낸스 연결 점검 중..."
python3 autotrade.py --check

sudo tee /etc/systemd/system/autotrade.service >/dev/null <<EOF
[Unit]
Description=Binance autotrade
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=$(pwd)
ExecStart=/usr/bin/python3 $(pwd)/autotrade.py
Restart=always
RestartSec=20
User=$(whoami)

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now autotrade
echo
echo "✅ 설정 완료! 텔레그램에 '자동매매 시작' 메시지가 오면 정상입니다."
echo "   이 창은 닫아도 됩니다. 서버가 24시간 알아서 돌아가요."
