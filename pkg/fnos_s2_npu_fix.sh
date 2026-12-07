#!/bin/bash
# ==============================================================================
# fnOS S2 (RK3568 / RKNPU lite) NPU 占用率 + 人脸识别修复脚本
# ------------------------------------------------------------------------------
# 解决的问题：
#   1) 监控面板有 NPU 栏但一直 0%（库版本不匹配 + 用户态无设备权限）
#   2) 相册"使用人脸识别"回退到 CPU/ONNX，不调用 NPU
#
# 修复内容（全部幂等，可重复执行）：
#   C. txt2vec / img2vec 剥 core_mask -> RK3568 是 RKNPU lite，不支持 core_mask
#   D. face_det ONNX->RKNN 转换器     -> 绕过 ai_manager 永久降级 ONNX 的失败记忆
#   E. 重启服务并输出验证信息
#
# 用法：
#   sudo bash fnos_s2_npu_fix.sh            安装 / 重新安装修复
#   sudo bash fnos_s2_npu_fix.sh rollback   回退到修复前状态
#
# 回退说明：所有被替换的程序都备份为 *.real，rollback 会还原它们；
#           libhwinfo 链接恢复为 0.8（若原先是 0.8）。
#
# 适用设备：fnOS S2 / RK3568（RKNPU lite），RKNN 运行时已安装：
#   /var/apps/trim.ai-runtime-rk3568/target
# ==============================================================================

set -u

ACTION="${1:-install}"
SCRIPT_NAME="$(basename "$0")"

AI_DIR=/usr/trim/lib/ai_manager
FACE_BIN="$AI_DIR/com.trim.face_det/cp311/face_det.bin"
TXT_BIN="$AI_DIR/com.trim.txt2vec/cp311/txt2vec.bin"
IMG_BIN="$AI_DIR/com.trim.img2vec/cp311/img2vec.bin"

HWINFO_LINK=/usr/trim/lib/libhwinfo.so.0
HWINFO_07=/usr/trim/lib/libhwinfo.so.0.7
HWINFO_08=/usr/trim/lib/libhwinfo.so.0.8

RKROOT=/var/apps/trim.ai-runtime-rk3568/target
RKMODELS="$RKROOT/models"
RKPENV="$RKROOT/penv/lib/python3.11/site-packages"
DET_MODEL="$RKMODELS/face_det.rk3568.rknn"
REC_MODEL="$RKMODELS/face_rec.rk3568.rknn"

LOG=/tmp/fnos_s2_npu_fix.log

log() { echo "[$(date '+%F %T')] $*"; }

# ---- 必须以 root 运行 ----
if [ "$(id -u)" -ne 0 ]; then
  echo "ERROR: 本脚本需要 root 权限，请用: sudo bash $SCRIPT_NAME" >&2
  exit 1
fi

exec > >(tee -a "$LOG") 2>&1
log "========== $ACTION 开始 =========="

# ------------------------------------------------------------------------------
# 备份原始二进制：仅当 .real 不存在，且当前文件确实是 ELF 时才备份。
# 这样重复执行不会把包装器误当成原始程序备份。
# ------------------------------------------------------------------------------
backup_real() {
  local bin="$1"
  [ -f "$bin" ] || return 0
  if [ -e "${bin}.real" ]; then
    log "备份已存在，跳过: ${bin}.real"
    return 0
  fi
  if head -c 4 "$bin" 2>/dev/null | grep -qa ELF; then
    cp -a "$bin" "${bin}.real"
    log "已备份原始程序: ${bin}.real"
  else
    log "WARN: $bin 不是原始 ELF 且无 .real，跳过安装以免破坏"
    return 1
  fi
}

# ------------------------------------------------------------------------------
# 通用包装器：剥掉 RK3568 不支持的 --rknn_core_mask 参数
# ------------------------------------------------------------------------------
install_strip_wrapper() {
  local bin="$1"
  [ -f "$bin" ] || { log "SKIP 不存在: $bin"; return 0; }
  backup_real "$bin" || return 0
  rm -f "$bin"
  cat > "$bin" <<'WRAP'
#!/bin/bash
# RK3568 = RKNPU lite，不支持 --rknn_core_mask；剥掉后再交给原始程序。
args=(); skip=0
for a in "$@"; do
  if [ "$skip" = 1 ]; then skip=0; continue; fi
  case "$a" in
    --rknn_core_mask) skip=1; continue ;;
    --rknn_core_mask=*) continue ;;
  esac
  args+=("$a")
done
exec "$(dirname "$0")/$(basename "$0").real" "${args[@]}"
WRAP
  chmod 755 "$bin"
  log "已安装 core_mask 剥除包装器: $bin"
}

# ------------------------------------------------------------------------------
# face_det 包装器：把 ai_manager 下发的 ONNX 启动命令改写成 RKNN。
# ai_manager 内部 failedBootCmdCache 会在 core_mask 失败后永久降级 ONNX，
# 重启 ai_manager 也清不掉，所以只能从启动命令层面转换。
# ------------------------------------------------------------------------------
install_face_converter() {
  [ -f "$FACE_BIN" ] || { log "SKIP 不存在: $FACE_BIN"; return 0; }
  backup_real "$FACE_BIN" || return 0
  rm -f "$FACE_BIN"
  cat > "$FACE_BIN" <<'WRAP'
#!/bin/bash
# RK3568 is RKNPU lite. fnOS ai_manager permanently degrades to ONNX after
# core_mask boot failures. This wrapper converts its ONNX boot cmd to RKNN
# so face detection actually runs on the NPU.
REAL="$(dirname "$0")/$(basename "$0").real"
RKROOT=/var/apps/trim.ai-runtime-rk3568/target
RKMODELS="$RKROOT/models"
RKPENV="$RKROOT/penv/lib/python3.11/site-packages"

is_onnx=0; skip_next=0; sock=""; loglvl="info"; args=()
for a in "$@"; do
  if [ "$skip_next" = 1 ]; then skip_next=0; continue; fi
  case "$a" in
    ONNX) is_onnx=1; args+=("$a"); continue ;;
    --rknn_core_mask) skip_next=1; continue ;;
    --rknn_core_mask=*) continue ;;
    --socket_path=*) sock="${a#--socket_path=}" ;;
    --log_level=*)   loglvl="${a#--log_level=}" ;;
  esac
  args+=("$a")
done

if [ "$is_onnx" = 1 ] \
   && [ -f "$RKMODELS/face_det.rk3568.rknn" ] \
   && [ -f "$RKMODELS/face_rec.rk3568.rknn" ]; then
  export PYTHONPATH="$RKPENV"
  export LD_LIBRARY_PATH="/usr/trim/lib:$RKROOT/lib:${LD_LIBRARY_PATH}"
  [ -z "$sock" ] && sock=/run/com.trim.face_det_internal.sock
  echo "[face_det wrapper] $(date '+%F %T') converting ONNX -> RKNN (RK3568)" >> /tmp/face_det_wrapper.log
  exec "$REAL" --model_format RKNN \
    --det_rknn_model "$RKMODELS/face_det.rk3568.rknn" \
    --rec_rknn_model "$RKMODELS/face_rec.rk3568.rknn" \
    --log_level "$loglvl" --socket_path "$sock"
fi
exec "$REAL" "${args[@]}"
WRAP
  chmod 755 "$FACE_BIN"
  log "已安装 ONNX->RKNN 转换包装器: $FACE_BIN"
}

# ------------------------------------------------------------------------------
# 回退
# ------------------------------------------------------------------------------
do_rollback() {
  log "---- 停止 ai_manager ----"
  systemctl stop ai_manager 2>/dev/null || true

  for bin in "$FACE_BIN" "$TXT_BIN" "$IMG_BIN"; do
    if [ -e "${bin}.real" ]; then
      mv -f "${bin}.real" "$bin"
      chmod 755 "$bin"
      log "已还原: $bin"
    fi
  done

  if [ -L "$HWINFO_LINK" ] && [ -e "$HWINFO_08" ]; then
    ln -sfn "$HWINFO_08" "$HWINFO_LINK"
    log "libhwinfo.so.0 已恢复指向 0.8"
  fi

  log "---- 启动 ai_manager ----"
  systemctl start ai_manager 2>/dev/null || true
  log "========== rollback 完成 =========="
}

# ------------------------------------------------------------------------------
# 安装
# ------------------------------------------------------------------------------
do_install() {

  # RKNN 模型检查
  log "---- RKNN 模型检查 ----"
  if [ -f "$DET_MODEL" ] && [ -f "$REC_MODEL" ]; then
    ls -lh "$DET_MODEL" "$REC_MODEL"
  else
    log "WARN: RKNN 模型缺失，ONNX->RKNN 转换将不会触发"
  fi

  # C/D. 停服务、装包装器
  log "---- C/D. 安装包装器 ----"
  systemctl stop ai_manager 2>/dev/null || true
  sleep 2
  pkill -f '/usr/trim/lib/ai_manager/com.trim.face_det/cp311/face_det.bin' 2>/dev/null || true
  pkill -f '/usr/trim/lib/ai_manager/com.trim.txt2vec/cp311/txt2vec.bin' 2>/dev/null || true
  pkill -f '/usr/trim/lib/ai_manager/com.trim.img2vec/cp311/img2vec.bin' 2>/dev/null || true
  sleep 1
  install_strip_wrapper "$TXT_BIN"
  install_strip_wrapper "$IMG_BIN"
  install_face_converter

  # E. 重启服务
  log "---- E. 重启服务 ----"
  systemctl start ai_manager 2>/dev/null || true
  systemctl restart sysinfo_service resmon_service 2>/dev/null || true
  sleep 4

  log "---- 验证信息 ----"
  log "服务状态:"
  systemctl is-active ai_manager sysinfo_service resmon_service 2>/dev/null || true
  log "NPU 设备节点:"
  ls -l /dev/dri/card* 2>/dev/null || true
  log "face_det 包装器首行:"
  head -n 2 "$FACE_BIN" 2>/dev/null
  log "NPU 底层负载(空闲通常为 0):"
  cat /proc/rknpu/load 2>/dev/null || true
  log "========== install 完成 =========="
  log "下一步: 去相册重新点一次『使用人脸识别』，然后执行:"
  log "  grep -aE 'model_format:|RKNN pools' /usr/trim/logs/ai_manager/com.trim.face_det/stdout.log | tail -5"
  log "  看到 model_format:RKNN 和 RKNN pools loaded 即表示走 NPU 成功"
}

case "$ACTION" in
  install)   do_install ;;
  rollback)  do_rollback ;;
  *)
    echo "用法: sudo bash $SCRIPT_NAME [install|rollback]" >&2
    exit 2
    ;;
esac
