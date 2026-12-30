#!/usr/bin/env bash
# 事务管家 · 一键部署（Alibaba Cloud Linux 4 / RHEL 9 系）
# 用法：sudo bash /opt/affair-manager/backend/deploy.sh
#
# 本脚本必须是 LF 换行。从 Windows 传上来带 \r 时，bash 会把 \r 当成参数的一部分，
# 典型症状是 `set: pipefail: invalid option name` 或 `[: 0: integer expression expected`
# （明明用 root 跑却报「需要 root」）。先在服务器上修一次：
#     sed -i 's/\r$//' deploy.sh
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/affair-manager/backend}"
DATA_DIR="${DATA_DIR:-/var/lib/affair-manager}"
LOG_DIR="${LOG_DIR:-/var/log/affair-manager}"
SVC=affair-manager
PORT=8000

C()  { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }
OK() { printf '\033[1;32m    %s\033[0m\n' "$*"; }
WARN(){ printf '\033[1;33m    ! %s\033[0m\n' "$*"; }
die(){ printf '\n\033[1;31m[X] %s\033[0m\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "需要 root：sudo bash $0"

C "0/10 路径检查"
# 解压位置猜错是最常见的失败：tar 的顶层目录可能是 affair-manager/ 也可能是 backend/，
# 解压到 /opt 还是 /opt/affair-manager 结论不同。这里以脚本自身所在目录兜底，
# 只有连脚本旁边都没有 run.py 时才算真的没解压。
if [ ! -f "$APP_DIR/run.py" ]; then
  SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  if [ -f "$SELF_DIR/run.py" ]; then
    WARN "APP_DIR=$APP_DIR 里没有 run.py，改用脚本所在目录：$SELF_DIR"
    APP_DIR="$SELF_DIR"
  fi
fi
[ -f "$APP_DIR/run.py" ] || die "APP_DIR=$APP_DIR 里没有 run.py。
   代码没解压到这个位置。要么先解压，要么用环境变量指定真实位置：
   APP_DIR=/你的/真实/路径 bash $0"
OK "程序盘 $APP_DIR"
echo "    数据盘 $DATA_DIR"
echo "    日志盘 $LOG_DIR"

C "1/10 系统检查"
. /etc/os-release
echo "    $PRETTY_NAME  $(uname -m)"
command -v python3 >/dev/null || die "没有 python3"
python3 -V

C "2/10 时区"
timedatectl set-timezone Asia/Shanghai
timedatectl | grep -i "time zone" || WARN "时区读取失败，不影响启动"

C "3/10 基础依赖"
dnf install -y python3 python3-pip tar curl >/dev/null 2>&1 || dnf install -y python3 python3-pip tar curl
OK "已就绪"

C "4/10 运行用户与目录"
id affair >/dev/null 2>&1 || useradd -r -s /sbin/nologin -d "$DATA_DIR" affair
mkdir -p "$DATA_DIR/backups" "$LOG_DIR"
OK "user=affair  代码=$APP_DIR  数据=$DATA_DIR"

C "5/10 交换分区"
if [ ! -f /swapfile ]; then
  dd if=/dev/zero of=/swapfile bs=1M count=2048 status=none
  chmod 600 /swapfile
  mkswap /swapfile >/dev/null
  swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
  OK "已创建 2G swap"
else
  OK "已存在，跳过"
fi

C "6/10 虚拟环境与依赖（首次约 1-3 分钟，请耐心等）"
cd "$APP_DIR"
[ -x .venv/bin/python ] || python3 -m venv .venv
.venv/bin/pip install -U pip -q
.venv/bin/pip config set global.index-url https://mirrors.aliyun.com/pypi/simple/ >/dev/null
.venv/bin/pip install -r requirements.txt --progress-bar off
.venv/bin/python -c "import fastapi, uvicorn, sqlalchemy, alembic, aiosqlite" || die "依赖安装不完整"
OK "依赖齐了"

C "7/10 配置文件 .env 与密钥"
if [ -f .env ]; then
  OK ".env 已存在，保留原配置（不覆盖已有密钥）"
else
  cat > .env <<EOF
ENV=prod
DATABASE_URL=sqlite+aiosqlite:///$DATA_DIR/affairs.db
DATA_DIR_OVERRIDE=$DATA_DIR
LOG_DIR=$LOG_DIR
SQLITE_WAL=true
ECHO_SQL=false
DISPLAY_TIMEZONE=Asia/Shanghai
SOFT_DELETE_RETENTION_DAYS=30
AUDIT_LOG_RETENTION_DAYS=90
TOOL_WRITE_RATE_LIMIT=60
TOOL_READ_RATE_LIMIT=300
IDEMPOTENCY_TTL_HOURS=24
EVENT_LOG_ENABLED=true
EVENT_FLUSH_WINDOW_SEC=1.0
LOG_LEVEL=INFO
LOG_FORMAT=json
LOG_RETENTION_DAYS=30
AUTO_MIGRATE=false
AUTH_ENABLED=true
# v1.0：不再有全局访问码。用户凭邀请码注册，每人一把自己的访问码。
# 下面两行只作兼容保留，留空即可。
API_TOKEN=
AGENT_TOKEN=
# 生产必须 false：否则任何能从服务器本机发起的请求都免登录
ALLOW_LOCAL_OWNER=false
# 用户必须自己填 API-KEY 才能开会议室；false = 回落服务器全局 Key
MEETING_REQUIRE_USER_KEY=true
AI_KEY_VERIFY_URL=true
BACKUP_ENABLED=true
BACKUP_RETENTION_COUNT=7
BACKUP_ON_STARTUP=true
PIN_MAX_COUNT=5
SORT_WEIGHT_STEP=1000
CORS_ORIGINS=http://127.0.0.1:8000,http://localhost,null
DOCS_PUBLIC=false
EOF
  chmod 600 .env
  OK "已生成新配置"
fi

# 运维台密码 + 用户 Key 的加密主密钥（一次生成，明文只打印一次）
OPS_PLAIN=$(.venv/bin/python -m scripts.gen_secrets --emit-ops-password --no-color 2>/dev/null | tail -1)
if [ "$OPS_PLAIN" = "__EXISTS__" ]; then
  OPS_PLAIN=""
  OK "运维密码与 AI 主密钥已存在，保持不变"
else
  chmod 600 .env
  OK "运维台密码已生成（只显示一次，见文末）"
fi

# 校验：AI_KEY_SECRET 必须在，否则用户存 Key 会 503
grep -q '^AI_KEY_SECRET=.' .env || die "AI_KEY_SECRET 没写进 .env，密钥生成失败"

C "8/10 建表"
.venv/bin/python -m alembic upgrade head 2>&1 | tail -5
TABLES=$(.venv/bin/python -c "
import sqlite3
c=sqlite3.connect('$DATA_DIR/affairs.db')
print(c.execute(\"select count(*) from sqlite_master where type='table'\").fetchone()[0])
")
[ "$TABLES" -ge 30 ] || die "表数量异常（$TABLES 张），迁移没跑完"
OK "表数量 $TABLES"

chown -R affair:affair "$APP_DIR" "$DATA_DIR" "$LOG_DIR"

C "9/10 systemd 服务"
cat > /etc/systemd/system/$SVC.service <<EOF
[Unit]
Description=Affair Manager Backend
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=affair
Group=affair
WorkingDirectory=$APP_DIR
EnvironmentFile=$APP_DIR/.env
Environment=LANG=C.UTF-8
Environment=HOME=$DATA_DIR
Environment=PYTHONUNBUFFERED=1
ExecStart=$APP_DIR/.venv/bin/python run.py --host 0.0.0.0 --port $PORT
Restart=always
RestartSec=3
StandardOutput=append:$LOG_DIR/stdout.log
StandardError=append:$LOG_DIR/stderr.log

[Install]
WantedBy=multi-user.target
EOF

if systemctl is-active --quiet firewalld; then
  firewall-cmd --permanent --add-port=$PORT/tcp >/dev/null
  firewall-cmd --reload >/dev/null
  OK "firewalld 已放行 $PORT"
else
  WARN "firewalld 未运行，跳过（别忘了云安全组）"
fi

systemctl daemon-reload
systemctl enable $SVC >/dev/null 2>&1
systemctl restart $SVC

C "10/10 自检"
for i in $(seq 1 20); do
  if curl -s -m 2 "http://127.0.0.1:$PORT/healthz" | grep -q '"ok":true'; then
    break
  fi
  sleep 1
done

if curl -s -m 3 "http://127.0.0.1:$PORT/healthz" | grep -q '"ok":true'; then
  OK "服务已启动"
  curl -s "http://127.0.0.1:$PORT/healthz"
  echo
else
  echo
  WARN "服务没起来，下面是最近的日志："
  journalctl -u $SVC -n 30 --no-pager || true
  echo
  WARN "如果上面是 Permission denied 且 getenforce = Enforcing，执行："
  echo "    setenforce 0 && systemctl restart $SVC"
  echo "    确认是 SELinux 后：sed -i 's/^SELINUX=enforcing/SELINUX=permissive/' /etc/selinux/config"
  exit 1
fi

IP=$(curl -s -m 3 http://100.100.100.200/latest/meta-data/eipv4 2>/dev/null || true)
PUBLIC="${IP:-<公网IP>}"
printf '\n\033[1;32m================ 部署完成 ================\033[0m\n'
echo "  健康检查   http://127.0.0.1:$PORT/healthz"
echo "  运维台     http://$PUBLIC:$PORT/ops      （需安全组放行 $PORT）"
if [ -n "${OPS_PLAIN:-}" ]; then
  echo
  printf '  运维台密码 \033[1;33m%s\033[0m\n' "$OPS_PLAIN"
  echo "  ★ 只显示这一次，请立刻抄走。丢了只能重置："
  echo "     cd $APP_DIR && sudo -u affair .venv/bin/python -m scripts.gen_secrets --rotate-ops"
else
  echo "  运维台密码 沿用上次生成的那一个（未变更）"
fi
echo
printf '\033[1;36m  ---- 下一步：给自己的手机开一个账号 ----\033[0m\n'
echo "  1) 生成用户注册码（一次 5 条）："
echo "     cd $APP_DIR && sudo -u affair .venv/bin/python -m scripts.gen_invite -n 5"
echo "  2) 手机 App 里填地址 http://$PUBLIC:$PORT，用其中一条码注册，"
echo "     App 会自动给你生成一把访问码（只显示一次，记得抄下来）。"
echo "  3) 想要 AI 助手接入，再生成 AI 注册码："
echo "     sudo -u affair .venv/bin/python -m scripts.gen_invite --kind ai -n 2"
echo
echo "  常用命令："
echo "     systemctl status $SVC          查看状态"
echo "     journalctl -u $SVC -f          实时日志"
echo "     python3 $APP_DIR/logs.py       彩色看请求与事件"
echo "     curl http://127.0.0.1:$PORT/api/v1/auth/ping   看是否需要初始化"
printf '\033[1;32m=========================================\033[0m\n'
